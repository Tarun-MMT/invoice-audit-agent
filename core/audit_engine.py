from pathlib import Path
from typing import Literal
import fitz
from PIL import Image
from pydantic import BaseModel, Field
from core.citation_check import build_dispute_email, verify_contract_citations
from core.gemini_client import RENDERED_DIR, generate_structured
from core.hybrid_search import ContractRetriever
from core.models import AuditFlag, AuditReport, ExtractedInvoice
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
        """Step 1: Multimodal extraction of structured invoice fields & line items."""
        images = self._render_bill_images(bill_path)
        prompt = (
            "You are an expert Indian GST Accounts Payable parser. "
            "Extract all header fields and line items from the attached invoice page(s) accurately. "
            "Preserve exact SKU/fee codes (such as SKU-NET-01 or FEE-RUSH-99), quantities, pre-tax unit prices, "
            "GST rates, and line totals."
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

        # Step 1: Multimodal structured extraction
        invoice = self.extract_invoice(bill_path)
        trace.append(
            f"Step 1 (Multimodal Extraction): Parsed {invoice.invoice_number} from '{invoice.vendor_name}' "
            f"with {len(invoice.line_items)} line item(s), Grand Total {invoice.currency} {invoice.grand_total:,.2f}."
        )

        # Step 2A: Duplicate invoice check in SQLite
        dup = self.ledger.is_duplicate_invoice(invoice.invoice_number)
        if dup:
            trace.append(
                f"Step 2A (SQLite Duplicate Check): MATCH FOUND — {invoice.invoice_number} was already paid on {dup['paid_date']}."
            )
            flags.append(
                AuditFlag(
                    flag_type="DUPLICATE_INVOICE",
                    severity="HIGH",
                    expected_value="Unpaid unique invoice ID",
                    billed_value=f"{invoice.invoice_number} (Paid {dup['paid_date']})",
                    overcharge_amount=round(invoice.grand_total, 2),
                    explanation=f"Invoice {invoice.invoice_number} was already settled on {dup['paid_date']} for {invoice.currency} {dup['paid_amount']:,.2f}.",
                    citation=f"[SQLite Ledger: {invoice.invoice_number}]",
                )
            )
            email = build_dispute_email(invoice, flags, invoice.grand_total)
            return AuditReport(
                invoice=invoice,
                status="REJECTED",
                total_overcharge=round(invoice.grand_total, 2),
                flags=flags,
                reasoning_trace=trace,
                dispute_email_draft=email,
            )
        trace.append("Step 2A (SQLite Duplicate Check): Passed (new invoice ID).")

        # Step 2B: Purchase Order lookup & line-item reconciliation
        po = self.ledger.get_po_details(invoice.po_number or "")
        if not po:
            trace.append(f"Step 2B (PO Lookup): PO '{invoice.po_number}' not found in SQLite ledger.")
            flags.append(
                AuditFlag(
                    flag_type="PO_NOT_FOUND",
                    severity="HIGH",
                    expected_value="Valid approved Purchase Order",
                    billed_value=str(invoice.po_number or "Missing"),
                    overcharge_amount=round(invoice.grand_total, 2),
                    explanation="Invoice references a missing or unapproved Purchase Order.",
                    citation="[SQLite PO Ledger]",
                )
            )
        else:
            trace.append(f"Step 2B (PO Lookup): Loaded {po['po_number']} with {len(po['items'])} approved SKU(s).")
            po_items = po["items"]

            for item in invoice.line_items:
                sku_key = item.sku.strip().upper()
                tax_mult = 1.0 + (item.tax_rate / 100.0)

                if sku_key not in po_items:
                    # Step 3 (Agentic Retrieval): Unrecognized SKU or surcharge -> check vendor contract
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
                                overcharge_amount=round(item.line_total, 2),
                                explanation=verdict.reasoning,
                                citation=verified_cite,
                            )
                        )
                    continue

                approved = po_items[sku_key]

                # Check unit price overcharge
                if item.unit_price > approved["approved_unit_price"] + 0.01:
                    diff_with_tax = (item.unit_price - approved["approved_unit_price"]) * item.quantity * tax_mult
                    trace.append(
                        f"Step 3 (Agentic Contract Search): Price mismatch on {item.sku} "
                        f"({item.unit_price} vs PO {approved['approved_unit_price']}) — verifying locked contract rate."
                    )
                    verdict, hits = self._verify_against_contract(
                        invoice.vendor_name,
                        query=f"{item.sku} unit rate price lock schedule",
                        issue_context=(
                            f"PO {po['po_number']} lists {item.sku} at {approved['approved_unit_price']}, "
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
                            expected_value=f"{invoice.currency} {approved['approved_unit_price']:,.2f} / unit",
                            billed_value=f"{invoice.currency} {item.unit_price:,.2f} / unit",
                            overcharge_amount=round(diff_with_tax, 2),
                            explanation=verdict.reasoning,
                            citation=verified_cite,
                        )
                    )

                # Check quantity overbilling
                if item.quantity > approved["approved_qty"] + 1e-6:
                    extra_units = item.quantity - approved["approved_qty"]
                    diff_with_tax = extra_units * approved["approved_unit_price"] * tax_mult
                    trace.append(
                        f"Step 3 (Agentic Contract Search): Quantity mismatch on {item.sku} "
                        f"({item.quantity} vs PO {approved['approved_qty']}) — verifying quantity tolerance clause."
                    )
                    verdict, hits = self._verify_against_contract(
                        invoice.vendor_name,
                        query=f"{item.sku} billed quantities exceed approved Purchase Order",
                        issue_context=(
                            f"PO {po['po_number']} approved qty {approved['approved_qty']} for {item.sku}, "
                            f"but invoice billed qty {item.quantity}. Does the contract allow over-delivery billing?"
                        ),
                    )
                    cit_check = verify_contract_citations(f"{verdict.reasoning} {verdict.citation}", hits)
                    verified_cite = verdict.citation if cit_check["is_valid"] else f"[PO: {po['po_number']}]"
                    flags.append(
                        AuditFlag(
                            flag_type="QUANTITY_MISMATCH",
                            severity="MEDIUM",
                            sku=item.sku,
                            expected_value=f"{approved['approved_qty']} units",
                            billed_value=f"{item.quantity} units",
                            overcharge_amount=round(diff_with_tax, 2),
                            explanation=verdict.reasoning,
                            citation=verified_cite,
                        )
                    )

        total_overcharge = round(sum(f.overcharge_amount for f in flags), 2)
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
