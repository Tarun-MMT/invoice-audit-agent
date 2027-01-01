import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
BILLS_DIR = DATA_DIR / "bills"
CONTRACTS_DIR = DATA_DIR / "contracts"
CHROMA_DIR = DATA_DIR / "chroma_db"
DB_PATH = DATA_DIR / "po_ledger.db"


@dataclass(frozen=True)
class AppConfig:
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "").strip()
    extraction_model: str = os.getenv("GEMINI_EXTRACTION_MODEL", "gemini-2.5-flash")
    embedding_model: str = os.getenv("GEMINI_EMBEDDING_MODEL", "text-embedding-004")
    app_pin: str = os.getenv("AUDIT_APP_PIN", "").strip()
    max_upload_bytes: int = 10 * 1024 * 1024
    max_bill_pages: int = 15
    max_contract_pages: int = 40
    retention_days: int = 2555


DEFAULT_CONFIG = AppConfig()
