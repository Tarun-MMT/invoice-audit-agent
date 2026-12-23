from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal
import fitz
from PIL import Image
from pydantic import BaseModel, Field
from core.citation_check import build_dispute_email, verify_contract_citations
from core.gemini_client import RENDERED_DIR, generate_structured
from core.hybrid_search import ContractRetriever
from core.models import (
    AuditFlag,
    AuditReport,
    ExtractedInvoice,
    apply_gst_inclusive,
    parse_invoice_date,
    to_money,
    validate_gstin,
)
from core.po_ledger import POLedger

class ClauseVerdict(BaseModel):
    violates_contract: bool = Field(..., description="True if the contract disallows the billed rate, qty, or fee")
    expected_rule: str = Field(..., description="Exact rate or rule stated in the contract")
    reasoning: str = Field(..., description="Concise explanation grounded strictly in the retrieved pages")
    citation: str = Field(..., description="Exact inline citation formatted as [Filename.pdf, Page X]")

class InvoiceAuditEngine:
    def __init__(self, ledger: POLedger | None = None, retriever: ContractRetriever | None = None):
        self.ledger = ledger or POLedger()
        self.retriever = retriever or ContractRetriever()

    def _render_bill_images(self, bill_path: Path, dpi: int = 150) -> list[Image.Image]:
        """Convert PDF pages or load an image bill for multimodal extraction."""
        bill_path = Path(bill_path)
        if bill_path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
            return [Image.open(bill_path)]

        doc = fitz.open(bill_path)
        images: list[Image.Image] = []
        for idx in range(len(doc)):
            out_path = RENDERED_DIR / f"bill_{bill_path.stem}_p{idx + 1}.png"
            if not out_path.exists():
                pix = doc[idx].get_pixmap(dpi=dpi)
                pix.save(str(out_path))
            images.append(Image.open(out_path))
        doc.close()
        return images

    def extract_invoice(self, bill_path: Path) -> ExtractedInvoice:
        images = self._render_bill_images(bill_path)
        prompt = (
            "You are an expert Indian GST Accounts Payable parser. "
            "First classify whether the document is a standard tax invoice ('INVOICE') or a return/credit memo ('CREDIT_NOTE'). "
            "Format invoice_date strictly as YYYY-MM-DD. "
            "Extract all header fields and line items from the attached document page(s) accurately. "
            "For a CREDIT_NOTE / return, preserve negative quantities (or negative line totals) as printed. "
            "Preserve exact SKU/fee codes (such as SKU-NET-01 or FEE-RUSH-99), quantities, pre-tax unit prices, "
            "GST rates, and line totals."
            "Return currency strictly as a 3-letter ISO 4217 code (e.g., INR, USD, EUR). "
        )
        return generate_structured([prompt, *images], ExtractedInvoice)

    def _verify_against_contract(self, vendor_name: str, query: str, issue_context: str) -> tuple[ClauseVerdict, list[dict]]:
        """Step 3 helper: Retrieve top contract pages via Hybrid RRF and verify clause compliance."""
        hits = self.retriever.search(f"{vendor_name} {query}", top_k=2)
        if not hits:
            return (
                ClauseVerdict(
                    violates_contract=True,
                    expected_rule="No matching vendor contract clause found",
                    reasoning="No supporting contract clause exists in the indexed knowledge base.",
                    citation="[No_Contract_Found.pdf, Page 0]",
                ),
                [],
            )

        context_blocks = [
            f"--- Source: {h['source']} | Page {h['page']} (RRF={h['rrf_score']}) ---\n{h['text']}"
            for h in hits
        ]
        prompt = (
            "You are a procurement contract compliance auditor. Using ONLY the retrieved contract excerpts below, "
            "determine whether the billed invoice item violates the vendor's agreement. "
            "Cite the exact source as [Filename.pdf, Page X].\n\n"
            f"Audit Question: {issue_context}\n\n"
            f"Retrieved Contract Pages:\n" + "\n\n".join(context_blocks)
        )
        verdict = generate_structured([prompt], ClauseVerdict)
        return verdict, hits
    def audit_bill(self, bill_path: Path) -> AuditReport:
        """Execute the full multi-step Agentic Invoice & Contract Audit pipeline."""
        trace: list[str] = []
        flags: list[AuditFlag] = []

        invoice = self.extract_invoice(bill_path)
        trace.append(
            f"Step 1 (Multimodal Extraction): Parsed {invoice.invoice_number} from '{invoice.vendor_name}' "
            f"with {len(invoice.line_items)} line item(s), Grand Total {invoice.currency} {invoice.grand_total:,.2f}."
        )
        if invoice.document_type == "CREDIT_NOTE":
            credit_value = to_money(abs(invoice.grand_total))
            trace.append(
                f"Step 1B (Document Classification): Classified {invoice.invoice_number} as a CREDIT_NOTE / Return "
                f"(Credit Value: {invoice.currency} {credit_value:,.2f}) — routing to Credit Memo reconciliation."
            )
            flags.append(
                AuditFlag(
                    flag_type="CREDIT_NOTE_REVIEW",
                    severity="LOW",
                    expected_value="Standard payable INVOICE",
                    billed_value=f"CREDIT_NOTE ({invoice.currency} -{credit_value:,.2f})",
                    overcharge_amount=Decimal("0.00"),
                    explanation=(
                        f"Document {invoice.invoice_number} is a vendor Credit Note / Return for "
                        f"{invoice.currency} {credit_value:,.2f}. Apply as a credit adjustment against PO {invoice.po_number or 'N/A'} "
                        "rather than processing as a standard payout."
                    ),
                    citation=f"[Document Header: {invoice.invoice_number}]",
                )
            )
            return AuditReport(
                invoice=invoice,
                status="FLAGGED_FOR_REVIEW",
                total_overcharge=Decimal("0.00"),
                flags=flags,
                reasoning_trace=trace,
                dispute_email_draft=None,
            )
        dup = self.ledger.is_duplicate_invoice(invoice.invoice_number)
        if dup:
            paid_amt = to_money(dup["paid_amount"])
            trace.append(
                f"Step 2A (SQLite Duplicate Check): MATCH FOUND — {invoice.invoice_number} was already paid on {dup['paid_date']}."
            )
            flags.append(
                AuditFlag(
                    flag_type="DUPLICATE_INVOICE",
                    severity="HIGH",
                    expected_value="Unpaid unique invoice ID",
                    billed_value=f"{invoice.invoice_number} (Paid {dup['paid_date']})",
                    overcharge_amount=to_money(invoice.grand_total),
                    explanation=f"Invoice {invoice.invoice_number} was already settled on {dup['paid_date']} for {invoice.currency} {paid_amt:,.2f}.",
                    citation=f"[SQLite Ledger: {invoice.invoice_number}]",
                )
            )
            email = build_dispute_email(invoice, flags, to_money(invoice.grand_total))
            return AuditReport(
                invoice=invoice,
                status="REJECTED",
                total_overcharge=to_money(invoice.grand_total),
                flags=flags,
                reasoning_trace=trace,
                dispute_email_draft=email,
            )
        trace.append("Step 2A (SQLite Duplicate Check): Passed (new invoice ID).")

        trace.append("Step 2A (SQLite Duplicate Check): Passed (new invoice ID).")

        today = date.today()
        if invoice.invoice_date > today:
            trace.append(
                f"Step 2A (Date Validation): Future-dated invoice detected ({invoice.invoice_date} > {today})."
            )
            flags.append(
                AuditFlag(
                    flag_type="INVALID_INVOICE_DATE",
                    severity="HIGH",
                    expected_value=f"On or before {today.isoformat()}",
                    billed_value=invoice.invoice_date.isoformat(),
                    overcharge_amount=Decimal("0.00"),
                    explanation=f"Invoice date {invoice.invoice_date.isoformat()} is in the future relative to audit date {today.isoformat()}.",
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
                        expected_value="Valid 15-character Indian GSTIN with matching Mod-36 checksum",
                        billed_value=invoice.vendor_gstin or "Missing",
                        overcharge_amount=Decimal("0.00"),
                        explanation=gstin_msg,
                        citation=f"[Document Header: {invoice.invoice_number}]",
                    )
                )
            else:
                trace.append(f"Step 2A (GSTIN Validation): Verified {invoice.vendor_gstin} structure and Mod-36 checksum.")
        po = self.ledger.get_po_details(invoice.po_number or "")
        if not po:
            trace.append(f"Step 2B (PO Lookup): PO '{invoice.po_number}' not found in SQLite ledger.")
            flags.append(
                AuditFlag(
                    flag_type="PO_NOT_FOUND",
                    severity="HIGH",
                    expected_value="Valid approved Purchase Order",
                    billed_value=str(invoice.po_number or "Missing"),
                    overcharge_amount=to_money(invoice.grand_total),
                    explanation="Invoice references a missing or unapproved Purchase Order.",
                    citation="[SQLite PO Ledger]",
                )
            )
        else:
            trace.append(f"Step 2B (PO Lookup): Loaded {po['po_number']} with {len(po['items'])} approved SKU(s).")
            po_date = parse_invoice_date(po["approved_date"])
            if invoice.invoice_date < po_date:
                trace.append(
                    f"Step 2B (PO Date Check): Invoice dated {invoice.invoice_date} precedes PO approval {po_date}."
                )
                flags.append(
                    AuditFlag(
                        flag_type="INVALID_INVOICE_DATE",
                        severity="MEDIUM",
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
            po_items = po["items"]
            po_currency = str(po.get("currency") or "INR").strip().upper()
            if invoice.currency != po_currency:
                trace.append(
                f"Step 2B (Currency Check): Invoice currency {invoice.currency} does not match PO {po['po_number']} ({po_currency})."
                )
                flags.append(
                    AuditFlag(
                       flag_type="CURRENCY_MISMATCH",
                       severity="HIGH",
                       expected_value=po_currency,
                       billed_value=invoice.currency,
                       overcharge_amount=Decimal("0.00"),
                       explanation=(
                        f"Invoice {invoice.invoice_number} is billed in {invoice.currency}, whereas Purchase Order "
                        f"{po['po_number']} is denominated in {po_currency}."
                    ),
                    citation=f"[PO: {po['po_number']}]",
                )
            )
            for item in invoice.line_items:
                sku_key = item.sku.strip().upper()
                qty_dec = Decimal(str(item.quantity))

                if sku_key not in po_items:
                    trace.append(
                        f"Step 3 (Agentic Contract Search): '{item.sku}' ({item.description}) is not on {po['po_number']} — querying contract rules."
                    )
                    verdict, hits = self._verify_against_contract(
                        invoice.vendor_name,
                        query=f"{item.sku} {item.description} prohibited surcharges fees",
                        issue_context=(
                            f"Vendor billed {invoice.currency} {item.unit_price:,.2f} (plus {item.tax_rate}% tax) "
                            f"for '{item.sku} - {item.description}', which is not listed on {po['po_number']}. Is this allowed?"
                        ),
                    )
                    cit_check = verify_contract_citations(f"{verdict.reasoning} {verdict.citation}", hits)
                    verified_cite = verdict.citation if cit_check["is_valid"] else f"{verdict.citation} [Unverified Citation]"
                    trace.append(
                        f"Step 3B (Citation Guardrail): Verified {cit_check['verified']}/{cit_check['total']} citation(s) for {item.sku}."
                    )

                    if verdict.violates_contract:
                        flags.append(
                            AuditFlag(
                                flag_type="UNAUTHORIZED_FEE",
                                severity="HIGH",
                                sku=item.sku,
                                expected_value=verdict.expected_rule,
                                billed_value=f"{invoice.currency} {item.line_total:,.2f}",
                                overcharge_amount=to_money(item.line_total),
                                explanation=verdict.reasoning,
                                citation=verified_cite,
                            )
                        )
                    continue

                approved = po_items[sku_key]
                approved_price = to_money(approved["approved_unit_price"])
                approved_qty = Decimal(str(approved["approved_qty"]))
                approved_tax_rate = to_money(approved.get("tax_rate", Decimal("18.00")))

                if item.tax_rate > approved_tax_rate:
                    valid_qty = min(qty_dec, approved_qty)
                    valid_price = min(item.unit_price, approved_price)
                    rate_diff_pct = item.tax_rate - approved_tax_rate
                    excess_gst = to_money((valid_price * valid_qty) * (rate_diff_pct / Decimal("100.00")))
                    trace.append(
                        f"Step 2C (GST Slab Check): Tax rate mismatch on {item.sku} "
                        f"(billed {item.tax_rate}% vs PO {approved_tax_rate}%)."
                    )
                    flags.append(
                        AuditFlag(
                            flag_type="TAX_RATE_MISMATCH",
                            severity="MEDIUM",
                            sku=item.sku,
                            expected_value=f"{approved_tax_rate}% GST",
                            billed_value=f"{item.tax_rate}% GST",
                            overcharge_amount=excess_gst,
                            explanation=(
                                f"Vendor applied {item.tax_rate}% GST on {item.sku}, exceeding the "
                                f"approved {approved_tax_rate}% GST slab on {po['po_number']}."
                            ),
                            citation=f"[PO: {po['po_number']}]",
                        )
                    )


                if item.unit_price > approved_price + Decimal("0.01"):
                    diff_with_tax = apply_gst_inclusive(extra_units * approved_price, item.tax_rate)
                    trace.append(
                        f"Step 3 (Agentic Contract Search): Price mismatch on {item.sku} "
                        f"({item.unit_price} vs PO {approved_price}) — verifying locked contract rate."
                    )
                    verdict, hits = self._verify_against_contract(
                        invoice.vendor_name,
                        query=f"{item.sku} unit rate price lock schedule",
                        issue_context=(
                            f"PO {po['po_number']} lists {item.sku} at {approved_price}, "
                            f"but invoice billed {item.unit_price}. Verify the contracted rate."
                        ),
                    )
                    cit_check = verify_contract_citations(f"{verdict.reasoning} {verdict.citation}", hits)
                    verified_cite = verdict.citation if cit_check["is_valid"] else f"[PO: {po['po_number']}]"
                    flags.append(
                        AuditFlag(
                            flag_type="PRICE_OVERCHARGE",
                            severity="HIGH",
                            sku=item.sku,
                            expected_value=f"{invoice.currency} {approved_price:,.2f} / unit",
                            billed_value=f"{invoice.currency} {item.unit_price:,.2f} / unit",
                            overcharge_amount=diff_with_tax,
                            explanation=verdict.reasoning,
                            citation=verified_cite,
                        )
                    )

                if qty_dec > approved_qty + Decimal("0.000001"):
                    extra_units = qty_dec - approved_qty
                    diff_with_tax = apply_gst_inclusive(extra_units * approved_price, item.tax_rate)
                    trace.append(
                        f"Step 3 (Agentic Contract Search): Quantity mismatch on {item.sku} "
                        f"({qty_dec} vs PO {approved_qty}) — verifying quantity tolerance clause."
                    )
                    verdict, hits = self._verify_against_contract(
                        invoice.vendor_name,
                        query=f"{item.sku} billed quantities exceed approved Purchase Order",
                        issue_context=(
                            f"PO {po['po_number']} approved qty {approved_qty} for {item.sku}, "
                            f"but invoice billed qty {qty_dec}. Does the contract allow over-delivery billing?"
                        ),
                    )
                    cit_check = verify_contract_citations(f"{verdict.reasoning} {verdict.citation}", hits)
                    verified_cite = verdict.citation if cit_check["is_valid"] else f"[PO: {po['po_number']}]"
                    flags.append(
                        AuditFlag(
                            flag_type="QUANTITY_MISMATCH",
                            severity="MEDIUM",
                            sku=item.sku,
                            expected_value=f"{approved_qty} units",
                            billed_value=f"{qty_dec} units",
                            overcharge_amount=diff_with_tax,
                            explanation=verdict.reasoning,
                            citation=verified_cite,
                        )
                    )

        total_overcharge = to_money(sum((f.overcharge_amount for f in flags), Decimal("0.00")))
        status: Literal["APPROVED", "FLAGGED_FOR_REVIEW", "REJECTED"] = (
            "APPROVED" if not flags else "FLAGGED_FOR_REVIEW"
        )
        dispute_email = build_dispute_email(invoice, flags, total_overcharge) if flags else None
        trace.append(f"Step 4 (Final Verdict): Status={status}, Flags={len(flags)}, Overcharge={invoice.currency} {total_overcharge:,.2f}.")

        return AuditReport(
            invoice=invoice,
            status=status,
            total_overcharge=total_overcharge,
            flags=flags,
            reasoning_trace=trace,
            dispute_email_draft=dispute_email,
        )

        return AuditReport(
            invoice=invoice,
            status=status,
            total_overcharge=total_overcharge,
            flags=flags,
            reasoning_trace=trace,
            dispute_email_draft=dispute_email,
        )
