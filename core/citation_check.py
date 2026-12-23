from decimal import Decimal
import re
from core.models import AuditFlag, ExtractedInvoice

CITATION_PATTERN = re.compile(
    r"([A-Za-z0-9][^\[\]\n]*?\.pdf)\s*[,|\-:]?\s*(?:page|pg\.?|p\.?)\s*(\d+)",
    flags=re.IGNORECASE,
)

def verify_contract_citations(text: str, retrieved_pages: list[dict]) -> dict:
    """Verify [Contract.pdf, Page X] citations against retrieved pages and lexical overlap."""
    valid_sources: set[tuple[str, int]] = set()
    page_text_map: dict[tuple[str, int], str] = {}

    for doc in retrieved_pages:
        src = str(doc.get("source", "")).strip().lower()
        page = int(doc.get("page", 0))
        body = str(doc.get("text", "")).lower()
        if src and page > 0:
            valid_sources.add((src, page))
            page_text_map[(src, page)] = body

    matches = CITATION_PATTERN.findall(text)
    if not matches:
        return {"total": 0, "verified": 0, "unverified": [], "is_valid": False}

    claim_tokens = [
        w
        for w in re.findall(r"[a-z0-9]{4,}", text.lower())
        if w not in {"page", "pages", "section", "clause", "contract", "vendor", "invoice"}
    ]

    verified = 0
    unverified: list[str] = []
    for raw_file, raw_page in matches:
        pair = (raw_file.strip().lower(), int(raw_page))
        if pair not in valid_sources:
            unverified.append(f"{raw_file.strip()} (Page {raw_page} not in retrieved context)")
            continue
        src_txt = page_text_map.get(pair, "")
        if src_txt and claim_tokens:
            overlap = sum(1 for tok in claim_tokens if tok in src_txt) / len(claim_tokens)
            if overlap < 0.12:
                unverified.append(f"{raw_file.strip()} (Page {raw_page} low lexical support)")
                continue
        verified += 1

    return {
        "total": len(matches),
        "verified": verified,
        "unverified": unverified,
        "is_valid": verified == len(matches),
    }

def build_dispute_email(invoice: ExtractedInvoice, flags: list[AuditFlag], total_overcharge: Decimal) -> str:
    """Generate a formal accounts-payable dispute email citing each audit discrepancy."""
    bullet_lines = []
    for idx, flag in enumerate(flags, start=1):
        cite = f" (Ref: {flag.citation})" if flag.citation else ""
        bullet_lines.append(
            f"{idx}. [{flag.flag_type}] {flag.explanation} "
            f"(Expected: {flag.expected_value} | Billed: {flag.billed_value}){cite}"
        )
    findings_block = "\n".join(bullet_lines)

    return (
        f"Subject: Payment Hold & Audit Discrepancy Notice – Invoice {invoice.invoice_number} "
        f"(PO: {invoice.po_number or 'N/A'})\n\n"
        f"Dear {invoice.vendor_name} Billing Team,\n\n"
        f"During our automated accounts-payable reconciliation for Invoice {invoice.invoice_number} "
        f"(dated {invoice.invoice_date}, billed total {invoice.currency} {invoice.grand_total:,.2f}), "
        f"our audit flagged the following discrepancy totaling {invoice.currency} {total_overcharge:,.2f}:\n\n"
        f"{findings_block}\n\n"
        f"Please issue a revised GST credit note or corrected tax invoice referencing PO "
        f"{invoice.po_number or 'N/A'} so we can release settlement promptly.\n\n"
        f"Regards,\n"
        f"Accounts Payable & Procurement Audit Desk"
    )
