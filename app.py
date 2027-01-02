import hashlib
import hmac
from pathlib import Path

import pandas as pd
import streamlit as st

from core.audit_engine import InvoiceAuditEngine
from core.config import BILLS_DIR, CONTRACTS_DIR, DATA_DIR, DEFAULT_CONFIG
from core.exceptions import DocumentValidationError, DuplicateSettlementError
from core.hybrid_search import ContractRetriever
from core.models import AuditReport
from core.po_ledger import POLedger
from core.workflow_service import (
    approve_invoice_decision,
    format_audit_markdown,
    save_validated_upload,
    settle_invoice_payment,
)

UPLOADED_BILLS_DIR = DATA_DIR / "uploaded_bills"

st.set_page_config(
    page_title="Agentic Invoice & Contract Auditor",
    page_icon="🧾",
    layout="wide",
)
required_pin = DEFAULT_CONFIG.app_pin
if required_pin and not st.session_state.get("authenticated_user"):
    st.title("🔐 Restricted AP Audit Workspace")
    pin_in = st.text_input("Enter AP Reviewer Access PIN", type="password")
    role_in = st.selectbox("Select Role", ["AP_REVIEWER", "FINANCE_ADMIN"])
    if st.button("Unlock Workspace", type="primary"):
        if hmac.compare_digest(pin_in, required_pin):
            st.session_state["authenticated_user"] = role_in
            st.rerun()
        else:
            st.error("Invalid access PIN.")
    st.stop()


@st.cache_resource
def init_services():
    ledger = POLedger()
    retriever = ContractRetriever()
    try:
        retriever.sync_contracts_folder()
    except Exception as exc:
        st.warning(
            "Contract indexing could not complete at startup. "
            f"The app will continue; configure Gemini and use Sync Contracts Folder to retry. ({type(exc).__name__})"
        )
    engine = InvoiceAuditEngine(ledger=ledger, retriever=retriever)
    return ledger, retriever, engine


ledger, retriever, engine = init_services()

with st.sidebar:
    st.header("📂 Vendor Contracts (RAG)")
    uploaded_contracts = st.file_uploader(
        "Upload New Contract PDF(s)", type=["pdf"], accept_multiple_files=True
    )
    if uploaded_contracts:
        indexed_hashes: set[str] = st.session_state.setdefault("indexed_contract_hashes", set())
        for file in uploaded_contracts:
            raw_bytes = file.getvalue()
            file_digest = hashlib.sha256(raw_bytes).hexdigest()
            if file_digest in indexed_hashes:
                continue
            try:
                dest = save_validated_upload(
                    raw_bytes,
                    file.name,
                    target_dir=CONTRACTS_DIR,
                    allowed_exts={".pdf"},
                    max_pages=DEFAULT_CONFIG.max_contract_pages,
                )
                chunks_indexed = retriever.index_contract(dest)
                indexed_hashes.add(file_digest)
                st.success(f"Indexed `{dest.name}` ({chunks_indexed} clause chunks)")
            except DocumentValidationError as upload_err:
                st.error(f"Rejected `{file.name}`: {upload_err}")

    indexed_pdfs = sorted(p.name for p in CONTRACTS_DIR.glob("*.pdf"))
    st.caption(f"**Active Contracts ({len(indexed_pdfs)}):**")
    for pdf_name in indexed_pdfs:
        st.markdown(f"- `{pdf_name}`")

    if st.button("🔄 Sync Contracts Folder"):
        sync_summary = retriever.sync_contracts_folder()
        st.success(
            f"Synced — New: {len(sync_summary['indexed'])}, "
            f"Updated: {len(sync_summary['updated'])}, Removed: {len(sync_summary['deleted'])}"
        )

    st.divider()
    st.header("🗄️ SQLite PO Ledger")
    st.caption("Approved POs: `PO-2026-101`, `PO-2026-102`")
    confirm_reset = st.checkbox(
        "Confirm permanent reset of demo ledger & audit history",
        value=False,
        key="confirm_demo_reset",
    )
    if st.button("Reset Demo Ledger & Re-seed", disabled=not confirm_reset):
        from generate_sample_data import seed_database

        seed_database(reset=True)
        st.session_state.pop("last_report", None)
        st.session_state.pop("last_bill_hash", None)
        st.session_state.pop("approved_report_hash", None)
        st.success("Reset SQLite ledger to initial demo state!")

    if st.button("🛡️ Verify Audit Log Hash Chain"):
        ok, msg = ledger.verify_audit_log_integrity()
        if ok:
            st.success(msg)
        else:
            st.error(msg)

    if st.button("🧹 Purge Expired Audit Logs (>7 yrs)"):
        deleted = ledger.purge_expired_records(retention_days=DEFAULT_CONFIG.retention_days)
        st.info(f"Retention check complete: {deleted} expired record(s) removed.")

