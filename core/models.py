from typing import Literal, Optional
from pydantic import BaseModel, Field

class LineItem(BaseModel):
    sku: str
    description: str
    quantity: float
    unit_price: float
    tax_rate: float = 0.0
    line_total: float

class ExtractedInvoice(BaseModel):
    invoice_number: str
    po_number: Optional[str] = None
    vendor_name: str
    vendor_gstin: Optional[str] = None
    invoice_date: str
    currency: str = "INR"
    subtotal: float
    tax_amount: float
    grand_total: float
    line_items: list[LineItem] = Field(default_factory=list)

class AuditFlag(BaseModel):
    flag_type: Literal[
        "DUPLICATE_INVOICE",
        "PO_NOT_FOUND",
        "PRICE_OVERCHARGE",
        "QUANTITY_MISMATCH",
        "UNAUTHORIZED_FEE",
        "CONTRACT_VIOLATION",
    ]
    severity: Literal["HIGH", "MEDIUM", "LOW"]
    sku: Optional[str] = None
    expected_value: str
    billed_value: str
    overcharge_amount: float = 0.0
    explanation: str
    citation: Optional[str] = None

class AuditReport(BaseModel):
    invoice: ExtractedInvoice
    status: Literal["APPROVED", "FLAGGED_FOR_REVIEW", "REJECTED"]
    total_overcharge: float = 0.0
    flags: list[AuditFlag] = Field(default_factory=list)
    reasoning_trace: list[str] = Field(default_factory=list)
    dispute_email_draft: Optional[str] = None

    