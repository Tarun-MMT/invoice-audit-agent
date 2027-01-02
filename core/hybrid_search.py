import hashlib
import json
import math
import ntpath
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any

import fitz
from google.genai import types

from core.gemini_client import (
    CHROMA_DIR,
    CONTRACTS_DIR,
    FLASH_MODEL,
    RENDERED_DIR,
    call_with_retry,
    get_embedding,
    get_gemini_client,
    redact_sensitive,
)

SECTION_HEADING_RE = re.compile(
    r"^(?:Section\s+\d+(?:\.\d+)*[:.\-\s]*.*|\d+\.\d+(?:\.\d+)*\s+.*)$",
    re.IGNORECASE,
)
CLAUSE_SUBHEADING_RE = re.compile(r"^(\d+\.\d+(?:\.\d+)*)\b")
SKU_PATTERN = re.compile(r"\b(?:SKU|FEE|ITEM)-[A-Z0-9]+(?:-[A-Z0-9]+)*\b", re.IGNORECASE)
VENDOR_SUFFIX_RE = re.compile(
    r"\b(?:pvt|private|ltd|limited|llp|inc|corp|corporation|co|company|enterprise|enterprises|infra|supplies|cloud)\b",
    re.IGNORECASE,
)


class LocalDenseCollection:
    """Small persistent cosine-similarity collection with a Chroma-compatible API."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)
        self.store_path = self.path / "dense_vectors.json"
        self.entries: dict[str, dict] = self._load()

    def _load(self) -> dict[str, dict]:
        if not self.store_path.exists():
            return {}
        try:
            data = json.loads(self.store_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}

    def _save(self) -> None:
        self.store_path.write_text(json.dumps(self.entries, indent=2), encoding="utf-8")

    def count(self) -> int:
        return len(self.entries)

    def upsert(
        self,
        ids: list[str],
        embeddings: list[list[float]],
        documents: list[str],
        metadatas: list[dict],
    ) -> None:
        for doc_id, embedding, document, metadata in zip(ids, embeddings, documents, metadatas, strict=False):
            self.entries[doc_id] = {
                "embedding": embedding,
                "document": document,
                "metadata": dict(metadata),
            }
        self._save()

    def get(
        self,
        where: dict[str, str] | None = None,
        include: list[str] | None = None,
    ) -> dict:
        ids: list[str] = []
        documents: list[str] = []
        metadatas: list[dict] = []
        for doc_id, entry in self.entries.items():
            metadata = entry["metadata"]
            if where and any(metadata.get(key) != value for key, value in where.items()):
                continue
            ids.append(doc_id)
            documents.append(entry["document"])
            metadatas.append(metadata)
        return {"ids": ids, "documents": documents, "metadatas": metadatas}

    @staticmethod
    def _cosine(left: list[float], right: list[float]) -> float:
        if not left or not right or len(left) != len(right):
            return 1.0
        dot = sum(a * b for a, b in zip(left, right, strict=False))
        left_norm = math.sqrt(sum(a * a for a in left))
        right_norm = math.sqrt(sum(b * b for b in right))
        if left_norm == 0 or right_norm == 0:
            return 1.0
        similarity = dot / (left_norm * right_norm)
        return 1.0 - max(-1.0, min(1.0, similarity))

    def query(
        self,
        query_embeddings: list[list[float]],
        n_results: int,
        where: dict[str, str] | None = None,
        include: list[str] | None = None,
    ) -> dict:
        query_embedding = query_embeddings[0] if query_embeddings else []
        candidates = []
        for doc_id, entry in self.entries.items():
            metadata = entry["metadata"]
            if where and any(metadata.get(key) != value for key, value in where.items()):
                continue
            distance = self._cosine(query_embedding, entry["embedding"])
            candidates.append((doc_id, entry, distance))
        candidates.sort(key=lambda item: item[2])
        selected = candidates[:n_results]
        return {
            "ids": [[doc_id for doc_id, _, _ in selected]],
            "documents": [[entry["document"] for _, entry, _ in selected]],
            "metadatas": [[entry["metadata"] for _, entry, _ in selected]],
            "distances": [[distance for _, _, distance in selected]],
        }

    def delete(self, ids: list[str]) -> None:
        for doc_id in ids:
            self.entries.pop(doc_id, None)
        self._save()


def resolve_image_path(stored_path: str) -> Path:
    """Resolve stored Windows or Linux image paths dynamically relative to RENDERED_DIR."""
    return RENDERED_DIR / ntpath.basename(stored_path)


def normalize_vendor_key(vendor_name: str | None) -> str:
    """Normalize a vendor name or contract filename into a canonical vendor slug for strict isolation."""
    if not vendor_name:
        return ""
    cleaned = re.sub(r"\.(pdf|png|jpg|jpeg)$", "", vendor_name.strip(), flags=re.IGNORECASE)
    cleaned = cleaned.replace("_", " ").replace("-", " ")
    cleaned = VENDOR_SUFFIX_RE.sub(" ", cleaned)
    tokens = re.findall(r"[a-z0-9]+", cleaned.lower())
    return "_".join(tokens)


def extract_exact_skus(text: str) -> list[str]:
    """Extract canonical uppercase SKU / fee identifiers (e.g. SKU-NET-01, FEE-RUSH-99)."""
    return sorted({m.group(0).upper() for m in SKU_PATTERN.finditer(text or "")})


def _tokenize(text: str) -> list[str]:
    """Tokenize text while preserving dotted clause numbers (4.2, 1.1) and hyphenated SKUs (sku-net-01)."""
    if not text:
        return []
    tokens = re.findall(r"[a-z0-9]+(?:[.-][a-z0-9]+)*", text.lower())
    expanded: list[str] = []
    for tok in tokens:
        expanded.append(tok)
        if "-" in tok:
            expanded.append(tok.replace("-", ""))
    return expanded


def chunk_contract_page(page_text: str, page_num: int, max_chars: int = 900) -> list[dict]:
    """Split a contract page into clause-aware chunks while preserving section headers and clause IDs."""
    lines = [ln.rstrip() for ln in (page_text or "").splitlines() if ln.strip()]
    if not lines:
        return []

    current_section = f"Page {page_num}"
    current_clause = ""
    buffer: list[str] = []
    chunks: list[dict] = []

    def _flush() -> None:
        if not buffer:
            return
        body = "\n".join(buffer).strip()
        if not body:
            return
        chunks.append(
            {
                "section": current_section,
                "clause": current_clause or current_section,
                "page": page_num,
                "text": body,
                "skus": extract_exact_skus(body),
            }
        )
        buffer.clear()

    for line in lines:
        stripped = line.strip()
        is_section = stripped.lower().startswith("section ")
        clause_match = CLAUSE_SUBHEADING_RE.match(stripped)

        if is_section:
            _flush()
            current_section = stripped.lstrip("# ").strip()
            current_clause = current_section
            buffer.append(stripped)
        elif clause_match:
            _flush()
            current_clause = f"{current_section} | Clause {clause_match.group(1)}"
            buffer.append(stripped)
        else:
            if sum(len(x) for x in buffer) + len(stripped) > max_chars and buffer:
                _flush()
            buffer.append(stripped)

    _flush()
    return chunks


class ContractRetriever:
    def __init__(self, collection_name: str = "vendor_contracts", lexical_index_path: Path | None = None):
        collection_dir = CHROMA_DIR / collection_name
        self.collection = LocalDenseCollection(collection_dir)
        self.lexical_index_path = (
            Path(lexical_index_path)
            if lexical_index_path
            else (Path(CHROMA_DIR) / f"{collection_name}_bm25.json")
        )
        self._lexical_cache: dict = self._load_lexical_index()

    def _load_lexical_index(self) -> dict:
        if self.lexical_index_path.exists():
            try:
                data = json.loads(self.lexical_index_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and "chunks" in data:
                    return data
            except (json.JSONDecodeError, OSError):
                pass
        return {"chunks": {}}

    def _save_lexical_index(self) -> None:
        self.lexical_index_path.parent.mkdir(parents=True, exist_ok=True)
        self.lexical_index_path.write_text(json.dumps(self._lexical_cache, indent=2), encoding="utf-8")

    def _describe_visual_page(self, image_path: Path, source_name: str, page_num: int) -> str:
        """Transcribe tables, scanned text, or rate charts on a contract page using Gemini Vision."""
        client = get_gemini_client()
        with fitz.open(image_path) as doc:
            pix = doc[0].get_pixmap(matrix=fitz.Matrix(1, 1))
            image_bytes = pix.tobytes("png")
        prompt = (
            f"Extract all text, rate tables, SKU codes, surcharge rules, and clauses from "
            f"{source_name} (Page {page_num}) verbatim in clean structured text."
        )
        res = call_with_retry(
            client.models.generate_content,
            model=FLASH_MODEL,
            contents=[
                prompt,
                types.Part.from_bytes(data=image_bytes, mime_type="image/png"),
            ],
        )
        return str(res.text).strip() if res and res.text else ""

    def _infer_contract_vendor_key(self, first_page_text: str, pdf_path: Path) -> str:
        """Infer canonical vendor_key from contract title/header, falling back to filename."""
        for line in (first_page_text or "").splitlines()[:6]:
            cleaned = line.lstrip("# ").strip()
            if " - " in cleaned:
                candidate = cleaned.split(" - ", 1)[1].strip()
                key = normalize_vendor_key(candidate)
                if key:
                    return key
        stem_prefix = pdf_path.stem.split("_", 1)[0]
        return normalize_vendor_key(stem_prefix) or normalize_vendor_key(pdf_path.stem)

    def remove_contract(self, source_name: str) -> int:
        """Remove all stale embeddings and persistent lexical entries for a modified or deleted contract."""
        removed = 0
        if self.collection.count() > 0:
            existing = self.collection.get(where={"source": source_name}, include=[])
            stale_ids = existing.get("ids") or []
            if stale_ids:
                self.collection.delete(ids=stale_ids)
                removed = len(stale_ids)

        chunks_map = self._lexical_cache.get("chunks", {})
        stale_lex_ids = [cid for cid, entry in chunks_map.items() if entry.get("source") == source_name]
        for cid in stale_lex_ids:
            del chunks_map[cid]
        if stale_lex_ids:
            self._save_lexical_index()
        return max(removed, len(stale_lex_ids))

    def index_contract(self, pdf_path: Path, dpi: int = 150) -> int:
        """Render pages, split into clause-aware chunks with vendor/section metadata, and update Chroma + BM25."""
        pdf_path = Path(pdf_path)
        file_hash = hashlib.sha256(pdf_path.read_bytes()).hexdigest()[:12]
        clean_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", pdf_path.stem)

        self.remove_contract(pdf_path.name)

        doc = fitz.open(pdf_path)
        first_page_text = str(doc[0].get_text("text")).strip() if len(doc) > 0 else ""
        vendor_key = self._infer_contract_vendor_key(first_page_text, pdf_path)

        indexed_chunks = 0
        chunks_map = self._lexical_cache.setdefault("chunks", {})

        for idx in range(len(doc)):
            page = doc[idx]
            page_num = idx + 1
            raw_text = str(page.get_text("text")).strip()

            img_filename = f"{clean_stem}_{file_hash}_p{page_num}.png"
            img_path = RENDERED_DIR / img_filename
            if not img_path.exists():
                pix = page.get_pixmap(dpi=dpi)
                pix.save(str(img_path))

            has_raster = len(page.get_images(full=True)) > 0
            has_vector = len(page.get_drawings()) > 15
            if len(raw_text) < 80 or has_raster or has_vector:
                vision_text = self._describe_visual_page(img_path, pdf_path.name, page_num)
                combined_text = f"{raw_text}\n\n{vision_text}".strip()
            else:
                combined_text = raw_text

            page_chunks = chunk_contract_page(combined_text, page_num=page_num)
            if not page_chunks and combined_text:
                page_chunks = [
                    {
                        "section": f"Page {page_num}",
                        "clause": f"Page {page_num}",
                        "page": page_num,
                        "text": combined_text,
                        "skus": extract_exact_skus(combined_text),
                    }
                ]

            for c_idx, chunk in enumerate(page_chunks):
                doc_id = f"{clean_stem}_{file_hash}_p{page_num}_c{c_idx + 1}"
                skus_csv = ",".join(chunk["skus"])
                meta = {
                    "source": pdf_path.name,
                    "vendor_key": vendor_key,
                    "file_hash": file_hash,
                    "page": page_num,
                    "section": chunk["section"],
                    "clause": chunk["clause"],
                    "skus": skus_csv,
                    "image_path": str(img_path),
                }
                embedding = get_embedding(chunk["text"], task_type="RETRIEVAL_DOCUMENT")
                self.collection.upsert(
                    ids=[doc_id],
                    embeddings=[embedding],
                    documents=[chunk["text"]],
                    metadatas=[meta],
                )
                chunks_map[doc_id] = {
                    **meta,
                    "text": chunk["text"],
                    "tokens": _tokenize(chunk["text"]),
                }
                indexed_chunks += 1

        doc.close()
        self._save_lexical_index()
        return indexed_chunks

    def sync_contracts_folder(self, folder: Path = CONTRACTS_DIR) -> dict[str, list[str]]:
        """Synchronize folder with Chroma & BM25: index new PDFs, re-index modified hashes, purge deleted PDFs."""
        folder = Path(folder)
        pdfs = sorted(folder.glob("*.pdf"))
        disk_by_name = {p.name: p for p in pdfs}

        existing = (
            self.collection.get(include=["metadatas"]) if self.collection.count() > 0 else {"metadatas": []}
        )
        indexed_hashes: dict[str, str] = {}
        for m in existing.get("metadatas") or []:
            if m and "source" in m:
                indexed_hashes[str(m["source"])] = str(m.get("file_hash", ""))

        indexed_list: list[str] = []
        updated_list: list[str] = []
        deleted_list: list[str] = []

        for source_name in sorted(indexed_hashes.keys()):
            if source_name not in disk_by_name:
                self.remove_contract(source_name)
                deleted_list.append(source_name)

        for name, pdf_path in disk_by_name.items():
            current_hash = hashlib.sha256(pdf_path.read_bytes()).hexdigest()[:12]
            try:
                if name not in indexed_hashes:
                    self.index_contract(pdf_path)
                    indexed_list.append(name)
                elif indexed_hashes[name] != current_hash:
                    self.index_contract(pdf_path)
                    updated_list.append(name)
            except Exception as exc:
                action = "Index" if name not in indexed_hashes else "Re-index"
                print(f"[contract-sync] {action} failed for {name}: {redact_sensitive(str(exc))}")

        return {"indexed": indexed_list, "updated": updated_list, "deleted": deleted_list}

    def _bm25_scores(
        self,
        query: str,
        candidate_entries: list[tuple[str, dict]],
        k1: float = 1.5,
        b: float = 0.75,
    ) -> dict[str, float]:
        """Compute Okapi BM25 scores over persistent pre-tokenized vendor candidates with exact SKU boosting."""
        n_docs = len(candidate_entries)
        if n_docs == 0:
            return {}

        tokenized_list = [
            entry.get("tokens") or _tokenize(entry.get("text", "")) for _, entry in candidate_entries
        ]
        avgdl = sum(len(t) for t in tokenized_list) / max(n_docs, 1)

        doc_freqs: Counter = Counter()
        for tokens in tokenized_list:
            for tok in set(tokens):
                doc_freqs[tok] += 1

        q_tokens = _tokenize(query)
        exact_query_skus = set(extract_exact_skus(query))
        scores: dict[str, float] = {}

        for (doc_id, entry), tokens in zip(candidate_entries, tokenized_list, strict=False):
            tf = Counter(tokens)
            dl = len(tokens)
            score = 0.0
            for qt in q_tokens:
                if qt not in tf:
                    continue
                df = doc_freqs[qt]
                idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                denom = tf[qt] + k1 * (1.0 - b + b * (dl / max(avgdl, 1e-6)))
                score += idf * ((tf[qt] * (k1 + 1.0)) / denom)

            if exact_query_skus:
                doc_skus = {s.strip().upper() for s in str(entry.get("skus", "")).split(",") if s.strip()}
                matched_skus = exact_query_skus & doc_skus
                if matched_skus:
                    score += 3.0 * len(matched_skus)

            if score > 0.0:
                scores[doc_id] = score

        return scores

    def search(
        self,
        query: str,
        top_k: int = 3,
        rrf_k: int = 60,
        vendor_name: str | None = None,
        candidate_limit: int = 12,
        min_rrf_score: float = 0.012,
        max_cosine_distance: float = 0.65,
    ) -> list[dict]:
        """Vendor-isolated, candidate-limited Hybrid RRF search excluding zero-score BM25 hits & low-relevance noise."""
        total_docs = self.collection.count()
        if total_docs == 0:
            return []

        vendor_key = normalize_vendor_key(vendor_name)
        where_filter: dict[str, Any] | None = {"vendor_key": vendor_key} if vendor_key else None

        q_emb = get_embedding(query, task_type="RETRIEVAL_QUERY")
        n_candidates = min(max(candidate_limit, top_k * 3), total_docs)
        try:
            dense_res = self.collection.query(
                query_embeddings=[q_emb],
                n_results=n_candidates,
                where=where_filter,
                include=["documents", "metadatas", "distances"],
            )
        except Exception:
            return []

        dense_ids = (dense_res.get("ids") or [[]])[0]
        dense_docs = (dense_res.get("documents") or [[]])[0]
        dense_metas = (dense_res.get("metadatas") or [[]])[0]
        dense_dists = (dense_res.get("distances") or [[]])[0]

        if vendor_key and not dense_ids:
            return []

        dense_rank: dict[str, int] = {}
        dense_distance_map: dict[str, float] = {}
        meta_by_id: dict[str, dict] = {}
        text_by_id: dict[str, str] = {}

        for rank_idx, doc_id in enumerate(dense_ids):
            dist = float(dense_dists[rank_idx]) if rank_idx < len(dense_dists) else 1.0
            dense_distance_map[doc_id] = dist
            if dist <= max_cosine_distance:
                dense_rank[doc_id] = rank_idx + 1
            meta_by_id[doc_id] = dict(dense_metas[rank_idx]) if dense_metas[rank_idx] else {}
            text_by_id[doc_id] = dense_docs[rank_idx] or ""

        chunks_map = self._lexical_cache.get("chunks", {})
        if not chunks_map:
            raw_subset = self.collection.get(where=where_filter, include=["documents", "metadatas"])
            for did, dtext, dmeta in zip(
                raw_subset.get("ids") or [],
                raw_subset.get("documents") or [],
                raw_subset.get("metadatas") or [],
                strict=False,
            ):
                chunks_map[did] = {**(dmeta or {}), "text": dtext or "", "tokens": _tokenize(dtext or "")}

        lexical_candidates = [
            (cid, entry)
            for cid, entry in chunks_map.items()
            if not vendor_key or entry.get("vendor_key") == vendor_key
        ]
        bm25_scores = self._bm25_scores(query, lexical_candidates)
        sorted_bm25 = sorted(bm25_scores.items(), key=lambda kv: kv[1], reverse=True)[:n_candidates]
        bm25_rank = {doc_id: rank + 1 for rank, (doc_id, _) in enumerate(sorted_bm25)}

        for doc_id, _ in sorted_bm25:
            if doc_id not in meta_by_id and doc_id in chunks_map:
                entry = chunks_map[doc_id]
                meta_by_id[doc_id] = entry
                text_by_id[doc_id] = entry.get("text", "")

        candidate_ids = set(dense_rank.keys()) | set(bm25_rank.keys())
        fused: list[dict] = []
        for doc_id in candidate_ids:
            rrf_score = 0.0
            if doc_id in dense_rank:
                rrf_score += 1.0 / (rrf_k + dense_rank[doc_id])
            if doc_id in bm25_rank:
                rrf_score += 1.0 / (rrf_k + bm25_rank[doc_id])

            if rrf_score < min_rrf_score:
                continue

            meta = meta_by_id.get(doc_id) or {}
            raw_page = meta.get("page", 0)
            page_num = int(raw_page) if isinstance(raw_page, (int, float, str)) else 0
            fused.append(
                {
                    "id": doc_id,
                    "source": str(meta.get("source", "")),
                    "vendor_key": str(meta.get("vendor_key", "")),
                    "section": str(meta.get("section", "")),
                    "clause": str(meta.get("clause", "")),
                    "page": page_num,
                    "image_path": str(meta.get("image_path", "")),
                    "text": text_by_id.get(doc_id, ""),
                    "bm25_score": round(bm25_scores.get(doc_id, 0.0), 4),
                    "cosine_distance": round(dense_distance_map.get(doc_id, 1.0), 4),
                    "rrf_score": round(rrf_score, 6),
                }
            )

        fused.sort(key=lambda item: item["rrf_score"], reverse=True)
        return fused[:top_k]

    def benchmark_retrieval(self, queries: list[dict], top_k: int = 3) -> dict:
        """Item #60: Measure retrieval latency, recall@K, and cross-vendor isolation across corpus growth."""
        latencies_ms: list[float] = []
        hits_matched = 0
        cross_vendor_leaks = 0

        for q in queries:
            t0 = time.perf_counter()
            results = self.search(
                query=q["query"],
                top_k=top_k,
                vendor_name=q.get("vendor_name"),
            )
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            expected_vendor = normalize_vendor_key(q.get("vendor_name"))
            if expected_vendor and any(r.get("vendor_key") != expected_vendor for r in results):
                cross_vendor_leaks += 1

            expected_sub = str(q.get("expected_text", "")).lower()
            if expected_sub and any(expected_sub in r.get("text", "").lower() for r in results):
                hits_matched += 1

        n = max(len(queries), 1)
        return {
            "corpus_chunks": self.collection.count(),
            "queries_tested": len(queries),
            "recall_at_k": round(hits_matched / n, 4),
            "cross_vendor_leaks": cross_vendor_leaks,
            "avg_latency_ms": round(sum(latencies_ms) / n, 2),
            "max_latency_ms": round(max(latencies_ms) if latencies_ms else 0.0, 2),
        }
