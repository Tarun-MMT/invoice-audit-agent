import json
import os
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeVar

from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, ValidationError

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
CONTRACTS_DIR = DATA_DIR / "contracts"
BILLS_DIR = DATA_DIR / "sample_bills"
RENDERED_DIR = DATA_DIR / "rendered_pages"
CHROMA_DIR = Path(os.getenv("CHROMA_DB_DIR", str(DATA_DIR / "chroma_db")))
DB_PATH = Path(os.getenv("PO_LEDGER_DB_PATH", str(DATA_DIR / "po_ledger.db")))

for folder in (CONTRACTS_DIR, BILLS_DIR, RENDERED_DIR, CHROMA_DIR):
    folder.mkdir(parents=True, exist_ok=True)

load_dotenv(ROOT_DIR / ".env")

# Item #82: Environment-configurable model identifiers with verified defaults
FLASH_MODEL = os.getenv("GEMINI_FLASH_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
FALLBACK_FLASH_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "").strip()
ALLOW_MODEL_FALLBACK = os.getenv("GEMINI_ALLOW_FALLBACK", "false").strip().lower() in {"1", "true", "yes"}
EMBED_MODEL = os.getenv("GEMINI_EMBED_MODEL", "gemini-embedding-001").strip() or "gemini-embedding-001"
REQUEST_TIMEOUT_MS = int(os.getenv("GEMINI_TIMEOUT_MS", "45000"))

T = TypeVar("T", bound=BaseModel)

# Approximate USD pricing per 1M tokens for cost estimation (#86)
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-flash-lite": (0.075, 0.30),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.0-flash": (0.10, 0.40),
    "gemini-embedding-001": (0.02, 0.00),
}

SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
    re.compile(r"(?i)(api[_-]?key|token|authorization|secret)\s*[:=]\s*['\"]?[^\s'\",}]+"),
)


def redact_sensitive(text: str) -> str:
    """Item #87: Strip API keys, bearer tokens, and raw credentials before logging or returning errors."""
    cleaned = str(text or "")
    for pat in SECRET_PATTERNS:
        cleaned = pat.sub("[REDACTED_SECRET]", cleaned)
    return cleaned


class RetryExhaustedError(RuntimeError):
    """Item #80: Raised when all transient retry attempts have been exhausted."""


class MalformedModelResponseError(ValueError):
    """Item #81: Raised when Gemini returns unparseable or schema-invalid JSON."""


@dataclass
class AuditTelemetry:
    """Items #84, #85, #86: Per-audit tracker for model versions, latency, tokens, and estimated USD cost."""

    models_used: list[str] = field(default_factory=list)
    api_calls: int = 0
    total_latency_ms: float = 0.0
    prompt_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    fallback_events: list[str] = field(default_factory=list)

    def record_call(
        self,
        model: str,
        latency_ms: float,
        prompt_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        if model and model not in self.models_used:
            self.models_used.append(model)
        self.api_calls += 1
        self.total_latency_ms = round(self.total_latency_ms + latency_ms, 2)
        self.prompt_tokens += max(int(prompt_tokens or 0), 0)
        self.output_tokens += max(int(output_tokens or 0), 0)

        in_rate, out_rate = MODEL_PRICING_PER_1M.get(model, (0.15, 0.60))
        call_cost = (
            (self.prompt_tokens if False else max(int(prompt_tokens or 0), 0)) / 1_000_000.0
        ) * in_rate + (max(int(output_tokens or 0), 0) / 1_000_000.0) * out_rate
        self.estimated_cost_usd = round(self.estimated_cost_usd + call_cost, 6)

    def to_dict(self) -> dict[str, Any]:
        return {
            "models_used": list(self.models_used),
            "api_calls": self.api_calls,
            "total_latency_ms": self.total_latency_ms,
            "prompt_tokens": self.prompt_tokens,
            "output_tokens": self.output_tokens,
            "estimated_cost_usd": self.estimated_cost_usd,
            "fallback_events": list(self.fallback_events),
        }


_ACTIVE_TELEMETRY: AuditTelemetry | None = None
_CLIENT_SINGLETON: Any | None = None
_VERIFIED_MODELS_CACHE: dict[str, bool] = {}


def start_audit_telemetry() -> AuditTelemetry:
    global _ACTIVE_TELEMETRY
    _ACTIVE_TELEMETRY = AuditTelemetry()
    return _ACTIVE_TELEMETRY


def get_active_telemetry() -> AuditTelemetry | None:
    return _ACTIVE_TELEMETRY


def set_gemini_client(client: Any | None) -> None:
    """Inject a custom or mock client (Item #89) or reset the singleton when None."""
    global _CLIENT_SINGLETON
    _CLIENT_SINGLETON = client


def get_gemini_client() -> Any:
    """Item #79 & #88: Reuse a singleton Gemini client configured with explicit HTTP request timeout."""
    global _CLIENT_SINGLETON
    if _CLIENT_SINGLETON is not None:
        return _CLIENT_SINGLETON

    raw_key = os.getenv("GEMINI_API_KEY", "")
    clean_key = raw_key.strip().strip('"').strip("'")
    if not clean_key:
        raise RuntimeError("GEMINI_API_KEY is missing. Add it to your .env file without quotes.")

    _CLIENT_SINGLETON = genai.Client(
        api_key=clean_key,
        http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS),
    )
    return _CLIENT_SINGLETON


