"""Passagens curtas, com intervalos de caracteres rastreáveis até o OCR."""

import re
import uuid

import numpy as np

from doclens.contracts import Box, ModelProvider, OCRBlock, Passage, Span
from doclens.query import folded

INDEX_VERSION = "sentences-spans-context-v5"
ABBREVIATIONS = {
    "sr",
    "sra",
    "dr",
    "dra",
    "prof",
    "profa",
    "art",
    "av",
    "ex",
    "pag",
    "estr",
    "rod",
    "al",
    "tv",
    "pca",
    "inc",
    "par",
    "cl",
    "fl",
    "fls",
    "proc",
    "doc",
    "docs",
    "ref",
    "obs",
    "tel",
    "cel",
    "cep",
    "cpf",
    "rg",
    "cnpj",
    "prob",
    "est",
    "ling",
    "proj",
    "eng",
    "adm",
    "lab",
    "dep",
    "coord",
    "sec",
    "min",
    "max",
    "aprox",
    "no",
    "num",
}
CLAUSE_PREFIX_RE = re.compile(
    r"^\s*(?:(?:cl[aá]usula|artigo|art|item|se[cç][aã]o|par[aá]grafo|cap[ií]tulo|anexo)\s+)?"
    r"(?:\d+[º°ª]?|[ivxlcdm]+|[a-z])\s*$",
    re.IGNORECASE,
)


def _visual_rows(blocks: list[dict]) -> list[list[dict]]:
    rows: list[list[dict]] = []
    for block in blocks:
        if not block["text"].strip():
            continue
        box = block.get("box")
        if not box:
            rows.append([block])
            continue
        cy = float(np.mean([point[1] for point in box]))
        height = max(point[1] for point in box) - min(point[1] for point in box)
        if rows and rows[-1][0].get("box"):
            prev_cy = float(
                np.mean([np.mean([point[1] for point in part["box"]]) for part in rows[-1]])
            )
            prev_height = float(
                np.median(
                    [
                        max(point[1] for point in part["box"])
                        - min(point[1] for point in part["box"])
                        for part in rows[-1]
                    ]
                )
            )
            if abs(cy - prev_cy) <= 0.55 * max(height, prev_height):
                rows[-1].append(block)
                continue
        rows.append([block])
    return rows


def _is_tabular_row(row: list[dict]) -> bool:
    if len(row) < 2 or not all(block.get("box") for block in row):
        return False
    ordered = sorted(row, key=lambda block: min(point[0] for point in block["box"]))
    height = float(
        np.median(
            [
                max(point[1] for point in block["box"]) - min(point[1] for point in block["box"])
                for block in ordered
            ]
        )
    )
    return any(
        min(point[0] for point in right["box"]) - max(point[0] for point in left["box"])
        > max(1.0, height) * 2.0
        for left, right in zip(ordered, ordered[1:], strict=False)
    )


def _paragraphs(blocks: list[dict]) -> list[list[dict]]:
    groups: list[list[dict]] = []
    heights = [
        max(p[1] for p in b["box"]) - min(p[1] for p in b["box"]) for b in blocks if b.get("box")
    ]
    typical_height = float(np.median(heights)) if heights else 1.0
    bottom = None
    prev_tabular = False
    for row in _visual_rows(blocks):
        tabular = _is_tabular_row(row)
        has_box = all(block.get("box") for block in row)
        # Sem geometria ou em linhas tabulares, cada linha forma um grupo próprio.
        new_group = not groups or bottom is None or not has_box or tabular or prev_tabular
        if has_box and bottom is not None and not new_group:
            top = min(min(p[1] for p in block["box"]) for block in row)
            new_group = top - bottom > typical_height * 0.55
        if new_group:
            groups.append([])
        groups[-1].extend(row)
        if has_box:
            row_bottom = max(max(p[1] for p in block["box"]) for block in row)
            bottom = max(row_bottom, bottom if not new_group else 0)
        else:
            bottom = None
        prev_tabular = tabular
    return groups


