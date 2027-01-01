from unittest.mock import patch

from core.audit_engine import InvoiceAuditEngine
from generate_sample_data import seed_database, write_pdf


def test_malformed_corrupt_pdf_handled_gracefully(tmp_path):
    """Item #138: Corrupted or truncated PDFs return PROCESSING_FAILED or EXTRACTION_FAILED without crashing."""
    ledger = seed_database(db_path=tmp_path / "corrupt.db", reset=True)
    corrupt_pdf = tmp_path / "corrupt_invoice.pdf"
    corrupt_pdf.write_bytes(b"%PDF-1.4\nCORRUPTED_TRUNCATED_BINARY_STREAM_0000")

    engine = InvoiceAuditEngine(ledger=ledger)
    report = engine.audit_bill(corrupt_pdf)

    assert report.status in {"PROCESSING_FAILED", "EXTRACTION_FAILED"}
    assert any(f.flag_type in {"PROCESSING_ERROR", "EXTRACTION_ERROR"} for f in report.flags)
    assert len(report.reasoning_trace) >= 1


def test_gemini_api_failure_returns_extraction_failed_gracefully(tmp_path):
    """Item #139: Upstream Gemini API timeout/outage fails closed with EXTRACTION_FAILED and audit trail."""
    ledger = seed_database(db_path=tmp_path / "api_fail.db", reset=True)
    valid_pdf = tmp_path / "valid_bill.pdf"
    write_pdf(
        valid_pdf,
        [
            "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
            "Invoice No: INV-API-FAIL-01 | Date: 2026-12-09 | PO Reference: PO-2026-101",
            "1) SKU-NET-01 | Switch | Qty: 1 | Unit: 1200.00 | GST 18% | Total: 1416.00",
            "Subtotal: 1200.00 | Total GST (18%): 216.00 | Grand Total: 1416.00",
        ],
    )

    with patch.object(
        InvoiceAuditEngine,
        "extract_invoice",
        side_effect=RuntimeError("503 Service Unavailable: Gemini upstream timeout"),
    ):
        engine = InvoiceAuditEngine(ledger=ledger)
        report = engine.audit_bill(valid_pdf)

    assert report.status == "EXTRACTION_FAILED"
    assert any(f.flag_type == "EXTRACTION_ERROR" for f in report.flags)
    assert any("503 Service Unavailable" in f.explanation for f in report.flags)
