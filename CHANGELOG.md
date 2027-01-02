# Changelog

All notable changes to **Agentic Invoice & Contract Auditor** are documented in this file.

## - 2027-01-01
### Added
- **Multimodal GST Invoice Extraction (`core/audit_engine.py`, `core/gemini_client.py`):** Structured extraction via `gemini-3.5-flash-lite` + Pydantic v2 schemas (`ExtractedInvoice`, `LineItem`) with 200 DPI PyMuPDF rendering, Mod-36 Indian GSTIN checksum validation, and independent line-to-header arithmetic verification.
- **Deterministic 3-Way Reconciliation (`core/po_ledger.py`):** SQLite ledger enforcing vendor-scoped duplicate invoice detection, Purchase Order (PO) price/quantity/UOM/tax-rate validation, Goods Receipt Note (GRN) cumulative quantity matching, PO amendments, credit notes, and cancellation notices.
- **Hybrid RRF Contract Search & Citation Verification (`core/hybrid_search.py`, `core/citation_check.py`):** Vendor-isolated retrieval combining dense embeddings (`gemini-embedding-001` in ChromaDB) and Okapi BM25 via Reciprocal Rank Fusion (`k=60`), paired with strict `[Contract.pdf, Page X]` provenance and lexical entailment verification.
- **Security & Tamper-Evident Governance (`core/security.py`, `security.md`):** Upload magic-byte/page/size validation, prompt-injection sanitization, secret redaction in logs/errors, optional PIN authentication, and SHA-256 hash-chained audit decision logging.
- **Productionization, Observability & CI/CD (`Dockerfile`, `.github/workflows/ci.yml`, `core/health.py`, `core/observability.py`, `DEPLOYMENT.md`):** Multi-stage container build, CLI health probe, structured JSON logging, stage-level latency metrics (`PERF_MONITOR`), and automated Ruff, Pyright, Pytest, and `pip-audit` workflows.
- **17-Test Automated Suite (`tests/`):** Offline deterministic unit and integration tests covering citations, error resilience, ledger atomicity, vendor isolation, prompt injection, 3-way matching edge cases, and Streamlit UI workflows.
