import hashlib
import math
import ntpath
import os
import re
from collections import Counter
from pathlib import Path
import chromadb
import fitz
from PIL import Image
from core.gemini_client import (
    CHROMA_DIR,
    CONTRACTS_DIR,
    FLASH_MODEL,
    RENDERED_DIR,
    call_with_retry,
    get_embedding,
    get_gemini_client,
)

def resolve_image_path(stored_path: str) -> Path:
    """Resolve stored Windows or Linux image paths dynamically relative to RENDERED_DIR."""
    return RENDERED_DIR / ntpath.basename(stored_path)

def _tokenize(text: str) -> list[str]:
    """Tokenize text while preserving alphanumeric SKU/section identifiers like SKU-NET-01."""
    return re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", text.lower())

class ContractRetriever:
    def __init__(self, collection_name: str = "vendor_contracts"):
        self.client = chromadb.PersistentClient(path=str(CHROMA_DIR))
        self.collection = self.client.get_or_create_collection(
            name=collection_name,
            metadata={"hnsw:space": "cosine"},
        )

    def _describe_visual_page(self, image_path: Path, source_name: str, page_num: int) -> str:
        """Transcribe tables, scanned text, or rate charts on a contract page using Gemini Vision."""
        client = get_gemini_client()
        img = Image.open(image_path)
        prompt = (
            f"Extract all text, rate tables, SKU codes, surcharge rules, and clauses from "
            f"{source_name} (Page {page_num}) verbatim in clean structured text."
        )
        res = call_with_retry(
            client.models.generate_content,
            model=FLASH_MODEL,
            contents=[prompt, img],
        )
        return str(res.text).strip() if res and res.text else ""

    def index_contract(self, pdf_path: Path, dpi: int = 150) -> int:
        """Render each contract page at 150 DPI, enrich scanned/visual pages, and upsert into ChromaDB."""
        pdf_path = Path(pdf_path)
        file_hash = hashlib.sha256(pdf_path.read_bytes()).hexdigest()[:8]
        clean_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", pdf_path.stem)

        doc = fitz.open(pdf_path)
        indexed_pages = 0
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

            embedding = get_embedding(combined_text)
            doc_id = f"{clean_stem}_{file_hash}_p{page_num}"
            self.collection.upsert(
                ids=[doc_id],
                embeddings=[embedding],
                documents=[combined_text],
                metadatas=[
                    {
                        "source": pdf_path.name,
                        "page": page_num,
                        "image_path": str(img_path),
                    }
                ],
            )
            indexed_pages += 1

        doc.close()
        return indexed_pages

    def sync_contracts_folder(self, folder: Path = CONTRACTS_DIR) -> list[str]:
        """Incrementally index any contract PDFs not yet stored in ChromaDB."""
        pdfs = sorted(folder.glob("*.pdf"))
        if not pdfs:
            return []

        existing = self.collection.get(include=["metadatas"]) if self.collection.count() > 0 else {"metadatas": []}
        indexed_sources = {
            str(m["source"]) for m in (existing.get("metadatas") or []) if m and "source" in m
        }


        newly_indexed = []
        for pdf_path in pdfs:
            if pdf_path.name not in indexed_sources:
                self.index_contract(pdf_path)
                newly_indexed.append(pdf_path.name)
        return newly_indexed

    def _bm25_scores(self, query: str, docs: list[str], k1: float = 1.5, b: float = 0.75) -> list[float]:
        """Compute Okapi BM25 lexical relevance scores across indexed contract pages."""
        tokenized_docs = [_tokenize(d) for d in docs]
        n_docs = len(tokenized_docs)
        if n_docs == 0:
            return []

        avgdl = sum(len(d) for d in tokenized_docs) / max(n_docs, 1)
        doc_freqs = Counter()
        for tokens in tokenized_docs:
            for tok in set(tokens):
                doc_freqs[tok] += 1

        q_tokens = _tokenize(query)
        scores = []
        for tokens in tokenized_docs:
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
            scores.append(score)
        return scores

    def search(self, query: str, top_k: int = 3, rrf_k: int = 60) -> list[dict]:
        """Retrieve top-K contract pages via Reciprocal Rank Fusion (Dense Cosine + BM25)."""
        total_docs = self.collection.count()
        if total_docs == 0:
            return []

        all_records = self.collection.get(include=["documents", "metadatas"])
        ids = all_records["ids"]
        docs = all_records["documents"] or []
        metas = all_records["metadatas"] or []

        # 1. Dense Cosine ranking
        q_emb = get_embedding(query)
        dense_res = self.collection.query(query_embeddings=[q_emb], n_results=total_docs)
        dense_ids = dense_res["ids"][0] if dense_res["ids"] else []
        dense_rank = {doc_id: rank + 1 for rank, doc_id in enumerate(dense_ids)}

        # 2. Sparse BM25 ranking
        bm25_vals = self._bm25_scores(query, docs)
        bm25_order = sorted(range(len(ids)), key=lambda i: bm25_vals[i], reverse=True)
        bm25_rank = {ids[idx]: rank + 1 for rank, idx in enumerate(bm25_order)}

        # 3. Reciprocal Rank Fusion
        fused = []
        for idx, doc_id in enumerate(ids):
            r_dense = dense_rank.get(doc_id, total_docs + 1)
            r_bm25 = bm25_rank.get(doc_id, total_docs + 1)
            rrf_score = (1.0 / (rrf_k + r_dense)) + (1.0 / (rrf_k + r_bm25))
            meta = metas[idx] or {}
            raw_page = meta.get("page", 0)
            page_num = int(raw_page) if isinstance(raw_page, (int, float, str)) else 0
            fused.append(
                {
                    "id": doc_id,
                    "source": str(meta.get("source", "")),
                    "page": page_num,
                    "image_path": str(meta.get("image_path", "")),
                    "text": docs[idx],
                    "rrf_score": round(rrf_score, 6),
                }
            )


        fused.sort(key=lambda item: item["rrf_score"], reverse=True)
        return fused[:top_k]
