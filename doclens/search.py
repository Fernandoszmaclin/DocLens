"""Busca nas mesmas passagens, com normalização lexical e filtro de relevância."""

import json
import math
import re
import threading
from collections import Counter
from functools import lru_cache

import numpy as np
import snowballstemmer
from sklearn.feature_extraction.text import TfidfVectorizer

from doclens.config import ROOT
from doclens.contracts import ModelProvider, SearchChunk
from doclens.errors import ModelOutputError
from doclens.models import validate_embeddings, validate_relevance
from doclens.passages import make_chunks  # noqa: F401 — contrato usado pela avaliação
from doclens.query import QueryInterpretation, folded, interpret_query, library_vocabulary

# Lista explícita, sem download de corpus. Negações (não/sem) continuam sendo conteúdo.
STOP_WORDS = set(
    """
a ao aos aquela aquelas aquele aqueles aquilo as ate com como da das de dela delas dele
dele deles do dos e ela elas ele eles em entre era eram essa essas esse esses esta estas
este estes eu foi fomos for foram ha isso isto ja lhe lhes mais mas me mesmo meu meus
minha minhas muito na nas nem no nos nossa nossas nosso nossos o os ou para pela pelas
pelo pelos por qual quais quando que quem se seja sejam seu seus sua suas tambem te tem
temos ter teve ti tu tua tuas um uma umas uns voce voces sao ser sera serao so sobre
onde quanto quantos pode podem posso preciso quero conseguir fazer estar estamos
""".split()
)
CANDIDATE_LIMIT = 30


@lru_cache(maxsize=8192)
def lexical_tokens(text: str) -> tuple[str, ...]:
    # Cada chamada usa uma instância própria: o stemmer mantém estado interno mutável.
    stemmer = snowballstemmer.stemmer("portuguese")
    normalized = re.sub(
        r"(?<![\d.])(\d{1,3}(?:\.\d{3})+)(?![\d.\-/])",
        lambda match: match.group(1).replace(".", ""),
        folded(text),
    )
    words = re.findall(r"[^\W_]+", normalized)
    return tuple(
        stemmer.stemWord(word)
        for word in words
        if word not in STOP_WORDS and (len(word) > 1 or word.isdigit())
    )


def _thousand_grouped_pattern(digits: str) -> re.Pattern:
    grouped = re.sub(r"(?<=\d)(?=(?:\d{3})+$)", r"\\.?", digits)
    return re.compile(r"(?<!\d)" + grouped + r"(?!\d)")


def _clock_patterns(normalized: str) -> list[re.Pattern]:
    patterns = []
    for clock in re.findall(r"(?<!\w)\d{1,2}:\d{2}(?!\w)", normalized):
        hour, minute = clock.split(":")
        patterns.append(re.compile(r"(?<!\d)" + hour + r"\s*:\s*" + minute + r"(?!\d)"))
    return patterns


def _short_date_patterns(normalized: str) -> list[re.Pattern]:
    patterns = []
    for token in re.findall(r"(?<!\w)\d{1,2}/\d{1,2}(?!\w|/\d)", normalized):
        day, month = token.split("/")
        patterns.append(re.compile(r"(?<!\d)" + day + r"\s*/\s*" + month + r"(?!\d|/\d)"))
    return patterns


def passage_identifier_patterns(query: str) -> list[re.Pattern]:
    """Datas curtas (DD/MM) e horários (HH:MM) devem ocorrer no próprio trecho."""
    normalized = folded(query)
    return _short_date_patterns(normalized) + _clock_patterns(normalized)


