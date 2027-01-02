import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

DATA_DIR = BASE_DIR / "data"
BILLS_DIR = DATA_DIR / "sample_bills"
CONTRACTS_DIR = DATA_DIR / "contracts"
RENDERED_DIR = DATA_DIR / "rendered_pages"
CHROMA_DIR = Path(os.getenv("CHROMA_DB_DIR", "").strip() or (DATA_DIR / "chroma_db"))
DB_PATH = Path(os.getenv("PO_LEDGER_DB_PATH", "").strip() or (DATA_DIR / "po_ledger.db"))


def _env_first(*names: str, default: str = "") -> str:
    for name in names:
        val = os.getenv(name, "").strip()
        if val:
            return val
    return default


@dataclass(frozen=True)
class AppConfig:
    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", "").strip())
    extraction_model: str = field(
        default_factory=lambda: _env_first(
            "GEMINI_FLASH_MODEL", "GEMINI_EXTRACTION_MODEL", default="gemini-3.5-flash-lite"
        )
    )
    embedding_model: str = field(
        default_factory=lambda: _env_first(
            "GEMINI_EMBED_MODEL", "GEMINI_EMBEDDING_MODEL", default="gemini-embedding-001"
        )
    )
    app_pin: str = field(default_factory=lambda: os.getenv("AUDIT_APP_PIN", "").strip())
    max_upload_bytes: int = 10 * 1024 * 1024
    max_bill_pages: int = 15
    max_contract_pages: int = 40
    retention_days: int = 2555


DEFAULT_CONFIG = AppConfig()