def verify_model_availability(model_name: str, client: Any | None = None) -> bool:
    """Item #76: Verify that a configured Gemini model identifier exists and is accessible."""
    if not model_name:
        return False
    if model_name in _VERIFIED_MODELS_CACHE:
        return _VERIFIED_MODELS_CACHE[model_name]

    active_client = client or get_gemini_client()
    try:
        active_client.models.get(model=model_name)
        _VERIFIED_MODELS_CACHE[model_name] = True
        return True
    except genai_errors.APIError as exc:
        if getattr(exc, "code", None) in {400, 404}:
            _VERIFIED_MODELS_CACHE[model_name] = False
            return False
        raise


TRANSIENT_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})


def _is_transient_api_error(exc: Exception) -> bool:
    """Item #78: Classify transient vs permanent errors using structured google.genai.errors.APIError first."""
    if isinstance(exc, genai_errors.APIError):
        code = getattr(exc, "code", None)
        status = str(getattr(exc, "status", "")).upper()
        if code in TRANSIENT_HTTP_CODES or status in {
            "RESOURCE_EXHAUSTED",
            "UNAVAILABLE",
            "DEADLINE_EXCEEDED",
            "INTERNAL",
        }:
            return True
        if code is not None and 400 <= int(code) < 500:
            return False
    msg = redact_sensitive(str(exc)).lower()
    return any(
        tok in msg
        for tok in ("429", "503", "504", "resource exhausted", "unavailable", "timed out", "timeout")
    )


def call_with_retry(
    fn,
    *args,
    max_retries: int = 4,
    base_delay: float = 1.5,
    max_delay: float = 30.0,
    **kwargs,
):
    """Items #77, #78, #80, #87: Exponential backoff with full jitter, structured APIError classification, and safe logging."""
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            last_exc = exc
            safe_msg = redact_sensitive(str(exc)).splitlines()[0]
            if not _is_transient_api_error(exc):
                raise RuntimeError(f"Non-retryable Gemini API error: {safe_msg}") from exc
            if attempt == max_retries - 1:
                raise RetryExhaustedError(
                    f"Gemini API failed after {max_retries} attempts (last error: {safe_msg})"
                ) from exc
            exp_cap = min(max_delay, base_delay * (2**attempt))
            jitter_wait = round(random.uniform(base_delay * 0.5, exp_cap), 2)
            print(
                f"[gemini-retry] Transient error ({safe_msg}); retrying in {jitter_wait}s (attempt {attempt + 1}/{max_retries})..."
            )
            time.sleep(jitter_wait)
    raise RetryExhaustedError(f"Gemini API failed after {max_retries} attempts.") from last_exc


def _extract_usage_tokens(response: Any) -> tuple[int, int]:
    usage = getattr(response, "usage_metadata", None)
    if not usage:
        return 0, 0
    in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
    out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
    return in_tok, out_tok


