import re
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field

from core.gemini_client import generate_structured
from core.models import AuditFlag, ExtractedInvoice

CITATION_PATTERN = re.compile(
    r"([A-Za-z0-9][^\[\]\n]*?\.pdf)\s*[,|\-:]?\s*(?:page|pg\.?|p\.?)\s*(\d+)",
    flags=re.IGNORECASE,
)


class ClaimSupportVerdict(BaseModel):
    support_status: Literal["SUPPORTED", "CONTRADICTED", "INSUFFICIENT_EVIDENCE"] = Field(
        ...,
        description=(
            "SUPPORTED if the cited passage explicitly entails the claim; "
            "CONTRADICTED if the cited passage states the opposite or allows what the claim says is prohibited; "
            "INSUFFICIENT_EVIDENCE if the passage does not contain enough information to verify the claim."
        ),
    )
    supporting_excerpt: str = Field(
        default="",
        description="Verbatim quote from the cited contract passage that supports or contradicts the claim (empty if insufficient).",
    )
    rationale: str = Field(
        ...,
        description="Concise explanation of why the cited passage supports, contradicts, or fails to support the claim.",
    )


def verify_citation_existence(text: str, retrieved_pages: list[dict]) -> dict[str, Any]:
    """Step 1 (Existence & Provenance): Verify cited filenames & page numbers against retrieved source metadata."""
    by_source_page: dict[tuple[str, int], list[dict]] = {}
    for doc in retrieved_pages or []:
        src = str(doc.get("source", "")).strip()
        raw_page = doc.get("page", 0)
        try:
            page = int(raw_page) if isinstance(raw_page, (int, float, str)) else 0
        except (TypeError, ValueError):
            page = 0
        if src and page > 0:
            by_source_page.setdefault((src.lower(), page), []).append(doc)

    raw_matches = CITATION_PATTERN.findall(text or "")
    if not raw_matches:
        return {
            "total_citations": 0,
            "existing_citations": 0,
            "fabricated_citations": [],
            "provenance": [],
            "matched_chunks": [],
            "all_exist": False,
        }

    seen_pairs: set[tuple[str, int]] = set()
    ordered_pairs: list[tuple[str, int]] = []
    for raw_file, raw_page in raw_matches:
        pair = (raw_file.strip(), int(raw_page))
        key = (pair[0].lower(), pair[1])
        if key not in seen_pairs:
            seen_pairs.add(key)
            ordered_pairs.append(pair)

    fabricated: list[str] = []
    provenance: list[dict[str, Any]] = []
    matched_chunks: list[dict] = []

    for display_file, page_num in ordered_pairs:
        key = (display_file.lower(), page_num)
        docs = by_source_page.get(key)
        if not docs:
            fabricated.append(f"{display_file} (Page {page_num} not found in retrieved contract metadata)")
            continue
        for d in docs:
            matched_chunks.append(d)
            provenance.append(
                {
                    "source": str(d.get("source", display_file)),
                    "page": page_num,
                    "section": str(d.get("section", "")),
                    "clause": str(d.get("clause", "")),
                    "file_hash": str(d.get("file_hash", "")),
                    "chunk_id": str(d.get("id", "")),
                }
            )

    existing_count = len(ordered_pairs) - len(fabricated)
    return {
        "total_citations": len(ordered_pairs),
        "existing_citations": existing_count,
        "fabricated_citations": fabricated,
        "provenance": provenance,
        "matched_chunks": matched_chunks,
        "all_exist": len(ordered_pairs) > 0 and len(fabricated) == 0,
    }