st.title("🧾 Agentic Invoice & Contract Auditor")
st.markdown(
    "Multimodal GST bill extraction + **SQLite 3-Way PO Reconciliation** + "
    "**Hybrid RRF (Dense + BM25) Contract Verification**."
)

col_src, col_act = st.columns([2, 1])
with col_src:
    source_mode = st.radio(
        "Choose Invoice Source:",
        ["Sample Test Bills", "Upload Invoice (PDF / Image)"],
        horizontal=True,
    )

target_bill_path: Path | None = None
current_bill_hash: str | None = None

if source_mode == "Sample Test Bills":
    sample_files = sorted(BILLS_DIR.glob("*.pdf"))
    selected_name = st.selectbox(
        "Select a sample GST invoice to audit:",
        [f.name for f in sample_files],
    )
    if selected_name:
        target_bill_path = BILLS_DIR / selected_name
        current_bill_hash = hashlib.sha256(target_bill_path.read_bytes()).hexdigest()
else:
    uploaded_bill = st.file_uploader("Upload Vendor Invoice", type=["pdf", "png", "jpg", "jpeg"])
    if uploaded_bill:
        try:
            upload_digest = hashlib.sha256(uploaded_bill.getvalue()).hexdigest()
            cached_hash = st.session_state.get("uploaded_bill_digest")
            cached_path_str = st.session_state.get("uploaded_bill_saved_path")
            if cached_hash == upload_digest and cached_path_str and Path(cached_path_str).exists():
                target_bill_path = Path(cached_path_str)
            else:
                target_bill_path = save_validated_upload(
                    uploaded_bill.getvalue(),
                    uploaded_bill.name,
                    target_dir=UPLOADED_BILLS_DIR,
                    allowed_exts={".pdf", ".png", ".jpg", ".jpeg"},
                    max_pages=DEFAULT_CONFIG.max_bill_pages,
                )
                st.session_state["uploaded_bill_digest"] = upload_digest
                st.session_state["uploaded_bill_saved_path"] = str(target_bill_path)
            current_bill_hash = upload_digest
        except DocumentValidationError as bill_err:
            st.error(f"Rejected uploaded invoice: {bill_err}")

with col_act:
    st.write("")
    st.write("")
    run_audit = st.button(
        "🚀 Run Agentic Audit",
        type="primary",
        use_container_width=True,
        disabled=target_bill_path is None,
    )

if run_audit and target_bill_path and current_bill_hash:
    with st.spinner(f"Auditing {target_bill_path.name} across SQLite POs & Vendor Contracts..."):
        fresh_report = engine.audit_bill(target_bill_path)
        if fresh_report.invoice is None:
            st.error(f"Audit Status: {fresh_report.status} — Document could not be parsed cleanly.")
            for flag in fresh_report.flags:
                st.warning(f"**{flag.flag_type}**: {flag.explanation}")
            with st.expander("Agent Reasoning Trace", expanded=True):
                for step in fresh_report.reasoning_trace:
                    st.write(step)
            st.stop()
        st.session_state["last_report"] = fresh_report
        st.session_state["last_bill_name"] = target_bill_path.name
        st.session_state["last_bill_hash"] = current_bill_hash
        st.session_state.pop("approved_report_hash", None)

report: AuditReport | None = st.session_state.get("last_report")
audited_bill_hash: str | None = st.session_state.get("last_bill_hash")
is_stale_report = bool(
    report is not None
    and current_bill_hash is not None
    and audited_bill_hash is not None
    and current_bill_hash != audited_bill_hash
)

