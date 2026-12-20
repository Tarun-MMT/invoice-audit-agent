import os 
import time 
from pathlib import Path
from typing import Type,TypeVar
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
CONTRACTS_DIR = DATA_DIR / "contracts"
BILLS_DIR = DATA_DIR / "sample_bills"
RENDERED_DIR = DATA_DIR / "rendered_pages"
CHROMA_DIR = DATA_DIR / "chroma_db"
DB_PATH = DATA_DIR / "procurement.db"

for folder in (CONTRACTS_DIR, BILLS_DIR, RENDERED_DIR, CHROMA_DIR):
    folder.mkdir(parents=True, exist_ok=True)

load_dotenv(ROOT_DIR / ".env")

FLASH_MODEL = "gemini-3.5-flash-lite"
EMBED_MODEL = "gemini-embedding-001"

T = TypeVar("T", bound=BaseModel)

def get_gemini_client() -> genai.Client:
    raw_key = os.getenv("GEMINI_API_KEY","")
    clean_key = raw_key.strip().strip("").strip("'")
    if not clean_key:
        raise RuntimeError("GEMINI_API_KEY is missing, Add it to your .env file without quotes.")
    return genai.Client(api_key=clean_key)

def call_with_retry(fn, *args, max_retries: int = 5, **kwargs):
    """Execute a Gemini API call with prgressive backoff on 429/503 transient errors."""
    for attempt in range(max_retries):
        try:
            return fn(*args,**kwargs)
        except Exception as exc:
            msg = str(exc).lower()
            is_transient = any(code in msg for code in ("429","503","resource exhausted","unavailable"))
            if not is_transient or attempt == max_retries - 1:
                raise
            wait_sec = 10 * (attempt + 1)
            print(f"[rate-limit] Transient API error ({exc}); retrying in {wait_sec}s...")
            time.sleep(wait_sec)

def generate_structured(contents: list, schema: Type[T], model: str = FLASH_MODEL) -> T:
    """Call Gemini and validate the response directly into a Pydantic model."""
    client = get_gemini_client()
    response = call_with_retry(
        client.models.generate_content,
        model=model,
        contents=contents,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=schema,
            temperature=0.0,
        ),
    )
    if response is None or not response.text:
        raise ValueError("Gemini returned an empty response body.")
    return schema.model_validate_json(response.text)

def get_embedding(text: str, model: str = EMBED_MODEL) -> list[float]:
    """Generate a dense embedding vector for contract indexing or retrieval."""
    client = get_gemini_client()
    res = call_with_retry(
        client.models.embed_content,
        model=model,
        contents=text,
    )
    if res is None or not res.embeddings or not res.embeddings[0].values:
        raise ValueError("Gemini returned an empty embedding response.")
    return res.embeddings[0].values

