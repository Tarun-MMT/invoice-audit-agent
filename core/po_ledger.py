import sqlite3
from pathlib import Path
from typing import Optional
from core.gemini_client import DB_PATH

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
                CREATE TABLE IF NOT EXISTS purchase_orders (
                    po_number TEXT PRIMARY KEY,
                    vendor_name TEXT NOT NULL,
                    vendor_gstin TEXT NOT NULL,
                    approved_date TEXT NOT NULL,
                    currency TEXT DEFAULT 'INR'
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
            return dict(row) if row else None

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

            return {
                **dict(po_row),
                "items": {row["sku"].upper(): dict(row) for row in items},
            }

    def record_approved_invoice(
        self, invoice_number: str, po_number: Optional[str], vendor_name: str, paid_amount: float, paid_date: str
    ) -> None:
        """Persist an approved invoice after Human-in-the-Loop sign-off."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO paid_invoices (invoice_number, po_number, vendor_name, paid_amount, paid_date)
                VALUES (?, ?, ?, ?, ?)
                """,
                (invoice_number.strip(), po_number, vendor_name.strip(), paid_amount, paid_date),
            )