def _verify_claim_entailment(
    claim_text: str,
    matched_chunks: list[dict],
    use_llm: bool = True,
    structured_generator=None,
) -> ClaimSupportVerdict:
    """Step 2 (Semantic Entailment): Check whether cited passages actually support or contradict the claim."""
    if not matched_chunks:
        return ClaimSupportVerdict(
            support_status="INSUFFICIENT_EVIDENCE",
            supporting_excerpt="",
            rationale="No valid cited passages were matched in retrieved evidence.",
        )

    evidence_blocks = []
    for ch in matched_chunks:
        header = f"[{ch.get('source', 'Unknown')}, Page {ch.get('page', 0)} | {ch.get('clause', '')}]"
        evidence_blocks.append(f"{header}\n{ch.get('text', '')}")
    combined_evidence = "\n\n".join(evidence_blocks)

    if not use_llm:
        claim_words = {
            w
            for w in re.findall(r"[a-z0-9.-]{3,}", claim_text.lower())
            if w not in {"page", "pages", "section", "clause", "contract", "vendor", "invoice"}
        }
        ev_lower = combined_evidence.lower()
        overlap = (sum(1 for w in claim_words if w in ev_lower) / len(claim_words)) if claim_words else 0.0
        first_line = next((ln.strip() for ln in combined_evidence.splitlines()[1:] if ln.strip()), "")
        if overlap >= 0.35:
            return ClaimSupportVerdict(
                support_status="SUPPORTED",
                supporting_excerpt=first_line[:240],
                rationale=f"Deterministic lexical entailment matched ({overlap:.0%} key term coverage).",
            )
        return ClaimSupportVerdict(
            support_status="INSUFFICIENT_EVIDENCE",
            supporting_excerpt="",
            rationale=f"Insufficient term support in cited passage ({overlap:.0%} coverage).",
        )

    prompt = (
        "You are a strict legal and procurement NLI (Natural Language Inference) verifier.\n"
        "Compare the GENERATED CLAIM against ONLY the CITED CONTRACT PASSAGES below.\n"
        "Classify the relationship into one of three exact states:\n"
        "- SUPPORTED: The cited passages explicitly confirm the rate, rule, prohibition, or exception stated in the claim.\n"
        "- CONTRADICTED: The cited passages state the opposite of the claim (for example, the claim says a fee/rate is prohibited or violated, "
        "but the cited passage explicitly permits it or specifies a different value).\n"
        "- INSUFFICIENT_EVIDENCE: The cited passages are unrelated or do not contain enough specifics to prove or disprove the claim.\n\n"
        "If SUPPORTED or CONTRADICTED, copy the exact verbatim sentence/clause from the passage into supporting_excerpt.\n\n"
        f"GENERATED CLAIM:\n{claim_text}\n\n"
        f"CITED CONTRACT PASSAGES:\n{combined_evidence}"
    )
    generator = structured_generator or generate_structured
    return generator([prompt], ClaimSupportVerdict)


def verify_contract_citations(
    text: str,
    retrieved_pages: list[dict],
    use_llm: bool = True,
    structured_generator=None,
) -> dict[str, Any]:
    """Verify citation existence + provenance separately from semantic claim support (SUPPORTED/CONTRADICTED/INSUFFICIENT_EVIDENCE)."""
    existence = verify_citation_existence(text, retrieved_pages)
    total = existence["total_citations"]
    existing = existence["existing_citations"]
    fabricated = existence["fabricated_citations"]
    provenance = existence["provenance"]
    matched_chunks = existence["matched_chunks"]

    if total == 0:
        return {
            "total": 0,
            "verified": 0,
            "existing_citations": 0,
            "unverified": ["No [Filename.pdf, Page X] citation found in claim"],
            "fabricated_citations": [],
            "support_status": "INSUFFICIENT_EVIDENCE",
            "supporting_excerpt": "",
            "rationale": "Claim did not include any verifiable document/page citation.",
            "provenance": [],
            "is_valid": False,
        }

    if not existence["all_exist"]:
        return {
            "total": total,
            "verified": existing,
            "existing_citations": existing,
            "unverified": fabricated,
            "fabricated_citations": fabricated,
            "support_status": "INSUFFICIENT_EVIDENCE",
            "supporting_excerpt": "",
            "rationale": f"Fabricated or unretrieved citation(s): {'; '.join(fabricated)}",
            "provenance": provenance,
            "is_valid": False,
        }

    entailment = _verify_claim_entailment(
        text,
        matched_chunks,
        use_llm=use_llm,
        structured_generator=structured_generator,
    )
    is_supported = entailment.support_status == "SUPPORTED"
    unverified_reasons = [] if is_supported else [f"{entailment.support_status}: {entailment.rationale}"]

    return {
        "total": total,
        "verified": existing if is_supported else 0,
        "existing_citations": existing,
        "unverified": unverified_reasons,
        "fabricated_citations": [],
        "support_status": entailment.support_status,
        "supporting_excerpt": entailment.supporting_excerpt,
        "rationale": entailment.rationale,
        "provenance": provenance,
        "is_valid": is_supported,
    }


