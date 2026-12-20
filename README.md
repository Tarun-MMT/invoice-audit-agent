# 🧾 Agentic Invoice & Contract Auditor

An end-to-end **Agentic Accounts Payable (AP) Reconciliation & Compliance Pipeline** that automates Indian GST invoice auditing by combining **Multimodal LLM Extraction**, **Deterministic SQLite 3-Way Purchase Order (PO) Checks**, and **Live Hybrid RRF (Dense Cosine + Okapi BM25) Contract Verification**.

Built to eliminate LLM hallucination on financial math and database lookups by pairing strict **Pydantic** structured schemas with deterministic SQLite verification, citation-grounded contract reasoning, and a **Streamlit Human-in-the-Loop (HITL)** review workbench.

---

## 🏗️ System Architecture

```text
  [Vendor Invoice (PDF / PNG / JPG)]
                 │
                 ▼  (150 DPI Render via PyMuPDF)
  ┌──────────────────────────────────────────────────────┐
  │  Step 1: Multimodal Structured Extraction            │
  │  Gemini 3.5 Flash-Lite + Pydantic (`ExtractedInvoice`)│
  └─────────────────────────┬────────────────────────────┘
                            │
                            ▼
  ┌──────────────────────────────────────────────────────┐
  │  Step 2: Deterministic SQLite Ledger Reconciliation  │
  │  • Duplicate Invoice ID Check (`paid_invoices`)      │
  │  • 3-Way PO SKU, Unit Price & Quantity Check         │
  └─────────────────────────┬────────────────────────────┘
                            │  (Triggered on unknown SKUs, surcharges,
                            │   price hikes, or quantity mismatches)
                            ▼
  ┌──────────────────────────────────────────────────────┐
  │  Step 3: Agentic Hybrid RRF Contract Retrieval       │
  │  Dense Cosine (`gemini-embedding-001` + ChromaDB)    │
  │       + Sparse Lexical (`Okapi BM25`)                │
  │  ──► Reciprocal Rank Fusion (k=60) ──► Clause Audit  │
  └─────────────────────────┬────────────────────────────┘
                            │
                            ▼
  ┌──────────────────────────────────────────────────────┐
  │  Step 4: Citation Guardrail & HITL Workbench         │
  │  • `[Contract.pdf, Page X]` Metadata + Overlap Check │
  │  • Auto-Drafted Vendor Dispute Email                 │
  │  • Streamlit Review UI + SQLite Settlement Persistence│
  └──────────────────────────────────────────────────────┘
```

---

## ✨ Key Engineering Highlights

* **Strict Schema Enforcement (`core/models.py`):** Uses Gemini `response_schema` with Pydantic v2 (`ExtractedInvoice`, `LineItem`, `AuditFlag`, `AuditReport`) to guarantee type-safe JSON extraction across header fields, GSTINs, SKUs, tax rates, and line totals.
* **Deterministic + Agentic Separation (`core/audit_engine.py` & `core/po_ledger.py`):** Offloads duplicate invoice detection and GST overcharge arithmetic to SQLite and Python, invoking the LLM + RAG pipeline dynamically only when policy or contract clause interpretation is required.
* **Live Hybrid RRF Contract Search (`core/hybrid_search.py`):** Fuses semantic embeddings (`gemini-embedding-001` in ChromaDB) with exact lexical matching (`Okapi BM25`) via Reciprocal Rank Fusion so exact identifiers (`SKU-NET-01`, `FEE-RUSH-99`, `Section 4.2`) rank accurately alongside semantic policy queries.
* **Citation Grounding Guardrail (`core/citation_check.py`):** Verifies every `[Filename.pdf, Page X]` reference against retrieved page metadata and lexical overlap before surfacing findings or drafting vendor dispute notices.
* **Human-in-the-Loop Workbench (`app.py`):** Interactive Streamlit dashboard featuring sample GST test bills, custom invoice/contract PDF uploads, step-by-step agent reasoning traces, auto-generated dispute emails, and one-click SQLite ledger recording.

