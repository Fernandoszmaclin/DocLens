"""Regressões de cache de busca, hidratação preguiçosa de caixas e equivalência numérica."""

import json
import uuid

import numpy as np
import pytest

from doclens import search, storage
from doclens.config import Settings
from doclens.search import SearchCorpus, rank_chunks, score_chunks
from doclens.service import DocumentService
from tests.support import FakeModels, image_bytes


def _seed_multipage_service(tmp_path) -> tuple[DocumentService, str]:
    settings = Settings(data_dir=tmp_path / "data", model_dir=tmp_path / "models", preprocess=False)
    service = DocumentService(settings, FakeModels())
    doc_id = str(uuid.uuid4())
    blocks = [
        {
            "id": 0,
            "text": "Manutenção de notebooks e computadores da equipe.",
            "box": [[10.0, 10.0], [300.0, 10.0], [300.0, 30.0], [10.0, 30.0]],
        },
        {
            "id": 1,
            "text": "Referência MEM-023/2026 para suporte de equipamentos.",
            "box": [[10.0, 40.0], [320.0, 40.0], [320.0, 60.0], [10.0, 60.0]],
        },
    ]
    pages = [
        {
            "number": page_number,
            "width": 400,
            "height": 400,
            "text": f"Página {page_number}: " + "\n".join(b["text"] for b in blocks),
            "blocks": blocks,
        }
        for page_number in range(1, 5)
    ]
    chunks = [
        {
            "id": f"chunk-{page_number}-{block['id']}",
            "page": page_number,
            "text": f"Página {page_number}: {block['text']}",
            "block_ids": [block["id"]],
            "spans": [{"block_id": block["id"], "start": 0, "end": 18}],
            "context_text": f"Comunicado {page_number}",
            "embedding": np.array([1.0 if block["id"] == 0 else 0.7, 0.0, 0.0], dtype=np.float32),
        }
        for page_number in range(1, 5)
        for block in blocks
    ]
    service.store.save(
        {
            "id": doc_id,
            "filename": "multipage.png",
            "created_at": "2026-10-03T00:00:00+00:00",
            "duration_seconds": 1.0,
            "preprocess": False,
        },
        pages,
        chunks,
    )
    with service.store.connect() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO metadata VALUES ('index', ?)", (service.index_key,)
        )
    return service, doc_id


def test_lazy_boxes_hydrates_only_final_hits(tmp_path, monkeypatch):
    service, _ = _seed_multipage_service(tmp_path)
    box_calls = []
    original_boxes = storage.passage_boxes

    def spy_boxes(blocks, spans, *, blocks_by_id=None):
        box_calls.append(spans)
        return original_boxes(blocks, spans, blocks_by_id=blocks_by_id)

    monkeypatch.setattr(storage, "passage_boxes", spy_boxes)

    # Sem resultados -> nenhuma caixa calculada.
    empty = service.search_response("astronomia", "tfidf", 2)
    assert empty["results"] == []
    assert len(box_calls) == 0

    # top_k=2 de 8 trechos -> apenas os 2 hits finais calculam passage_boxes.
    response = service.search_response("computadores", "tfidf", 2)
    assert len(response["results"]) == 2
    assert len(box_calls) == 2

    # As caixas hidratadas sob demanda devem bater exatamente com Store.chunks().
    by_id = {chunk["id"]: chunk["boxes"] for chunk in service.store.chunks()}
    for hit in response["results"]:
        assert hit["boxes"] == by_id[hit["id"]]


