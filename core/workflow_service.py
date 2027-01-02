import hashlib
import re
from datetime import datetime
from io import BytesIO
from pathlib import Path

import fitz
from PIL import Image, UnidentifiedImageError

from core.config import DEFAULT_CONFIG
from core.exceptions import DocumentValidationError
from core.interfaces import LedgerRepository
from core.models import AuditReport, ExtractedInvoice


def save_validated_upload(
    raw_bytes: bytes,
    original_filename: str,
    target_dir: Path,
    allowed_exts: set[str],
    max_pages: int,
) -> Path:
    """Items #153 & #154: Validate upload size, magic bytes, and page limits before saving."""
    if not raw_bytes:
        raise DocumentValidationError("Uploaded file is empty (0 bytes).")
    if len(raw_bytes) > DEFAULT_CONFIG.max_upload_bytes:
        limit_mb = DEFAULT_CONFIG.max_upload_bytes // (1024 * 1024)
        raise DocumentValidationError(f"File exceeds {limit_mb} MB size limit.")

    orig_path = Path(original_filename)
    ext = orig_path.suffix.lower()
    if ext not in allowed_exts:
        raise DocumentValidationError(f"Unsupported file extension '{ext}'. Allowed: {sorted(allowed_exts)}")

    if ext == ".pdf":
        if not raw_bytes.startswith(b"%PDF"):
            raise DocumentValidationError("Invalid PDF header: file content is not a valid PDF document.")
        try:
            with fitz.open(stream=raw_bytes, filetype="pdf") as doc:
                page_count = len(doc)
        except Exception as exc:
            raise DocumentValidationError(f"Corrupted or unreadable PDF document: {exc}") from exc
        if page_count == 0 or page_count > max_pages:
            raise DocumentValidationError(
                f"PDF page count ({page_count}) must be between 1 and {max_pages} pages."
            )
    else:
        try:
            with Image.open(BytesIO(raw_bytes)) as img:
                img.verify()
        except (UnidentifiedImageError, Exception) as exc:
            raise DocumentValidationError(f"Corrupted or invalid image content: {exc}") from exc

    safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", orig_path.stem).strip("_") or "upload"
    short_hash = hashlib.sha256(raw_bytes).hexdigest()[:8]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / f"{safe_stem}_{stamp}_{short_hash}{ext}"
    dest.write_bytes(raw_bytes)
    return dest


def format_audit_markdown(report: AuditReport, inv: ExtractedInvoice) -> str:
    """Item #154: Build clean Markdown summary for downloadable audit reports."""
    lines = [
        f"# Audit Report — {inv.invoice_number}",
        f"- **Vendor:** {inv.vendor_name} (`{inv.vendor_gstin or 'N/A'}`)",
        f"- **PO Reference:** {inv.po_number or 'Missing'}",
        f"- **Invoice Date:** {inv.invoice_date.isoformat()}",
        f"- **Status:** {report.status} (Evidence: {report.evidence_status})",
        f"- **Billed Grand Total:** {inv.currency} {inv.grand_total:,.2f}",
        f"- **Confirmed Overcharge:** {inv.currency} {report.confirmed_overcharge:,.2f}",
        f"- **Unresolved Exposure:** {inv.currency} {report.estimated_exposure:,.2f}",
        "",
        "## Findings",
    ]
    if report.flags:
        for fl in report.flags:
            lines.append(
                f"- **[{fl.severity}] {fl.flag_type}** ({fl.sku or 'Header'}): {fl.explanation} "
                f"(Expected: `{fl.expected_value}` | Billed: `{fl.billed_value}` | Citation: `{fl.citation}` | Support: `{fl.support_status}`)"
            )
    else:
        lines.append("- No discrepancies detected.")
    return "\n".join(lines)


def approve_invoice_decision(
    ledger: LedgerRepository,
    report: AuditReport,
    inv: ExtractedInvoice,
    reviewer_id: str,
    decision_notes: str,
    has_exceptions: bool,
) -> str:
    """Item #154: Record HITL approval or exception override in the ledger."""
    decision_code = "EXCEPTION_OVERRIDDEN_APPROVED" if has_exceptions else "APPROVED_FOR_PAYMENT"
    ledger.record_audit_decision(
        vendor_name=inv.vendor_name,
        invoice_number=inv.invoice_number,
        po_number=inv.po_number,
        audit_status=report.status,
        decision=decision_code,
        reviewer_id=reviewer_id.strip(),
        overcharge_amount=report.confirmed_overcharge,
        decision_notes=decision_notes.strip() or "Standard 3-way match approval",
    )
    return decision_code


def settle_invoice_payment(
    ledger: LedgerRepository,
    report: AuditReport,
    inv: ExtractedInvoice,
    reviewer_id: str,
    decision_notes: str,
) -> None:
    """Item #154: Settle an approved invoice and log PAYMENT_RECORDED."""
    actor = reviewer_id.strip()
    po_exists = bool(inv.po_number and ledger.get_po_details(inv.po_number))
    settled_po = inv.po_number if po_exists else None

    ledger.record_approved_invoice(
        invoice_number=inv.invoice_number,
        po_number=settled_po,
        vendor_name=inv.vendor_name,
        paid_amount=inv.grand_total,
        paid_date=inv.invoice_date,
        settled_by=actor,
    )
    if settled_po:
        for item in inv.line_items:
            ledger.record_invoiced_line(
                po_number=settled_po,
                vendor_name=inv.vendor_name,
                invoice_number=inv.invoice_number,
                sku=item.sku,
                billed_qty=item.quantity,
            )
    ledger.record_audit_decision(
        vendor_name=inv.vendor_name,
        invoice_number=inv.invoice_number,
        po_number=inv.po_number,
        audit_status=report.status,
        decision="PAYMENT_RECORDED",
        reviewer_id=actor,
        overcharge_amount=report.confirmed_overcharge,
        decision_notes=f"Payment settled in ledger. {decision_notes.strip()}".strip(),
    )
