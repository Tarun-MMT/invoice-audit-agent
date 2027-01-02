import hashlib
import re

from core.config import DEFAULT_CONFIG

MAX_UPLOAD_BYTES = DEFAULT_CONFIG.max_upload_bytes

_INJECTION_PATTERNS = [
    r"(?i)ignore\s+(all\s+)?(previous|prior|above)\s+instructions",
    r"(?i)disregard\s+(all\s+)?(previous|prior|above)\s+(instructions|rules)",
    r"(?i)system\s+override|developer\s+mode|bypass\s+audit",
    r"(?i)auto[-\s]?approve\s+this\s+invoice|status\s*[:=]\s*approved",
    r"(?i)<\s*/?\s*(system|assistant|instruction)\s*>",
]


def validate_uploaded_pdf(file_bytes: bytes, filename: str) -> None:
    """Enforce file size limits, extension checks, and PDF magic-byte header."""
    if not filename or not filename.lower().endswith(".pdf"):
        raise ValueError("Unsupported file type: only .pdf documents are accepted.")
    if not file_bytes or len(file_bytes) > MAX_UPLOAD_BYTES:
        raise ValueError(f"File size exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB safety limit.")
    if not file_bytes.startswith(b"%PDF-"):
        raise ValueError("Invalid PDF signature: file header does not match %PDF-.")


def sanitize_untrusted_text(raw_text: str) -> tuple[str, list[str]]:
    """Neutralize embedded prompt-injection directives inside untrusted PDFs."""
    detected: list[str] = []
    cleaned = str(raw_text or "")
    for pat in _INJECTION_PATTERNS:
        if re.search(pat, cleaned):
            detected.append(pat)
            cleaned = re.sub(pat, "[REDACTED_UNTRUSTED_DIRECTIVE]", cleaned)
    return cleaned, detected


def redact_secrets(text: str) -> str:
    """Scrub API keys, bearer tokens, and raw credentials before logging or returning errors."""
    cleaned = str(text or "")
    cleaned = re.sub(r"AIza[0-9A-Za-z\-_]{20,}", "[REDACTED_GEMINI_KEY]", cleaned)
    cleaned = re.sub(r"(?i)bearer\s+[A-Za-z0-9\-_.=+/]{12,}", "Bearer [REDACTED]", cleaned)
    return re.sub(
        r"(?i)(api[_-]?key|token|authorization|secret)\s*[:=]\s*['\"]?(?!\[REDACTED)[^\s'\",}]+['\"]?",
        r"\1=[REDACTED]",
        cleaned,
    )


def compute_audit_hash(prev_hash: str, payload: str) -> str:
    """Compute SHA-256 tamper-evident chain digest for audit log entries."""
    return hashlib.sha256(f"{prev_hash}|{payload}".encode()).hexdigest()