---

## 📊 End-to-End Evaluation Benchmark

Evaluated across 5 realistic Indian GST invoice scenarios (`benchmark.py`):

| Test Invoice | Scenario Tested | Predicted Verdict | Discrepancy Flag | Billed Overcharge (INR) | Expected Overcharge (INR) | Latency | Result |
| :--- | :--- | :--- | :--- | :---: | :---: | :---: | :---: |
| `INV-APEX-8842_clean.pdf` | Valid 3-way PO & contract match | `APPROVED` | `None` | ₹0.00 | ₹0.00 | 3.11s | ✅ PASS |
| `INV-APEX-8801_duplicate.pdf` | Already-settled duplicate invoice ID | `REJECTED` | `DUPLICATE_INVOICE` | ₹12,390.00 | ₹12,390.00 | 2.40s | ✅ PASS |
| `INV-APEX-8850_price_hike.pdf` | Unit rate overcharge (`₹1,450` vs `₹1,200`) | `FLAGGED_FOR_REVIEW` | `PRICE_OVERCHARGE` | ₹1,475.00 | ₹1,475.00 | 6.81s | ✅ PASS |
| `INV-VELO-3019_surcharge.pdf` | Prohibited express fuel/rush surcharge | `FLAGGED_FOR_REVIEW` | `UNAUTHORIZED_FEE` | ₹2,950.00 | ₹2,950.00 | 5.86s | ✅ PASS |
| `INV-VELO-3025_qty_mismatch.pdf` | Quantity overbilling (`15` vs `10` units) | `FLAGGED_FOR_REVIEW` | `QUANTITY_MISMATCH` | ₹50,150.00 | ₹50,150.00 | 4.56s | ✅ PASS |

### Summary Metrics
* **Verdict Classification Accuracy:** `5/5 (100.0%)`
* **Discrepancy Type Precision:** `5/5 (100.0%)`
* **Exact Overcharge Math Accuracy:** `5/5 (100.0%)`
* **Mean End-to-End Audit Latency:** `4.55s / invoice`

---

## 📂 Project Structure

```text
invoice-audit-agent/
├── app.py                     # Streamlit Human-in-the-Loop (HITL) audit workbench
├── benchmark.py               # Automated 5-scenario accuracy & latency benchmark
├── generate_sample_data.py    # Offline generator for SQLite POs, contracts & GST bills
├── requirements.txt           # Project dependencies
├── .env.example               # Environment variable template
├── core/
│   ├── models.py              # Pydantic v2 schemas for extraction & audit reports
│   ├── gemini_client.py       # Google GenAI SDK wrapper with 429/503 retry backoff
│   ├── po_ledger.py           # SQLite Purchase Order & duplicate invoice ledger
│   ├── hybrid_search.py       # Multimodal PDF ingestion + live Dense/BM25 RRF search
│   ├── citation_check.py      # [Contract.pdf, Page X] verifier & dispute email builder
│   └── audit_engine.py        # Multi-step agentic reconciliation orchestrator
└── data/
    ├── contracts/             # Vendor Master Supply Agreements & Rate Cards (PDF)
    └── sample_bills/          # Sample GST invoices for testing & benchmarking (PDF)
```

---

## 🚀 Quickstart Setup

### 1. Clone & Install Dependencies
```bash
git clone https://github.com<your-username>/invoice-audit-agent.git
cd invoice-audit-agent
pip install -r requirements.txt
```

### 2. Configure Your Gemini API Key
Create a `.env` file in the project root (see `.env.example`):
```env
GEMINI_API_KEY=your_google_ai_studio_api_key
```

### 3. Seed Sample Contracts, SQLite POs & Test Invoices
```bash
python generate_sample_data.py
```

### 4. Launch the Streamlit Audit Workbench
```bash
streamlit run app.py
```

### 5. Run the Evaluation Benchmark
```bash
python benchmark.py
```
