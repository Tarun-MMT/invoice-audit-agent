import json
import math
import shutil
import tempfile
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.audit_engine import InvoiceAuditEngine
from core.citation_check import evaluate_citation_benchmark
from core.gemini_client import (
    ALLOW_MODEL_FALLBACK,
    BILLS_DIR,
    CONTRACTS_DIR,
    EMBED_MODEL,
    FALLBACK_FLASH_MODEL,
    FLASH_MODEL,
    REQUEST_TIMEOUT_MS,
    get_embedding,
)
from core.hybrid_search import ContractRetriever, normalize_vendor_key
from core.po_ledger import POLedger

DEFAULT_GROUND_TRUTH: list[dict[str, Any]] = [
    {
        "id": "SCEN-01-CLEAN",
        "file": "INV-APEX-8842_clean.pdf",
        "category": "clean_match",
        "expected_status": "APPROVED",
        "expected_flags": [],
        "expected_overcharge": 0.0,
        "expected_exposure": 0.0,
    },
    {
        "id": "SCEN-02-DUPLICATE",
        "file": "INV-APEX-8801_duplicate.pdf",
        "category": "duplicate_invoice",
        "expected_status": "REJECTED",
        "expected_flags": ["DUPLICATE_INVOICE"],
        "expected_overcharge": 12390.0,
        "expected_exposure": 0.0,
    },
    {
        "id": "SCEN-03-PRICE-HIKE",
        "file": "INV-APEX-8850_price_hike.pdf",
        "category": "price_overcharge",
        "expected_status": "REJECTED",
        "expected_flags": ["PRICE_OVERCHARGE"],
        "expected_overcharge": 1475.0,
        "expected_exposure": 0.0,
    },
    {
        "id": "SCEN-04-UNAUTHORIZED-FEE",
        "file": "INV-VELO-3019_surcharge.pdf",
        "category": "unauthorized_fee",
        "expected_status": "REJECTED",
        "expected_flags": ["UNAUTHORIZED_FEE"],
        "expected_overcharge": 2950.0,
        "expected_exposure": 0.0,
    },
    {
        "id": "SCEN-05-QTY-MISMATCH",
        "file": "INV-VELO-3025_qty_mismatch.pdf",
        "category": "quantity_mismatch",
        "expected_status": "FLAGGED_FOR_REVIEW",
        "expected_flags": ["QUANTITY_MISMATCH"],
        "expected_overcharge": 50150.0,
        "expected_exposure": 0.0,
    },
    {
        "id": "SCEN-06-MISSING-PO",
        "file": "INV-UNKNOWN-PO-9001.pdf",
        "category": "missing_evidence_po",
        "expected_status": "INSUFFICIENT_EVIDENCE",
        "expected_flags": ["PO_NOT_FOUND"],
        "expected_overcharge": 0.0,
        "expected_exposure": 11800.0,
    },
    {
        "id": "SCEN-07-CONTRADICTORY-CONTRACT",
        "file": "INV-APEX-CONTRADICT-9002.pdf",
        "category": "contradictory_contract",
        "expected_status": "INSUFFICIENT_EVIDENCE",
        "expected_flags": ["UNKNOWN_SKU"],
        "expected_overcharge": 0.0,
        "expected_exposure": 5900.0,
    },
    {
        "id": "SCEN-08-VENDOR-MISMATCH",
        "file": "INV-WRONG-VENDOR-9003.pdf",
        "category": "vendor_mismatch",
        "expected_status": "REJECTED",
        "expected_flags": ["VENDOR_MISMATCH"],
        "expected_overcharge": 14160.0,
        "expected_exposure": 0.0,
    },
]

RETRIEVAL_EVAL_QUERIES: list[dict[str, str]] = [
    {
        "query": "express fuel rush handling surcharge prohibited",
        "vendor_name": "VeloTech Cloud & Infra Ltd",
        "expected_substring": "rush handling",
    },
    {
        "query": "SKU-NET-01 unit price lock rate",
        "vendor_name": "Apex Enterprise Supplies Pvt Ltd",
        "expected_substring": "SKU-NET-01",
    },
    {
        "query": "Clause 2.2 duplicate invoice void non-payable",
        "vendor_name": "Apex Enterprise Supplies Pvt Ltd",
        "expected_substring": "2.2",
    },
]


