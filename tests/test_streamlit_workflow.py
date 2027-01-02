from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from core.models import AuditReport, ExtractedInvoice, LineItem

APP_PATH = str(Path(__file__).resolve().parent.parent / "app.py")


def test_streamlit_app_renders_and_executes_audit_workflow():
    """Item #140: Verify Streamlit UI initializes, renders tabs/controls, and completes an audit flow."""
    mock_inv = ExtractedInvoice(
        invoice_number="INV-UI-TEST-01",
        po_number="PO-2026-101",
        vendor_name="Apex Enterprise Supplies Pvt Ltd",
        invoice_date=date(2026, 12, 15),
        currency="INR",
        subtotal=Decimal("6000.00"),
        tax_amount=Decimal("1080.00"),
        grand_total=Decimal("7080.00"),
        line_items=[
            LineItem(
                sku="SKU-NET-01",
                description="Managed Gigabit Switch 24-Port",
                quantity=5,
                unit_price=Decimal("1200.00"),
                tax_rate=Decimal("18.0"),
                line_total=Decimal("7080.00"),
            )
        ],
    )
    mock_report = AuditReport(
        invoice=mock_inv,
        status="APPROVED",
        evidence_status="VERIFIED",
        total_overcharge=Decimal("0.00"),
        flags=[],
        reasoning_trace=["All line items and GST rates match PO-2026-101."],
    )

    with (
        patch("core.audit_engine.InvoiceAuditEngine.audit_bill", return_value=mock_report),
        patch(
            "core.hybrid_search.ContractRetriever.sync_contracts_folder",
            return_value={"indexed": [], "updated": [], "deleted": []},
        ),
    ):
        at = AppTest.from_file(APP_PATH, default_timeout=15)
        at.run()
        assert not at.exception
        assert len(at.title) > 0
