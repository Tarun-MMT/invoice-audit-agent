import shutil
import sqlite3
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from core.config import DB_PATH
from core.exceptions import DuplicateSettlementError
from core.models import to_money
from core.security import compute_audit_hash


class POLedger:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_tables()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    @contextmanager
    def _session(self):
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _money_str(value: Decimal | float | str) -> str:
        return f"{to_money(value):.2f}"

    MIGRATIONS: list[tuple[int, str, str]] = [
        (
            1,
            "core_ledger_tables_and_indexes",
            """
            CREATE TABLE IF NOT EXISTS purchase_orders (
                po_number TEXT PRIMARY KEY CHECK (LENGTH(TRIM(po_number)) > 0),
                vendor_name TEXT NOT NULL CHECK (LENGTH(TRIM(vendor_name)) > 0),
                currency TEXT NOT NULL DEFAULT 'INR' CHECK (LENGTH(TRIM(currency)) = 3),
                approved_date TEXT NOT NULL CHECK (LENGTH(TRIM(approved_date)) = 10),
                status TEXT NOT NULL DEFAULT 'APPROVED'
            );

            CREATE TABLE IF NOT EXISTS po_line_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                po_number TEXT NOT NULL REFERENCES purchase_orders(po_number) ON DELETE CASCADE,
                sku TEXT NOT NULL CHECK (LENGTH(TRIM(sku)) > 0),
                description TEXT NOT NULL CHECK (LENGTH(TRIM(description)) > 0),
                approved_qty REAL NOT NULL CHECK (approved_qty > 0),
                approved_unit_price TEXT NOT NULL CHECK (CAST(approved_unit_price AS REAL) >= 0),
                approved_tax_rate REAL NOT NULL CHECK (approved_tax_rate >= 0 AND approved_tax_rate <= 100),
                UNIQUE(po_number, sku)
            );

            CREATE TABLE IF NOT EXISTS paid_invoices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vendor_name TEXT NOT NULL CHECK (LENGTH(TRIM(vendor_name)) > 0),
                invoice_number TEXT NOT NULL CHECK (LENGTH(TRIM(invoice_number)) > 0),
                po_number TEXT REFERENCES purchase_orders(po_number) ON DELETE RESTRICT,
                paid_amount TEXT NOT NULL CHECK (CAST(paid_amount AS REAL) > 0),
                paid_date TEXT NOT NULL CHECK (LENGTH(TRIM(paid_date)) = 10),
                settled_by TEXT NOT NULL DEFAULT 'SYSTEM',
                settled_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(vendor_name COLLATE NOCASE, invoice_number COLLATE NOCASE)
            );

            CREATE INDEX IF NOT EXISTS idx_po_vendor ON purchase_orders(vendor_name COLLATE NOCASE);
            CREATE INDEX IF NOT EXISTS idx_po_items_po_sku ON po_line_items(po_number, sku COLLATE NOCASE);
            CREATE INDEX IF NOT EXISTS idx_paid_vendor_inv ON paid_invoices(vendor_name COLLATE NOCASE, invoice_number COLLATE NOCASE);
            CREATE INDEX IF NOT EXISTS idx_paid_po_number ON paid_invoices(po_number);
            """,
        ),
        (
            2,
            "audit_history_table",
            """
            CREATE TABLE IF NOT EXISTS audit_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vendor_name TEXT NOT NULL CHECK (LENGTH(TRIM(vendor_name)) > 0),
                invoice_number TEXT NOT NULL CHECK (LENGTH(TRIM(invoice_number)) > 0),
                po_number TEXT,
                decision TEXT NOT NULL CHECK (LENGTH(TRIM(decision)) > 0),
                overcharge_amount TEXT NOT NULL DEFAULT '0.00' CHECK (CAST(overcharge_amount AS REAL) >= 0),
                reviewer_id TEXT NOT NULL CHECK (LENGTH(TRIM(reviewer_id)) > 0),
                reviewer_notes TEXT NOT NULL DEFAULT '',
                reviewed_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_audit_history_vendor_inv
                ON audit_history(vendor_name COLLATE NOCASE, invoice_number COLLATE NOCASE);
            CREATE INDEX IF NOT EXISTS idx_audit_history_reviewed_at
                ON audit_history(reviewed_at DESC);
            """,
        ),
        (
            3,
            "three_way_grn_amendments_and_line_billing",
            """
            CREATE TABLE IF NOT EXISTS goods_receipts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                grn_number TEXT NOT NULL CHECK (LENGTH(TRIM(grn_number)) > 0),
                po_number TEXT NOT NULL REFERENCES purchase_orders(po_number) ON DELETE CASCADE,
                sku TEXT NOT NULL CHECK (LENGTH(TRIM(sku)) > 0),
                received_qty REAL NOT NULL CHECK (received_qty >= 0),
                unit_of_measure TEXT NOT NULL DEFAULT 'PCS',
                received_date TEXT NOT NULL,
                UNIQUE(grn_number, po_number, sku)
            );

            CREATE TABLE IF NOT EXISTS po_amendments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                po_number TEXT NOT NULL REFERENCES purchase_orders(po_number) ON DELETE CASCADE,
                sku TEXT NOT NULL CHECK (LENGTH(TRIM(sku)) > 0),
                amended_qty REAL,
                amended_unit_price TEXT,
                amended_tax_rate REAL,
                amendment_ref TEXT NOT NULL,
                approved_date TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS invoiced_line_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                po_number TEXT NOT NULL REFERENCES purchase_orders(po_number) ON DELETE CASCADE,
                vendor_name TEXT NOT NULL,
                invoice_number TEXT NOT NULL,
                sku TEXT NOT NULL,
                billed_qty REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'SETTLED',
                recorded_at TEXT NOT NULL
            );
            """,
        ),
    ]

    def _init_tables(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                );
                """
            )
            conn.commit()
            applied_versions = {
                row["version"] for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            for version, name, sql_script in self.MIGRATIONS:
                if version in applied_versions:
                    continue
                conn.executescript(sql_script)
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, datetime('now'))",
                    (version, name),
                )
                conn.commit()
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(audit_history)").fetchall()}
            if cols and "decided_at" not in cols:
                conn.execute("ALTER TABLE audit_history ADD COLUMN decided_at TEXT NOT NULL DEFAULT '';")
                conn.commit()
            if cols and "entry_hash" not in cols:
                conn.execute("ALTER TABLE audit_history ADD COLUMN entry_hash TEXT NOT NULL DEFAULT '';")
                conn.commit()
            po_item_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(po_line_items)").fetchall()
            }
            if po_item_cols and "unit_of_measure" not in po_item_cols:
                conn.execute(
                    "ALTER TABLE po_line_items ADD COLUMN unit_of_measure TEXT NOT NULL DEFAULT 'PCS';"
                )
                conn.commit()
        finally:
            conn.close()

    def is_duplicate_invoice(
        self,
        invoice_number: str,
        vendor_name: str | None = None,
    ) -> dict | None:
        if not invoice_number or not invoice_number.strip():
            raise ValueError("invoice_number cannot be empty")
        clean_inv = invoice_number.strip()
        with self._session() as conn:
            if vendor_name and vendor_name.strip():
                row = conn.execute(
                    """
                    SELECT * FROM paid_invoices
                    WHERE LOWER(vendor_name) = LOWER(?) AND LOWER(invoice_number) = LOWER(?)
                    """,
                    (vendor_name.strip(), clean_inv),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM paid_invoices WHERE LOWER(invoice_number) = LOWER(?)",
                    (clean_inv,),
                ).fetchone()
            if not row:
                return None
            record = dict(row)
            record["paid_amount"] = to_money(record["paid_amount"])
            return record

    def get_po_details(self, po_number: str) -> dict | None:
        if not po_number or not po_number.strip():
            return None
        with self._session() as conn:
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

            parsed_items: dict[str, dict] = {}
            for row in items:
                sku_key = row["sku"].strip().upper()
                if sku_key in parsed_items:
                    raise ValueError(
                        f"Duplicate SKU '{sku_key}' found on Purchase Order '{po_row['po_number']}'"
                    )
                item_dict = dict(row)
                item_dict["approved_unit_price"] = to_money(item_dict["approved_unit_price"])
                item_dict["tax_rate"] = to_money(item_dict["approved_tax_rate"])
                item_dict["unit_of_measure"] = (item_dict.get("unit_of_measure") or "PCS").strip().upper()
                parsed_items[sku_key] = item_dict

            return {
                **dict(po_row),
                "items": parsed_items,
            }

    def record_approved_invoice(
        self,
        invoice_number: str,
        po_number: str | None,
        vendor_name: str,
        paid_amount: Decimal | float | str,
        paid_date: date | str,
        settled_by: str = "SYSTEM",
    ) -> None:
        if not invoice_number or not invoice_number.strip():
            raise ValueError("invoice_number cannot be empty")
        if not vendor_name or not vendor_name.strip():
            raise ValueError("vendor_name cannot be empty")
        if not settled_by or not settled_by.strip():
            raise ValueError("settled_by cannot be empty")

        clean_inv = invoice_number.strip()
        clean_vendor = vendor_name.strip()
        clean_po = po_number.strip() if po_number and po_number.strip() else None
        clean_actor = settled_by.strip()
        amount_str = self._money_str(paid_amount)
        if Decimal(amount_str) <= Decimal("0.00"):
            raise ValueError("paid_amount must be greater than 0.00")
        iso_date = paid_date.isoformat() if isinstance(paid_date, date) else str(paid_date).strip()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                """
                SELECT id, paid_date, paid_amount FROM paid_invoices
                WHERE LOWER(vendor_name) = LOWER(?) AND LOWER(invoice_number) = LOWER(?)
                """,
                (clean_vendor, clean_inv),
            ).fetchone()
            if existing:
                raise DuplicateSettlementError(
                    f"Invoice '{clean_inv}' for vendor '{clean_vendor}' was already settled on "
                    f"{existing['paid_date']} for {existing['paid_amount']}."
                )

            conn.execute(
                """
                INSERT INTO paid_invoices (vendor_name, invoice_number, po_number, paid_amount, paid_date, settled_by)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (clean_vendor, clean_inv, clean_po, amount_str, iso_date, clean_actor),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            if "UNIQUE constraint failed" in str(exc):
                raise DuplicateSettlementError(
                    f"Invoice '{clean_inv}' for vendor '{clean_vendor}' is already settled."
                ) from exc
            raise ValueError(f"Database constraint violation during settlement: {exc}") from exc
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def record_audit_decision(
        self,
        vendor_name: str,
        invoice_number: str,
        po_number: str | None,
        audit_status: str,
        decision: str,
        reviewer_id: str,
        decision_notes: str | None = None,
        overcharge_amount: Decimal | float | str = Decimal("0.00"),
    ) -> None:
        if not vendor_name or not vendor_name.strip():
            raise ValueError("vendor_name cannot be empty")
        if not invoice_number or not invoice_number.strip():
            raise ValueError("invoice_number cannot be empty")
        if not reviewer_id or not reviewer_id.strip():
            raise ValueError("reviewer_id cannot be empty")

        clean_po = po_number.strip() if po_number and po_number.strip() else None
        clean_notes = (decision_notes or "").strip()
        overcharge_str = self._money_str(overcharge_amount)
        now_iso = datetime.now(UTC).isoformat()

        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            prev = conn.execute("SELECT entry_hash FROM audit_history ORDER BY id DESC LIMIT 1").fetchone()
            prev_hash = prev["entry_hash"] if prev and prev["entry_hash"] else "GENESIS"
            payload = f"{vendor_name.strip()}|{invoice_number.strip()}|{clean_po}|{decision.strip()}|{overcharge_str}|{reviewer_id.strip()}|{now_iso}"
            entry_hash = compute_audit_hash(prev_hash, payload)

            conn.execute(
                """
                INSERT INTO audit_history (
                    vendor_name, invoice_number, po_number, decision,
                    overcharge_amount, reviewer_id, reviewer_notes, reviewed_at, decided_at, entry_hash
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    vendor_name.strip(),
                    invoice_number.strip(),
                    clean_po,
                    decision.strip(),
                    overcharge_str,
                    reviewer_id.strip(),
                    clean_notes,
                    now_iso,
                    now_iso,
                    entry_hash,
                ),
            )

    def verify_audit_log_integrity(self) -> tuple[bool, str]:
        """Item #147: Verify the SHA-256 hash chain across all audit_history rows."""
        with self._session() as conn:
            rows = conn.execute("SELECT * FROM audit_history ORDER BY id ASC").fetchall()
        prev_hash = "GENESIS"
        for r in rows:
            if not r["entry_hash"]:
                continue
            payload = f"{r['vendor_name']}|{r['invoice_number']}|{r['po_number']}|{r['decision']}|{r['overcharge_amount']}|{r['reviewer_id']}|{r['reviewed_at']}"
            expected = compute_audit_hash(prev_hash, payload)
            if r["entry_hash"] != expected:
                return False, f"Tampering detected on audit_history row id={r['id']}"
            prev_hash = r["entry_hash"]
        return True, f"Verified {len(rows)} audit log entries."

    def purge_expired_records(self, retention_days: int = 2555) -> int:
        if retention_days < 1:
            raise ValueError("retention_days must be at least 1")
        cutoff = datetime.now(UTC).timestamp() - (retention_days * 86400)
        cutoff_iso = datetime.fromtimestamp(cutoff, tz=UTC).isoformat()
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.execute("DELETE FROM audit_history WHERE reviewed_at < ?", (cutoff_iso,))
            deleted = cur.rowcount
            if deleted > 0:
                remaining = conn.execute("SELECT * FROM audit_history ORDER BY id ASC").fetchall()
                prev_hash = "GENESIS"
                for r in remaining:
                    if not r["entry_hash"]:
                        continue
                    payload = (
                        f"{r['vendor_name']}|{r['invoice_number']}|{r['po_number']}|"
                        f"{r['decision']}|{r['overcharge_amount']}|{r['reviewer_id']}|{r['reviewed_at']}"
                    )
                    new_hash = compute_audit_hash(prev_hash, payload)
                    conn.execute("UPDATE audit_history SET entry_hash = ? WHERE id = ?", (new_hash, r["id"]))
                    prev_hash = new_hash
        return deleted

    def get_audit_history(
        self,
        vendor_name: str | None = None,
        invoice_number: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        with self._session() as conn:
            if vendor_name and invoice_number:
                rows = conn.execute(
                    """
                    SELECT * FROM audit_history
                    WHERE LOWER(vendor_name) = LOWER(?) AND LOWER(invoice_number) = LOWER(?)
                    ORDER BY decided_at DESC LIMIT ?
                    """,
                    (vendor_name.strip(), invoice_number.strip(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM audit_history ORDER BY decided_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            results = []
            for row in rows:
                item = dict(row)
                item["overcharge_amount"] = to_money(item["overcharge_amount"])
                results.append(item)
            return results

    def backup_database(self, backup_dir: Path | None = None) -> Path:
        target_dir = backup_dir or (self.db_path.parent / "backups")
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup_path = target_dir / f"{self.db_path.stem}_{stamp}.db"

        src_conn = self._connect()
        dst_conn = sqlite3.connect(backup_path)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        return backup_path

    def record_goods_receipt(
        self,
        grn_number: str,
        po_number: str,
        sku: str,
        received_qty: float,
        received_date: date | str,
        unit_of_measure: str = "PCS",
    ) -> None:
        iso_date = (
            received_date.isoformat() if isinstance(received_date, date) else str(received_date).strip()
        )
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO goods_receipts (grn_number, po_number, sku, received_qty, unit_of_measure, received_date)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(grn_number, po_number, sku) DO UPDATE SET
                    received_qty = excluded.received_qty,
                    unit_of_measure = excluded.unit_of_measure,
                    received_date = excluded.received_date
                """,
                (
                    grn_number.strip(),
                    po_number.strip(),
                    sku.strip().upper(),
                    float(received_qty),
                    unit_of_measure.strip().upper(),
                    iso_date,
                ),
            )

    def record_po_amendment(
        self,
        po_number: str,
        sku: str,
        amendment_ref: str,
        approved_date: date | str,
        amended_qty: float | None = None,
        amended_unit_price: Decimal | float | str | None = None,
        amended_tax_rate: float | None = None,
    ) -> None:
        iso_date = (
            approved_date.isoformat() if isinstance(approved_date, date) else str(approved_date).strip()
        )
        price_str = self._money_str(amended_unit_price) if amended_unit_price is not None else None
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO po_amendments (po_number, sku, amended_qty, amended_unit_price, amended_tax_rate, amendment_ref, approved_date)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    po_number.strip(),
                    sku.strip().upper(),
                    amended_qty,
                    price_str,
                    amended_tax_rate,
                    amendment_ref.strip(),
                    iso_date,
                ),
            )

    def get_three_way_balance(self, po_number: str, sku: str) -> dict:
        """Return ordered_qty, received_qty (GRN), prior_invoiced_qty, and latest PO amendment for a SKU."""
        clean_po = po_number.strip()
        clean_sku = sku.strip().upper()
        with self._session() as conn:
            grn_rows = conn.execute(
                "SELECT grn_number, received_qty FROM goods_receipts WHERE LOWER(po_number) = LOWER(?) AND UPPER(sku) = ?",
                (clean_po, clean_sku),
            ).fetchall()
            inv_row = conn.execute(
                """
                SELECT COALESCE(SUM(billed_qty), 0.0) AS total_billed
                FROM invoiced_line_history
                WHERE LOWER(po_number) = LOWER(?) AND UPPER(sku) = ? AND status = 'SETTLED'
                """,
                (clean_po, clean_sku),
            ).fetchone()
            amend = conn.execute(
                """
                SELECT * FROM po_amendments
                WHERE LOWER(po_number) = LOWER(?) AND UPPER(sku) = ?
                ORDER BY id DESC LIMIT 1
                """,
                (clean_po, clean_sku),
            ).fetchone()

        return {
            "has_grn": len(grn_rows) > 0,
            "grn_numbers": [r["grn_number"] for r in grn_rows],
            "received_qty": float(sum(r["received_qty"] for r in grn_rows)),
            "prior_invoiced_qty": float(inv_row["total_billed"]) if inv_row else 0.0,
            "amendment": dict(amend) if amend else None,
        }

    def record_invoiced_line(
        self,
        po_number: str,
        vendor_name: str,
        invoice_number: str,
        sku: str,
        billed_qty: float,
        status: str = "SETTLED",
    ) -> None:
        now_iso = datetime.now(UTC).isoformat()
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO invoiced_line_history (po_number, vendor_name, invoice_number, sku, billed_qty, status, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    po_number.strip(),
                    vendor_name.strip(),
                    invoice_number.strip(),
                    sku.strip().upper(),
                    float(billed_qty),
                    status,
                    now_iso,
                ),
            )

    def restore_database(self, backup_path: Path) -> Path:
        if not backup_path.exists() or not backup_path.is_file():
            raise FileNotFoundError(f"Backup file not found: {backup_path}")

        check_conn = sqlite3.connect(backup_path)
        try:
            integrity = check_conn.execute("PRAGMA integrity_check;").fetchone()
            if not integrity or integrity[0].lower() != "ok":
                raise ValueError(f"Backup file failed SQLite integrity check: {backup_path}")
        finally:
            check_conn.close()

        safety_backup = self.backup_database()
        for suffix in ("-wal", "-shm"):
            Path(f"{self.db_path}{suffix}").unlink(missing_ok=True)
        shutil.copy2(backup_path, self.db_path)
        self._init_tables()
        return safety_backup
