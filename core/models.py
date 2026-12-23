from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
import re
from typing import Literal, Optional
from pydantic import BaseModel, Field, field_validator, model_validator

MONEY_QUANT = Decimal("0.01")
RATE_QUANT = Decimal("0.01")
ROUNDING_POLICY = ROUND_HALF_UP
MONEY_QUANT = Decimal("0.01")
RATE_QUANT = Decimal("0.01")
ROUNDING_POLICY = ROUND_HALF_UP

ALLOWED_GST_RATES: frozenset[Decimal] = frozenset({
    Decimal("0.00"),
    Decimal("0.25"),
    Decimal("3.00"),
    Decimal("5.00"),
    Decimal("12.00"),
    Decimal("18.00"),
    Decimal("28.00"),
})

def to_money(value: Decimal | float | int | str) -> Decimal:
    """Convert any numeric input safely via str() and round to 2 decimal places (ROUND_HALF_UP)."""
    if isinstance(value, Decimal):
        return value.quantize(MONEY_QUANT, rounding=ROUNDING_POLICY)
    return Decimal(str(value)).quantize(MONEY_QUANT, rounding=ROUNDING_POLICY)

def apply_gst_inclusive(pre_tax_amount: Decimal, tax_rate_pct: Decimal) -> Decimal:
    """Apply GST percentage to a pre-tax amount and quantize per accounting policy."""
    multiplier = Decimal("1.00") + (tax_rate_pct / Decimal("100.00"))
    return (pre_tax_amount * multiplier).quantize(MONEY_QUANT, rounding=ROUNDING_POLICY)

ACCEPTED_DATE_FORMATS = (
    "%Y-%m-%d",   # 2026-12-23 (ISO standard)
    "%d-%m-%Y",   # 23-12-2026 (Indian standard)
    "%d/%m/%Y",   # 23/12/2026
    "%d-%b-%Y",   # 23-Dec-2026
    "%d %b %Y",   # 23 Dec 2026
    "%d %B %Y",   # 23 December 2026
)

