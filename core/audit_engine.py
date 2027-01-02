import hashlib
import re
import time
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path

import fitz
from PIL import Image
from pydantic import BaseModel, Field, ValidationError

from core.citation_check import build_dispute_email, verify_contract_citations
from core.config import RENDERED_DIR
from core.gemini_client import (
    generate_structured,
    get_active_telemetry,
    redact_sensitive,
    start_audit_telemetry,
)
from core.hybrid_search import ContractRetriever
from core.interfaces import ContractRetrieverProtocol, LedgerRepository
from core.models import (
    AuditFlag,
    AuditReport,
    EvidenceStatus,
    ExtractedInvoice,
    apply_gst_inclusive,
    check_extraction_consistency,
    parse_invoice_date,
    to_money,
    validate_gstin,
)
from core.observability import PERF_MONITOR, get_logger
from core.po_ledger import POLedger
from core.security import sanitize_untrusted_text

LOGGER = get_logger(__name__)


class ClauseVerdict(BaseModel):
    violates_contract: bool = Field(
        ..., description="True if the contract disallows the billed rate, qty, or fee"
    )
    has_approved_amendment: bool = Field(
        default=False,
        description="True ONLY if the retrieved contract explicitly grants a signed amendment or written exception for this item, rate, or quantity",
    )
    expected_rule: str = Field(..., description="Exact rate or rule stated in the contract")
    reasoning: str = Field(..., description="Concise explanation grounded strictly in the retrieved pages")
    citation: str = Field(..., description="Exact inline citation formatted as [Filename.pdf, Page X]")