def identifier_patterns(query: str) -> list[re.Pattern]:
    """Códigos e números explícitos devem existir na fonte; semântica confunde números."""
    normalized = folded(query)
    codes = re.findall(r"\b[a-z]{2,}(?=[a-z0-9_/-]*\d)[a-z0-9]*(?:[-_/][a-z0-9]+)*\b", normalized)
    patterns = [
        re.compile(r"(?<!\w)" + r"[\s_/.-]*".join(re.findall(r"[a-z]+|\d+", code)) + r"(?!\w)")
        for code in codes
    ]
    patterns.extend(_clock_patterns(normalized))
    for token in re.findall(r"(?<!\w)\d+(?:[./-]\d+)+(?!\w)", normalized):
        parts = re.findall(r"\d+", token)
        digits = "".join(parts)
        if len(digits) < 4 and not ("/" in token and len(digits) >= 3):
            continue
        if len(parts) == 2 and len(parts[1]) == 3 and "." in token:
            patterns.append(_thousand_grouped_pattern(digits))
        else:
            patterns.append(re.compile(r"(?<!\d)" + r"[\s./-]*".join(parts) + r"(?!\d)"))
    for number in re.findall(r"(?<![\w./:-])\d{3,}(?![\w./:-])", normalized):
        patterns.append(
            _thousand_grouped_pattern(number)
            if len(number) >= 4
            else re.compile(r"(?<!\d)" + number + r"(?!\d)")
        )
    return patterns


def matches_identifiers(chunk: dict, patterns: list[re.Pattern]) -> bool:
    source = folded(
        "\n".join(chunk.get(key, "") for key in ("source_text", "filename", "context_text", "text"))
    )
    return all(pattern.search(source) for pattern in patterns)


def matches_passage_identifiers(chunk: dict, patterns: list[re.Pattern]) -> bool:
    passage = folded(f"{chunk.get('context_text', '')}\n{chunk['text']}")
    return all(pattern.search(passage) for pattern in patterns)


