from __future__ import annotations

import os
import sqlite3
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class HealthStatus:
    status: str
    timestamp_utc: str
    python_version: str
    sqlite_ok: bool
    chroma_dir_ok: bool
    api_key_configured: bool
    details: dict[str, str]


def check_system_health(
    db_path: Path | None = None,
    chroma_dir: Path | None = None,
    require_api_key: bool = False,
) -> HealthStatus:
    load_dotenv()
    resolved_db = db_path or Path(os.getenv("PO_LEDGER_DB_PATH", "data/po_ledger.db"))
    resolved_chroma = chroma_dir or Path(os.getenv("CHROMA_DB_DIR", "data/chroma_db"))
    details: dict[str, str] = {}

    sqlite_ok = False
    try:
        resolved_db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(resolved_db, timeout=3.0) as conn:
            conn.execute("SELECT 1;").fetchone()
        sqlite_ok = True
        details["sqlite"] = f"ok ({resolved_db})"
    except Exception as exc:
        details["sqlite"] = f"error: {exc}"

    chroma_dir_ok = False
    try:
        resolved_chroma.mkdir(parents=True, exist_ok=True)
        probe = resolved_chroma / ".health_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        chroma_dir_ok = True
        details["chroma_dir"] = f"ok ({resolved_chroma})"
    except Exception as exc:
        details["chroma_dir"] = f"error: {exc}"

    api_key_configured = bool(os.getenv("GEMINI_API_KEY", "").strip())
    details["gemini_api_key"] = "configured" if api_key_configured else "missing"

    is_healthy = sqlite_ok and chroma_dir_ok and (api_key_configured or not require_api_key)
    return HealthStatus(
        status="healthy" if is_healthy else "unhealthy",
        timestamp_utc=datetime.now(UTC).isoformat(),
        python_version=sys.version.split()[0],
        sqlite_ok=sqlite_ok,
        chroma_dir_ok=chroma_dir_ok,
        api_key_configured=api_key_configured,
        details=details,
    )


if __name__ == "__main__":
    import json

    require_key = "--require-api-key" in sys.argv
    result = check_system_health(require_api_key=require_key)
    print(json.dumps(asdict(result), indent=2))
    sys.exit(0 if result.status == "healthy" else 1)