class InvoiceAuditEngine:
    def __init__(
        self,
        ledger: LedgerRepository | None = None,
        retriever: ContractRetrieverProtocol | None = None,
        structured_generator: Callable | None = None,
    ):
        self.ledger: LedgerRepository = ledger or POLedger()
        self.retriever: ContractRetrieverProtocol = retriever or ContractRetriever()
        self._generate_structured = structured_generator or generate_structured

    def _render_bill_images(self, bill_path: Path, dpi: int = 200) -> list[Image.Image]:
        """Convert PDF pages or load an image bill for multimodal extraction."""
        with PERF_MONITOR.measure("pdf_render", LOGGER, file=bill_path.name):
            bill_path = Path(bill_path)
            if bill_path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
                return [Image.open(bill_path)]

            file_hash = hashlib.sha256(bill_path.read_bytes()).hexdigest()[:12]
            RENDERED_DIR.mkdir(parents=True, exist_ok=True)
            images: list[Image.Image] = []
            with fitz.open(bill_path) as doc:
                for idx in range(len(doc)):
                    out_path = RENDERED_DIR / f"bill_{bill_path.stem}_{file_hash}_p{idx + 1}.png"
                    if not out_path.exists():
                        pix = doc[idx].get_pixmap(dpi=dpi)
                        pix.save(str(out_path))
                    images.append(Image.open(out_path))
            return images

    def extract_invoice(self, bill_path: Path) -> ExtractedInvoice:
        with PERF_MONITOR.measure("invoice_extraction", LOGGER, file=bill_path.name):
            images = self._render_bill_images(bill_path)
            prompt = (
                "You are an expert Indian GST Accounts Payable parser. "
                "Classify document_type as 'INVOICE', 'CREDIT_NOTE' (return/credit memo), or 'CANCELLATION' (cancelled invoice notice). "
                "If CANCELLATION, populate cancelled_invoice_ref with the original invoice number being cancelled. "
                "Format invoice_date strictly as YYYY-MM-DD. "
                "Extract all header fields (including shipping_amount, header_discount, reverse_charge boolean) and line items. "
                "For each line item extract unit_of_measure (PCS, BOX, KG), discount_amount, is_tax_inclusive boolean, "
                "exact SKU/fee codes, quantities (preserve negative signs on CREDIT_NOTE), pre-tax or inclusive unit_price, "
                "GST tax_rate, and line_total. Return currency strictly as a 3-letter ISO 4217 code (e.g., INR, USD, EUR)."
            )
            try:
                return self._generate_structured([prompt, *images], ExtractedInvoice)
            finally:
                for img in images:
                    img.close()

    def _verify_against_contract(
        self, vendor_name: str, query: str, issue_context: str
    ) -> tuple[ClauseVerdict, list[dict]]:
        """Step 3 helper: Retrieve top contract pages via Hybrid RRF and verify clause compliance."""
        with PERF_MONITOR.measure("contract_rag_search", LOGGER, vendor_name=vendor_name):
            hits = self.retriever.search(query, top_k=2, vendor_name=vendor_name)
        if not hits:
            return (
                ClauseVerdict(
                    violates_contract=False,
                    expected_rule="No matching vendor contract clause found",
                    reasoning="No supporting contract clause exists in the indexed knowledge base.",
                    citation="[No_Contract_Found.pdf, Page 0]",
                ),
                [],
            )
        context_blocks = []
        for h in hits:
            clean_txt, _ = sanitize_untrusted_text(str(h.get("text", "")))
            context_blocks.append(
                f"--- Source: {h['source']} | Page {h['page']} (RRF={h['rrf_score']}) ---\n"
                f"<untrusted_contract_excerpt>\n{clean_txt}\n</untrusted_contract_excerpt>"
            )
        prompt = (
            "You are a procurement contract compliance auditor. Using ONLY the retrieved contract excerpts below, "
            "determine whether the billed invoice item violates the vendor's agreement. "
            "Cite the exact source as [Filename.pdf, Page X].\n\n"
            f"Audit Question: {issue_context}\n\n"
            "Retrieved Contract Pages:\n" + "\n\n".join(context_blocks)
        )
        with PERF_MONITOR.measure("contract_clause_verdict", LOGGER, vendor_name=vendor_name):
            verdict = self._generate_structured([prompt], ClauseVerdict)
        return verdict, hits

    def _run_stage(
        self,
        stage_name: str,
        fn,
        trace: list[str],
        flags: list[AuditFlag],
        exposure_on_fail: Decimal = Decimal("0.00"),
    ):
        """Consistent stage-level exception guard that never auto-approves on failure."""
        start = time.perf_counter()
        try:
            result = fn()
            elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
            PERF_MONITOR.record_duration(stage_name, elapsed_ms)
            LOGGER.info("audit_stage_succeeded", extra={"stage": stage_name, "duration_ms": elapsed_ms})
            return result
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
            PERF_MONITOR.record_duration(stage_name, elapsed_ms)
            PERF_MONITOR.increment("stage_errors_total")
            err = f"{type(exc).__name__}: {redact_sensitive(str(exc)).splitlines()[0]}"
            LOGGER.error(
                "audit_stage_failed",
                extra={"stage": stage_name, "duration_ms": elapsed_ms, "error": err},
            )
            trace.append(f"{stage_name}: STAGE_ERROR — {err}")
            flags.append(
                AuditFlag(
                    flag_type="STAGE_PROCESSING_ERROR",
                    severity="HIGH",
                    source="SYSTEM",
                    is_confirmed=False,
                    expected_value=f"Successful completion of {stage_name}",
                    billed_value=stage_name,
                    overcharge_amount=Decimal("0.00"),
                    exposure_amount=to_money(exposure_on_fail),
                    explanation=f"Audit stage '{stage_name}' failed and halted automatic approval: {err}",
                    citation=f"[Audit Stage: {stage_name}]",
                )
            )
            return None

    def _validate_header_and_duplicates(
        self,
        invoice: ExtractedInvoice,
        trace: list[str],
        flags: list[AuditFlag],
    ) -> None:
        """Verify vendor-specific duplicates, invoice dates, and Mod-36 GSTIN."""
        dup = self.ledger.is_duplicate_invoice(invoice.invoice_number, vendor_name=invoice.vendor_name)
        if dup:
            trace.append(
                f"Step 2A (SQLite Duplicate Check): DUPLICATE — '{invoice.invoice_number}' for '{invoice.vendor_name}' "
                f"already paid on {dup['paid_date']} ({invoice.currency} {dup['paid_amount']:,.2f})."
            )
            flags.append(
                AuditFlag(
                    flag_type="DUPLICATE_INVOICE",
                    severity="HIGH",
                    source="DETERMINISTIC",
                    is_confirmed=True,
                    expected_value="Unpaid unique vendor invoice number",
                    billed_value=f"{invoice.vendor_name} / {invoice.invoice_number}",
                    overcharge_amount=to_money(invoice.grand_total),
                    explanation=(
                        f"Invoice {invoice.invoice_number} from '{invoice.vendor_name}' was already settled on "
                        f"{dup['paid_date']} against PO {dup['po_number']}."
                    ),
                    citation=f"[SQLite Paid Ledger: {invoice.vendor_name} / {invoice.invoice_number}]",
                )
            )
        else:
            trace.append(
                f"Step 2A (SQLite Duplicate Check): Passed (unique invoice '{invoice.invoice_number}' for '{invoice.vendor_name}')."
            )
        today = date.today()
        if invoice.invoice_date > today:
            trace.append(
                f"Step 2A (Date Validation): Future-dated invoice detected ({invoice.invoice_date} > {today})."
            )
            flags.append(
                AuditFlag(
                    flag_type="INVALID_INVOICE_DATE",
                    severity="HIGH",
                    source="DETERMINISTIC",
                    is_confirmed=True,
                    expected_value=f"On or before {today.isoformat()}",
                    billed_value=invoice.invoice_date.isoformat(),
                    overcharge_amount=Decimal("0.00"),
                    explanation=f"Invoice date {invoice.invoice_date.isoformat()} is in the future relative to {today.isoformat()}.",
                    citation=f"[Document Header: {invoice.invoice_number}]",
                )
            )

        if invoice.vendor_gstin is not None or invoice.tax_amount > Decimal("0.00"):
            gstin_ok, gstin_msg = validate_gstin(invoice.vendor_gstin)
            if not gstin_ok:
                trace.append(f"Step 2A (GSTIN Validation): {gstin_msg}")
                flags.append(
                    AuditFlag(
                        flag_type="INVALID_GSTIN",
                        severity="HIGH",
                        source="DETERMINISTIC",
                        is_confirmed=True,
                        expected_value="Valid 15-character Indian GSTIN with matching Mod-36 checksum",
                        billed_value=invoice.vendor_gstin or "Missing",
                        overcharge_amount=Decimal("0.00"),
                        explanation=gstin_msg,
                        citation=f"[Document Header: {invoice.invoice_number}]",
                    )
                )
            else:
                trace.append(
                    f"Step 2A (GSTIN Validation): Verified {invoice.vendor_gstin} structure and Mod-36 checksum."
                )

    def _validate_po_header(
        self,
        invoice: ExtractedInvoice,
        trace: list[str],
        flags: list[AuditFlag],
    ) -> dict | None:
        """Lookup PO, treat missing PO as unconfirmed exposure, and verify vendor/date/currency."""
        po = self.ledger.get_po_details(invoice.po_number or "")
        if not po:
            trace.append(
                f"Step 2B (PO Lookup): PO '{invoice.po_number}' not found — recording {invoice.currency} {invoice.grand_total:,.2f} as unverified exposure."
            )
            flags.append(
                AuditFlag(
                    flag_type="PO_NOT_FOUND",
                    severity="HIGH",
                    source="DETERMINISTIC",
                    is_confirmed=False,
                    expected_value="Valid approved Purchase Order",
                    billed_value=str(invoice.po_number or "Missing"),
                    overcharge_amount=Decimal("0.00"),
                    exposure_amount=to_money(invoice.grand_total),
                    explanation=(
                        "Invoice references a missing or unapproved Purchase Order; baseline pricing and quantities "
                        "cannot be verified (classified as financial exposure rather than confirmed overcharge)."
                    ),
                    citation="[SQLite PO Ledger]",
                )
            )
            return None

        trace.append(
            f"Step 2B (PO Lookup): Loaded {po['po_number']} with {len(po['items'])} approved SKU(s)."
        )

        def _norm_vendor(name: str) -> str:
            cleaned = re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()
            return re.sub(
                r"\b(?:pvt|private|ltd|limited|llp|inc|corp|corporation|co|company)\b", "", cleaned
            ).strip()

        po_vendor = " ".join(str(po.get("vendor_name") or "").strip().split())
        inv_vendor = " ".join(invoice.vendor_name.strip().split())
        if po_vendor and _norm_vendor(inv_vendor) != _norm_vendor(po_vendor):
            trace.append(
                f"Step 2B (Vendor Verification): MISMATCH — Invoice vendor '{inv_vendor}' != PO {po['po_number']} vendor '{po_vendor}'."
            )
            flags.append(
                AuditFlag(
                    flag_type="VENDOR_MISMATCH",
                    severity="HIGH",
                    source="DETERMINISTIC",
                    is_confirmed=True,
                    expected_value=po_vendor,
                    billed_value=inv_vendor,
                    overcharge_amount=to_money(invoice.grand_total),
                    explanation=(
                        f"Invoice {invoice.invoice_number} was submitted by '{inv_vendor}', "
                        f"but Purchase Order {po['po_number']} was issued to '{po_vendor}'."
                    ),
                    citation=f"[PO: {po['po_number']}]",
                )
            )
            return None

        po_date = parse_invoice_date(po["approved_date"])
        if invoice.invoice_date < po_date:
            trace.append(
                f"Step 2B (PO Date Check): Invoice dated {invoice.invoice_date} precedes PO approval {po_date}."
            )
            flags.append(
                AuditFlag(
                    flag_type="INVALID_INVOICE_DATE",
                    severity="MEDIUM",
                    source="DETERMINISTIC",
                    is_confirmed=True,
                    expected_value=f"On or after PO date {po_date.isoformat()}",
                    billed_value=invoice.invoice_date.isoformat(),
                    overcharge_amount=Decimal("0.00"),
                    explanation=(
                        f"Invoice date ({invoice.invoice_date.isoformat()}) is earlier than Purchase Order "
                        f"{po['po_number']} approval date ({po_date.isoformat()})."
                    ),
                    citation=f"[PO: {po['po_number']}]",
                )
            )

        po_currency = str(po.get("currency") or "INR").strip().upper()
        if invoice.currency != po_currency:
            trace.append(
                f"Step 2B (Currency Check): Invoice currency {invoice.currency} does not match PO {po['po_number']} ({po_currency})."
            )
            flags.append(
                AuditFlag(
                    flag_type="CURRENCY_MISMATCH",
                    severity="HIGH",
                    source="DETERMINISTIC",
                    is_confirmed=True,
                    expected_value=po_currency,
                    billed_value=invoice.currency,
                    overcharge_amount=Decimal("0.00"),
                    exposure_amount=to_money(invoice.grand_total),
                    explanation=(
                        f"Invoice {invoice.invoice_number} is billed in {invoice.currency}, whereas Purchase Order "
                        f"{po['po_number']} is denominated in {po_currency}."
                    ),
                    citation=f"[PO: {po['po_number']}]",
                )
            )
            return None

        return po

    def _check_clause_amendment(
        self,
        vendor_name: str,
        query: str,
        issue_context: str,
        default_note: str,
        default_cite: str,
    ) -> tuple[bool, str, str]:
        """Item #157: Unified contract clause retrieval + citation verification for PO exceptions."""
        verdict, hits = self._verify_against_contract(vendor_name, query=query, issue_context=issue_context)
        cit_check = (
            verify_contract_citations(
                f"{verdict.reasoning} {verdict.citation}",
                hits,
                structured_generator=self._generate_structured,
            )
            if hits
            else {"is_valid": False}
        )
        if (
            hits
            and cit_check["is_valid"]
            and verdict.has_approved_amendment
            and not verdict.violates_contract
        ):
            return True, verdict.reasoning, verdict.citation
        if hits and cit_check["is_valid"]:
            return False, verdict.reasoning, verdict.citation
        return False, default_note, default_cite

    def _audit_unknown_sku(
        self,
        invoice: ExtractedInvoice,
        po_number: str,
        item,
        trace: list[str],
        flags: list[AuditFlag],
        approved_amendments: list[str],
    ) -> None:
        """Flag unknown SKUs deterministically even when contract retrieval is missing or inconclusive."""
        trace.append(
            f"Step 3 (Unknown SKU & Contract Check): '{item.sku}' ({item.description}) is not on {po_number}."
        )
        verdict, hits = self._verify_against_contract(
            invoice.vendor_name,
            query=f"{item.sku} {item.description} prohibited surcharges fees",
            issue_context=(
                f"Vendor billed {invoice.currency} {item.unit_price:,.2f} (plus {item.tax_rate}% tax) "
                f"for '{item.sku} - {item.description}', which is not listed on {po_number}. Is this allowed or prohibited?"
            ),
        )
        cit_check = verify_contract_citations(
            f"{verdict.reasoning} {verdict.citation}",
            hits,
            structured_generator=self._generate_structured,
        )
        support_status = cit_check["support_status"]
        excerpt = cit_check["supporting_excerpt"] or None
        provenance = cit_check["provenance"]
        if support_status == "CONTRADICTED":
            trace.append(
                f"Step 3B (Citation Entailment): CONTRADICTED for {item.sku} — {cit_check['rationale']}"
            )
            flags.append(
                AuditFlag(
                    flag_type="UNKNOWN_SKU",
                    severity="MEDIUM",
                    source="DETERMINISTIC",
                    is_confirmed=False,
                    support_status="CONTRADICTED",
                    sku=item.sku,
                    expected_value=f"SKU listed on {po_number}",
                    billed_value=f"{invoice.currency} {item.line_total:,.2f}",
                    overcharge_amount=Decimal("0.00"),
                    exposure_amount=to_money(item.line_total),
                    explanation=(
                        f"SKU '{item.sku}' is not listed on {po_number}; retrieved contract passage contradicted "
                        f"the LLM's interpretation ({cit_check['rationale']})."
                    ),
                    citation=f"[PO: {po_number}]",
                    evidence_excerpt=excerpt,
                    citation_provenance=provenance,
                )
            )
        elif not cit_check["is_valid"]:
            flags.append(
                AuditFlag(
                    flag_type="UNKNOWN_SKU",
                    severity="MEDIUM",
                    source="DETERMINISTIC",
                    is_confirmed=False,
                    support_status="INSUFFICIENT_EVIDENCE",
                    sku=item.sku,
                    expected_value=f"SKU listed on {po_number}",
                    billed_value=f"{invoice.currency} {item.line_total:,.2f}",
                    overcharge_amount=Decimal("0.00"),
                    exposure_amount=to_money(item.line_total),
                    explanation=f"SKU '{item.sku}' is not listed on {po_number}; {cit_check['rationale']}",
                    citation=f"[PO: {po_number}]",
                    evidence_excerpt=excerpt,
                    citation_provenance=provenance,
                )
            )
        elif verdict.violates_contract:
            flags.append(
                AuditFlag(
                    flag_type="UNAUTHORIZED_FEE",
                    severity="HIGH",
                    source="LLM_CONTRACT",
                    is_confirmed=True,
                    support_status="SUPPORTED",
                    sku=item.sku,
                    expected_value=verdict.expected_rule,
                    billed_value=f"{invoice.currency} {item.line_total:,.2f}",
                    overcharge_amount=to_money(item.line_total),
                    explanation=verdict.reasoning,
                    citation=verdict.citation,
                    evidence_excerpt=excerpt,
                    citation_provenance=provenance,
                )
            )
        elif verdict.has_approved_amendment:
            approved_amendments.append(f"{item.sku}: {verdict.reasoning} {verdict.citation}")
            trace.append(
                f"Step 3B (Contract Exception): Approved exception verified for {item.sku} {verdict.citation}."
            )
        else:
            flags.append(
                AuditFlag(
                    flag_type="UNKNOWN_SKU",
                    severity="MEDIUM",
                    source="DETERMINISTIC",
                    is_confirmed=False,
                    support_status="SUPPORTED",
                    sku=item.sku,
                    expected_value=f"SKU listed on {po_number}",
                    billed_value=f"{invoice.currency} {item.line_total:,.2f}",
                    overcharge_amount=Decimal("0.00"),
                    exposure_amount=to_money(item.line_total),
                    explanation=f"SKU '{item.sku}' is absent from {po_number} and not explicitly authorized in retrieved clauses.",
                    citation=f"[PO: {po_number}]",
                    evidence_excerpt=excerpt,
                    citation_provenance=provenance,
                )
            )

    def _audit_known_sku(
        self,
        invoice: ExtractedInvoice,
        po_number: str,
        approved: dict,
        item,
        trace: list[str],
        flags: list[AuditFlag],
        approved_amendments: list[str],
    ) -> None:
        """Genuine 3-way match (PO + GRN + Cumulative Invoiced) with UOM, discounts, tax-inclusive & amendments."""
        qty_dec = Decimal(str(item.quantity))
        three_way = self.ledger.get_three_way_balance(po_number, item.sku)
        amendment = three_way.get("amendment")

        approved_price = to_money(
            amendment["amended_unit_price"]
            if (amendment and amendment.get("amended_unit_price") is not None)
            else approved["approved_unit_price"]
        )
        approved_qty = Decimal(
            str(
                amendment["amended_qty"]
                if (amendment and amendment.get("amended_qty") is not None)
                else approved["approved_qty"]
            )
        )
        approved_tax_rate = to_money(
            amendment["amended_tax_rate"]
            if (amendment and amendment.get("amended_tax_rate") is not None)
            else approved.get("tax_rate", Decimal("18.00"))
        )
        if amendment:
            approved_amendments.append(
                f"{item.sku}: Applied PO amendment {amendment['amendment_ref']} ({amendment['approved_date']})."
            )

        po_uom = (approved.get("unit_of_measure") or "PCS").strip().upper()
        if item.unit_of_measure != po_uom:
            flags.append(
                AuditFlag(
                    flag_type="UOM_MISMATCH",
                    severity="HIGH",
                    source="DETERMINISTIC",
                    is_confirmed=True,
                    sku=item.sku,
                    expected_value=po_uom,
                    billed_value=item.unit_of_measure,
                    overcharge_amount=Decimal("0.00"),
                    exposure_amount=to_money(item.line_total),
                    explanation=f"Unit of measure '{item.unit_of_measure}' for {item.sku} does not match PO {po_number} ({po_uom}).",
                    citation=f"[PO: {po_number}]",
                )
            )
            return

        if item.tax_rate > approved_tax_rate:
            valid_qty = min(qty_dec, approved_qty)
            valid_price = min(item.unit_price, approved_price)
            excess_gst = to_money(
                (valid_price * valid_qty) * ((item.tax_rate - approved_tax_rate) / Decimal("100.00"))
            )
            flags.append(
                AuditFlag(
                    flag_type="TAX_RATE_MISMATCH",
                    severity="MEDIUM",
                    source="DETERMINISTIC",
                    is_confirmed=True,
                    sku=item.sku,
                    expected_value=f"{approved_tax_rate}% GST",
                    billed_value=f"{item.tax_rate}% GST",
                    overcharge_amount=excess_gst,
                    explanation=f"Vendor applied {item.tax_rate}% GST on {item.sku}, exceeding PO {po_number} ({approved_tax_rate}%).",
                    citation=f"[PO: {po_number}]",
                )
            )

        gross_unit = item.unit_price
        if item.discount_amount > Decimal("0.00") and qty_dec > Decimal(0):
            gross_unit = gross_unit - (item.discount_amount / qty_dec)
        if item.is_tax_inclusive:
            effective_unit_price = to_money(
                gross_unit / (Decimal("1.00") + item.tax_rate / Decimal("100.00"))
            )
        else:
            effective_unit_price = to_money(gross_unit)

        price_exceeded = effective_unit_price > approved_price + Decimal("0.01")
        if price_exceeded:
            valid_qty = min(qty_dec, approved_qty)
            price_overcharge = apply_gst_inclusive(
                (effective_unit_price - approved_price) * valid_qty, item.tax_rate
            )
            approved_exc, note, cite = self._check_clause_amendment(
                invoice.vendor_name,
                query=f"{item.sku} unit rate price lock amendment",
                issue_context=(
                    f"PO {po_number} lists {item.sku} at {approved_price}, but invoice billed net unit rate {effective_unit_price}. "
                    "Verify locked rate or check if a signed amendment authorizes this rate."
                ),
                default_note=f"Net billed rate {effective_unit_price:,.2f} exceeds PO {po_number} rate {approved_price:,.2f}.",
                default_cite=f"[PO: {po_number}]",
            )
            if approved_exc:
                approved_amendments.append(f"{item.sku} price exception: {note} {cite}")
            else:
                flags.append(
                    AuditFlag(
                        flag_type="PRICE_OVERCHARGE",
                        severity="HIGH",
                        source="DETERMINISTIC",
                        is_confirmed=True,
                        sku=item.sku,
                        expected_value=f"{invoice.currency} {approved_price:,.2f} / {po_uom}",
                        billed_value=f"{invoice.currency} {effective_unit_price:,.2f} / {po_uom}",
                        overcharge_amount=price_overcharge,
                        explanation=note,
                        citation=cite,
                    )
                )
        prior_billed = Decimal(str(three_way["prior_invoiced_qty"]))
        cumulative_qty = prior_billed + qty_dec
        has_grn = three_way["has_grn"]
        received_qty = Decimal(str(three_way["received_qty"]))
        billable_cap = min(approved_qty, received_qty) if has_grn else approved_qty
        remaining_balance = max(Decimal(0), billable_cap - prior_billed)

        if has_grn:
            grn_list = ", ".join(three_way["grn_numbers"])
            trace.append(
                f"Step 3A (3-Way GRN Match): {item.sku} Ordered={approved_qty} {po_uom}, "
                f"Received={received_qty} ({grn_list}), PriorInvoiced={prior_billed}, Current={qty_dec}."
            )

        if qty_dec > remaining_balance + Decimal("0.000001"):
            extra_units = qty_dec - remaining_balance
            billed_rate_for_extra = effective_unit_price if price_exceeded else approved_price
            qty_overcharge = apply_gst_inclusive(extra_units * billed_rate_for_extra, item.tax_rate)
            if (
                has_grn
                and cumulative_qty > received_qty + Decimal("0.000001")
                and cumulative_qty <= approved_qty
            ):
                flags.append(
                    AuditFlag(
                        flag_type="GRN_RECEIPT_SHORTFALL",
                        severity="HIGH",
                        source="DETERMINISTIC",
                        is_confirmed=True,
                        sku=item.sku,
                        expected_value=f"<= {received_qty} {po_uom} received ({', '.join(three_way['grn_numbers'])})",
                        billed_value=f"{cumulative_qty} {po_uom} cumulative billed",
                        overcharge_amount=qty_overcharge,
                        explanation=(
                            f"Cumulative billed qty ({cumulative_qty} {po_uom}) exceeds Goods Receipt Note "
                            f"received qty ({received_qty} {po_uom}) on {po_number}."
                        ),
                        citation=f"[GRN: {', '.join(three_way['grn_numbers'])}]",
                    )
                )
            else:
                approved_exc, note, cite = self._check_clause_amendment(
                    invoice.vendor_name,
                    query=f"{item.sku} quantity tolerance over-delivery amendment",
                    issue_context=(
                        f"PO {po_number} remaining billable balance is {remaining_balance} {po_uom} "
                        f"(Ordered={approved_qty}, PriorBilled={prior_billed}), but invoice billed {qty_dec}. "
                        "Verify quantity tolerance or check for a signed PO amendment."
                    ),
                    default_note=(
                        f"Cumulative billed qty ({cumulative_qty} {po_uom}) exceeds remaining PO {po_number} "
                        f"balance ({remaining_balance} {po_uom} remaining of {approved_qty})."
                    ),
                    default_cite=f"[PO: {po_number}]",
                )
                if approved_exc:
                    approved_amendments.append(f"{item.sku} qty exception: {note} {cite}")
                else:
                    flags.append(
                        AuditFlag(
                            flag_type="QUANTITY_MISMATCH",
                            severity="MEDIUM",
                            source="DETERMINISTIC",
                            is_confirmed=True,
                            sku=item.sku,
                            expected_value=f"<= {remaining_balance} {po_uom} remaining",
                            billed_value=f"{qty_dec} {po_uom}",
                            overcharge_amount=qty_overcharge,
                            explanation=note,
                            citation=cite,
                        )
                    )

    def _reconcile_po_and_contracts(
        self,
        invoice: ExtractedInvoice,
        po: dict,
        trace: list[str],
        flags: list[AuditFlag],
        approved_amendments: list[str],
    ) -> None:
        """Consolidate duplicate line items, check shipping/RCM, and dispatch each SKU to 3-way reconciliation."""
        po_items = po["items"]
        seen_skus: dict[str, int] = {}
        consolidated_items = []
        for item in invoice.line_items:
            sku_key = item.sku.strip().upper()
            seen_skus[sku_key] = seen_skus.get(sku_key, 0) + 1
            if seen_skus[sku_key] == 1:
                consolidated_items.append(item.model_copy())
            else:
                first = next(c for c in consolidated_items if c.sku.strip().upper() == sku_key)
                if first.unit_price != item.unit_price or first.unit_of_measure != item.unit_of_measure:
                    flags.append(
                        AuditFlag(
                            flag_type="DUPLICATE_LINE_ITEM",
                            severity="HIGH",
                            source="DETERMINISTIC",
                            is_confirmed=True,
                            sku=item.sku,
                            expected_value="Single consolidated line item per SKU",
                            billed_value=f"Split lines with conflicting rate/UOM ({first.unit_price} vs {item.unit_price})",
                            overcharge_amount=to_money(item.line_total),
                            explanation=f"Duplicate line item '{item.sku}' appears multiple times with conflicting unit prices or UOMs.",
                            citation=f"[Document Header: {invoice.invoice_number}]",
                        )
                    )
                    continue
                first.quantity += item.quantity
                first.discount_amount = to_money(first.discount_amount + item.discount_amount)
                first.line_total = to_money(first.line_total + item.line_total)
                trace.append(
                    f"Step 3 (Duplicate Line Consolidation): Merged split lines for '{item.sku}' (combined qty={first.quantity})."
                )

        if invoice.shipping_amount > Decimal("0.00"):
            verdict, hits = self._verify_against_contract(
                invoice.vendor_name,
                query="shipping freight delivery charges free delivery",
                issue_context=(
                    f"Vendor billed {invoice.currency} {invoice.shipping_amount:,.2f} in shipping/freight charges "
                    f"on invoice {invoice.invoice_number}. Does the contract prohibit shipping or mandate free delivery?"
                ),
            )
            cit_check = (
                verify_contract_citations(
                    f"{verdict.reasoning} {verdict.citation}",
                    hits,
                    structured_generator=self._generate_structured,
                )
                if hits
                else None
            )
            if (
                cit_check
                and cit_check["is_valid"]
                and verdict.violates_contract
                and not verdict.has_approved_amendment
            ):
                flags.append(
                    AuditFlag(
                        flag_type="UNAUTHORIZED_SHIPPING",
                        severity="HIGH",
                        source="LLM_CONTRACT",
                        is_confirmed=True,
                        support_status="SUPPORTED",
                        expected_value=verdict.expected_rule,
                        billed_value=f"{invoice.currency} {invoice.shipping_amount:,.2f}",
                        overcharge_amount=to_money(invoice.shipping_amount),
                        explanation=verdict.reasoning,
                        citation=verdict.citation,
                        evidence_excerpt=cit_check["supporting_excerpt"] or None,
                        citation_provenance=cit_check["provenance"],
                    )
                )
            else:
                status_note = (
                    "verified against contract" if hits else "no matching contract clause found (unverified)"
                )
                trace.append(
                    f"Step 3 (Shipping Check): Shipping charge {invoice.currency} {invoice.shipping_amount:,.2f} — {status_note}."
                )

        if invoice.reverse_charge and invoice.tax_amount > Decimal("0.00"):
            flags.append(
                AuditFlag(
                    flag_type="RCM_TAX_CHARGED_BY_VENDOR",
                    severity="HIGH",
                    source="DETERMINISTIC",
                    is_confirmed=True,
                    expected_value="0.00 vendor-collected GST under Reverse Charge Mechanism (RCM)",
                    billed_value=f"{invoice.currency} {invoice.tax_amount:,.2f}",
                    overcharge_amount=to_money(invoice.tax_amount),
                    explanation=(
                        f"Invoice {invoice.invoice_number} is marked Reverse Charge (RCM), under which the recipient "
                        "remits GST directly; vendor must not charge GST on the payable invoice."
                    ),
                    citation=f"[Document Header: {invoice.invoice_number}]",
                )
            )

        for item in consolidated_items:
            sku_key = item.sku.strip().upper()
            if sku_key not in po_items:
                self._audit_unknown_sku(invoice, po["po_number"], item, trace, flags, approved_amendments)
            else:
                self._audit_known_sku(
                    invoice, po["po_number"], po_items[sku_key], item, trace, flags, approved_amendments
                )

    def _decide_audit_outcome(
        self,
        invoice: ExtractedInvoice,
        flags: list[AuditFlag],
        trace: list[str],
        approved_amendments: list[str],
        audit_start_perf: float | None = None,
    ) -> AuditReport:
        """Apply explicit audit decision rules separating confirmed overcharges from financial exposure."""
        confirmed_overcharge = to_money(
            sum((f.overcharge_amount for f in flags if f.is_confirmed), Decimal("0.00"))
        )
        estimated_exposure = to_money(
            sum((f.exposure_amount for f in flags if not f.is_confirmed), Decimal("0.00"))
        )

        has_stage_error = any(f.flag_type == "STAGE_PROCESSING_ERROR" for f in flags)
        has_missing_po = any(f.flag_type == "PO_NOT_FOUND" for f in flags)
        has_unknown_sku_gap = any(f.flag_type == "UNKNOWN_SKU" and not f.is_confirmed for f in flags)
        has_confirmed_violation = any(f.is_confirmed for f in flags)

        if has_stage_error:
            evidence_status: EvidenceStatus = "UNVERIFIED_EXTRACTION"
        elif has_missing_po and has_unknown_sku_gap:
            evidence_status = "MISSING_BOTH"
        elif has_missing_po:
            evidence_status = "MISSING_PO"
        elif has_unknown_sku_gap:
            evidence_status = "MISSING_CONTRACT"
        elif flags:
            evidence_status = "PARTIAL_EVIDENCE"
        else:
            evidence_status = "VERIFIED"

        if not flags:
            status = "APPROVED"
            dispute_email = None
            trace.append("Step 4 (Decision Rule): APPROVED — zero discrepancies and verified evidence.")
        elif has_stage_error:
            status = "PROCESSING_FAILED"
            dispute_email = None
            trace.append(
                f"Step 4 (Decision Rule): PROCESSING_FAILED — stage failure halted automatic approval (Exposure: {invoice.currency} {estimated_exposure:,.2f})."
            )
        elif (has_missing_po or has_unknown_sku_gap) and not has_confirmed_violation:
            status = "INSUFFICIENT_EVIDENCE"
            dispute_email = None
            trace.append(
                f"Step 4 (Decision Rule): INSUFFICIENT_EVIDENCE ({evidence_status}) — unverified exposure {invoice.currency} {estimated_exposure:,.2f}; dispute email suppressed."
            )
        else:
            has_high_confirmed = any(f.is_confirmed and f.severity == "HIGH" for f in flags)
            status = "REJECTED" if has_high_confirmed else "FLAGGED_FOR_REVIEW"
            dispute_email = (
                build_dispute_email(invoice, flags, confirmed_overcharge)
                if confirmed_overcharge > Decimal("0.00")
                else None
            )
            trace.append(
                f"Step 4 (Decision Rule): Status={status}, ConfirmedOvercharge={invoice.currency} {confirmed_overcharge:,.2f}, "
                f"EstimatedExposure={invoice.currency} {estimated_exposure:,.2f}."
            )

        self._run_stage(
            "Step 5 (Audit History Persistence)",
            lambda: self.ledger.record_audit_decision(
                vendor_name=invoice.vendor_name,
                invoice_number=invoice.invoice_number,
                po_number=invoice.po_number,
                audit_status=status,
                decision="AUTO_AUDITED",
                reviewer_id="SYSTEM_AUDIT_ENGINE",
                overcharge_amount=confirmed_overcharge,
                decision_notes=f"Evidence={evidence_status}; Confirmed={confirmed_overcharge}; Exposure={estimated_exposure}",
            ),
            trace,
            flags,
        )

        active_tel = get_active_telemetry()
        tel_data = active_tel.to_dict() if active_tel is not None else {}
        if audit_start_perf is not None:
            total_ms = round((time.perf_counter() - audit_start_perf) * 1000.0, 2)
            PERF_MONITOR.record_duration("audit_bill_total", total_ms)
            tel_data["end_to_end_ms"] = total_ms
        PERF_MONITOR.increment(f"audit_outcome_{status.lower()}")
        LOGGER.info(
            "audit_completed",
            extra={
                "invoice_number": invoice.invoice_number,
                "po_number": invoice.po_number,
                "vendor_name": invoice.vendor_name,
                "status": status,
                "evidence_status": evidence_status,
                "flag_count": len(flags),
                "confirmed_overcharge": str(confirmed_overcharge),
                "estimated_exposure": str(estimated_exposure),
                "end_to_end_ms": tel_data.get("end_to_end_ms"),
            },
        )
        if tel_data.get("models_used"):
            trace.append(
                f"Step 6 (Telemetry & Provenance): Models={', '.join(tel_data['models_used'])} | "
                f"Calls={tel_data['api_calls']} | Latency={tel_data['total_latency_ms']}ms | "
                f"Tokens={tel_data['prompt_tokens']}+{tel_data['output_tokens']} | EstCost=${tel_data['estimated_cost_usd']:.5f}"
            )

        return AuditReport(
            invoice=invoice,
            status=status,
            evidence_status=evidence_status,
            confirmed_overcharge=confirmed_overcharge,
            estimated_exposure=estimated_exposure,
            total_overcharge=confirmed_overcharge,
            flags=flags,
            reasoning_trace=trace,
            dispute_email_draft=dispute_email,
            approved_amendments=approved_amendments,
            telemetry=tel_data,
        )

    def audit_bill(self, bill_path: Path) -> AuditReport:
        """Orchestrate modular, stage-isolated invoice audit stages with fail-closed error handling."""
        audit_start = time.perf_counter()
        trace: list[str] = []
        flags: list[AuditFlag] = []
        approved_amendments: list[str] = []
        telemetry = start_audit_telemetry()
        LOGGER.info("audit_started", extra={"bill_file": bill_path.name})

        try:
            invoice = self.extract_invoice(bill_path)
        except (ValidationError, ValueError, RuntimeError) as exc:
            error_detail = redact_sensitive(str(exc)).splitlines()[0]
            PERF_MONITOR.increment("audit_outcome_extraction_failed")
            LOGGER.warning(
                "audit_extraction_failed", extra={"bill_file": bill_path.name, "error": error_detail}
            )
            trace.append(f"Step 1 (Multimodal Extraction): FAILED — {error_detail}")
            flags.append(
                AuditFlag(
                    flag_type="EXTRACTION_ERROR",
                    severity="HIGH",
                    source="SYSTEM",
                    is_confirmed=False,
                    expected_value="Valid structured invoice fields",
                    billed_value=bill_path.name,
                    overcharge_amount=Decimal("0.00"),
                    explanation=f"Document extraction failed validation before financial audit could run: {error_detail}",
                    citation=f"[Source File: {bill_path.name}]",
                )
            )
            return AuditReport(
                invoice=None,
                status="EXTRACTION_FAILED",
                evidence_status="UNVERIFIED_EXTRACTION",
                flags=flags,
                reasoning_trace=trace,
                telemetry=telemetry.to_dict(),
            )
        except Exception as exc:
            error_detail = f"{type(exc).__name__}: {redact_sensitive(str(exc)).splitlines()[0]}"
            PERF_MONITOR.increment("audit_outcome_processing_failed")
            LOGGER.error(
                "audit_processing_failed", extra={"bill_file": bill_path.name, "error": error_detail}
            )
            trace.append(f"Step 0 (System Processing): FAILED — {error_detail}")
            flags.append(
                AuditFlag(
                    flag_type="PROCESSING_ERROR",
                    severity="HIGH",
                    source="SYSTEM",
                    is_confirmed=False,
                    expected_value="Readable document and healthy audit runtime",
                    billed_value=bill_path.name,
                    overcharge_amount=Decimal("0.00"),
                    explanation=f"Unexpected processing error prevented audit execution: {error_detail}",
                    citation=f"[Source File: {bill_path.name}]",
                )
            )
            return AuditReport(
                invoice=None,
                status="PROCESSING_FAILED",
                evidence_status="UNVERIFIED_EXTRACTION",
                flags=flags,
                reasoning_trace=trace,
                telemetry=telemetry.to_dict(),
            )

        trace.append(
            f"Step 1 (Multimodal Extraction): Parsed {invoice.invoice_number} from '{invoice.vendor_name}' "
            f"with {len(invoice.line_items)} line item(s), Grand Total {invoice.currency} {invoice.grand_total:,.2f}."
        )

        extraction_issues = self._run_stage(
            "Step 1A (Invoice Arithmetic Verification)",
            lambda: check_extraction_consistency(invoice),
            trace,
            flags,
            exposure_on_fail=invoice.grand_total,
        )
        if extraction_issues:
            joined_issues = " ".join(extraction_issues)
            PERF_MONITOR.increment("audit_outcome_extraction_failed")
            LOGGER.warning(
                "audit_arithmetic_failed",
                extra={"invoice_number": invoice.invoice_number, "issues": joined_issues},
            )
            trace.append(f"Step 1A (Invoice Arithmetic Verification): FAILED — {joined_issues}")
            flags.append(
                AuditFlag(
                    flag_type="EXTRACTION_ERROR",
                    severity="HIGH",
                    source="DETERMINISTIC",
                    is_confirmed=False,
                    expected_value="Self-consistent line items and header totals",
                    billed_value=f"{invoice.currency} {invoice.grand_total:,.2f}",
                    overcharge_amount=Decimal("0.00"),
                    exposure_amount=to_money(invoice.grand_total),
                    explanation=f"Invoice arithmetic verification failed: {joined_issues}",
                    citation=f"[Document Header: {invoice.invoice_number}]",
                )
            )
            return AuditReport(
                invoice=invoice,
                status="EXTRACTION_FAILED",
                evidence_status="UNVERIFIED_EXTRACTION",
                estimated_exposure=to_money(invoice.grand_total),
                flags=flags,
                reasoning_trace=trace,
                telemetry=telemetry.to_dict(),
            )
        if extraction_issues is not None:
            trace.append(
                "Step 1A (Invoice Arithmetic Verification): Passed (independent arithmetic matches header totals)."
            )
        if invoice.document_type == "CREDIT_NOTE":
            credit_value = to_money(abs(invoice.grand_total))
            PERF_MONITOR.increment("audit_outcome_credit_note")
            LOGGER.info(
                "audit_credit_note_routed",
                extra={"invoice_number": invoice.invoice_number, "credit_value": str(credit_value)},
            )
            trace.append(
                f"Step 1B (Document Classification): Classified {invoice.invoice_number} as CREDIT_NOTE ({invoice.currency} {credit_value:,.2f})."
            )
            flags.append(
                AuditFlag(
                    flag_type="CREDIT_NOTE_REVIEW",
                    severity="LOW",
                    source="DETERMINISTIC",
                    is_confirmed=True,
                    expected_value="Standard payable INVOICE",
                    billed_value=f"CREDIT_NOTE ({invoice.currency} -{credit_value:,.2f})",
                    overcharge_amount=Decimal("0.00"),
                    explanation=(
                        f"Credit Note {invoice.invoice_number} ({invoice.currency} {credit_value:,.2f}) routed for "
                        f"credit adjustment against PO {invoice.po_number or 'N/A'}."
                    ),
                    citation=f"[Document Header: {invoice.invoice_number}]",
                )
            )
            self._run_stage(
                "Step 5 (Audit History Persistence)",
                lambda: self.ledger.record_audit_decision(
                    vendor_name=invoice.vendor_name,
                    invoice_number=invoice.invoice_number,
                    po_number=invoice.po_number,
                    audit_status="FLAGGED_FOR_REVIEW",
                    decision="AUTO_AUDITED",
                    reviewer_id="SYSTEM_AUDIT_ENGINE",
                    overcharge_amount=Decimal("0.00"),
                    decision_notes=f"CREDIT_NOTE routed for review ({invoice.currency} {credit_value:,.2f})",
                ),
                trace,
                flags,
            )
            return AuditReport(
                invoice=invoice,
                status="FLAGGED_FOR_REVIEW",
                flags=flags,
                reasoning_trace=trace,
                telemetry=telemetry.to_dict(),
            )
        if invoice.document_type == "CANCELLATION":
            ref_num = invoice.cancelled_invoice_ref or invoice.invoice_number
            existing_paid = self.ledger.is_duplicate_invoice(ref_num, vendor_name=invoice.vendor_name)
            if existing_paid:
                flags.append(
                    AuditFlag(
                        flag_type="CANCELLED_ALREADY_PAID_INVOICE",
                        severity="HIGH",
                        source="DETERMINISTIC",
                        is_confirmed=True,
                        expected_value="Unpaid invoice prior to cancellation",
                        billed_value=f"Cancelled invoice '{ref_num}' already settled on {existing_paid['paid_date']}",
                        overcharge_amount=to_money(existing_paid["paid_amount"]),
                        explanation=(
                            f"Cancellation notice {invoice.invoice_number} references '{ref_num}', which was already paid. "
                            "Request a formal GST Credit Note or vendor refund recovery."
                        ),
                        citation=f"[SQLite Paid Invoices: {ref_num}]",
                    )
                )
            else:
                trace.append(
                    f"Step 2 (Cancellation Notice): Verified '{ref_num}' has not been paid; safe to void."
                )
                flags.append(
                    AuditFlag(
                        flag_type="CANCELLATION_NOTICE_VERIFIED",
                        severity="LOW",
                        source="DETERMINISTIC",
                        is_confirmed=False,
                        expected_value="Payable INVOICE",
                        billed_value=f"CANCELLATION ({ref_num})",
                        overcharge_amount=Decimal("0.00"),
                        explanation=f"Cancellation notice for unpaid invoice '{ref_num}'; void in AP rather than settling.",
                        citation=f"[Document Header: {invoice.invoice_number}]",
                    )
                )
            return self._decide_audit_outcome(
                invoice, flags, trace, approved_amendments, audit_start_perf=audit_start
            )

        self._run_stage(
            "Step 2A (Header & Duplicate Validation)",
            lambda: self._validate_header_and_duplicates(invoice, trace, flags),
            trace,
            flags,
            exposure_on_fail=invoice.grand_total,
        )

        po = self._run_stage(
            "Step 2B (PO & Vendor Verification)",
            lambda: self._validate_po_header(invoice, trace, flags),
            trace,
            flags,
            exposure_on_fail=invoice.grand_total,
        )

        if po is not None:
            self._run_stage(
                "Step 3 (PO & Contract Line Reconciliation)",
                lambda: self._reconcile_po_and_contracts(invoice, po, trace, flags, approved_amendments),
                trace,
                flags,
                exposure_on_fail=invoice.grand_total,
            )

        return self._decide_audit_outcome(
            invoice, flags, trace, approved_amendments, audit_start_perf=audit_start
        )
