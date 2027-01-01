from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol, TypeVar

T = TypeVar("T")
StructuredGeneratorFn = Callable[[list[Any], type[T]], T]


class LedgerRepository(Protocol):
    """Item #155: Abstract repository interface for Purchase Order and Audit History persistence."""

    def is_duplicate_invoice(self, invoice_number: str, vendor_name: str | None = None) -> dict | None: ...
    def get_po_details(self, po_number: str) -> dict | None: ...
    def record_approved_invoice(
        self,
        invoice_number: str,
        po_number: str | None,
        vendor_name: str,
        paid_amount: Decimal | float | str,
        paid_date: date | str,
        settled_by: str = "SYSTEM",
    ) -> None: ...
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
    ) -> None: ...
    def get_audit_history(
        self, vendor_name: str | None = None, invoice_number: str | None = None, limit: int = 50
    ) -> list[dict]: ...
    def record_goods_receipt(
        self,
        grn_number: str,
        po_number: str,
        sku: str,
        received_qty: float,
        received_date: date | str,
        unit_of_measure: str = "PCS",
    ) -> None: ...
    def record_po_amendment(
        self,
        po_number: str,
        sku: str,
        amendment_ref: str,
        approved_date: date | str,
        amended_qty: float | None = None,
        amended_unit_price: Decimal | float | str | None = None,
        amended_tax_rate: float | None = None,
    ) -> None: ...
    def get_three_way_balance(self, po_number: str, sku: str) -> dict: ...
    def record_invoiced_line(
        self,
        po_number: str,
        vendor_name: str,
        invoice_number: str,
        sku: str,
        billed_qty: float,
        status: str = "SETTLED",
    ) -> None: ...


class ContractRetrieverProtocol(Protocol):
    """Item #156: Abstract interface for hybrid dense + lexical contract search."""

    def search(
        self,
        query: str,
        top_k: int = 3,
        rrf_k: int = 60,
        vendor_name: str | None = None,
        candidate_limit: int = 12,
        min_rrf_score: float = 0.012,
        max_cosine_distance: float = 0.65,
    ) -> list[dict]: ...
    def sync_contracts_folder(self, folder: Path = ...) -> dict[str, list[str]]: ...
