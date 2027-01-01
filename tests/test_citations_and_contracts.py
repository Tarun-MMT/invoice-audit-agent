from datetime import date
from decimal import Decimal
from unittest.mock import patch

from core.audit_engine import InvoiceAuditEngine
from core.citation_check import verify_contract_citations
from core.models import ExtractedInvoice, LineItem
from generate_sample_data import seed_database, write_pdf


def test_missing_contract_and_po_returns_insufficient_evidence(tmp_path):
    """Item #134: Missing PO or missing contract evidence yields INSUFFICIENT_EVIDENCE without auto-approving."""
    ledger = seed_database(db_path=tmp_path / "missing_po.db", reset=True)
    pdf_path = tmp_path / "INV-MISSING-PO.pdf"
    write_pdf(
        pdf_path,
        [
            "# TAX INVOICE - APEX ENTERPRISE SUPPLIES PVT LTD",
            "Invoice No: INV-MISSING-PO | Date: 2026-12-05 | PO Reference: PO-9999-MISSING",
            "1) SKU-NET-01 | Switch | Qty: 1 | Unit: 1200.00 | GST 18% | Total: 1416.00",
            "Subtotal: 1200.00 | Total GST (18%): 216.00 | Grand Total: 1416.00",
        ],
    )

    fake_inv = ExtractedInvoice(
        invoice_number="INV-MISSING-PO",
        po_number="PO-9999-MISSING",
        vendor_name="Apex Enterprise Supplies Pvt Ltd",
        vendor_gstin="33AABCA4821M1Z5",
        invoice_date=date(2026, 12, 5),
        currency="INR",
        subtotal=Decimal("1200.00"),
        tax_amount=Decimal("216.00"),
        grand_total=Decimal("1416.00"),
        line_items=[
            LineItem(
                sku="SKU-NET-01",
                description="Switch",
                quantity=1,
                unit_price=Decimal("1200.00"),
                tax_rate=Decimal("18.0"),
                line_total=Decimal("1416.00"),
            )
        ],
    )

    with (
        patch.object(InvoiceAuditEngine, "extract_invoice", return_value=fake_inv),
        patch("core.audit_engine.validate_gstin", return_value=(True, "Valid")),
    ):
        engine = InvoiceAuditEngine(ledger=ledger)
        report = engine.audit_bill(pdf_path)

    assert report.status == "INSUFFICIENT_EVIDENCE"
    assert any(f.flag_type == "PO_NOT_FOUND" for f in report.flags)
    assert report.evidence_status in {"MISSING_PO", "MISSING_BOTH"}


def test_citation_verification_failure_blocks_unsupported_quotes():
    """Item #135: Fabricated or unretrieved contract citations must fail verification and never report valid."""
    hits = [
        {
            "source": "VeloTech_SLA_and_RateCard_2026.pdf",
            "page": 2,
            "text": "Section 4.2: Express fuel surcharges, rush handling fees, and packaging surcharges are strictly disallowed.",
        }
    ]
    res = verify_contract_citations(
        "Section 9.9 allows a 15% rush surcharge [VeloTech_SLA_and_RateCard_2026.pdf, Page 99].",
        hits,
    )
    assert res["is_valid"] is False
    assert res["verified"] == 0