class SearchCorpus:
    """Estrutura reutilizável em memória para evitar reprocessamento por consulta."""

    def __init__(self, chunks: list[SearchChunk]):
        self.chunks = chunks
        self.vocabulary = library_vocabulary(chunks)
        self.folded_sources = tuple(
            folded(
                "\n".join(
                    chunk.get(key, "")
                    for key in ("source_text", "filename", "context_text", "text")
                )
            )
            for chunk in chunks
        )
        self.folded_passages = tuple(
            folded(f"{chunk.get('context_text', '')}\n{chunk['text']}") for chunk in chunks
        )
        self.exclusion_tokens = tuple(
            frozenset(lexical_tokens(f"{chunk.get('context_text', '')} {chunk['text']}"))
            for chunk in chunks
        )
        self.anchor_tokens = tuple(
            frozenset(
                lexical_tokens(
                    f"{chunk.get('context_text', '')} {chunk['text']} "
                    f"{chunk.get('source_text', '')}"
                )
            )
            for chunk in chunks
        )
        self.text_tokens = tuple(frozenset(lexical_tokens(chunk["text"])) for chunk in chunks)
        self._lock = threading.Lock()
        self._embedding_matrix: np.ndarray | None = None
        self._tfidf_ready = False
        self._tfidf_index: tuple | None = None

    def _get_embedding_matrix(self) -> np.ndarray:
        with self._lock:
            if self._embedding_matrix is None:
                try:
                    self._embedding_matrix = validate_embeddings(
                        [item["embedding"] for item in self.chunks], len(self.chunks)
                    )
                except (TypeError, ValueError) as exc:
                    raise ModelOutputError() from exc
            return self._embedding_matrix

    def _get_tfidf_index(self):
        with self._lock:
            if not self._tfidf_ready:
                texts = [item["text"] for item in self.chunks]
                if texts:
                    vectorizer = TfidfVectorizer(
                        tokenizer=lexical_tokens,
                        token_pattern=None,
                        lowercase=False,
                        ngram_range=(1, 2),
                        sublinear_tf=True,
                    )
                    try:
                        doc_matrix = vectorizer.fit_transform(texts)
                    except ValueError:
                        self._tfidf_index = None
                    else:
                        self._tfidf_index = (
                            doc_matrix,
                            vectorizer.build_analyzer(),
                            vectorizer.vocabulary_,
                            vectorizer.idf_,
                            math.log(1 + len(texts)) + 1.0,
                        )
                self._tfidf_ready = True
            return self._tfidf_index

    def filter_indices(
        self,
        excluded_terms: list[str],
        identifiers: list[re.Pattern],
        passage_identifiers: list[re.Pattern] | None = None,
    ) -> list[int]:
        indices = list(range(len(self.chunks)))
        for excluded in excluded_terms:
            excluded_tokens = set(lexical_tokens(excluded))
            excluded_identifiers = identifier_patterns(excluded)
            if excluded_tokens:
                indices = [
                    index
                    for index in indices
                    if not excluded_tokens.issubset(self.exclusion_tokens[index])
                    and not (
                        excluded_identifiers
                        and all(
                            pattern.search(self.folded_sources[index])
                            for pattern in excluded_identifiers
                        )
                    )
                ]
        if identifiers:
            indices = [
                index
                for index in indices
                if all(pattern.search(self.folded_sources[index]) for pattern in identifiers)
            ]
        if passage_identifiers:
            indices = [
                index
                for index in indices
                if all(
                    pattern.search(self.folded_passages[index]) for pattern in passage_identifiers
                )
            ]
        return indices

    def score_semantic(
        self, query: str, models: ModelProvider, indices: list[int] | None = None
    ) -> np.ndarray:
        count = len(self.chunks) if indices is None else len(indices)
        if count == 0 or not lexical_tokens(query):
            return np.zeros(count)
        matrix = self._get_embedding_matrix()
        vector = validate_embeddings(models.embed([query]), 1)[0]
        if matrix.shape[1] != len(vector):
            raise ModelOutputError()
        subset = matrix if indices is None else matrix[indices]
        return np.clip(subset @ vector, -1, 1)

    def score_tfidf(
        self, query: str, models: ModelProvider, indices: list[int] | None = None
    ) -> np.ndarray:
        if indices is not None:
            return score_chunks([self.chunks[index] for index in indices], query, "tfidf", models)
        if not self.chunks or not lexical_tokens(query):
            return np.zeros(len(self.chunks))
        index = self._get_tfidf_index()
        if index is None:
            return np.zeros(len(self.chunks))
        doc_matrix, analyzer, vocab, idf, oov_idf = index
        counts = Counter(analyzer(query))
        if not counts:
            return np.zeros(len(self.chunks))
        col_indices, values = [], []
        norm_sq = 0.0
        for term, tf in counts.items():
            sub_tf = 1.0 + math.log(tf)
            col = vocab.get(term)
            if col is not None:
                weight = sub_tf * float(idf[col])
                col_indices.append(col)
                values.append(weight)
                norm_sq += weight * weight
            else:
                weight = sub_tf * oov_idf
                norm_sq += weight * weight
        if not col_indices or norm_sq == 0.0:
            return np.zeros(len(self.chunks))
        query_vector = np.asarray(values, dtype=np.float64) / math.sqrt(norm_sq)
        return np.asarray(doc_matrix[:, col_indices] @ query_vector).ravel()


def search_policy() -> dict:
    defaults = {
        "semantic": {
            "min_score": 0.2,
            "relative_ratio": 0.85,
            "min_relevance": -3.25,
            "fallback_min_relevance": -8.0,
            "min_unanchored_score": 0.5,
        },
        "tfidf": {
            "min_score": 0.02,
            "relative_ratio": 0.6,
            "min_relevance": -2.25,
            "lexical_fallback_min_relevance": -8.5,
        },
        "hybrid": {
            "rank_constant": 60,
            "relative_ratio": 0.6,
            "min_relevance": -2.25,
            "relevance_bonus": 0.002,
            "fallback_min_relevance": -8.0,
            "lexical_fallback_min_relevance": -8.5,
            "min_semantic_only_relevance": 2.0,
            "origin_head_size": 3,
            "min_unanchored_score": 0.5,
        },
    }
    path = ROOT / "config" / "search.json"
    if path.exists():
        for method, values in json.loads(path.read_text(encoding="utf-8"))["methods"].items():
            defaults[method] = {**defaults.get(method, {}), **values}
    return defaults


