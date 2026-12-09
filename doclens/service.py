"""Orquestração mantém OCR, NLP e persistência separados da camada HTTP."""

import shutil
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from PIL import Image

from doclens.config import MODEL_NAME, Settings
from doclens.contracts import ModelProvider, OCRBlock, ProcessedPage, SearchChunk
from doclens.errors import DocumentError
from doclens.models import validate_embeddings
from doclens.passages import INDEX_VERSION
from doclens.query import interpret_query
from doclens.search import SearchCorpus, make_chunks, rank_chunks
from doclens.storage import Store
from doclens.vision import load_pages, preprocess_image, recognize


class DocumentService:
    def __init__(self, settings: Settings, models: ModelProvider):
        self.settings, self.models = settings, models
        self.store = Store(settings.data_dir)
        self.lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._verified_index: tuple[tuple[int, int, int], str] | None = None
        self._corpus_cache: tuple[tuple[int, int, int], SearchCorpus, dict] | None = None

    @property
    def index_key(self):
        return f"{INDEX_VERSION}:{MODEL_NAME}:{self.settings.model_revision}"

    def _attach_embeddings(self, chunks: list[SearchChunk]) -> None:
        vectors = validate_embeddings(
            self.models.embed([chunk["text"] for chunk in chunks]), len(chunks)
        )
        for chunk, vector in zip(chunks, vectors, strict=True):
            chunk["embedding"] = vector

    def _process_page(
        self,
        original: np.ndarray,
        number: int,
        directory: Path,
        native_blocks: list[OCRBlock] | None = None,
    ) -> tuple[ProcessedPage, list[SearchChunk], bool]:
        if native_blocks is not None:
            image, blocks, used_ocr = original, native_blocks, False
        else:
            image = preprocess_image(original) if self.settings.preprocess else original
            blocks = recognize(image, self.models.reader)
            used_ocr = True
        Image.fromarray(image).save(directory / f"{number}.png")
        page = {
            "number": number,
            "width": image.shape[1],
            "height": image.shape[0],
            "text": "\n".join(block["text"] for block in blocks),
            "blocks": blocks,
        }
        chunks = [{**chunk, "page": number} for chunk in make_chunks(blocks, self.models)]
        return page, chunks, used_ocr

    def _ensure_index_locked(self):
        rev = self.store.revision()
        if self.store.index_key() == self.index_key:
            if rev != (0, 0, 0):
                with self._cache_lock:
                    self._verified_index = (rev, self.index_key)
            return
        pages = self.store.pages_for_index()
        chunks = []
        for page in pages:
            chunks.extend(
                {**chunk, "document_id": page["document_id"], "page": page["number"]}
                for chunk in make_chunks(page["blocks"], self.models)
            )
        if chunks:
            self._attach_embeddings(chunks)
        if pages:
            self.store.backup_index()
        self.store.replace_index(chunks, self.index_key)
        rev = self.store.revision()
        if rev != (0, 0, 0):
            with self._cache_lock:
                self._verified_index = (rev, self.index_key)
                self._corpus_cache = None

    def ensure_index(self):
        rev = self.store.revision()
        with self._cache_lock:
            if rev != (0, 0, 0) and self._verified_index == (rev, self.index_key):
                return
        if self.store.index_key() == self.index_key:
            if rev != (0, 0, 0):
                with self._cache_lock:
                    self._verified_index = (rev, self.index_key)
            return
        if not self.lock.acquire(blocking=False):
            raise DocumentError("O índice está sendo atualizado. Aguarde e tente novamente.", 409)
        try:
            self._ensure_index_locked()
        finally:
            self.lock.release()

    def _search_snapshot(self) -> tuple[SearchCorpus, dict]:
        rev = self.store.revision()
        with self._cache_lock:
            if self._corpus_cache is not None and rev != (0, 0, 0) and self._corpus_cache[0] == rev:
                return self._corpus_cache[1], self._corpus_cache[2]
        chunks, geometry_meta = self.store.search_chunks()
        corpus = SearchCorpus(chunks)
        if rev != (0, 0, 0) and self.store.revision() == rev:
            with self._cache_lock:
                self._corpus_cache = (rev, corpus, geometry_meta)
        return corpus, geometry_meta

    def ingest(self, content: bytes, filename: str) -> dict:
        if not self.lock.acquire(blocking=False):
            raise DocumentError(
                "Outro documento está sendo processado. Aguarde e tente novamente.", 409
            )
        document_id = str(uuid.uuid4())
        directory = self.settings.data_dir / document_id
        start = time.perf_counter()
        try:
            loaded_pages = load_pages(content, filename, self.settings, include_blocks=True)
            self._ensure_index_locked()
            directory.mkdir()
            pages, chunks, any_ocr = [], [], False
            for number, (original, native_blocks) in enumerate(loaded_pages, 1):
                page, page_chunks, used_ocr = self._process_page(
                    original, number, directory, native_blocks=native_blocks
                )
                any_ocr = any_ocr or used_ocr
                pages.append(page)
                chunks.extend(page_chunks)
            if not chunks:
                raise DocumentError(
                    "Nenhum texto foi reconhecido. "
                    "Use um documento impresso, legível e bem iluminado."
                )
            self._attach_embeddings(chunks)
            # Normaliza nomes recebidos de clientes Windows ou Unix; nunca vira caminho em disco.
            safe_name = Path(filename.replace("\\", "/")).name[:200]
            document = {
                "id": document_id,
                "filename": safe_name,
                "created_at": datetime.now(UTC).isoformat(),
                "duration_seconds": time.perf_counter() - start,
                "preprocess": bool(self.settings.preprocess and any_ocr),
            }
            self.store.save(document, pages, chunks)
            rev = self.store.revision()
            if rev != (0, 0, 0):
                with self._cache_lock:
                    self._verified_index = (rev, self.index_key)
                    self._corpus_cache = None
            return self.store.document(document_id)
        except Exception:
            # O alvo calculado precisa continuar dentro do diretório de dados configurado.
            if directory.resolve().parent == self.settings.data_dir.resolve():
                shutil.rmtree(directory, ignore_errors=True)
            raise
        finally:
            self.lock.release()

    def search(self, query: str, method: str, top_k: int) -> list[dict]:
        return self.search_response(query, method, top_k)["results"]

    def search_response(self, query: str, method: str, top_k: int) -> dict:
        self.ensure_index()
        corpus, geometry_meta = self._search_snapshot()
        response = {
            "query": query,
            "method": method,
            "interpreted_query": query,
            "corrections": [],
            "excluded_terms": [],
            "results": [],
        }
        if not corpus.chunks:
            return response
        if self.models.token_length(query) > self.models.token_budget:
            raise DocumentError("A consulta é muito longa para o modelo. Use uma frase mais curta.")
        interpretation = interpret_query(corpus.chunks, query, vocabulary=corpus.vocabulary)
        if self.models.token_length(interpretation.query) > self.models.token_budget:
            raise DocumentError("A consulta é muito longa para o modelo. Use uma frase mais curta.")
        hits = rank_chunks(
            corpus.chunks,
            query,
            method,
            self.models,
            top_k,
            interpretation=interpretation,
            corpus=corpus,
        )
        return {
            **response,
            "interpreted_query": interpretation.query,
            "corrections": interpretation.corrections,
            "excluded_terms": interpretation.excluded_terms,
            "results": self.store.attach_boxes(hits, geometry_meta),
        }
