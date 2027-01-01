class AuditAppError(Exception):
    """Base exception for all Invoice & Contract Audit domain errors."""


class ConfigurationError(AuditAppError):
    """Raised when required API keys or configuration settings are missing."""


class DocumentValidationError(AuditAppError, ValueError):
    """Raised when an uploaded invoice or contract fails size, format, or page checks."""


class ExtractionError(AuditAppError):
    """Raised when multimodal LLM invoice extraction fails or returns invalid data."""


class DuplicateSettlementError(AuditAppError, ValueError):
    """Raised when attempting to settle an invoice already recorded in paid_invoices."""


class AuditIntegrityError(AuditAppError):
    """Raised when audit log hash-chain verification detects tampering."""
