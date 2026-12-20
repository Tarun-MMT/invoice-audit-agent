from typing import Literal, Optional
from pydantic import BaseModel, Field 

class lineItem(BaseModel):
    sku: str = Field(...,description="Item SKU or HSN code if present,else normalized item name")
    description: str = Field(...,description="Line item description as printed on the invoice")
    quantity: float = Field(...,description="Billed quantity")
    unit_price: float = Field(...,description="Billed price per unit before tax")
    tax_rate: float = Field(0.0,description="GST/Tax percentage applied to this line item (e.g., 18.0)")
    line_total: float = Field(...,description="Total billed amount for this item including tax")

class ExtractedInvoice(BaseModel):
    Invoice_number: str = Field(...,description="Unique invoice ID printed on the bill")
    po_number: Optional[str] = Field(None, description="Referenced Purchase Order number, if listed")
    vendor_name: str = Field(...,description="Legal or trade name of the billing vendor")
    vendor_gstin: Optional[str] = Field(None,description="15-character GSTIN if present")
    invoice_data: str = Field(...,description="Invoice date in YYYY-MM-DD format")
    currency: str = Field("INR",description="Currency code, defaulting to INR")
    subtotal: float = Field(...,description="Pre-tax subtotal")
    tax_amount: float = Field(...,description="Total GST/tax charged")
    grand_total: float = Field(...,description="Final payable amount on the invoice")
    line_items: list[lineItem] = Field(default_factory=list)

FlagType = Literal[
    "DUPLICATE_INVOICE",
    "PO_NOT_FOUND",
    "PRICE_OVERCHARGE",
    "QUNATITY_MISMATCH",
    "UNAUTHORIZED_FEE",
    "CONTRACT_VIOLATION",
]

class AuditFlag(BaseModel):
    flag_type: FlagType
    severity: Literal["HIGH","MEDIUM","LOW"]
    sku: Optional[str] = None
    expected_value: str
    billed_value: str
    overcharge_amount: float=0.0
    explanation: str
    citation: Optional[str] = Field(
        None,description="Exact source reference like [Vendor_Contract.pdf, Page 2] or [PO-2026-101]"
    )

class AuditReport(BaseModel):
    invoice: ExtractedInvoice
    status: Literal["APPROVED","FLAGGED_FOR_REVIEW","REJECTED"]
    total_overcharge: float = 0.0
    flags: list[AuditFlag] = Field(default_factory=list)
    reasoning_trace: list[str] = Field(default_factory=list)
    dispute_email_draft: Optional[str] = None
    