import math
import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

MONEY_QUANT = Decimal("0.01")
RATE_QUANT = Decimal("0.01")
ROUNDING_POLICY = ROUND_HALF_UP

ALLOWED_GST_RATES: frozenset[Decimal] = frozenset(
    {
        Decimal("0.00"),
        Decimal("0.25"),
        Decimal("3.00"),
        Decimal("5.00"),
        Decimal("12.00"),
        Decimal("18.00"),
        Decimal("28.00"),
    }
)
UOM_ALIASES: dict[str, str] = {
    "PC": "PCS",
    "PCS": "PCS",
    "PIECE": "PCS",
    "PIECES": "PCS",
    "UNIT": "PCS",
    "UNITS": "PCS",
    "NOS": "PCS",
    "BOX": "BOX",
    "BOXES": "BOX",
    "BX": "BOX",
    "CARTON": "BOX",
    "CTN": "BOX",
    "KG": "KG",
    "KGS": "KG",
    "KILOGRAM": "KG",
    "KILOGRAMS": "KG",
}


def normalize_uom(value: str | None) -> str:
    if not value or not str(value).strip():
        return "PCS"
    cleaned = str(value).strip().upper()
    return UOM_ALIASES.get(cleaned, cleaned)


def to_money(value: Decimal | float | str) -> Decimal:
    """Convert any numeric input safely via str() and round to 2 decimal places (ROUND_HALF_UP)."""
    if value is None or isinstance(value, bool):
        raise ValueError("Monetary value cannot be None or boolean.")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"Monetary value must be finite (got {value}).")
        return value.quantize(MONEY_QUANT, rounding=ROUNDING_POLICY)
    cleaned = str(value).strip()
    if not cleaned:
        raise ValueError("Monetary value cannot be empty.")
    dec = Decimal(cleaned)
    if not dec.is_finite():
        raise ValueError(f"Monetary value must be finite (got {value}).")
    return dec.quantize(MONEY_QUANT, rounding=ROUNDING_POLICY)


def apply_gst_inclusive(pre_tax_amount: Decimal, tax_rate_pct: Decimal) -> Decimal:
    """Apply GST percentage to a pre-tax amount and quantize per accounting policy."""
    multiplier = Decimal("1.00") + (tax_rate_pct / Decimal("100.00"))
    return (pre_tax_amount * multiplier).quantize(MONEY_QUANT, rounding=ROUNDING_POLICY)


ACCEPTED_DATE_FORMATS = (
    "%Y-%m-%d",  # 2026-12-23 (ISO standard)
    "%d-%m-%Y",  # 23-12-2026 (Indian standard)
    "%d/%m/%Y",  # 23/12/2026
    "%d-%b-%Y",  # 23-Dec-2026
    "%d %b %Y",  # 23 Dec 2026
    "%d %B %Y",  # 23 December 2026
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


GSTIN_PATTERN = re.compile(r"^(0[1-9]|[1-2][0-9]|3[0-8]|97|99)[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
GSTIN_CHARSET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def validate_gstin(gstin: str | None) -> tuple[bool, str]:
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


ISO_4217_CURRENCIES: frozenset[str] = frozenset(
    {
        "AED",
        "AUD",
        "BDT",
        "BHD",
        "BRL",
        "CAD",
        "CHF",
        "CNY",
        "CZK",
        "DKK",
        "EGP",
        "EUR",
        "GBP",
        "HKD",
        "HUF",
        "IDR",
        "ILS",
        "INR",
        "JPY",
        "KES",
        "KRW",
        "KWD",
        "LKR",
        "MXN",
        "MYR",
        "NGN",
        "NOK",
        "NPR",
        "NZD",
        "OMR",
        "PHP",
        "PKR",
        "PLN",
        "QAR",
        "RUB",
        "SAR",
        "SEK",
        "SGD",
        "THB",
        "TRY",
        "TWD",
        "USD",
        "VND",
        "ZAR",
    }
)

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


INVALID_VENDOR_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "UNKNOWN",
        "N/A",
        "NA",
        "NONE",
        "NULL",
        "TBD",
        "TEST",
        "VENDOR",
        "SUPPLIER",
        "-",
    }
)


def validate_vendor_name(value: str) -> str:
    if value is None or not str(value).strip():
        raise ValueError("vendor_name cannot be empty")
    cleaned = " ".join(str(value).strip().split())
    if len(cleaned) < 2:
        raise ValueError(f"vendor_name '{cleaned}' is too short to be a valid legal vendor name")
    if cleaned.upper() in INVALID_VENDOR_PLACEHOLDERS:
        raise ValueError(f"vendor_name '{cleaned}' is a placeholder, not a valid vendor")
    if not any(ch.isalpha() for ch in cleaned):
        raise ValueError(f"vendor_name '{cleaned}' must contain alphabetic characters")
    return cleaned


