# 🧾 Invoice Audit Agent

[![Python 3.11+](https://shields.io)](https://python.org)
[![Streamlit](https://shields.io)](https://streamlit.io)
[![Google Gemini](https://shields.io)](https://google.dev)
[![Docker](https://shields.io)](Dockerfile)
[![License](https://shields.io)](LICENSE)

An **Agentic Indian GST Invoice & Contract Auditor** built with **Python**, **Google Gemini**, **Hybrid RRF (Dense + BM25)**, **ChromaDB**, **SQLite**, and **Streamlit**. It performs multimodal invoice extraction (PDFs and scanned images), **3-Way Purchase Order (PO) reconciliation**, and **citation-grounded contract compliance verification** with Human-in-the-Loop (HITL) settlement governance.

---

## ✨ Key Features

- **Multimodal GST Invoice Extraction:** Parses native PDFs and scanned invoice images via **Google Gemini** (`gemini-3.5-flash-lite`), extracting vendor GSTINs, PO references, line items, unit rates, and GST math.
- **SQLite 3-Way PO Reconciliation & Ledger (`core/po_ledger.py`):** Validates billed quantities, unit prices, and tax rates against approved Purchase Orders while preventing duplicate invoice payments across vendors.
- **Hybrid RRF Contract Retrieval (`core/hybrid_search.py`):** Combines dense vector embeddings (**ChromaDB** + `text-embedding-004`) with lexical keyword search (**BM25**) using Reciprocal Rank Fusion to retrieve exact SKU rate cards and surcharge clauses.
- **Verified Citation & Provenance Engine (`core/citation_check.py`):** Cross-checks every flagged discrepancy against contract evidence—explicitly labeling findings as `SUPPORTED`, `CONTRADICTED`, or `INSUFFICIENT_EVIDENCE` with page numbers, clause references, and SHA-256 file provenance.
- **HITL Governance & Tamper-Evident Audit Log:** Enforces two-step exception approval, written reviewer justifications for flagged invoices, SHA-256 hash-chain audit log integrity checks, and 7-year (2,555-day) retention purging.
- **Automated Dispute & Export Suite:** Generates copy-pasteable vendor dispute notices alongside downloadable **JSON** and **Markdown** audit reports.

---

## 🏗️ System Architecture

```mermaid
flowchart TD
    A["Invoice PDF / Scanned Image"] --> B["Document Validation & Extraction"]
    B -->|"Gemini Multimodal"| C["Structured GST Invoice Model"]
    
    C --> D[("SQLite PO Ledger")]
    C --> E["Hybrid RRF Retriever"]
    
    E <--> F[("ChromaDB Dense Index")]
    E <--> G[("BM25 Sparse Index")]
    
    D & E --> H["Agentic Audit Engine"]
    H --> I["Citation & Provenance Verifier"]
    
    I --> J{"Audit Verdict"}
    J -->|"APPROVED"| K["Step 1: Approve & Step 2: Settle"]
    J -->|"FLAGGED / REJECTED / INSUFFICIENT"| L["Exception Override Gate + Dispute Draft"]
    
    K & L --> M[("Tamper-Evident SQLite Audit Log")]
```

---

## 📸 Demo & Walkthrough

### 🎥 Full Video Walkthrough
https://github.com/user-attachments/assets/6e074b4d-3fac-44ac-baa1-4a1f92566b86

### 1. Approved Clean Invoice (`APPROVED`)
![Audit Approved Dashboard](docs/media/audit_approved.png)

### 2. Flagged / Rejected Discrepancy (`REJECTED`)
![Audit Rejected Dashboard](docs/media/audit_rejected.png)

### 3. Verified Contract Citation & Provenance
![Citation Evidence Panel](docs/media/citation_evidence.png)


## 📂 Project Structure

```text
invoice-audit-agent/
├── app.py                        # Streamlit web application & HITL governance UI
├── benchmark.py                  # Isolated evaluation runner across 105 synthetic scenarios
├── generate_sample_data.py       # Deterministic seeder for SQLite POs, contracts, bills & benchmark suite
├── core/
│   ├── audit_engine.py           # Core agentic audit workflow & discrepancy detection
│   ├── citation_check.py         # Grounding & provenance verification for contract citations
│   ├── config.py                 # Central environment & security configuration
│   ├── exceptions.py             # Custom domain & validation exceptions
│   ├── gemini_client.py          # Google Gemini API client with retry & telemetry tracking
│   ├── health.py                 # System & dependency health checks
│   ├── hybrid_search.py          # Hybrid RRF (ChromaDB dense + BM25 sparse) contract retriever
│   ├── interfaces.py             # Protocol/repository abstractions
│   ├── models.py                 # Pydantic data models & decimal currency helpers
│   ├── observability.py          # Token usage, latency & cost telemetry
│   ├── po_ledger.py              # SQLite PO ledger, duplicate guard & hash-chain audit log
│   ├── security.py               # Upload sanitization & prompt injection defenses
│   └── workflow_service.py       # Approval, settlement & Markdown report formatting services
├── data/
│   ├── contracts/                # Vendor Master Supply Agreements & SLAs (PDF)
│   ├── sample_bills/             # Baseline demo GST invoices
│   ├── synthetic_benchmark/      # 105 deterministic synthetic test cases + manifest
│   └── chroma_db/                # Persisted vector & BM25 indexes
├── docs/
│   └── media/                    # UI screenshots & demo walkthrough video
├── tests/                        # Pytest unit, security, retrieval & workflow test suite
├── Dockerfile                    # Container build definition
├── DEPLOYMENT.md                 # Production deployment guide
├── security.md                   # Security architecture & threat model
├── pyproject.toml                # Ruff & tooling configuration
└── requirements.txt              # Python dependencies
```

---

## 🚀 Getting Started

### 1. Clone the Repository
```bash
git clone https://github.com/Tarun-MMT/invoice-audit-agent.git
cd invoice-audit-agent
```

### 2. Create a Virtual Environment & Install Dependencies
```bash
python -m venv .venv

# Windows
.venv\Scripts\activate

# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
```

### 3. Configure Environment Variables
Create a `.env` file in the project root:
```env
GEMINI_API_KEY=your_gemini_api_key_here

# Optional overrides (defaults shown below)
GEMINI_EXTRACTION_MODEL=gemini-3.5-flash-lite
GEMINI_EMBEDDING_MODEL=text-embedding-004
AUDIT_APP_PIN=
```
*(Setting `AUDIT_APP_PIN` enables the AP Reviewer PIN login screen before entering the workspace.)*

### 4. Seed Sample Data & Benchmark Fixtures
Run the deterministic data generator to populate the SQLite PO ledger (`PO-2026-101`, `PO-2026-102`), 2 vendor contracts, 5 baseline demo bills, and the 105-scenario synthetic benchmark dataset:
```bash
python generate_sample_data.py
```

### 5. Launch the Streamlit Application
```bash
streamlit run app.py
```

---

## 📊 Evaluation Benchmark

The repository includes an isolated, reproducible benchmark suite (`benchmark.py`) spanning **105 deterministic scenarios** across **12 edge-case categories** (`clean_match`, `price_overcharge`, `quantity_mismatch`, `duplicate_invoice`, `cross_vendor_collision`, `incorrect_gst_rate`, `incorrect_gst_math`, `simultaneous_discrepancies`, `missing_po_evidence`, `contradictory_or_unknown_contract`, `scanned_image_invoice`, and `malformed_corrupt_pdf`).

```bash
python benchmark.py
```

| Metric | Result | Notes |
| :--- | :---: | :--- |
| **Verdict Accuracy / Macro-F1** | `59.82%` / `0.4699` | Evaluated on Free Tier (`15 RPM` quota limit) |
| **Discrepancy Flag Micro P / R / F1** | `0.5690` / `0.7021` / `0.6286` | Precision / Recall / F1 across multi-label flags |
| **Monetary Mean Absolute Error** | `INR 316.69` | Overcharge & exposure estimation accuracy |
| **End-to-End Latency (p50 / p95 / p99)** | `5.48s` / `13.74s` / `14.99s` | Includes multimodal extraction, RRF search & verification |

> **Note:** Benchmark runs output reproducible JSON and Markdown reports to `data/benchmark_reports/`. Using a paid-tier Gemini API key avoids Free Tier `429 RESOURCE_EXHAUSTED` (15 RPM) throttling during full 105-invoice batch runs.

---

## 🧪 Testing & Code Quality

Run the automated test suite covering citation grounding, 3-way PO matching, tax edge cases, retrieval isolation, and prompt-injection defenses:

```bash
# Run pytest suite
pytest

# Run linter
ruff check .
```

---

## 🐳 Docker & Documentation

- **Docker:** Build and run using the included [`Dockerfile`](Dockerfile) (see [`DEPLOYMENT.md`](DEPLOYMENT.md) for full instructions).
- **Security:** See [`security.md`](security.md) for upload validation, prompt injection mitigation, and audit log hash-chain details.
- **Changelog:** See [`CHANGELOG.md`](CHANGELOG.md) for version history.

---

## 📄 License

This project is licensed under the MIT License — see the [LICENSE](LICENSE) file for details.