def create_isolated_benchmark_env(tmp_dir: Path) -> tuple[POLedger, ContractRetriever]:
    """Item #106 & #121: Build an isolated SQLite DB (using non-destructive seed_database) and Chroma/BM25 store."""
    from generate_sample_data import seed_database

    iso_db = tmp_dir / "isolated_benchmark.db"
    iso_lex = tmp_dir / "isolated_bm25.json"
    collection_name = f"bench_contracts_{tmp_dir.name}"

    ledger = seed_database(db_path=iso_db, reset=False)
    retriever = ContractRetriever(collection_name=collection_name, lexical_index_path=iso_lex)
    if CONTRACTS_DIR.exists():
        retriever.sync_contracts_folder(CONTRACTS_DIR)
    return ledger, retriever


def compute_percentile(values: list[float], pct: float) -> float:
    """Item #114: Compute exact linear-interpolated latency percentile (p50, p95, p99)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 4)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(ordered[lo], 4)
    frac = rank - lo
    return round(ordered[lo] + frac * (ordered[hi] - ordered[lo]), 4)


def evaluate_retrieval_modes(
    retriever: ContractRetriever,
    queries: list[dict[str, str]] = RETRIEVAL_EVAL_QUERIES,
    k: int = 3,
) -> dict[str, dict[str, float]]:
    """Items #115 & #116: Compare Dense-Only, BM25-Only, and Hybrid RRF using Recall@K and MRR."""
    if retriever.collection.count() == 0:
        empty = {"recall_at_k": 0.0, "mrr": 0.0, "avg_latency_ms": 0.0}
        return {"dense_only": empty, "bm25_only": empty, "hybrid_rrf": empty}

    modes = ("dense_only", "bm25_only", "hybrid_rrf")
    stats: dict[str, dict[str, Any]] = {m: {"hits": 0, "rr_sum": 0.0, "latencies": []} for m in modes}

    for q in queries:
        query_text = q["query"]
        vendor_key = normalize_vendor_key(q.get("vendor_name"))
        where_filter: dict[str, Any] | None = {"vendor_key": vendor_key} if vendor_key else None
        expected_sub = q["expected_substring"].lower()

        t0 = time.perf_counter()
        q_emb = get_embedding(query_text, task_type="RETRIEVAL_QUERY")
        dense_res = retriever.collection.query(
            query_embeddings=[q_emb],
            n_results=min(k, retriever.collection.count()),
            where=where_filter,
            include=["documents"],
        )
        dense_docs = (dense_res.get("documents") or [[]])[0]
        stats["dense_only"]["latencies"].append((time.perf_counter() - t0) * 1000.0)
        for rank, text in enumerate(dense_docs, start=1):
            if expected_sub in str(text).lower():
                stats["dense_only"]["hits"] += 1
                stats["dense_only"]["rr_sum"] += 1.0 / rank
                break

        t0 = time.perf_counter()
        chunks_map = retriever._lexical_cache.get("chunks", {})
        cands = [
            (cid, entry)
            for cid, entry in chunks_map.items()
            if not vendor_key or entry.get("vendor_key") == vendor_key
        ]
        bm25_scores = retriever._bm25_scores(query_text, cands)
        top_bm25 = sorted(bm25_scores.items(), key=lambda kv: kv[1], reverse=True)[:k]
        stats["bm25_only"]["latencies"].append((time.perf_counter() - t0) * 1000.0)
        for rank, (cid, _) in enumerate(top_bm25, start=1):
            text = str(chunks_map.get(cid, {}).get("text", ""))
            if expected_sub in text.lower():
                stats["bm25_only"]["hits"] += 1
                stats["bm25_only"]["rr_sum"] += 1.0 / rank
                break

        t0 = time.perf_counter()
        hybrid_hits = retriever.search(query_text, top_k=k, vendor_name=q.get("vendor_name"))
        stats["hybrid_rrf"]["latencies"].append((time.perf_counter() - t0) * 1000.0)
        for rank, hit in enumerate(hybrid_hits, start=1):
            if expected_sub in str(hit.get("text", "")).lower():
                stats["hybrid_rrf"]["hits"] += 1
                stats["hybrid_rrf"]["rr_sum"] += 1.0 / rank
                break

    n = max(len(queries), 1)
    summary: dict[str, dict[str, float]] = {}
    for m in modes:
        lats = stats[m]["latencies"]
        summary[m] = {
            "recall_at_k": round(stats[m]["hits"] / n, 4),
            "mrr": round(stats[m]["rr_sum"] / n, 4),
            "avg_latency_ms": round(sum(lats) / n, 2),
        }
    return summary


