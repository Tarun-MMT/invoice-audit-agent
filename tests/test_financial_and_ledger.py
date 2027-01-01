import sqlite3
from datetime import date
from decimal import Decimal

import pytest

from core.models import (
    ExtractedInvoice,
    LineItem,
    apply_gst_inclusive,
    check_extraction_consistency,
    to_money,
)
from core.po_ledger import DuplicateSettlementError, POLedger


def test_duplicate_settlement_prevention_and_cross_vendor_safety(tmp_path):
    """Item #132: Block duplicate settlement for same vendor while allowing same invoice # for another vendor."""
    ledger = POLedger(tmp_path / "test_ledger.db")
    with ledger._connect() as conn:
        conn.execute(
            "INSERT INTO purchase_orders (po_number, vendor_name, currency, approved_date, status) VALUES (?, ?, ?, ?, ?)",
            ("PO-2026-101", "Apex Enterprise", "INR", "2026-11-01", "APPROVED"),
        )
    ledger.record_approved_invoice(
        "INV-8801", "PO-2026-101", "Apex Enterprise", Decimal("12390.00"), "2026-11-20"
    )

    assert ledger.is_duplicate_invoice("INV-8801", vendor_name="Apex Enterprise") is not None
    assert ledger.is_duplicate_invoice("INV-8801", vendor_name="VeloTech Cloud") is None
    with pytest.raises(DuplicateSettlementError):
        ledger.record_approved_invoice(
            "INV-8801", "PO-2026-101", "Apex Enterprise", Decimal("12390.00"), "2026-11-21"
        )


def test_financial_decimal_and_gst_calculations():
    """Item #131: Verify exact Decimal rounding and line-item/header GST reconciliation."""
    item = LineItem(
        sku="SKU-NET-01",
        description="Managed Gigabit Switch",
        quantity=3,
        unit_price=Decimal("1200.55"),
        tax_rate=Decimal("18.0"),
        line_total=Decimal("4249.95"),
    )
    pre_tax = to_money(item.unit_price * Decimal(str(item.quantity)))
    assert pre_tax == Decimal("3601.65")
    assert apply_gst_inclusive(pre_tax, item.tax_rate) == Decimal("4249.95")

    inv = ExtractedInvoice(
        invoice_number="INV-FIN-001",
        po_number="PO-2026-101",
        vendor_name="Apex Enterprise Supplies Pvt Ltd",
        invoice_date=date(2026, 12, 1),
        currency="INR",
        subtotal=Decimal("3601.65"),
        tax_amount=Decimal("648.30"),
        grand_total=Decimal("4249.95"),
        line_items=[item],
    )
    assert check_extraction_consistency(inv) == []


def test_database_transaction_atomicity_and_rollback(tmp_path):
    """Item #137: Ensure failed mid-transaction writes roll back cleanly without partial DB corruption."""
    db_file = tmp_path / "tx_test.db"
    ledger = POLedger(db_file)
    with pytest.raises(sqlite3.IntegrityError), ledger._connect() as conn:
        conn.execute(
            "INSERT INTO purchase_orders (po_number, vendor_name, currency, approved_date, status) VALUES (?, ?, ?, ?, ?)",
            ("PO-TX-1", "Vendor A", "INR", "2026-12-01", "APPROVED"),
        )
        conn.execute(
            "INSERT INTO po_line_items (po_number, sku, description, approved_qty, approved_unit_price, approved_tax_rate) VALUES (?, ?, ?, ?, ?, ?)",
            ("PO-NONEXISTENT", "SKU-1", "Broken FK Row", 1, "100.00", 18.0),
        )
    assert ledger.get_po_details("PO-TX-1") is None