if report is not None and report.invoice is not None:
    inv = report.invoice
    st.divider()

    if is_stale_report:
        st.warning(
            f"⏳ **STALE AUDIT REPORT** — Currently viewing results for `{st.session_state.get('last_bill_name')}`, "
            "which differs from the selected/uploaded invoice above. Click **Run Agentic Audit** to refresh before approving."
        )

    if report.status == "APPROVED":
        st.success(
            f"✅ **APPROVED BY AUDIT ENGINE** — Invoice `{inv.invoice_number}` matches PO & Contract terms 100% "
            f"(Evidence: `{report.evidence_status}`)."
        )
    elif report.status == "INSUFFICIENT_EVIDENCE":
        st.info(
            f"ℹ️ **INSUFFICIENT EVIDENCE** — Missing PO or contract records for `{inv.invoice_number}` "
            f"(Unresolved Exposure: **{inv.currency} {report.estimated_exposure:,.2f}** | Evidence: `{report.evidence_status}`)."
        )
    elif report.status in {"EXTRACTION_FAILED", "PROCESSING_FAILED"}:
        st.error(
            f"🛑 **{report.status}** — Document `{inv.invoice_number}` could not be verified "
            f"(Evidence: `{report.evidence_status}`)."
        )
    elif report.status == "FLAGGED_FOR_REVIEW":
        st.warning(
            f"⚠️ **FLAGGED FOR AP REVIEW** — {len(report.flags)} discrepancy(s) found "
            f"(Confirmed Overcharge: **{inv.currency} {report.confirmed_overcharge:,.2f}** | "
            f"Unresolved Exposure: **{inv.currency} {report.estimated_exposure:,.2f}**)."
        )
    else:
        st.error(
            f"🛑 **REJECTED** — Compliance failure on `{inv.invoice_number}` "
            f"(Confirmed Overcharge: **{inv.currency} {report.confirmed_overcharge:,.2f}** | "
            f"Unresolved Exposure: **{inv.currency} {report.estimated_exposure:,.2f}**)."
        )
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Invoice Number", inv.invoice_number)
    m2.metric("Billed Grand Total", f"{inv.currency} {inv.grand_total:,.2f}")
    m3.metric(
        "Confirmed Overcharge",
        f"{inv.currency} {report.confirmed_overcharge:,.2f}",
        delta=f"-{inv.currency} {report.confirmed_overcharge:,.2f}"
        if report.confirmed_overcharge > 0
        else "0.00",
        delta_color="inverse",
    )
    m4.metric(
        "Unresolved Exposure",
        f"{inv.currency} {report.estimated_exposure:,.2f}",
        delta=f"{inv.currency} {report.estimated_exposure:,.2f} unverified"
        if report.estimated_exposure > 0
        else "0.00",
        delta_color="off",
    )

    tab_items, tab_trace, tab_action = st.tabs(
        ["📋 Extracted Line Items & Flags", "🧠 Agent Reasoning Trace", "✉️ Dispute Email & HITL Approval"]
    )

    with tab_items:
        st.subheader(f"Vendor: {inv.vendor_name} (GSTIN: `{inv.vendor_gstin or 'N/A'}`)")
        if inv.line_items:
            df_items = pd.DataFrame([item.model_dump() for item in inv.line_items])
            st.dataframe(df_items, use_container_width=True, hide_index=True)

        if report.flags:
            st.subheader("🚩 Audit Discrepancies & Grounding Evidence")
            for flag in report.flags:
                amt_label = (
                    f"Confirmed Overcharge: {inv.currency} {flag.overcharge_amount:,.2f}"
                    if flag.is_confirmed
                    else f"Unresolved Exposure: {inv.currency} {flag.exposure_amount:,.2f}"
                )
                with st.expander(
                    f"[{flag.severity}] {flag.flag_type} — {flag.sku or 'Header'} ({amt_label})",
                    expanded=True,
                ):
                    col_finding, col_evidence = st.columns([1.3, 1])
                    with col_finding:
                        st.markdown(
                            f"**Expected:** `{flag.expected_value}`  |  **Billed:** `{flag.billed_value}`"
                        )
                        st.markdown(f"**Explanation:** {flag.explanation}")

                    with col_evidence:
                        if flag.citation:
                            if flag.support_status == "SUPPORTED":
                                st.success(f"✅ **Verified Grounding Source:** `{flag.citation}`")
                            elif flag.support_status == "CONTRADICTED":
                                st.error(f"❌ **Contradicted Citation (Unverified):** `{flag.citation}`")
                            elif flag.support_status == "INSUFFICIENT_EVIDENCE":
                                st.warning(
                                    f"⚠️ **Unverified Citation (Insufficient Evidence):** `{flag.citation}`"
                                )
                            else:
                                st.info(f"📌 **System / PO Reference:** `{flag.citation}`")

                        if flag.evidence_excerpt:
                            st.caption(f"📜 **Contract Excerpt:** “{flag.evidence_excerpt}”")
                        if flag.citation_provenance:
                            prov_items = [
                                f"{p.get('source')} p.{p.get('page')} ({p.get('clause') or p.get('section')}, hash `{p.get('file_hash', '')[:8]}`)"
                                for p in flag.citation_provenance
                            ]
                            st.caption(f"🔗 **Provenance:** {' | '.join(prov_items)}")
    with tab_trace:
        st.subheader("Step-by-Step Multi-Tool Execution Log")
        for step in report.reasoning_trace:
            st.markdown(f"- {step}")
        if report.telemetry:
            st.divider()
            t1, t2, t3, t4 = st.columns(4)
            t1.metric("Models Used", ", ".join(report.telemetry.get("models_used", [])) or "N/A")
            t2.metric("API Latency", f"{report.telemetry.get('total_latency_ms', 0):.0f} ms")
            t3.metric(
                "Total Tokens",
                f"{report.telemetry.get('prompt_tokens', 0) + report.telemetry.get('output_tokens', 0):,}",
            )
            t4.metric("Est. Inference Cost", f"${report.telemetry.get('estimated_cost_usd', 0.0):.5f}")

    with tab_action:
        st.subheader("📥 Export Audit Report")
        report_json = report.model_dump_json(indent=2)
        report_md = format_audit_markdown(report, inv)

        dl1, dl2 = st.columns(2)
        with dl1:
            st.download_button(
                "⬇️ Download Audit Report (JSON)",
                data=report_json,
                file_name=f"audit_report_{inv.invoice_number}.json",
                mime="application/json",
                use_container_width=True,
            )
        with dl2:
            st.download_button(
                "⬇️ Download Audit Summary (Markdown)",
                data=report_md,
                file_name=f"audit_report_{inv.invoice_number}.md",
                mime="text/markdown",
                use_container_width=True,
            )
        if report.dispute_email_draft:
            st.divider()
            st.subheader("Auto-Drafted Vendor Dispute Notice")
            st.text_area(
                "Ready to copy & send to vendor billing:",
                value=report.dispute_email_draft,
                height=220,
            )

        st.divider()
        st.subheader("Human-in-the-Loop (HITL) Governance & Settlement")

        has_exceptions = report.status != "APPROVED" or len(report.flags) > 0
        is_failed_extraction = report.status in {"EXTRACTION_FAILED", "PROCESSING_FAILED"}

        col_rev, col_note = st.columns([1, 2])
        with col_rev:
            reviewer_id = st.text_input("Reviewer ID", value="AP_REVIEWER_01", key="reviewer_id_input")
        with col_note:
            decision_notes = st.text_input(
                "Reviewer Notes / Override Justification"
                + (" (Required for Exceptions)" if has_exceptions else " (Optional)"),
                placeholder="Document specific PO/contract justification if overriding flagged discrepancies",
                key="decision_notes_input",
            )

        override_confirmed = True
        if has_exceptions:
            st.warning(
                f"🔒 **Exception Governance Active ({report.status}):** This invoice has unresolved flags or missing evidence. "
                "Settlement is blocked unless a reviewer explicitly acknowledges the risk and enters a written justification."
            )
            override_confirmed = st.checkbox(
                "I have reviewed all discrepancies/exposure above and authorize an explicit exception override.",
                value=False,
                key="exception_override_checkbox",
            )

        existing_settlement = ledger.is_duplicate_invoice(inv.invoice_number, vendor_name=inv.vendor_name)
        if existing_settlement:
            st.info(
                f"Invoice `{inv.invoice_number}` for `{inv.vendor_name}` is already recorded in `paid_invoices` "
                f"(Settled on {existing_settlement['paid_date']})."
            )

        is_approved_in_session = (
            audited_bill_hash is not None
            and st.session_state.get("approved_report_hash") == audited_bill_hash
        )

        can_approve = (
            not is_stale_report
            and not is_failed_extraction
            and not existing_settlement
            and bool(reviewer_id.strip())
            and (not has_exceptions or (override_confirmed and len(decision_notes.strip()) >= 10))
        )
        can_settle = not is_stale_report and not existing_settlement and is_approved_in_session
        col_approve, col_settle, col_reject, col_backup = st.columns(4)
        with col_approve:
            approve_label = "✅ Step 1: Approve Exception" if has_exceptions else "✅ Step 1: Approve Invoice"
            if st.button(approve_label, use_container_width=True, disabled=not can_approve):
                try:
                    decision_code = approve_invoice_decision(
                        ledger, report, inv, reviewer_id, decision_notes, has_exceptions
                    )
                    st.session_state["approved_report_hash"] = audited_bill_hash
                    st.success(
                        f"Step 1 complete: `{inv.invoice_number}` approved ({decision_code}) by `{reviewer_id}`."
                    )
                    st.rerun()
                except ValueError as val_err:
                    st.error(f"Approval blocked: {val_err}")

        with col_settle:
            if st.button("💳 Step 2: Record Payment", use_container_width=True, disabled=not can_settle):
                try:
                    settle_invoice_payment(ledger, report, inv, reviewer_id, decision_notes)
                    st.success(
                        f"Step 2 complete: Payment recorded for `{inv.invoice_number}` ({inv.vendor_name})."
                    )
                    st.rerun()
                except DuplicateSettlementError as dup_err:
                    st.error(str(dup_err))
                except ValueError as val_err:
                    st.error(f"Settlement blocked: {val_err}")

        with col_reject:
            if st.button("🚫 Record Rejection", use_container_width=True, disabled=is_stale_report):
                try:
                    ledger.record_audit_decision(
                        vendor_name=inv.vendor_name,
                        invoice_number=inv.invoice_number,
                        po_number=inv.po_number,
                        audit_status=report.status,
                        decision="REJECTED",
                        reviewer_id=reviewer_id.strip() or "AP_REVIEWER_01",
                        overcharge_amount=report.confirmed_overcharge,
                        decision_notes=decision_notes.strip() or "Rejected due to audit discrepancies",
                    )
                    st.session_state.pop("approved_report_hash", None)
                    st.warning(f"Rejection logged for `{inv.invoice_number}` by `{reviewer_id}`.")
                except ValueError as val_err:
                    st.error(f"Could not log decision: {val_err}")

        with col_backup:
            if st.button("💾 Backup SQLite Ledger", use_container_width=True):
                backup_file = ledger.backup_database()
                st.info(f"Verified backup created: `{backup_file.name}`")
        with st.expander("📜 Audit Decision History & Filtering (SQLite Ledger)", expanded=False):
            history_rows = ledger.get_audit_history(limit=100)
            if history_rows:
                df_hist = pd.DataFrame(history_rows)
                f1, f2 = st.columns(2)
                with f1:
                    vendor_filter = st.selectbox(
                        "Filter by Vendor",
                        ["All"] + sorted(df_hist["vendor_name"].dropna().unique().tolist()),
                        key="hist_vendor_filter",
                    )
                with f2:
                    decision_filter = st.selectbox(
                        "Filter by Reviewer Decision",
                        ["All"] + sorted(df_hist["decision"].dropna().unique().tolist()),
                        key="hist_decision_filter",
                    )
                if vendor_filter != "All":
                    df_hist = df_hist[df_hist["vendor_name"] == vendor_filter]
                if decision_filter != "All":
                    df_hist = df_hist[df_hist["decision"] == decision_filter]

                st.dataframe(df_hist, use_container_width=True, hide_index=True)
            else:
                st.caption("No audit decisions logged yet.")