def compute_classification_metrics(
    y_true: list[str],
    y_pred: list[str],
) -> dict[str, Any]:
    """Items #107, #109, #110, #111, #112: Per-class Precision, Recall, F1-score, Macro-F1 & Confusion Matrix."""
    labels = sorted(set(y_true) | set(y_pred))
    confusion: dict[str, dict[str, int]] = {actual: {pred: 0 for pred in labels} for actual in labels}
    for actual, pred in zip(y_true, y_pred, strict=False):
        confusion[actual][pred] += 1

    per_class: dict[str, dict[str, float | int]] = {}
    f1_values: list[float] = []
    for cls in labels:
        tp = confusion[cls][cls]
        fp = sum(confusion[other][cls] for other in labels if other != cls)
        fn = sum(confusion[cls][other] for other in labels if other != cls)
        support = sum(confusion[cls].values())

        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
        f1_values.append(f1)

        per_class[cls] = {
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "f1_score": round(f1, 4),
            "support": support,
        }

    exact_matches = sum(1 for a, p in zip(y_true, y_pred, strict=False) if a == p)
    total = max(len(y_true), 1)
    return {
        "accuracy": round(exact_matches / total, 4),
        "macro_f1": round(sum(f1_values) / max(len(f1_values), 1), 4),
        "per_class": per_class,
        "confusion_matrix": confusion,
    }


def compute_flag_precision_recall_f1(
    true_flag_sets: list[list[str]],
    pred_flag_sets: list[list[str]],
) -> dict[str, Any]:
    """Item #107, #109, #110, #111: True micro & per-class Precision, Recall, and F1 over discrepancy flag types."""
    all_classes = sorted({f for s in true_flag_sets for f in s} | {f for s in pred_flag_sets for f in s})
    tp_by_cls: Counter = Counter()
    fp_by_cls: Counter = Counter()
    fn_by_cls: Counter = Counter()

    for expected_list, predicted_list in zip(true_flag_sets, pred_flag_sets, strict=False):
        exp_counter = Counter(expected_list)
        pred_counter = Counter(predicted_list)
        for cls in all_classes:
            tp = min(exp_counter[cls], pred_counter[cls])
            tp_by_cls[cls] += tp
            fp_by_cls[cls] += max(pred_counter[cls] - tp, 0)
            fn_by_cls[cls] += max(exp_counter[cls] - tp, 0)

    per_class: dict[str, dict[str, float | int]] = {}
    for cls in all_classes:
        tp, fp, fn = tp_by_cls[cls], fp_by_cls[cls], fn_by_cls[cls]
        prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        rec = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
        per_class[cls] = {
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "f1_score": round(f1, 4),
            "tp": tp,
            "fp": fp,
            "fn": fn,
        }

    tot_tp = sum(tp_by_cls.values())
    tot_fp = sum(fp_by_cls.values())
    tot_fn = sum(fn_by_cls.values())
    micro_p = tot_tp / (tot_tp + tot_fp) if (tot_tp + tot_fp) > 0 else 1.0
    micro_r = tot_tp / (tot_tp + tot_fn) if (tot_tp + tot_fn) > 0 else 1.0
    micro_f1 = (2 * micro_p * micro_r / (micro_p + micro_r)) if (micro_p + micro_r) > 0 else 0.0

    return {
        "micro_precision": round(micro_p, 4),
        "micro_recall": round(micro_r, 4),
        "micro_f1": round(micro_f1, 4),
        "per_class": per_class,
    }