def score_chunks(
    chunks: list[SearchChunk], query: str, method: str, models: ModelProvider
) -> np.ndarray:
    if not chunks or not lexical_tokens(query):
        return np.zeros(len(chunks))
    if method == "semantic":
        try:
            matrix = validate_embeddings([item["embedding"] for item in chunks], len(chunks))
        except (TypeError, ValueError) as exc:
            raise ModelOutputError() from exc
        vector = validate_embeddings(models.embed([query]), 1)[0]
        if matrix.shape[1] != len(vector):
            raise ModelOutputError()
        return np.clip(matrix @ vector, -1, 1)
    if method != "tfidf":
        raise ValueError(f"Método de pontuação individual desconhecido: {method}")
    vectorizer = TfidfVectorizer(
        tokenizer=lexical_tokens,
        token_pattern=None,
        lowercase=False,
        ngram_range=(1, 2),
        sublinear_tf=True,
    )
    texts = [item["text"] for item in chunks]
    analyzer = vectorizer.build_analyzer()
    # Termos ausentes também entram no vetor da consulta. Descartá-los faria uma
    # pergunta específica parecer idêntica a uma única palavra genérica conhecida.
    vocabulary = sorted({term for text in [*texts, query] for term in analyzer(text)})
    if not vocabulary:
        return np.zeros(len(chunks))
    vectorizer.set_params(vocabulary=vocabulary)
    matrix = vectorizer.fit_transform(texts)
    return (matrix @ vectorizer.transform([query]).T).toarray().ravel()


def passage_identity(chunk: dict) -> tuple[str, str]:
    return (folded(chunk.get("context_text", "")), folded(chunk["text"]).strip())


def retrieve_candidates(chunks: list[dict], query: str, method: str, models, policy: dict):
    scores = score_chunks(chunks, query, method, models)
    candidates, seen = [], set()
    for index in np.argsort(-scores, kind="stable"):
        score = float(scores[index])
        if score <= 0 or score < policy[method]["min_score"]:
            break
        chunk = chunks[int(index)]
        identity = passage_identity(chunk)
        if identity in seen:
            continue
        seen.add(identity)
        candidates.append({**chunk, "score": score})
        if len(candidates) == CANDIDATE_LIMIT:
            break
    return candidates


def hybrid_candidates(chunks: list[dict], query: str, models, policy: dict) -> list[dict]:
    """RRF com pesos iguais: cada lista contribui 1/(constante + posição).

    A união conserva paráfrases sem palavras em comum. A fusão mantém o texto,
    os intervalos e as caixas de uma passagem; nunca agrupa destaques diferentes.
    """
    fused, origin_heads = {}, set()
    constant = policy["hybrid"]["rank_constant"]
    for method in ("semantic", "tfidf"):
        candidates = retrieve_candidates(chunks, query, method, models, policy)
        for position, chunk in enumerate(candidates, 1):
            identity = passage_identity(chunk)
            if position <= policy["hybrid"]["origin_head_size"]:
                origin_heads.add(identity)
            if identity not in fused:
                fused[identity] = {
                    **chunk,
                    "score": 0.0,
                    "semantic_score": 0.0,
                    "tfidf_score": 0.0,
                }
            fused[identity]["score"] += 1 / (constant + position)
            fused[identity][f"{method}_score"] = chunk["score"]
    # RRF favorece concordância. Reservar os três primeiros de cada origem evita
    # perder uma paráfrase forte que só o NLP encontrou antes de verificá-la.
    ordered = sorted(fused.values(), key=lambda item: item["score"], reverse=True)
    chosen = [item for item in ordered if passage_identity(item) in origin_heads]
    remaining = CANDIDATE_LIMIT - len(chosen)
    chosen.extend(
        [item for item in ordered if passage_identity(item) not in origin_heads][:remaining]
    )
    return sorted(chosen, key=lambda item: item["score"], reverse=True)


def _retrieve_corpus_candidates(
    corpus: SearchCorpus,
    query: str,
    method: str,
    models: ModelProvider,
    policy: dict,
    indices: list[int] | None = None,
) -> list[tuple[int, dict]]:
    scores = (
        corpus.score_semantic(query, models, indices)
        if method == "semantic"
        else corpus.score_tfidf(query, models, indices)
    )
    candidates, seen = [], set()
    for pos in np.argsort(-scores, kind="stable"):
        score = float(scores[pos])
        if score <= 0 or score < policy[method]["min_score"]:
            break
        chunk_index = int(pos) if indices is None else indices[int(pos)]
        chunk = corpus.chunks[chunk_index]
        identity = passage_identity(chunk)
        if identity in seen:
            continue
        seen.add(identity)
        candidates.append((chunk_index, {**chunk, "score": score}))
        if len(candidates) == CANDIDATE_LIMIT:
            break
    return candidates


