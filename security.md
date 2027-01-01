# Security Policy & Threat Model (`invoice-audit-agent`)

## 1. Security Assumptions & Trust Boundaries
- **Untrusted Inputs (#141, #142):** All uploaded vendor invoices and MSA contracts are treated as untrusted data. Text extracted from documents passes through `core.security.sanitize_untrusted_text` to strip prompt-injection directives, and deterministic SQLite/Decimal math overrides LLM opinions.
- **Human-in-the-Loop Governance (#143):** The agent never auto-settles payments or sends emails autonomously. All settlements require two-step human confirmation (`Approve` -> `Record Payment`) and written exception overrides.
- **Credential Hygiene (#144):** `GEMINI_API_KEY` and `AUDIT_APP_PIN` are loaded strictly from environment variables (`.env` is gitignored) and scrubbed from logs via `redact_secrets()`.
- **Upload Resource Limits (#145):** Uploads are capped at 10 MB, validated by magic bytes (`%PDF` / Pillow image verification), page-count bounded, and saved under SHA-256-suffixed sanitized filenames.
- **Access Control (#146):** Setting `AUDIT_APP_PIN` enables role-gated workspace authentication (`AP_REVIEWER` / `FINANCE_ADMIN`).
- **Audit Log Integrity & Retention (#147, #148):** Every row in `audit_history` is SHA-256 hash-chained (`verify_audit_log_integrity()`), and `purge_expired_records(retention_days=2555)` enforces a 7-year GST retention policy.
- **Dependency Scanning (#149):** Run `pip-audit` locally or via `.github/workflows/security-scan.yml` to detect known CVEs.
