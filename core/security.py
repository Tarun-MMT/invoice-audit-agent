import hashlib
import re

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB hard cap (#145)

_INJECTION_PATTERNS = [
    r"(?i)ignore\s+(all\s+)?(previous|prior|above)\s+instructions",
    r"(?i)system\s+override|developer\s+mode|bypass\s+audit",
    r"(?i)auto[-\s]?approve\s+this\s+invoice|status\s*[:=]\s*approved",
]


def validate_uploaded_pdf(file_bytes: bytes, filename: str) -> None:
    """Item #145: Enforce file size limits, extension checks, and PDF magic-byte header."""
    if not filename.lower().endswith(".pdf"):
        raise ValueError("Unsupported file type: only .pdf documents are accepted.")
    if not file_bytes or len(file_bytes) > MAX_UPLOAD_BYTES:
        raise ValueError(f"File size exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB safety limit.")
    if not file_bytes.startswith(b"%PDF-"):
        raise ValueError("Invalid PDF signature: file header does not match %PDF-.")


def sanitize_untrusted_text(raw_text: str) -> tuple[str, list[str]]:
    """Item #141: Neutralize embedded prompt-injection directives inside untrusted PDFs."""
    detected: list[str] = []
    cleaned = raw_text
    for pat in _INJECTION_PATTERNS:
        if re.search(pat, cleaned):
            detected.append(pat)
            cleaned = re.sub(pat, "[REDACTED_UNTRUSTED_DIRECTIVE]", cleaned)
    return cleaned, detected


def redact_secrets(text: str) -> str:
    """Item #144: Scrub API keys and bearer tokens before writing logs or UI error traces."""
    text = re.sub(r"AIza[0-9A-Za-z\-_]{20,}", "[REDACTED_GEMINI_KEY]", text)
    return re.sub(r"(?i)(api[_-]?key|token|secret)\s*[:=]\s*['\"]?[\w\-]{12,}['\"]?", r"\1=[REDACTED]", text)


def compute_audit_hash(prev_hash: str, payload: str) -> str:
    """Item #147: Compute SHA-256 tamper-evident chain digest for audit log entries."""
    return hashlib.sha256(f"{prev_hash}|{payload}".encode()).hexdigest()