def parse_invoice_date(value: date | datetime | str) -> date:
    """Parse and validate real calendar dates from ISO or Indian invoice formats."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        for fmt in ACCEPTED_DATE_FORMATS:
            try:
                return datetime.strptime(cleaned, fmt).date()
            except ValueError:
                continue
    raise ValueError(
        f"Invalid invoice_date '{value}'. Must be a valid calendar date (e.g., YYYY-MM-DD or DD-MM-YYYY)."
    )
GSTIN_PATTERN = re.compile(
    r"^(0[1-9]|[1-2][0-9]|3[0-8]|97|99)[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$"
)
GSTIN_CHARSET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

def validate_gstin(gstin: Optional[str]) -> tuple[bool, str]:
    if not gstin or not gstin.strip():
        return False, "Missing vendor GSTIN."
    code = gstin.strip().upper()
    if len(code) != 15:
        return False, f"GSTIN '{code}' must be 15 characters (got {len(code)})."
    if not GSTIN_PATTERN.match(code):
        return False, f"GSTIN '{code}' fails Indian 15-character state/PAN/entity structure."

    total = 0
    for idx, ch in enumerate(code[:14]):
        val = GSTIN_CHARSET.index(ch)
        weighted = val * (2 if idx % 2 == 1 else 1)
        quotient, remainder = divmod(weighted, 36)
        total += quotient + remainder

    expected_check_char = GSTIN_CHARSET[(36 - (total % 36)) % 36]
    if code[14] != expected_check_char:
        return (
            False,
            f"GSTIN '{code}' failed Mod-36 checksum (expected check digit '{expected_check_char}', got '{code[14]}').",
        )
    return True, "Valid GSTIN"
ISO_4217_CURRENCIES: frozenset[str] = frozenset({
    "AED", "AUD", "BDT", "BHD", "BRL", "CAD", "CHF", "CNY", "CZK", "DKK",
    "EGP", "EUR", "GBP", "HKD", "HUF", "IDR", "ILS", "INR", "JPY", "KES",
    "KRW", "KWD", "LKR", "MXN", "MYR", "NGN", "NOK", "NPR", "NZD", "OMR",
    "PHP", "PKR", "PLN", "QAR", "RUB", "SAR", "SEK", "SGD", "THB", "TRY",
    "TWD", "USD", "VND", "ZAR",
})

CURRENCY_ALIASES: dict[str, str] = {
    "₹": "INR",
    "RS": "INR",
    "RS.": "INR",
    "INR ₹": "INR",
    "$": "USD",
    "US$": "USD",
    "€": "EUR",
    "£": "GBP",
    "¥": "JPY",
}

def validate_currency_code(value: str) -> str:
    if not value or not str(value).strip():
        raise ValueError("currency code cannot be empty")
    cleaned = str(value).strip().upper()
    cleaned = CURRENCY_ALIASES.get(cleaned, cleaned)
    if len(cleaned) != 3 or not cleaned.isalpha() or cleaned not in ISO_4217_CURRENCIES:
        raise ValueError(
            f"Invalid ISO 4217 currency code '{value}'. Expected a valid 3-letter code such as INR, USD, or EUR."
        )
    return cleaned

TWO_PLACES = Decimal("0.01")
class LineItem(BaseModel):
    sku: str
    description: str
    quantity: float
    unit_price: Decimal
    tax_rate: Decimal = Decimal("0.00")
    line_total: Decimal

    @field_validator("unit_price", "tax_rate", "line_total", mode="before")
    @classmethod
    def _coerce_decimal(cls, v):
        return to_money(v)

    @field_validator("unit_price", mode="after")
    @classmethod
    def _validate_non_negative_unit_price(cls, v: Decimal) -> Decimal:
        if v < Decimal("0.00"):
            raise ValueError(f"unit_price cannot be negative (got {v})")
        return v

    @field_validator("quantity", mode="after")
    @classmethod
    def _validate_non_zero_quantity(cls, v: float) -> float:
        if v == 0:
            raise ValueError("quantity cannot be zero")
        return v
    @field_validator("tax_rate", mode="after")
    @classmethod
    def _validate_gst_slab(cls, v: Decimal) -> Decimal:
        if v not in ALLOWED_GST_RATES:
            valid_str = ", ".join(f"{r}%" for r in sorted(ALLOWED_GST_RATES))
            raise ValueError(f"Invalid GST rate {v}%. Must match configured GST slabs: [{valid_str}]")
        return v



class ExtractedInvoice(BaseModel):
    document_type: Literal["INVOICE", "CREDIT_NOTE"] = "INVOICE"
    invoice_number: str
    po_number: Optional[str] = None
    vendor_name: str
    vendor_gstin: Optional[str] = None
    invoice_date: date
    currency: str = "INR"
    subtotal: Decimal
    tax_amount: Decimal
    grand_total: Decimal
    line_items: list[LineItem] = Field(default_factory=list)

    @field_validator("invoice_date", mode="before")
    @classmethod
    def _coerce_invoice_date(cls, v) -> date:
        return parse_invoice_date(v)

    @field_validator("subtotal", "tax_amount", "grand_total", mode="before")
    @classmethod
    def _coerce_decimal(cls, v):
        return to_money(v)

    @field_validator("vendor_gstin", mode="before")
    @classmethod
    def _normalize_gstin(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = str(v).strip().upper().replace(" ", "")
        return cleaned or None
    
    @field_validator("currency", mode="before")
    @classmethod
    def _validate_currency(cls, v: str) -> str:
        return validate_currency_code(v)

    @model_validator(mode="after")
    def _validate_document_quantities(self) -> "ExtractedInvoice":
        if self.document_type == "INVOICE":
            bad_items = [item.sku for item in self.line_items if item.quantity <= 0]
            if bad_items:
                raise ValueError(
                    f"Standard INVOICE cannot contain zero or negative quantities (SKUs: {', '.join(bad_items)}). "
                    "Classify returns as CREDIT_NOTE."
                )
        elif self.document_type == "CREDIT_NOTE":
            if all(item.quantity > 0 for item in self.line_items) and self.grand_total >= Decimal("0.00"):
                raise ValueError(
                    "CREDIT_NOTE must have negative return quantities or a negative grand_total."
                )
        return self

class AuditFlag(BaseModel):
    flag_type: Literal[
        "DUPLICATE_INVOICE",
        "PO_NOT_FOUND",
        "INVALID_INVOICE_DATE",
        "INVALID_GSTIN",
        "CURRENCY_MISMATCH",
        "PRICE_OVERCHARGE",
        "QUANTITY_MISMATCH",
        "TAX_RATE_MISMATCH",
        "UNAUTHORIZED_FEE",
        "CONTRACT_VIOLATION",
        "CREDIT_NOTE_REVIEW",
    ]
    severity: Literal["HIGH", "MEDIUM", "LOW"]
    sku: Optional[str] = None
    expected_value: str
    billed_value: str
    overcharge_amount: Decimal = Decimal("0.00")
    explanation: str
    citation: Optional[str] = None

    @field_validator("overcharge_amount", mode="before")
    @classmethod
    def _coerce_decimal(cls, v):
        return to_money(v)

class AuditReport(BaseModel):
    invoice: ExtractedInvoice
    status: Literal["APPROVED", "FLAGGED_FOR_REVIEW", "REJECTED"]
    total_overcharge: Decimal = Decimal("0.00")
    flags: list[AuditFlag] = Field(default_factory=list)
    reasoning_trace: list[str] = Field(default_factory=list)
    dispute_email_draft: Optional[str] = None

    @field_validator("total_overcharge", mode="before")
    @classmethod
    def _coerce_decimal(cls, v):
        return to_money(v)


    