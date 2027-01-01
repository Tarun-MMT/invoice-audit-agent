from datetime import date
from decimal import Decimal
from pathlib import Path

from core.audit_engine import InvoiceAuditEngine
from core.models import AuditReport, ExtractedInvoice, LineItem, check_extraction_consistency
from core.po_ledger import POLedger
from core.workflow_service import settle_invoice_payment

VALID_GSTIN = "29AABCU9603R1ZJ"


class DummyRetriever:
    def search(
        self,
        query: str,
        top_k: int = 3,
        rrf_k: int = 60,
        vendor_name=None,
        candidate_limit: int = 12,
        min_rrf_score: float = 0.012,
        max_cosine_distance: float = 0.65,
    ) -> list[dict]:
        return []

    def sync_contracts_folder(self, folder: Path = Path(".")) -> dict[str, list[str]]:
        return {"indexed": [], "updated": [], "deleted": []}


def _setup_ledger(tmp_path: Path) -> POLedger:
    ledger = POLedger(db_path=tmp_path / "three_way.db")
    with ledger._connect() as conn:
        conn.execute(
            "INSERT INTO purchase_orders (po_number, vendor_name, currency, approved_date, status) VALUES (?, ?, ?, ?, ?)",
            ("PO-3W-01", "Apex Steel Ltd", "INR", "2026-01-10", "APPROVED"),
        )
        conn.executemany(
            "INSERT INTO po_line_items (po_number, sku, description, approved_qty, approved_unit_price, approved_tax_rate, unit_of_measure) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("PO-3W-01", "STEEL-ROD", "TMT Steel Rods", 100.0, "500.00", 18.0, "KG"),
                ("PO-3W-01", "BOLT-BOX", "Industrial Bolts Box", 20.0, "1000.00", 12.0, "BOX"),
            ],
        )
    return ledger


def _run_invoice(ledger: POLedger, invoice: ExtractedInvoice) -> AuditReport:
    engine = InvoiceAuditEngine(
        ledger=ledger, retriever=DummyRetriever(), structured_generator=lambda contents, schema: invoice
    )
    engine._render_bill_images = lambda bill_path, dpi=150: []
    return engine.audit_bill(Path("dummy.png"))


def test_genuine_three_way_partial_delivery_and_cumulative_partial_invoices(tmp_path: Path):
    ledger = _setup_ledger(tmp_path)
    ledger.record_goods_receipt(
        "GRN-001",
        "PO-3W-01",
        "STEEL-ROD",
        received_qty=60.0,
        received_date="2026-01-15",
        unit_of_measure="KG",
    )

    inv1 = ExtractedInvoice(
        invoice_number="INV-P1",
        po_number="PO-3W-01",
        vendor_name="Apex Steel Ltd",
        vendor_gstin=VALID_GSTIN,
        invoice_date=date(2026, 1, 16),
        subtotal=Decimal("20000.00"),
        tax_amount=Decimal("3600.00"),
        grand_total=Decimal("23600.00"),
        line_items=[
            LineItem(
                sku="STEEL-ROD",
                description="TMT Steel Rods",
                quantity=40.0,
                unit_of_measure="KG",
                unit_price=Decimal("500.00"),
                tax_rate=Decimal("18.00"),
                line_total=Decimal("23600.00"),
            )
        ],
    )
    rep1 = _run_invoice(ledger, inv1)
    assert rep1.status == "APPROVED"
    settle_invoice_payment(ledger, rep1, inv1, "AP_01", "First partial delivery")

    inv2 = ExtractedInvoice(
        invoice_number="INV-P2",
        po_number="PO-3W-01",
        vendor_name="Apex Steel Ltd",
        vendor_gstin=VALID_GSTIN,
        invoice_date=date(2026, 1, 18),
        subtotal=Decimal("15000.00"),
        tax_amount=Decimal("2700.00"),
        grand_total=Decimal("17700.00"),
        line_items=[
            LineItem(
                sku="STEEL-ROD",
                description="TMT Steel Rods",
                quantity=30.0,
                unit_of_measure="KG",
                unit_price=Decimal("500.00"),
                tax_rate=Decimal("18.00"),
                line_total=Decimal("17700.00"),
            )
        ],
    )
    rep2 = _run_invoice(ledger, inv2)
    assert rep2.status == "REJECTED"
    assert any(f.flag_type == "GRN_RECEIPT_SHORTFALL" for f in rep2.flags)


def test_po_amendment_and_mixed_gst_rates_with_discounts(tmp_path: Path):
    ledger = _setup_ledger(tmp_path)
    ledger.record_po_amendment(
        "PO-3W-01",
        "STEEL-ROD",
        amendment_ref="AMD-2026-09",
        approved_date="2026-01-12",
        amended_unit_price="550.00",
    )
    inv = ExtractedInvoice(
        invoice_number="INV-AMD-1",
        po_number="PO-3W-01",
        vendor_name="Apex Steel Ltd",
        vendor_gstin=VALID_GSTIN,
        invoice_date=date(2026, 1, 14),
        subtotal=Decimal("6500.00"),
        tax_amount=Decimal("1110.00"),
        grand_total=Decimal("7610.00"),
        line_items=[
            LineItem(
                sku="STEEL-ROD",
                description="TMT Steel Rods",
                quantity=10.0,
                unit_of_measure="KG",
                unit_price=Decimal("560.00"),
                discount_amount=Decimal("100.00"),
                tax_rate=Decimal("18.00"),
                line_total=Decimal("6490.00"),
            ),
            LineItem(
                sku="BOLT-BOX",
                description="Industrial Bolts Box",
                quantity=1.0,
                unit_of_measure="BOX",
                unit_price=Decimal("1000.00"),
                tax_rate=Decimal("12.00"),
                line_total=Decimal("1120.00"),
            ),
        ],
    )
    rep = _run_invoice(ledger, inv)
    assert rep.status == "APPROVED"
    assert any("AMD-2026-09" in a for a in rep.approved_amendments)


