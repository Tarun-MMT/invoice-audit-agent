from pathlib import Path
import pandas as pd
import streamlit as st
from core.audit_engine import InvoiceAuditEngine
from core.gemini_client import BILLS_DIR, CONTRACTS_DIR
from core.hybrid_search import ContractRetriever
from core.models import AuditReport
from core.po_ledger import POLedger

st.set_page_config(
    page_title="Agentic Invoice & Contract Auditor",
    page_icon="🧾",
    layout="wide",
)

@st.cache_resource
def init_services():
    ledger = POLedger()
    retriever = ContractRetriever()
    retriever.sync_contracts_folder()
    engine = InvoiceAuditEngine(ledger=ledger, retriever=retriever)
    return ledger, retriever, engine

ledger, retriever, engine = init_services()

# --- Sidebar: Knowledge Base & Upload Controls ---
with st.sidebar:
    st.header("📂 Vendor Contracts (RAG)")
    uploaded_contracts = st.file_uploader(
        "Upload New Contract PDF(s)", type=["pdf"], accept_multiple_files=True
    )
    if uploaded_contracts:
        for file in uploaded_contracts:
            dest = CONTRACTS_DIR / file.name
            dest.write_bytes(file.getvalue())
            pages = retriever.index_contract(dest)
            st.success(f"Indexed {file.name} ({pages} pages)")

    indexed_pdfs = sorted(p.name for p in CONTRACTS_DIR.glob("*.pdf"))
    st.caption(f"**Active Contracts ({len(indexed_pdfs)}):**")
    for pdf_name in indexed_pdfs:
        st.markdown(f"- `{pdf_name}`")

    st.divider()
    st.header("🗄️ SQLite PO Ledger")
    st.caption("Approved POs: `PO-2026-101`, `PO-2026-102`")
    if st.button("Reset Demo Ledger & Re-seed"):
        from generate_sample_data import seed_database
        seed_database()
        st.success("Reset SQLite ledger to initial demo state!")

# --- Main Workspace ---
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
if source_mode == "Sample Test Bills":
    sample_files = sorted(BILLS_DIR.glob("*.pdf"))
    selected_name = st.selectbox(
        "Select a sample GST invoice to audit:",
        [f.name for f in sample_files],
    )
    if selected_name:
        target_bill_path = BILLS_DIR / selected_name
else:
    uploaded_bill = st.file_uploader(
        "Upload Vendor Invoice", type=["pdf", "png", "jpg", "jpeg"]
    )
    if uploaded_bill:
        temp_path = BILLS_DIR / f"uploaded_{uploaded_bill.name}"
        temp_path.write_bytes(uploaded_bill.getvalue())
        target_bill_path = temp_path

with col_act:
    st.write("")
    st.write("")
    run_audit = st.button("🚀 Run Agentic Audit", type="primary", use_container_width=True)

if run_audit and target_bill_path:
    with st.spinner(f"Auditing {target_bill_path.name} across SQLite POs & Vendor Contracts..."):
        report = engine.audit_bill(target_bill_path)
        st.session_state["last_report"] = report
        st.session_state["last_bill_name"] = target_bill_path.name
# --- Render Audit Report ---
report: AuditReport | None = st.session_state.get("last_report")
if report:
    inv = report.invoice
    st.divider()

    # Status Banner
    if report.status == "APPROVED":
        st.success(f"✅ **APPROVED FOR PAYMENT** — Invoice `{inv.invoice_number}` matches PO & Contract terms 100%.")
    elif report.status == "FLAGGED_FOR_REVIEW":
        st.warning(
            f"⚠️ **FLAGGED FOR AP REVIEW** — {len(report.flags)} discrepancy(s) found "
            f"(Total Overcharge: **{inv.currency} {report.total_overcharge:,.2f}**)."
        )
    else:
        st.error(
            f"🛑 **REJECTED** — Critical compliance failure on `{inv.invoice_number}` "
            f"(Blocked Amount: **{inv.currency} {report.total_overcharge:,.2f}**)."
        )

    # Top KPI Metrics
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Invoice Number", inv.invoice_number)
    m2.metric("PO Reference", inv.po_number or "Missing")
    m3.metric("Billed Grand Total", f"{inv.currency} {inv.grand_total:,.2f}")
    m4.metric(
        "Detected Overcharge",
        f"{inv.currency} {report.total_overcharge:,.2f}",
        delta=f"-{inv.currency} {report.total_overcharge:,.2f}" if report.total_overcharge > 0 else "0.00",
        delta_color="inverse",
    )

    # Tabs: Line Items & Flags | Agent Reasoning Trace | Dispute Email & HITL
    tab_items, tab_trace, tab_action = st.tabs(
        ["📋 Extracted Line Items & Flags", "🧠 Agent Reasoning Trace", "✉️ Dispute Email & HITL Approval"]
    )

    with tab_items:
        st.subheader(f"Vendor: {inv.vendor_name} (GSTIN: `{inv.vendor_gstin or 'N/A'}`)")
        if inv.line_items:
            df_items = pd.DataFrame([item.model_dump() for item in inv.line_items])
            st.dataframe(df_items, use_container_width=True, hide_index=True)

        if report.flags:
            st.subheader("🚩 Audit Discrepancies & Contract Citations")
            for flag in report.flags:
                with st.expander(
                    f"[{flag.severity}] {flag.flag_type} — {flag.sku or 'Header'} "
                    f"(Overcharge: {inv.currency} {flag.overcharge_amount:,.2f})",
                    expanded=True,
                ):
                    st.markdown(f"**Expected:** `{flag.expected_value}`  |  **Billed:** `{flag.billed_value}`")
                    st.markdown(f"**Explanation:** {flag.explanation}")
                    if flag.citation:
                        st.info(f"**Verified Grounding Source:** `{flag.citation}`")

    with tab_trace:
        st.subheader("Step-by-Step Multi-Tool Execution Log")
        for step in report.reasoning_trace:
            st.markdown(f"- {step}")

    with tab_action:
        if report.dispute_email_draft:
            st.subheader("Auto-Drafted Vendor Dispute Notice")
            st.text_area(
                "Ready to copy & send to vendor billing:",
                value=report.dispute_email_draft,
                height=260,
            )

        st.subheader("Human-in-the-Loop (HITL) Settlement Action")
        if ledger.is_duplicate_invoice(inv.invoice_number):
            st.info(f"Invoice `{inv.invoice_number}` is already recorded in `paid_invoices` in SQLite.")
        else:
            if st.button("✅ Approve & Record Invoice in SQLite Paid Ledger"):
                ledger.record_approved_invoice(
                    invoice_number=inv.invoice_number,
                    po_number=inv.po_number,
                    vendor_name=inv.vendor_name,
                    paid_amount=inv.grand_total,
                    paid_date=inv.invoice_date,
                )
                st.success(
                    f"Recorded `{inv.invoice_number}` in SQLite! Re-running audit on this bill will now catch it as a DUPLICATE_INVOICE."
                )