def _hybrid_corpus_candidates(
    corpus: SearchCorpus,
    query: str,
    models: ModelProvider,
    policy: dict,
    indices: list[int] | None = None,
) -> list[tuple[int, dict]]:
    fused: dict[tuple[str, str], tuple[int, dict]] = {}
    origin_heads = set()
    constant = policy["hybrid"]["rank_constant"]
    for method in ("semantic", "tfidf"):
        candidates = _retrieve_corpus_candidates(corpus, query, method, models, policy, indices)
        for position, (chunk_index, chunk) in enumerate(candidates, 1):
            identity = passage_identity(chunk)
            if position <= policy["hybrid"]["origin_head_size"]:
                origin_heads.add(identity)
            if identity not in fused:
                fused[identity] = (
                    chunk_index,
                    {
                        **chunk,
                        "score": 0.0,
                        "semantic_score": 0.0,
                        "tfidf_score": 0.0,
                    },
                )
            fused[identity][1]["score"] += 1 / (constant + position)
            fused[identity][1][f"{method}_score"] = chunk["score"]
    ordered = sorted(fused.values(), key=lambda pair: pair[1]["score"], reverse=True)
    chosen = [pair for pair in ordered if passage_identity(pair[1]) in origin_heads]
    remaining = CANDIDATE_LIMIT - len(chosen)
    chosen.extend(
        [pair for pair in ordered if passage_identity(pair[1]) not in origin_heads][:remaining]
    )
    return sorted(chosen, key=lambda pair: pair[1]["score"], reverse=True)


def _is_complete_lexical_match(
    chunk: dict,
    method: str,
    query_tokens: set[str],
    text_tokens: frozenset[str] | set[str],
) -> bool:
    if not query_tokens or not query_tokens.issubset(text_tokens):
        return False
    if method == "hybrid":
        return chunk.get("tfidf_score", 0) > 0
    if method == "tfidf":
        return chunk.get("score", 0) > 0
    return False


def candidate_is_relevant(
    chunk,
    value,
    method,
    policy,
    query_tokens,
    *,
    anchor_tokens: frozenset[str] | set[str] | None = None,
    text_tokens: frozenset[str] | set[str] | None = None,
):
    selected = policy[method]
    semantic = chunk.get("semantic_score", 0) if method == "hybrid" else chunk["score"]
    if anchor_tokens is None:
        anchor_tokens = set(
            lexical_tokens(
                f"{chunk.get('context_text', '')} {chunk['text']} {chunk.get('source_text', '')}"
            )
        )
    anchored = bool(query_tokens & anchor_tokens)
    if method == "hybrid":
        # Concordar nas posições não torna um texto relevante. Candidatos sem
        # evidência semântica precisam passar pelo critério lexical ou ter logit positivo.
        verified = value >= selected["min_relevance"] and (
            semantic >= 0.4
            or value >= 0
            or chunk["tfidf_score"] > 0
            and value >= policy["tfidf"]["min_relevance"]
        )
    else:
        verified = value >= selected["min_relevance"] and (
            method != "semantic" or semantic >= 0.4 or value >= 0
        )
    if method in ("hybrid", "semantic") and not anchored and value < 0:
        verified = verified and semantic >= selected["min_unanchored_score"]
    # Mesma recuperação de paráfrases do NLP: o verificador também pode errar.
    if text_tokens is None:
        text_tokens = set(lexical_tokens(chunk["text"]))
    strong_agreement = (
        method in ("semantic", "hybrid")
        and value >= selected["fallback_min_relevance"]
        and semantic >= 0.6
        and bool(query_tokens & text_tokens)
    )
    complete_lexical = _is_complete_lexical_match(chunk, method, query_tokens, text_tokens) and (
        value >= selected.get("lexical_fallback_min_relevance", -8.5)
    )
    return verified or strong_agreement or complete_lexical