def build_dispute_email(invoice: ExtractedInvoice, flags: list[AuditFlag], total_overcharge: Decimal) -> str:
    """Generate a formal accounts-payable dispute email citing each confirmed audit discrepancy & excerpt."""
    confirmed_flags = [f for f in flags if f.is_confirmed and f.overcharge_amount > Decimal("0.00")] or flags
    bullet_lines = []
    for idx, flag in enumerate(confirmed_flags, start=1):
        cite = f" (Ref: {flag.citation})" if flag.citation else ""
        excerpt_note = f' — Contract Clause: "{flag.evidence_excerpt}"' if flag.evidence_excerpt else ""
        bullet_lines.append(
            f"{idx}. [{flag.flag_type}] {flag.explanation} "
            f"(Expected: {flag.expected_value} | Billed: {flag.billed_value}){cite}{excerpt_note}"
        )
    findings_block = "\n".join(bullet_lines)

    return (
        f"Subject: Payment Hold & Audit Discrepancy Notice – Invoice {invoice.invoice_number} "
        f"(PO: {invoice.po_number or 'N/A'})\n\n"
        f"Dear {invoice.vendor_name} Billing Team,\n\n"
        f"During our automated accounts-payable reconciliation for Invoice {invoice.invoice_number} "
        f"(dated {invoice.invoice_date}, billed total {invoice.currency} {invoice.grand_total:,.2f}), "
        f"our audit flagged the following confirmed discrepancy totaling {invoice.currency} {total_overcharge:,.2f}:\n\n"
        f"{findings_block}\n\n"
        f"Please issue a revised GST credit note or corrected tax invoice referencing PO "
        f"{invoice.po_number or 'N/A'} so we can release settlement promptly.\n\n"
        f"Regards,\n"
        f"Accounts Payable & Procurement Audit Desk"
    )


DEFAULT_CITATION_EVAL_CASES: list[dict[str, Any]] = [
    {
        "name": "fabricated_page_citation",
        "claim": "Rush handling fee FEE-RUSH-99 is prohibited under [Apex_SLA.pdf, Page 99].",
        "retrieved_pages": [
            {
                "source": "Apex_SLA.pdf",
                "page": 2,
                "section": "Section 4",
                "clause": "Clause 4.2",
                "file_hash": "abc12345",
                "text": "4.2 Unapproved rush fees (FEE-RUSH-99) are strictly prohibited without prior written PO amendment.",
            }
        ],
        "expected_status": "INSUFFICIENT_EVIDENCE",
        "expected_is_valid": False,
    },
    {
        "name": "valid_citation_contradicted_claim",
        "claim": "SKU-NET-01 unit rate is locked at INR 10,000 per unit [Apex_SLA.pdf, Page 1].",
        "retrieved_pages": [
            {
                "source": "Apex_SLA.pdf",
                "page": 1,
                "section": "Section 2",
                "clause": "Clause 2.1",
                "file_hash": "abc12345",
                "text": "2.1 Approved unit price for SKU-NET-01 is INR 12,500 per unit for all Q1-Q4 orders.",
            }
        ],
        "expected_status": "CONTRADICTED",
        "expected_is_valid": False,
    },
    {
        "name": "valid_citation_supported_claim",
        "claim": "Unapproved rush fees FEE-RUSH-99 are strictly prohibited [Apex_SLA.pdf, Page 2].",
        "retrieved_pages": [
            {
                "source": "Apex_SLA.pdf",
                "page": 2,
                "section": "Section 4",
                "clause": "Clause 4.2",
                "file_hash": "abc12345",
                "text": "4.2 Unapproved rush fees (FEE-RUSH-99) are strictly prohibited without prior written PO amendment.",
            }
        ],
        "expected_status": "SUPPORTED",
        "expected_is_valid": True,
    },
]


def evaluate_citation_benchmark(
    cases: list[dict[str, Any]] | None = None,
    use_llm: bool = True,
) -> dict[str, Any]:
    """Evaluate citation verification against labelled examples (fabricated, contradicted, and supported claims)."""
    eval_cases = cases or DEFAULT_CITATION_EVAL_CASES
    passed = 0
    details: list[dict[str, Any]] = []

    for case in eval_cases:
        res = verify_contract_citations(case["claim"], case["retrieved_pages"], use_llm=use_llm)
        status_ok = res["support_status"] == case["expected_status"]
        valid_ok = res["is_valid"] == case["expected_is_valid"]
        ok = status_ok and valid_ok
        if ok:
            passed += 1
        details.append(
            {
                "name": case["name"],
                "passed": ok,
                "expected_status": case["expected_status"],
                "actual_status": res["support_status"],
                "supporting_excerpt": res["supporting_excerpt"],
                "rationale": res["rationale"],
            }
        )

    total = len(eval_cases)
    return {
        "total_cases": total,
        "passed": passed,
        "accuracy": round(passed / max(total, 1), 4),
        "details": details,
    }