TWO_PLACES = Decimal("0.01")


class LineItem(BaseModel):
    sku: str
    description: str
    quantity: float
    unit_of_measure: str = "PCS"
    unit_price: Decimal
    discount_amount: Decimal = Decimal("0.00")
    is_tax_inclusive: bool = False
    tax_rate: Decimal = Decimal("0.00")
    line_total: Decimal

    @field_validator("unit_of_measure", mode="before")
    @classmethod
    def _normalize_item_uom(cls, v: str | None) -> str:
        return normalize_uom(v)

    @field_validator("unit_price", "discount_amount", "tax_rate", "line_total", mode="before")
    @classmethod
    def _coerce_decimal(cls, v):
        return to_money(v)

    @field_validator("unit_price", "discount_amount", mode="after")
    @classmethod
    def _validate_non_negative_money(cls, v: Decimal, info) -> Decimal:
        if v < Decimal("0.00"):
            raise ValueError(f"{info.field_name} cannot be negative (got {v})")
        return v

    @field_validator("quantity", mode="after")
    @classmethod
    def _validate_non_zero_quantity(cls, v: float) -> float:
        if not math.isfinite(v) or v == 0:
            raise ValueError("quantity must be a finite non-zero number")
        return v

    @field_validator("tax_rate", mode="after")
    @classmethod
    def _validate_gst_slab(cls, v: Decimal) -> Decimal:
        if v not in ALLOWED_GST_RATES:
            valid_str = ", ".join(f"{r}%" for r in sorted(ALLOWED_GST_RATES))
            raise ValueError(f"Invalid GST rate {v}%. Must match configured GST slabs: [{valid_str}]")
        return v

    @field_validator("sku", "description", mode="before")
    @classmethod
    def _validate_non_empty_item_text(cls, v: str, info) -> str:
        if v is None or not str(v).strip():
            raise ValueError(f"{info.field_name} cannot be empty")
        return str(v).strip()