def ranking_score(item, method, selected):
    if method == "semantic":
        return float(item["score"] + 0.02 * np.clip(item["relevance_score"], -4, 4))
    if method == "hybrid":
        # Um sinal positivo pode promover a frase que responde à consulta em vez
        # de um título genérico. O ajuste limitado conserva o sinal da fusão.
        return float(
            item["score"] + selected["relevance_bonus"] * np.clip(item["relevance_score"], 0, 4)
        )
    return item["score"]


def _filter_chunks(
    chunks: list[SearchChunk],
    excluded_terms: list[str],
    identifiers: list[re.Pattern],
    passage_identifiers: list[re.Pattern] | None = None,
) -> list[SearchChunk]:
    for excluded in excluded_terms:
        excluded_tokens = set(lexical_tokens(excluded))
        excluded_identifiers = identifier_patterns(excluded)
        if excluded_tokens:
            chunks = [
                chunk
                for chunk in chunks
                if not excluded_tokens.issubset(
                    lexical_tokens(f"{chunk.get('context_text', '')} {chunk['text']}")
                )
                and not (excluded_identifiers and matches_identifiers(chunk, excluded_identifiers))
            ]
    if identifiers:
        chunks = [chunk for chunk in chunks if matches_identifiers(chunk, identifiers)]
    if passage_identifiers:
        chunks = [
            chunk for chunk in chunks if matches_passage_identifiers(chunk, passage_identifiers)
        ]
    return chunks


def _verify_candidates(
    candidates: list[SearchChunk],
    query: str,
    method: str,
    models: ModelProvider,
    policy: dict,
    query_tokens: set[str],
    *,
    corpus: SearchCorpus | None = None,
    candidate_indices: list[int] | None = None,
) -> list[SearchChunk]:
    relevance = validate_relevance(
        models.rerank(
            query,
            [
                f"{chunk.get('context_text', '')} — {chunk['text']}".strip(" —")
                for chunk in candidates
            ],
        ),
        len(candidates),
    )
    accepted = []
    for position, (chunk, value) in enumerate(zip(candidates, relevance, strict=True)):
        score = float(value)
        chunk_index = (
            candidate_indices[position]
            if corpus is not None and candidate_indices is not None
            else None
        )
        anchor_tokens = (
            corpus.anchor_tokens[chunk_index]
            if chunk_index is not None
            else set(
                lexical_tokens(
                    f"{chunk.get('context_text', '')} {chunk['text']} "
                    f"{chunk.get('source_text', '')}"
                )
            )
        )
        text_tokens = (
            corpus.text_tokens[chunk_index]
            if chunk_index is not None
            else set(lexical_tokens(chunk["text"]))
        )
        if candidate_is_relevant(
            chunk,
            score,
            method,
            policy,
            query_tokens,
            anchor_tokens=anchor_tokens,
            text_tokens=text_tokens,
        ):
            accepted.append(
                {
                    **chunk,
                    "relevance_score": score,
                    "_full_lexical": _is_complete_lexical_match(
                        chunk, method, query_tokens, text_tokens
                    ),
                }
            )
    return accepted


def _filter_hybrid_neighbors(accepted: list[SearchChunk], policy: dict) -> list[SearchChunk]:
    if accepted:
        has_full_lexical = any(item.get("_full_lexical") for item in accepted)
        min_semantic_only = policy["hybrid"].get("min_semantic_only_relevance", 2.0)
        semantic_floor = (
            max(item["semantic_score"] for item in accepted) * policy["semantic"]["relative_ratio"]
        )
        lexical_floor = (
            max(item["tfidf_score"] for item in accepted) * policy["tfidf"]["relative_ratio"]
        )
        # RRF aproxima pontuações de vizinhos distantes. Os cortes de cada origem
        # evitam ampliar a lista com um tema apenas próximo do melhor resultado.
        accepted = [
            item
            for item in accepted
            if not (
                has_full_lexical
                and item["tfidf_score"] == 0
                and item["relevance_score"] < min_semantic_only
            )
            and (
                item["relevance_score"] >= 0
                or item.get("_full_lexical", False)
                or item["semantic_score"] > 0
                and item["semantic_score"] >= semantic_floor
                or (
                    item["tfidf_score"] > 0
                    and item["tfidf_score"] >= lexical_floor
                    and item["relevance_score"] >= policy["tfidf"]["min_relevance"]
                )
            )
        ]
    return accepted