def test_search_corpus_cache_reuses_snapshot_and_invalidates_on_changes(tmp_path, monkeypatch):
    service, doc_id = _seed_multipage_service(tmp_path)
    store_loads = 0
    fit_calls = 0
    original_search_chunks = service.store.search_chunks
    original_fit_transform = search.TfidfVectorizer.fit_transform

    def spy_search_chunks():
        nonlocal store_loads
        store_loads += 1
        return original_search_chunks()

    def spy_fit_transform(self, raw_documents, y=None):
        nonlocal fit_calls
        fit_calls += 1
        return original_fit_transform(self, raw_documents, y=y)

    monkeypatch.setattr(service.store, "search_chunks", spy_search_chunks)
    monkeypatch.setattr(search.TfidfVectorizer, "fit_transform", spy_fit_transform)

    # 1a busca carrega snapshot e ajusta TF-IDF uma vez.
    assert len(service.search("notebooks", "tfidf", 3)) == 3
    assert store_loads == 1
    assert fit_calls == 1

    # Buscas consecutivas reutilizam SearchCorpus e TF-IDF em memória.
    assert len(service.search("computadores", "tfidf", 3)) == 3
    assert len(service.search("notebooks", "hybrid", 3)) == 3
    assert store_loads == 1
    assert fit_calls == 1

    # Novo upload invalida o snapshot automaticamente.
    service.ingest(image_bytes(), "novo.png")
    assert len(service.search("equipe", "tfidf", 5)) >= 1
    assert store_loads == 2
    assert fit_calls == 2

    # Alteração externa direta no SQLite também invalida revision().
    with service.store.connect() as connection:
        connection.execute(
            "UPDATE chunks SET text=? WHERE document_id=? AND page=1",
            ("Impressora sem papel na recepção.", doc_id),
        )
    hits = service.search("impressora", "tfidf", 5)
    assert hits and "Impressora" in hits[0]["text"]
    assert store_loads == 3
    assert fit_calls == 3


@pytest.mark.parametrize(
    "query",
    [
        "computadores",
        "notebooks lentidão",
        "computadores quânticos extraterrestres",
        "computadores computadores extraterrestres",
        "astronomia inexistente",
        "MEM-023/2026",
        "Não quero notebooks: preciso de MEM-023/2026",
    ],
)
@pytest.mark.parametrize("method", ["hybrid", "semantic", "tfidf"])
def test_cached_corpus_matches_uncached_ranking_scores(query, method):
    chunks = [
        {
            "id": "1",
            "document_id": "d1",
            "page": 1,
            "filename": "memo_01.png",
            "context_text": "Informática",
            "text": "Os notebooks e computadores apresentam lentidão na equipe.",
            "source_text": (
                "Informática\nOs notebooks e computadores apresentam lentidão na equipe."
            ),
            "embedding": np.array([0.85, 0.2, 0.0], dtype=np.float32),
        },
        {
            "id": "2",
            "document_id": "d2",
            "page": 1,
            "filename": "memo_02.png",
            "context_text": "Solicitações",
            "text": "Memorando MEM-023/2026 sobre troca de equipamentos.",
            "source_text": "Solicitações\nMemorando MEM-023/2026 sobre troca de equipamentos.",
            "embedding": np.array([0.55, 0.1, 0.0], dtype=np.float32),
        },
        {
            "id": "3",
            "document_id": "d3",
            "page": 1,
            "filename": "memo_03.png",
            "context_text": "Agenda",
            "text": "Reunião administrativa agendada para sexta-feira.",
            "source_text": "Agenda\nReunião administrativa agendada para sexta-feira.",
            "embedding": np.array([0.1, 0.9, 0.0], dtype=np.float32),
        },
    ]
    models = FakeModels()
    corpus = SearchCorpus(chunks)

    # Equivalência direta dos escores TF-IDF e semânticos.
    np.testing.assert_allclose(
        corpus.score_tfidf(query, models),
        score_chunks(chunks, query, "tfidf", models),
        atol=1e-12,
    )
    np.testing.assert_allclose(
        corpus.score_semantic(query, models),
        score_chunks(chunks, query, "semantic", models),
        atol=1e-12,
    )

    baseline = rank_chunks(chunks, query, method, models, 5)
    cached = rank_chunks(chunks, query, method, models, 5, corpus=corpus)
    assert [hit["id"] for hit in cached] == [hit["id"] for hit in baseline]
    for c_hit, b_hit in zip(cached, baseline, strict=True):
        assert c_hit["score"] == pytest.approx(b_hit["score"], abs=1e-12)
        assert json.dumps(c_hit, sort_keys=True) == json.dumps(b_hit, sort_keys=True)
