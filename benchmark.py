import time
from pathlib import Path
from core.audit_engine import InvoiceAuditEngine
from core.gemini_client import BILLS_DIR
from core.hybrid_search import ContractRetriever
from core.po_ledger import POLedger
from generate_sample_data import seed_database
from decimal import Decimal
import time

GROUND_TRUTH = [
    {
        "file": "INV-APEX-8842_clean.pdf",
        "expected_status": "APPROVED",
        "expected_flags": [],
        "expected_overcharge": 0.0,
    },
    {
        "file": "INV-APEX-8801_duplicate.pdf",
        "expected_status": "REJECTED",
        "expected_flags": ["DUPLICATE_INVOICE"],
        "expected_overcharge": 12390.0,
    },
    {
        "file": "INV-APEX-8850_price_hike.pdf",
        "expected_status": "FLAGGED_FOR_REVIEW",
        "expected_flags": ["PRICE_OVERCHARGE"],
        "expected_overcharge": 1475.0,  # (1450 - 1200) * 5 * 1.18
    },
    {
        "file": "INV-VELO-3019_surcharge.pdf",
        "expected_status": "FLAGGED_FOR_REVIEW",
        "expected_flags": ["UNAUTHORIZED_FEE"],
        "expected_overcharge": 2950.0,  # 2500 * 1.18
    },
    {
        "file": "INV-VELO-3025_qty_mismatch.pdf",
        "expected_status": "FLAGGED_FOR_REVIEW",
        "expected_flags": ["QUANTITY_MISMATCH"],
        "expected_overcharge": 50150.0,  # (15 - 10) * 8500 * 1.18
    },
]

def run_benchmark() -> None:
    seed_database()  # Ensure clean SQLite state before evaluation
    ledger = POLedger()
    retriever = ContractRetriever()
    retriever.sync_contracts_folder()
    engine = InvoiceAuditEngine(ledger=ledger, retriever=retriever)

    status_hits = 0
    flag_hits = 0
    overcharge_hits = 0
    latencies: list[float] = []

    print("\n=== AGENTIC INVOICE & CONTRACT AUDITOR BENCHMARK ===")
    for case in GROUND_TRUTH:
        bill_path = BILLS_DIR / case["file"]
        t0 = time.perf_counter()
        report = engine.audit_bill(bill_path)
        elapsed = time.perf_counter() - t0
        latencies.append(elapsed)

        detected_types = sorted(f.flag_type for f in report.flags)
        expected_types = sorted(case["expected_flags"])

        ok_status = report.status == case["expected_status"]
        ok_flags = detected_types == expected_types
        ok_amount = abs(report.total_overcharge - case["expected_overcharge"]) <= Decimal("0.01")        

        status_hits += int(ok_status)
        flag_hits += int(ok_flags)
        overcharge_hits += int(ok_amount)

        print(
            f"- {case['file']}: Status={report.status} ({'PASS' if ok_status else 'FAIL'}) | "
            f"Flags={detected_types} ({'PASS' if ok_flags else 'FAIL'}) | "
            f"Overcharge=INR {report.total_overcharge:,.2f} (Exp {case['expected_overcharge']:,.2f}) | "
            f"Latency={elapsed:.2f}s"
        )

    n = len(GROUND_TRUTH)
    avg_lat = sum(latencies) / max(n, 1)
    print("\n=== SUMMARY METRICS (FOR CV) ===")
    print(f"Verdict Classification Accuracy : {status_hits}/{n} ({status_hits / n * 100:.1f}%)")
    print(f"Discrepancy Type Precision      : {flag_hits}/{n} ({flag_hits / n * 100:.1f}%)")
    print(f"Exact Overcharge Math Accuracy  : {overcharge_hits}/{n} ({overcharge_hits / n * 100:.1f}%)")
    print(f"Mean End-to-End Audit Latency   : {avg_lat:.2f}s / invoice")

if __name__ == "__main__":
    run_benchmark()