def _finish_ranking(
    accepted: list[SearchChunk], method: str, selected: dict, top_k: int
) -> list[dict]:
    # NLP combina cosseno com um ajuste limitado da avaliação conjunta. TF-IDF
    # mantém a ordem lexical; o verificador rejeita correspondências fora do assunto.
    accepted.sort(
        key=(
            (lambda item: (ranking_score(item, method, selected), item["score"]))
            if method == "tfidf"
            else (
                lambda item: (
                    ranking_score(item, method, selected),
                    item.get("_full_lexical", False),
                    item["relevance_score"],
                    item["score"],
                )
            )
        ),
        reverse=True,
    )
    if accepted:
        floor = accepted[0]["score"] * selected["relative_ratio"]
        accepted = [
            item
            for item in accepted
            if item["score"] >= floor
            or (method in ("semantic", "hybrid") and item["relevance_score"] >= 0)
            or (method in ("hybrid", "tfidf") and item.get("_full_lexical", False))
        ]
    if method == "hybrid":
        accepted = [
            {**item, "rrf_score": item["score"], "score": ranking_score(item, method, selected)}
            for item in accepted
        ]
    hidden_keys = {"embedding", "source_text", "_full_lexical"}
    return [
        {key: value for key, value in chunk.items() if key not in hidden_keys}
        for chunk in accepted[:top_k]
    ]


def rank_chunks(
    chunks: list[SearchChunk],
    query: str,
    method: str,
    models: ModelProvider,
    top_k: int,
    *,
    policy: dict | None = None,
    interpretation: QueryInterpretation | None = None,
    corpus: SearchCorpus | None = None,
) -> list[dict]:
    use_corpus = corpus is not None and chunks is corpus.chunks
    interpretation = interpretation or interpret_query(
        chunks, query, vocabulary=corpus.vocabulary if use_corpus else None
    )
    query = interpretation.query
    query_tokens = set(lexical_tokens(query))
    if not chunks or not query_tokens:
        return []
    policy = policy or search_policy()
    identifiers = identifier_patterns(query)
    passage_identifiers = passage_identifier_patterns(query)
    selected = policy[method]
    if use_corpus:
        active_indices: list[int] | None = None
        if interpretation.excluded_terms or identifiers or passage_identifiers:
            filtered_indices = corpus.filter_indices(
                interpretation.excluded_terms, identifiers, passage_identifiers
            )
            if not filtered_indices:
                return []
            if len(filtered_indices) < len(corpus.chunks):
                active_indices = filtered_indices
        pairs = (
            _hybrid_corpus_candidates(corpus, query, models, policy, active_indices)
            if method == "hybrid"
            else _retrieve_corpus_candidates(corpus, query, method, models, policy, active_indices)
        )
        if not pairs:
            return []
        candidate_indices = [pair[0] for pair in pairs]
        candidates = [pair[1] for pair in pairs]
        accepted = _verify_candidates(
            candidates,
            query,
            method,
            models,
            policy,
            query_tokens,
            corpus=corpus,
            candidate_indices=candidate_indices,
        )
    else:
        chunks = _filter_chunks(
            chunks, interpretation.excluded_terms, identifiers, passage_identifiers
        )
        if (identifiers or passage_identifiers) and not chunks:
            return []
        candidates = (
            hybrid_candidates(chunks, query, models, policy)
            if method == "hybrid"
            else retrieve_candidates(chunks, query, method, models, policy)
        )
        if not candidates:
            return []
        accepted = _verify_candidates(candidates, query, method, models, policy, query_tokens)
    if method == "hybrid":
        accepted = _filter_hybrid_neighbors(accepted, policy)
    return _finish_ranking(accepted, method, selected, top_k)