def _invoke_structured_once(client: Any, contents: list, schema: type[T], model: str) -> T:
    t0 = time.perf_counter()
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
    latency_ms = (time.perf_counter() - t0) * 1000.0
    in_tok, out_tok = _extract_usage_tokens(response)
    telemetry = get_active_telemetry()
    if telemetry is not None:
        telemetry.record_call(model=model, latency_ms=latency_ms, prompt_tokens=in_tok, output_tokens=out_tok)

    raw_text = getattr(response, "text", None) if response is not None else None
    if not raw_text or not str(raw_text).strip():
        raise MalformedModelResponseError(f"Model '{model}' returned an empty structured response.")
    try:
        return schema.model_validate_json(str(raw_text))
    except (ValidationError, ValueError, json.JSONDecodeError) as exc:
        safe_detail = redact_sensitive(str(exc)).splitlines()[0]
        raise MalformedModelResponseError(
            f"Malformed structured JSON returned by '{model}' for {schema.__name__}: {safe_detail}"
        ) from exc


def generate_structured(
    contents: list,
    schema: type[T],
    model: str = FLASH_MODEL,
    allow_fallback: bool = ALLOW_MODEL_FALLBACK,
    fallback_model: str = FALLBACK_FLASH_MODEL,
) -> T:
    """Items #76, #81, #84, #90: Validate structured JSON with explicit, opt-in fallback that records semantics."""
    client = get_gemini_client()
    if not verify_model_availability(model, client=client):
        raise ValueError(f"Configured Gemini model '{model}' is invalid or unavailable.")

    try:
        return _invoke_structured_once(client, contents, schema, model)
    except (RetryExhaustedError, MalformedModelResponseError) as primary_exc:
        if not (allow_fallback and fallback_model and fallback_model != model):
            raise
        if not verify_model_availability(fallback_model, client=client):
            raise
        telemetry = get_active_telemetry()
        if telemetry is not None:
            telemetry.fallback_events.append(
                f"Fallback {model} -> {fallback_model} after {type(primary_exc).__name__}"
            )
        return _invoke_structured_once(client, contents, schema, fallback_model)


def get_embedding(
    text: str,
    model: str = EMBED_MODEL,
    task_type: Literal["RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY"] = "RETRIEVAL_DOCUMENT",
) -> list[float]:
    """Item #83: Generate dense embeddings distinguishing RETRIEVAL_DOCUMENT vs RETRIEVAL_QUERY tasks."""
    client = get_gemini_client()
    t0 = time.perf_counter()
    res = call_with_retry(
        client.models.embed_content,
        model=model,
        contents=text,
        config=types.EmbedContentConfig(task_type=task_type),
    )
    latency_ms = (time.perf_counter() - t0) * 1000.0
    telemetry = get_active_telemetry()
    if telemetry is not None:
        approx_tokens = max(len(str(text or "")) // 4, 1)
        telemetry.record_call(
            model=model, latency_ms=latency_ms, prompt_tokens=approx_tokens, output_tokens=0
        )

    if res is None or not res.embeddings or not res.embeddings[0].values:
        raise ValueError("Gemini returned an empty embedding response.")
    return res.embeddings[0].values


class MockGeminiClient:
    """Item #89: Deterministic offline mock client for unit tests without network or API keys."""

    def __init__(self, structured_responses: list[str] | None = None, embedding_dim: int = 8):
        self._responses = list(structured_responses or [])
        self._dim = embedding_dim
        self.models = self

    def get(self, model: str) -> dict[str, str]:
        if "invalid" in model.lower() or "3.5" in model:
            raise genai_errors.APIError(
                404, {"error": {"message": f"Model {model} not found", "status": "NOT_FOUND"}}
            )
        return {"name": f"models/{model}"}

    def generate_content(self, model: str, contents: Any, config: Any = None) -> Any:
        payload = self._responses.pop(0) if self._responses else "{}"

        class _Usage:
            prompt_token_count = 120
            candidates_token_count = 45

        class _Resp:
            text = payload
            usage_metadata = _Usage()

        return _Resp()

    def embed_content(self, model: str, contents: str, config: Any = None) -> Any:
        seed = sum(ord(ch) for ch in str(contents or "x"))
        vec = [round(((seed + idx * 17) % 100) / 100.0, 4) for idx in range(self._dim)]

        class _Emb:
            values = vec

        class _EmbedResp:
            embeddings = [_Emb()]

        return _EmbedResp()
