from datetime import date
from decimal import Decimal
import sqlite3
from pathlib import Path
from typing import Optional
from core.gemini_client import DB_PATH
from core.models import to_money


class POLedger:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = db_path
        self._init_tables()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_tables(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS po_line_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    po_number TEXT NOT NULL,
                    sku TEXT NOT NULL,
                    description TEXT NOT NULL,
                    approved_qty REAL NOT NULL,
                    approved_unit_price REAL NOT NULL CHECK (approved_unit_price >= 0),
                    tax_rate REAL DEFAULT 18.0 CHECK (tax_rate IN (0, 0.25, 3, 5, 12, 18, 28)),
                    FOREIGN KEY (po_number) REFERENCES purchase_orders(po_number)
                );

                CREATE TABLE IF NOT EXISTS po_line_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    po_number TEXT NOT NULL,
                    sku TEXT NOT NULL,
                    description TEXT NOT NULL,
                    approved_qty REAL NOT NULL,
                    approved_unit_price REAL NOT NULL,
                    tax_rate REAL DEFAULT 18.0,
                    FOREIGN KEY (po_number) REFERENCES purchase_orders(po_number)
                );

                CREATE TABLE IF NOT EXISTS paid_invoices (
                    invoice_number TEXT PRIMARY KEY,
                    po_number TEXT,
                    vendor_name TEXT NOT NULL,
                    paid_amount REAL NOT NULL,
                    paid_date TEXT NOT NULL
                );
                """
            )

    def is_duplicate_invoice(self, invoice_number: str) -> Optional[dict]:
        """Return existing payment record if invoice_number was already paid."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM paid_invoices WHERE LOWER(invoice_number) = LOWER(?)",
                (invoice_number.strip(),),
            ).fetchone()
            if not row:
                return None
            record = dict(row)
            record["paid_amount"] = to_money(record["paid_amount"])
            return record

    def get_po_details(self, po_number: str) -> Optional[dict]:
        """Fetch PO header and approved line items keyed by uppercase SKU."""
        if not po_number:
            return None
        with self._connect() as conn:
            po_row = conn.execute(
                "SELECT * FROM purchase_orders WHERE LOWER(po_number) = LOWER(?)",
                (po_number.strip(),),
            ).fetchone()
            if not po_row:
                return None

            items = conn.execute(
                "SELECT * FROM po_line_items WHERE LOWER(po_number) = LOWER(?)",
                (po_number.strip(),),
            ).fetchall()

            parsed_items = {}
            for row in items:
                item_dict = dict(row)
                item_dict["approved_unit_price"] = to_money(item_dict["approved_unit_price"])
                item_dict["tax_rate"] = to_money(item_dict["tax_rate"])
                parsed_items[row["sku"].upper()] = item_dict

            return {
                **dict(po_row),
                "items": parsed_items,
            }

    def record_approved_invoice(
        self,
        invoice_number: str,
        po_number: Optional[str],
        vendor_name: str,
        paid_amount: Decimal | float,
        paid_date: date | str,
    ) -> None:
        iso_date = paid_date.isoformat() if isinstance(paid_date, date) else str(paid_date).strip()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO paid_invoices (invoice_number, po_number, vendor_name, paid_amount, paid_date)
                VALUES (?, ?, ?, ?, ?)
                """,
                (invoice_number.strip(), po_number, vendor_name.strip(), float(to_money(paid_amount)), iso_date),
            )


