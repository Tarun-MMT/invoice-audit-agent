# Deployment, Operations & Recovery Guide

## 1. Supported Python Versions
* **Supported:** Python `3.11` and `3.12` (`requires-python = ">=3.11,<3.13"` in `pyproject.toml`).
* **Primary Verified Runtime:** Python `3.11.18`.

## 2. Reproducible Development Setup

### Local Environment
```bash
git clone https://github.com/Tarun-MMT/invoice-audit-agent
cd invoice-audit-agent
conda create -n invoice-audit python=3.11.18 -y
conda activate invoice-audit
pip install --upgrade pip && pip install -r requirements.txt
pip install ruff pyright
cp .env.example .env   # Add your GEMINI_API_KEY
python -m core.health --require-api-key
ruff check . && pyright && pytest -v
streamlit run app.py
```

### Docker Container
```bash
docker build -t invoice-audit-agent:latest .
docker run -d --name invoice-audit -p 8501:8501 --env-file .env \
  -v "$(pwd)/data:/app/data" -v "(pwd)/chroma_db:/app/chroma_db" \
  invoice-audit-agent:latest
```

## 3. Observability & Health Checks
* **Health Check CLI:** `python -m core.health` (`--require-api-key` in production) checks SQLite connectivity, ChromaDB write permissions, and API key presence.
* **Structured Logging:** Configured via `LOG_LEVEL` (`INFO`) and `LOG_FORMAT` (`json` or `text`) in `core/observability.py`, automatically redacting `GEMINI_API_KEY`.
* **Performance Monitoring:** `PERF_MONITOR` tracks per-stage latency (`count`, `avg_ms`, `p95_ms`, `max_ms`) across PDF rendering, Gemini extraction, hybrid RAG retrieval, and 3-way validation.

## 4. Backup and Recovery Procedures
1. **Online Backup (Safe While Running):**
```bash
mkdir -p backups/$(date +%F)
python -c "import sqlite3; s=sqlite3.connect('data/po_ledger.db'); d=sqlite3.connect('backups/$(date +%F)/po_ledger.db'); s.backup(d); d.close(); s.close()"
tar -czf backups/$(date +%F)/chroma_db.tar.gz chroma_db/ data/contracts/
```
2. **Recovery:** Stop the Streamlit service, restore `data/po_ledger.db` and `chroma_db/` (or rebuild ChromaDB from `data/contracts/`), and verify with `python -m core.health --require-api-key`.

## 5. Known Deployment Limitations
* **Single-Node SQLite Concurrency:** SQLite serializes writes; multi-replica production deployments should migrate `POLedger` to PostgreSQL.
* **Persistent Volume Requirement:** Container deployments must mount `/app/data` and `/app/chroma_db` so ledger balances survive container restarts.
* **External Gemini API Dependency:** Vision extraction and embeddings require outbound HTTPS access to Google's Gemini API and adhere to API rate limits.
* **In-Memory Stage Metrics:** `PERF_MONITOR` stores latency histograms in process memory and resets on worker restart.