def sentence_ranges(text: str) -> list[tuple[int, int]]:
    """Pontuação final, preservando abreviações, prefixos estruturais e decimais."""
    start, ranges = 0, []
    for match in re.finditer(r"([.!?]+)[\"'”’»)\]]*(?=\s+\S|\s*$)", text):
        prefix = text[: match.start()]
        current = text[start : match.start()]
        last_word = re.search(r"([\w]+)$", prefix)
        if match[1] == ".":
            if last_word and folded(last_word[1]) in ABBREVIATIONS:
                continue
            if CLAUSE_PREFIX_RE.match(current) and match.end() < len(text):
                continue
        ranges.append((start, match.end()))
        start = match.end()
    if start < len(text):
        ranges.append((start, len(text)))
    return [
        (a + len(text[a:b]) - len(text[a:b].lstrip()), b - len(text[a:b]) + len(text[a:b].rstrip()))
        for a, b in ranges
        if text[a:b].strip()
    ]


def _bounded_ranges(text: str, start: int, end: int, models):
    """Divide apenas frases excessivas; nunca trunca tokens silenciosamente."""
    current = start
    for word in re.finditer(r"\S+", text[start:end]):
        word_start, word_end = start + word.start(), start + word.end()
        if models.token_length(text[current:word_end]) > models.token_budget:
            if word_start > current:
                yield current, word_start - 1
            current = word_start
            while models.token_length(text[current:word_end]) > models.token_budget:
                size = max(1, (word_end - current) // 2)
                while models.token_length(text[current : current + size]) > models.token_budget:
                    size = max(1, size // 2)
                yield current, current + size
                current += size
    if current < end:
        yield current, end


def make_chunks(blocks: list[OCRBlock], models: ModelProvider) -> list[Passage]:
    chunks = []
    paragraphs = _paragraphs(blocks)
    title = next((b["text"] for b in blocks if b.get("role") == "title"), "")
    heights = [
        max(p[1] for p in b["box"]) - min(p[1] for p in b["box"]) for b in blocks if b.get("box")
    ]
    if heights and not title:
        typical = float(np.median(heights))
        mixed_headings = []
        upper_headings = []
        for index, paragraph in enumerate(paragraphs):
            text = " ".join(b["text"] for b in paragraph).strip()
            words = text.split()
            if len(words) > 20 or _is_tabular_row(paragraph):
                break
            p_heights = [
                max(p[1] for p in b["box"]) - min(p[1] for p in b["box"])
                for b in paragraph
                if b.get("box")
            ]
            if not p_heights:
                continue
            med_height = float(np.median(p_heights))
            if med_height >= typical * 1.12 and not text.endswith("."):
                if not text.isupper():
                    mixed_headings.append((med_height, len(words) >= 3, -index, text))
                else:
                    upper_headings.append((med_height, -index, text))
        if mixed_headings and (
            not upper_headings
            or max(mixed_headings)[1]
            or max(mixed_headings)[0] >= max(upper_headings)[0]
        ):
            title = max(mixed_headings)[3]
        elif upper_headings:
            title = max(upper_headings)[2]
        elif mixed_headings:
            title = max(mixed_headings)[3]
    for paragraph in paragraphs:
        text, origins = "", []
        for block in paragraph:
            if text:
                text += " "
            start = len(text)
            text += block["text"]
            origins.append((block, start, len(text)))
        for a, b in sentence_ranges(text):
            for start, end in _bounded_ranges(text, a, b, models):
                spans = [
                    {
                        "block_id": block["id"],
                        "start": max(start, left) - left,
                        "end": min(end, right) - left,
                    }
                    for block, left, right in origins
                    if start < right and end > left
                ]
                chunks.append(
                    {
                        "id": str(uuid.uuid4()),
                        "text": text[start:end].strip(),
                        "block_ids": list(dict.fromkeys(span["block_id"] for span in spans)),
                        "spans": spans,
                        "context_text": title,
                    }
                )
    return chunks


def passage_boxes(
    blocks: list[OCRBlock],
    spans: list[Span],
    *,
    blocks_by_id: dict[int, OCRBlock] | None = None,
) -> list[Box]:
    """Recorta caixas de linha por proporção de caracteres; posição é aproximada."""
    by_id = blocks_by_id if blocks_by_id is not None else {block["id"]: block for block in blocks}
    boxes = []
    for span in spans:
        block = by_id[span["block_id"]]
        if not block.get("box"):
            continue
        box = np.asarray(block["box"], dtype=float)
        length = max(1, len(block["text"]))
        left, right = span["start"] / length, span["end"] / length
        top = box[1] - box[0]
        bottom = box[2] - box[3]
        boxes.append(
            [
                (box[0] + left * top).tolist(),
                (box[0] + right * top).tolist(),
                (box[3] + right * bottom).tolist(),
                (box[3] + left * bottom).tolist(),
            ]
        )
    return boxes
