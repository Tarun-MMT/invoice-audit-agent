from unittest.mock import patch

from core.hybrid_search import ContractRetriever
from generate_sample_data import write_pdf


def _fake_embedding(text: str, task_type: str = "RETRIEVAL_DOCUMENT") -> list[float]:
    t = text.lower()
    return [
        1.0 if "surcharge" in t or "fee-rush" in t else 0.1,
        1.0 if "switch" in t or "sku-net-01" in t else 0.1,
        1.0 if "apex" in t else 0.0,
        1.0 if "velotech" in t else 0.0,
    ]


def test_vendor_isolation_blocks_cross_vendor_leakage(tmp_path):
    """Item #133: Searching for Vendor A must never return chunks belonging to Vendor B."""
    contracts_dir = tmp_path / "contracts_iso"
    contracts_dir.mkdir(parents=True, exist_ok=True)
    write_pdf(
        contracts_dir / "MSA-APEX-2026.pdf",
        [
            "# MASTER SERVICE AGREEMENT",
            "Vendor: Apex Enterprise Supplies Pvt Ltd",
            "Clause 1.1 SKU-NET-01 rate INR 1200.00",
        ],
    )
    write_pdf(
        contracts_dir / "MSA-VELO-2026.pdf",
        [
            "# MASTER SERVICE AGREEMENT",
            "Vendor: VeloTech Cloud & Infra Ltd",
            "Clause 4.2 FEE-RUSH-99 Express Fuel Surcharge prohibited",
        ],
    )

    with patch("core.hybrid_search.get_embedding", side_effect=_fake_embedding):
        retriever = ContractRetriever(
            collection_name=f"test_iso_{tmp_path.name}",
            lexical_index_path=tmp_path / "bm25.json",
        )
        retriever.sync_contracts_folder(contracts_dir)

        apex_hits = retriever.search(
            "FEE-RUSH-99 surcharge", top_k=5, vendor_name="Apex Enterprise Supplies Pvt Ltd"
        )
        assert all("velotech" not in str(h.get("vendor_name", "")).lower() for h in apex_hits)
        assert not any("FEE-RUSH-99" in str(h.get("text", "")) for h in apex_hits)


def test_bm25_and_rrf_ranking_prioritize_exact_sku_match(tmp_path):
    """Item #136: BM25 exact token match + RRF fusion ranks the exact SKU clause #1 over generic text."""
    contracts_dir = tmp_path / "contracts_rrf"
    contracts_dir.mkdir(parents=True, exist_ok=True)
    write_pdf(
        contracts_dir / "MSA-APEX-RRF.pdf",
        [
            "# MASTER SERVICE AGREEMENT - APEX ENTERPRISE SUPPLIES PVT LTD",
            "General hardware maintenance and warranty terms for enterprise buyers.",
            "Clause 1.1 SKU-NET-01 Managed Gigabit Switch fixed rate INR 1200.00.",
        ],
    )

    with patch("core.hybrid_search.get_embedding", side_effect=_fake_embedding):
        retriever = ContractRetriever(
            collection_name=f"test_rrf_{tmp_path.name}",
            lexical_index_path=tmp_path / "bm25_rrf.json",
        )
        retriever.sync_contracts_folder(contracts_dir)

        hits = retriever.search("SKU-NET-01 rate", top_k=2, vendor_name="Apex Enterprise Supplies Pvt Ltd")
        assert len(hits) >= 1
        assert "SKU-NET-01" in hits[0]["text"]