class ExtractedInvoice(BaseModel):
    document_type: Literal["INVOICE", "CREDIT_NOTE", "CANCELLATION"] = "INVOICE"
    schema_version: str = Field(default="1.3.0", description="Data contract schema version")
    invoice_number: str
    cancelled_invoice_ref: str | None = None
    po_number: str | None = None
    vendor_name: str
    vendor_gstin: str | None = None
    invoice_date: date
    currency: str = "INR"
    shipping_amount: Decimal = Decimal("0.00")
    header_discount: Decimal = Decimal("0.00")
    reverse_charge: bool = False
    subtotal: Decimal
    tax_amount: Decimal
    grand_total: Decimal
    line_items: list[LineItem] = Field(default_factory=list)

    @field_validator("invoice_date", mode="before")
    @classmethod
    def _coerce_invoice_date(cls, v) -> date:
        return parse_invoice_date(v)

    @field_validator(
        "subtotal", "tax_amount", "grand_total", "shipping_amount", "header_discount", mode="before"
    )
    @classmethod
    def _coerce_decimal(cls, v):
        return to_money(v)

    @field_validator("shipping_amount", "header_discount", mode="after")
    @classmethod
    def _validate_non_negative_header_money(cls, v: Decimal, info) -> Decimal:
        if v < Decimal("0.00"):
            raise ValueError(f"{info.field_name} cannot be negative (got {v})")
        return v

    @field_validator("vendor_gstin", mode="before")
    @classmethod
    def _normalize_gstin(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = str(v).strip().upper().replace(" ", "")
        return cleaned or None

    @field_validator("currency", mode="before")
    @classmethod
    def _validate_currency(cls, v: str) -> str:
        return validate_currency_code(v)

    @field_validator("po_number", "cancelled_invoice_ref", mode="before")
    @classmethod
    def _normalize_optional_ref(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = str(v).strip()
        return cleaned or None

    @field_validator("invoice_number", mode="before")
    @classmethod
    def _validate_invoice_number(cls, v: str) -> str:
        if v is None or not str(v).strip():
            raise ValueError("invoice_number cannot be empty")
        return str(v).strip()

    @field_validator("vendor_name", mode="before")
    @classmethod
    def _validate_vendor_name(cls, v: str) -> str:
        return validate_vendor_name(v)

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
            has_neg_item = any(item.quantity < 0 for item in self.line_items)
            if not has_neg_item and self.grand_total >= Decimal("0.00"):
                raise ValueError(
                    "CREDIT_NOTE must have negative return quantities or a negative grand_total."
                )
            if has_neg_item and self.grand_total > Decimal("0.00"):
                raise ValueError(
                    "CREDIT_NOTE with negative return quantities cannot have a positive grand_total."
                )
        return self


CitationSupportStatus = Literal["SUPPORTED", "CONTRADICTED", "INSUFFICIENT_EVIDENCE", "NOT_APPLICABLE"]


class AuditFlag(BaseModel):
    flag_type: str
    severity: Literal["HIGH", "MEDIUM", "LOW"]
    source: Literal["DETERMINISTIC", "LLM_CONTRACT", "SYSTEM"] = "DETERMINISTIC"
    is_confirmed: bool = True
    support_status: CitationSupportStatus = "NOT_APPLICABLE"
    sku: str | None = None
    expected_value: str
    billed_value: str
    overcharge_amount: Decimal = Field(default=Decimal("0.00"))
    exposure_amount: Decimal = Field(default=Decimal("0.00"))
    explanation: str
    citation: str
    evidence_excerpt: str | None = None
    citation_provenance: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("overcharge_amount", "exposure_amount", mode="before")
    @classmethod
    def _coerce_flag_money(cls, v: Any) -> Decimal:
        return to_money(v)


EvidenceStatus = Literal[
    "VERIFIED",
    "PARTIAL_EVIDENCE",
    "MISSING_PO",
    "MISSING_CONTRACT",
    "MISSING_BOTH",
    "UNVERIFIED_EXTRACTION",
]

SCHEMA_VERSION = "1.2.0"


class AuditReport(BaseModel):
    schema_version: str = SCHEMA_VERSION
    invoice: ExtractedInvoice | None = None
    status: Literal[
        "APPROVED",
        "NEEDS_REVIEW",
        "FLAGGED_FOR_REVIEW",
        "REJECTED",
        "INSUFFICIENT_EVIDENCE",
        "EXTRACTION_FAILED",
        "PROCESSING_FAILED",
    ]
    evidence_status: EvidenceStatus = "VERIFIED"
    confirmed_overcharge: Decimal = Field(default=Decimal("0.00"))
    estimated_exposure: Decimal = Field(default=Decimal("0.00"))
    total_overcharge: Decimal = Field(default=Decimal("0.00"))
    flags: list[AuditFlag] = Field(default_factory=list)
    reasoning_trace: list[str] = Field(default_factory=list)
    dispute_email_draft: str | None = None
    approved_amendments: list[str] = Field(default_factory=list)
    telemetry: dict[str, Any] = Field(default_factory=dict)

    @field_validator("confirmed_overcharge", "estimated_exposure", "total_overcharge", mode="before")
    @classmethod
    def _coerce_report_money(cls, v: Any) -> Decimal:
        return to_money(v)


def check_extraction_consistency(invoice: ExtractedInvoice) -> list[str]:
    issues: list[str] = []
    if not invoice.line_items:
        issues.append("No line items were extracted from the document.")
        return issues

    computed_pre_tax = Decimal("0.00")
    computed_tax = Decimal("0.00")
    computed_grand = Decimal("0.00")

    for item in invoice.line_items:
        qty_dec = Decimal(str(item.quantity))
        gross_line = to_money(item.unit_price * qty_dec) - item.discount_amount
        if item.is_tax_inclusive:
            divisor = Decimal("1.00") + (item.tax_rate / Decimal("100.00"))
            expected_pre_tax = to_money(gross_line / divisor)
            expected_line_total = to_money(gross_line)
        else:
            expected_pre_tax = to_money(gross_line)
            expected_line_total = apply_gst_inclusive(expected_pre_tax, item.tax_rate)
        expected_line_tax = to_money(expected_line_total - expected_pre_tax)

        if abs(item.line_total - expected_line_total) > Decimal("0.05"):
            issues.append(
                f"Line '{item.sku}' math mismatch: extracted line_total {item.line_total:,.2f} "
                f"vs calculated {expected_line_total:,.2f}."
            )

        computed_pre_tax += expected_pre_tax
        computed_tax += expected_line_tax
        computed_grand += expected_line_total

    computed_pre_tax = to_money(computed_pre_tax - invoice.header_discount)
    computed_tax = to_money(computed_tax)
    expected_payable = (
        to_money(computed_pre_tax + invoice.shipping_amount)
        if invoice.reverse_charge
        else to_money(computed_grand - invoice.header_discount + invoice.shipping_amount)
    )

    if abs(invoice.subtotal - computed_pre_tax) > Decimal("0.10"):
        issues.append(
            f"Header subtotal ({invoice.subtotal:,.2f}) != line pre-tax sum ({computed_pre_tax:,.2f})."
        )
    if not invoice.reverse_charge and abs(invoice.tax_amount - computed_tax) > Decimal("0.10"):
        issues.append(f"Header tax_amount ({invoice.tax_amount:,.2f}) != line tax sum ({computed_tax:,.2f}).")
    if abs(invoice.grand_total - expected_payable) > Decimal("0.10"):
        issues.append(
            f"Header grand_total ({invoice.grand_total:,.2f}) != expected payable ({expected_payable:,.2f})."
        )
    return issues