def test_tax_inclusive_reverse_charge_rounding_and_uom_mismatch(tmp_path: Path):
    ledger = _setup_ledger(tmp_path)
    inv_incl = ExtractedInvoice(
        invoice_number="INV-INCL",
        po_number="PO-3W-01",
        vendor_name="Apex Steel Ltd",
        vendor_gstin=VALID_GSTIN,
        invoice_date=date(2026, 1, 14),
        subtotal=Decimal("500.00"),
        tax_amount=Decimal("90.00"),
        grand_total=Decimal("590.03"),
        line_items=[
            LineItem(
                sku="STEEL-ROD",
                description="TMT Steel Rods",
                quantity=1.0,
                unit_of_measure="KG",
                unit_price=Decimal("590.00"),
                is_tax_inclusive=True,
                tax_rate=Decimal("18.00"),
                line_total=Decimal("590.00"),
            )
        ],
    )
    assert check_extraction_consistency(inv_incl) == []
    assert _run_invoice(ledger, inv_incl).status == "APPROVED"

    inv_rcm = ExtractedInvoice(
        invoice_number="INV-RCM",
        po_number="PO-3W-01",
        vendor_name="Apex Steel Ltd",
        vendor_gstin=VALID_GSTIN,
        invoice_date=date(2026, 1, 14),
        reverse_charge=True,
        subtotal=Decimal("500.00"),
        tax_amount=Decimal("90.00"),
        grand_total=Decimal("500.00"),
        line_items=[
            LineItem(
                sku="STEEL-ROD",
                description="TMT Steel Rods",
                quantity=1.0,
                unit_of_measure="KG",
                unit_price=Decimal("500.00"),
                tax_rate=Decimal("18.00"),
                line_total=Decimal("590.00"),
            )
        ],
    )
    rep_rcm = _run_invoice(ledger, inv_rcm)
    assert any(f.flag_type == "RCM_TAX_CHARGED_BY_VENDOR" for f in rep_rcm.flags)

    inv_uom = ExtractedInvoice(
        invoice_number="INV-UOM",
        po_number="PO-3W-01",
        vendor_name="Apex Steel Ltd",
        vendor_gstin=VALID_GSTIN,
        invoice_date=date(2026, 1, 14),
        subtotal=Decimal("1000.00"),
        tax_amount=Decimal("120.00"),
        grand_total=Decimal("1120.00"),
        line_items=[
            LineItem(
                sku="BOLT-BOX",
                description="Industrial Bolts Box",
                quantity=1.0,
                unit_of_measure="PCS",
                unit_price=Decimal("1000.00"),
                tax_rate=Decimal("12.00"),
                line_total=Decimal("1120.00"),
            )
        ],
    )
    rep_uom = _run_invoice(ledger, inv_uom)
    assert any(f.flag_type == "UOM_MISMATCH" for f in rep_uom.flags)


def test_cancellation_duplicate_line_items_and_currency_mismatch(tmp_path: Path):
    ledger = _setup_ledger(tmp_path)
    ledger.record_approved_invoice("INV-PAID-99", "PO-3W-01", "Apex Steel Ltd", "5900.00", "2026-01-12")

    cancel_doc = ExtractedInvoice(
        document_type="CANCELLATION",
        invoice_number="CNL-99",
        cancelled_invoice_ref="INV-PAID-99",
        po_number="PO-3W-01",
        vendor_name="Apex Steel Ltd",
        vendor_gstin=VALID_GSTIN,
        invoice_date=date(2026, 1, 15),
        subtotal=Decimal("5000.00"),
        tax_amount=Decimal("900.00"),
        grand_total=Decimal("5900.00"),
        line_items=[
            LineItem(
                sku="STEEL-ROD",
                description="TMT Steel Rods",
                quantity=10.0,
                unit_of_measure="KG",
                unit_price=Decimal("500.00"),
                tax_rate=Decimal("18.00"),
                line_total=Decimal("5900.00"),
            )
        ],
    )
    rep_cancel = _run_invoice(ledger, cancel_doc)
    assert any(f.flag_type == "CANCELLED_ALREADY_PAID_INVOICE" for f in rep_cancel.flags)

    dup_lines = ExtractedInvoice(
        invoice_number="INV-DUP-LINE",
        po_number="PO-3W-01",
        vendor_name="Apex Steel Ltd",
        vendor_gstin=VALID_GSTIN,
        invoice_date=date(2026, 1, 15),
        subtotal=Decimal("1100.00"),
        tax_amount=Decimal("198.00"),
        grand_total=Decimal("1298.00"),
        line_items=[
            LineItem(
                sku="STEEL-ROD",
                description="TMT Steel Rods",
                quantity=1.0,
                unit_of_measure="KG",
                unit_price=Decimal("500.00"),
                tax_rate=Decimal("18.00"),
                line_total=Decimal("590.00"),
            ),
            LineItem(
                sku="STEEL-ROD",
                description="TMT Steel Rods",
                quantity=1.0,
                unit_of_measure="KG",
                unit_price=Decimal("600.00"),
                tax_rate=Decimal("18.00"),
                line_total=Decimal("708.00"),
            ),
        ],
    )
    rep_dup = _run_invoice(ledger, dup_lines)
    assert any(f.flag_type == "DUPLICATE_LINE_ITEM" for f in rep_dup.flags)