def run_synthetic_edge_scenarios(engine: InvoiceAuditEngine, tmp_dir: Path) -> list[dict[str, Any]]:
    """Items #117 & #118: Deterministic tests for contradictory contracts and missing PO/contract evidence."""
    import fitz

    results: list[dict[str, Any]] = []

    # 1. Missing PO scenario (#118)
    missing_po_pdf = tmp_dir / "INV-UNKNOWN-PO-9001.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text(
        (50, 60),
        "TAX INVOICE\n"
        "Invoice Number: INV-UNKNOWN-PO-9001\n"
        "PO Number: PO-9999-MISSING\n"
        "Vendor: Apex Office Supplies Pvt Ltd\n"
        "GSTIN: 29AABCA1234D1Z5\n"
        "Date: 2026-01-20\n"
        "Currency: INR\n"
        "SKU-LAP-01 | Enterprise Laptop | Qty: 1 | Rate: 10000.00 | GST: 18% | Total: 11800.00\n"
        "Subtotal: 10000.00 | Tax: 1800.00 | Grand Total: 11800.00\n",
    )
    doc.save(str(missing_po_pdf))
    doc.close()

    # 2. Vendor Mismatch scenario (#108)
    wrong_vendor_pdf = tmp_dir / "INV-WRONG-VENDOR-9003.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text(
        (50, 60),
        "TAX INVOICE\n"
        "Invoice Number: INV-WRONG-VENDOR-9003\n"
        "PO Number: PO-2026-101\n"
        "Vendor: Rogue Imposter Logistics Ltd\n"
        "GSTIN: 27AABCR9999K1Z1\n"
        "Date: 2026-01-22\n"
        "Currency: INR\n"
        "SKU-CHR-03 | Ergonomic Mesh Task Chair | Qty: 10 | Rate: 1200.00 | GST: 18% | Total: 14160.00\n"
        "Subtotal: 12000.00 | Tax: 2160.00 | Grand Total: 14160.00\n",
    )
    doc.save(str(wrong_vendor_pdf))
    doc.close()

    for pdf_file, expected_status, expected_flags, exp_overcharge, exp_exposure in [
        (missing_po_pdf, "INSUFFICIENT_EVIDENCE", ["PO_NOT_FOUND"], 0.0, 11800.0),
        (wrong_vendor_pdf, "REJECTED", ["VENDOR_MISMATCH"], 14160.0, 0.0),
    ]:
        t0 = time.perf_counter()
        rep = engine.audit_bill(pdf_file)
        elapsed = time.perf_counter() - t0
        results.append(
            {
                "file": pdf_file.name,
                "category": "missing_evidence"
                if expected_status == "INSUFFICIENT_EVIDENCE"
                else "vendor_mismatch",
                "expected_status": expected_status,
                "predicted_status": rep.status,
                "expected_flags": expected_flags,
                "predicted_flags": sorted(f.flag_type for f in rep.flags),
                "expected_overcharge": exp_overcharge,
                "predicted_overcharge": float(rep.confirmed_overcharge),
                "expected_exposure": exp_exposure,
                "predicted_exposure": float(rep.estimated_exposure),
                "latency_sec": round(elapsed, 4),
                "models_used": rep.telemetry.get("models_used", []),
            }
        )

    return results


def run_benchmark(
    output_dir: Path | None = None,
    include_synthetic: bool = True,
    synthetic_count: int = 105,
    synthetic_seed: int = 20260101,
) -> dict[str, Any]:
    """Run isolated end-to-end, retrieval, and citation benchmarks and export reproducible reports."""
    from generate_sample_data import generate_synthetic_benchmark_suite

    tmp_root = Path(tempfile.mkdtemp(prefix="invoice_audit_bench_"))
    report_dir = output_dir or (BILLS_DIR.parent / "benchmark_reports")
    report_dir.mkdir(parents=True, exist_ok=True)

    try:
        ledger, retriever = create_isolated_benchmark_env(tmp_root)
        engine = InvoiceAuditEngine(ledger=ledger, retriever=retriever)

        scenario_records: list[dict[str, Any]] = []
        latencies_sec: list[float] = []
        overcharge_abs_errors: list[float] = []
        y_true_status: list[str] = []
        y_pred_status: list[str] = []
        true_flag_sets: list[list[str]] = []
        pred_flag_sets: list[list[str]] = []
        models_observed: set[str] = set()

        print("\n=== AGENTIC INVOICE & CONTRACT AUDITOR BENCHMARK (ISOLATED ENV) ===")
        for case in DEFAULT_GROUND_TRUTH:
            bill_path = BILLS_DIR / case["file"]
            if not bill_path.exists():
                continue

            t0 = time.perf_counter()
            report = engine.audit_bill(bill_path)
            elapsed = time.perf_counter() - t0
            latencies_sec.append(elapsed)

            detected_types = sorted(f.flag_type for f in report.flags)
            expected_types = sorted(case["expected_flags"])
            pred_overcharge = float(report.confirmed_overcharge)
            exp_overcharge = float(case["expected_overcharge"])
            abs_err = round(abs(pred_overcharge - exp_overcharge), 2)

            overcharge_abs_errors.append(abs_err)
            y_true_status.append(case["expected_status"])
            y_pred_status.append(report.status)
            true_flag_sets.append(expected_types)
            pred_flag_sets.append(detected_types)
            models_observed.update(report.telemetry.get("models_used", []))

            scenario_records.append(
                {
                    "id": case["id"],
                    "file": case["file"],
                    "category": case["category"],
                    "is_synthetic": False,
                    "expected_status": case["expected_status"],
                    "predicted_status": report.status,
                    "expected_flags": expected_types,
                    "predicted_flags": detected_types,
                    "expected_overcharge": exp_overcharge,
                    "predicted_overcharge": pred_overcharge,
                    "monetary_abs_error": abs_err,
                    "latency_sec": round(elapsed, 4),
                    "models_used": report.telemetry.get("models_used", []),
                }
            )
        for edge in run_synthetic_edge_scenarios(engine, tmp_root):
            latencies_sec.append(edge["latency_sec"])
            abs_err = round(abs(edge["predicted_overcharge"] - edge["expected_overcharge"]), 2)
            overcharge_abs_errors.append(abs_err)
            y_true_status.append(edge["expected_status"])
            y_pred_status.append(edge["predicted_status"])
            true_flag_sets.append(edge["expected_flags"])
            pred_flag_sets.append(edge["predicted_flags"])
            models_observed.update(edge.get("models_used", []))
            scenario_records.append({**edge, "is_synthetic": True, "monetary_abs_error": abs_err})

        if include_synthetic:
            synth_dir = tmp_root / "synthetic_cases"
            synth_cases = generate_synthetic_benchmark_suite(
                output_dir=synth_dir,
                count=synthetic_count,
                seed=synthetic_seed,
            )
            for sc in synth_cases:
                sc_path = synth_dir / sc["file"]
                t0 = time.perf_counter()
                rep = engine.audit_bill(sc_path)
                elapsed = time.perf_counter() - t0
                latencies_sec.append(elapsed)

                pred_over = float(rep.confirmed_overcharge)
                exp_over = float(sc["expected_overcharge"])
                abs_err = round(abs(pred_over - exp_over), 2)
                overcharge_abs_errors.append(abs_err)
                y_true_status.append(sc["expected_status"])
                y_pred_status.append(rep.status)
                true_flag_sets.append(sorted(sc["expected_flags"]))
                pred_flag_sets.append(sorted(f.flag_type for f in rep.flags))
                models_observed.update(rep.telemetry.get("models_used", []))
                scenario_records.append(
                    {
                        "id": sc["id"],
                        "file": sc["file"],
                        "category": sc["category"],
                        "is_synthetic": True,
                        "seed": sc["seed"],
                        "expected_status": sc["expected_status"],
                        "predicted_status": rep.status,
                        "expected_flags": sorted(sc["expected_flags"]),
                        "predicted_flags": sorted(f.flag_type for f in rep.flags),
                        "expected_overcharge": exp_over,
                        "predicted_overcharge": pred_over,
                        "monetary_abs_error": abs_err,
                        "latency_sec": round(elapsed, 4),
                        "models_used": rep.telemetry.get("models_used", []),
                    }
                )
        status_metrics = compute_classification_metrics(y_true_status, y_pred_status)
        flag_metrics = compute_flag_precision_recall_f1(true_flag_sets, pred_flag_sets)
        retrieval_comparison = evaluate_retrieval_modes(retriever, RETRIEVAL_EVAL_QUERIES, k=3)
        citation_eval = evaluate_citation_benchmark(use_llm=True)

        monetary_mae = round(sum(overcharge_abs_errors) / max(len(overcharge_abs_errors), 1), 2)
        latency_summary = {
            "mean_sec": round(sum(latencies_sec) / max(len(latencies_sec), 1), 4),
            "p50_sec": compute_percentile(latencies_sec, 50),
            "p95_sec": compute_percentile(latencies_sec, 95),
            "p99_sec": compute_percentile(latencies_sec, 99),
        }

        synthetic_total = sum(1 for r in scenario_records if r.get("is_synthetic"))
        baseline_total = len(scenario_records) - synthetic_total

        full_report: dict[str, Any] = {
            "generated_at_utc": datetime.now(UTC).isoformat(),
            "configuration": {
                "isolated_environment": True,
                "configured_flash_model": FLASH_MODEL,
                "configured_fallback_model": FALLBACK_FLASH_MODEL or None,
                "allow_model_fallback": ALLOW_MODEL_FALLBACK,
                "configured_embed_model": EMBED_MODEL,
                "request_timeout_ms": REQUEST_TIMEOUT_MS,
                "observed_runtime_models": sorted(models_observed),
                "total_scenarios": len(scenario_records),
                "baseline_scenarios": baseline_total,
                "synthetic_scenarios": synthetic_total,
                "synthetic_seed": synthetic_seed if include_synthetic else None,
            },
            "status_classification": status_metrics,
            "discrepancy_flag_metrics": flag_metrics,
            "monetary_mae_inr": monetary_mae,
            "latency_percentiles": latency_summary,
            "retrieval_ablation": retrieval_comparison,
            "citation_verification_eval": citation_eval,
            "scenarios": scenario_records,
        }

        json_path = report_dir / "benchmark_report.json"
        md_path = report_dir / "benchmark_report.md"
        json_path.write_text(json.dumps(full_report, indent=2), encoding="utf-8")

        md_lines = [
            "# Reproducible Audit Agent Benchmark Report",
            f"- **Generated (UTC):** `{full_report['generated_at_utc']}`",
            f"- **Flash Model:** `{FLASH_MODEL}` | **Embed Model:** `{EMBED_MODEL}`",
            f"- **Scenarios Evaluated:** `{len(scenario_records)}` (`{baseline_total}` baseline, `{synthetic_total}` clearly labelled synthetic with seed `{synthetic_seed}`)",
            f"- **Status Accuracy / Macro-F1:** `{status_metrics['accuracy']:.2%}` / `{status_metrics['macro_f1']:.4f}`",
            f"- **Flag Micro Precision / Recall / F1:** `{flag_metrics['micro_precision']:.4f}` / `{flag_metrics['micro_recall']:.4f}` / `{flag_metrics['micro_f1']:.4f}`",
            f"- **Monetary Mean Absolute Error (MAE):** `INR {monetary_mae:,.2f}`",
            f"- **Latency (p50 / p95 / p99):** `{latency_summary['p50_sec']}s` / `{latency_summary['p95_sec']}s` / `{latency_summary['p99_sec']}s`",
            f"- **Citation NLI Benchmark Accuracy:** `{citation_eval['accuracy']:.2%}` ({citation_eval['passed']}/{citation_eval['total_cases']})",
            "",
            "## Retrieval Mode Comparison (Recall@3 & MRR)",
            f"- **Dense Only:** Recall@3=`{retrieval_comparison['dense_only']['recall_at_k']}`, MRR=`{retrieval_comparison['dense_only']['mrr']}`",
            f"- **BM25 Only:** Recall@3=`{retrieval_comparison['bm25_only']['recall_at_k']}`, MRR=`{retrieval_comparison['bm25_only']['mrr']}`",
            f"- **Hybrid RRF:** Recall@3=`{retrieval_comparison['hybrid_rrf']['recall_at_k']}`, MRR=`{retrieval_comparison['hybrid_rrf']['mrr']}`",
        ]
        md_path.write_text("\n".join(md_lines), encoding="utf-8")

        print("\n=== BENCHMARK SUMMARY ===")
        print(
            f"Verdict Accuracy / Macro-F1     : {status_metrics['accuracy']:.2%} / {status_metrics['macro_f1']:.4f}"
        )
        print(
            f"Flag Micro P / R / F1           : {flag_metrics['micro_precision']:.4f} / "
            f"{flag_metrics['micro_recall']:.4f} / {flag_metrics['micro_f1']:.4f}"
        )
        print(f"Monetary Mean Absolute Error    : INR {monetary_mae:,.2f}")
        print(
            f"Latency (p50 / p95 / p99)       : {latency_summary['p50_sec']}s / "
            f"{latency_summary['p95_sec']}s / {latency_summary['p99_sec']}s"
        )
        print(f"Saved Reproducible Artifacts    : {json_path} & {md_path}")
        return full_report
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    run_benchmark()
