"""Entrada validada → páginas RGB → pré-processamento opcional → blocos OCR."""

import ctypes
import io
import math
import threading
import unicodedata
import warnings
from contextlib import closing
from pathlib import Path

import cv2
import numpy as np
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from PIL import Image, ImageOps, UnidentifiedImageError

from doclens.config import Settings
from doclens.errors import DocumentError

# PDFium exige serialização de todas as chamadas, inclusive entre serviços distintos.
PDF_LOCK = threading.Lock()
NATIVE_TEXT_MIN_ALNUM_WITH_RASTER = 50


def _order_blocks(raw: list[tuple[list[list[float]], str, float]]) -> list[dict]:
    # Letras e caixas da mesma linha podem começar em alturas diferentes. Ordenar somente
    # por y inverteria fragmentos de uma linha. Primeiro agrupamos pelo centro vertical.
    def center(item):
        return float(np.mean([point[1] for point in item[0]]))

    def height(item):
        return max(point[1] for point in item[0]) - min(point[1] for point in item[0])

    rows = []
    for item in sorted(raw, key=center):
        if rows and abs(center(item) - np.mean([center(part) for part in rows[-1]])) <= (
            0.55 * max(height(item), np.median([height(part) for part in rows[-1]]))
        ):
            rows[-1].append(item)
        else:
            rows.append([item])
    ordered = [item for row in rows for item in sorted(row, key=lambda x: min(p[0] for p in x[0]))]
    return [
        {
            "id": index,
            "text": text.strip(),
            "confidence": float(confidence),
            "box": [[float(x), float(y)] for x, y in box],
        }
        for index, (box, text, confidence) in enumerate(ordered)
        if text.strip()
    ]


def _has_full_page_raster(page, page_width: float, page_height: float) -> bool:
    if not hasattr(page, "get_objects") or page_width <= 0 or page_height <= 0:
        return False
    page_area = page_width * page_height
    try:
        for obj in page.get_objects():
            if getattr(obj, "type", None) != pdfium_c.FPDF_PAGEOBJ_IMAGE:
                continue
            left, bottom, right, top = obj.get_bounds()
            area = max(0.0, float(right) - float(left)) * max(0.0, float(top) - float(bottom))
            if area >= 0.5 * page_area:
                return True
    except Exception:
        return False
    return False


def _pdf_rect_to_box(
    page, bitmap_width: int, bitmap_height: int, rect: tuple[float, float, float, float]
) -> list[list[float]]:
    left, bottom, right, top = rect
    dx, dy = ctypes.c_int(), ctypes.c_int()
    corners = ((left, top), (right, top), (right, bottom), (left, bottom))
    points = []
    for x, y in corners:
        pdfium_c.FPDF_PageToDevice(
            page.raw, 0, 0, bitmap_width, bitmap_height, 0, x, y, ctypes.byref(dx), ctypes.byref(dy)
        )
        px = float(min(max(dx.value, 0), bitmap_width))
        py = float(min(max(dy.value, 0), bitmap_height))
        points.append([px, py])
    return points


def _extract_pdf_blocks(
    page, page_width: float, page_height: float, bitmap_width: int, bitmap_height: int
) -> list[dict] | None:
    if not hasattr(page, "get_textpage"):
        return None
    with closing(page.get_textpage()) as textpage:
        char_count = textpage.count_chars()
        if char_count <= 0:
            return None
        rect_buf = pdfium_c.FS_RECTF()
        raw_fragments: list[tuple[tuple[float, float, float, float], str]] = []
        chars: list[str] = []
        frag_box: list[float] | None = None
        prev_box: tuple[float, float, float, float] | None = None

        def flush():
            nonlocal chars, frag_box, prev_box
            text = "".join(chars).strip()
            if text and frag_box is not None:
                left, bottom, right, top = frag_box
                if right > left and top > bottom:
                    raw_fragments.append(((left, bottom, right, top), text))
            chars = []
            frag_box = None
            prev_box = None

        index = 0
        while index < char_count:
            code = pdfium_c.FPDFText_GetUnicode(textpage.raw, index)
            box_index = index
            if 0xD800 <= code <= 0xDBFF and index + 1 < char_count:
                low = pdfium_c.FPDFText_GetUnicode(textpage.raw, index + 1)
                if 0xDC00 <= low <= 0xDFFF:
                    ch = chr(0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00))
                    index += 2
                else:
                    index += 1
                    continue
            elif 0xD800 <= code <= 0xDFFF or code in (0, 0xFFFE, 0xFFFF):
                index += 1
                continue
            else:
                ch = "-" if code == 0x0002 else chr(code)
                index += 1

            if ch in ("\r", "\n"):
                flush()
                continue
            if ch == "\t" or ch == " " or unicodedata.category(ch) == "Zs":
                if chars and chars[-1] != " ":
                    chars.append(" ")
                continue
            if unicodedata.category(ch) in ("Cc", "Cf"):
                continue

            ok = pdfium_c.FPDFText_GetLooseCharBox(textpage.raw, box_index, rect_buf)
            left = float(rect_buf.left)
            bottom = float(rect_buf.bottom)
            right = float(rect_buf.right)
            top = float(rect_buf.top)
            has_box = (
                bool(ok)
                and all(math.isfinite(v) for v in (left, bottom, right, top))
                and (right > left or top > bottom)
            )
            if has_box:
                if left > right:
                    left, right = right, left
                if bottom > top:
                    bottom, top = top, bottom
                if prev_box is not None:
                    pl, pb, pr, pt = prev_box
                    h = max(1.0, top - bottom, pt - pb)
                    cy = 0.5 * (top + bottom)
                    pcy = 0.5 * (pt + pb)
                    if abs(cy - pcy) > 0.55 * h or left < pl - 0.5 * h or left - pr > 3.0 * h:
                        flush()
                if frag_box is None:
                    frag_box = [left, bottom, right, top]
                else:
                    frag_box[0] = min(frag_box[0], left)
                    frag_box[1] = min(frag_box[1], bottom)
                    frag_box[2] = max(frag_box[2], right)
                    frag_box[3] = max(frag_box[3], top)
                prev_box = (left, bottom, right, top)
            chars.append(ch)
        flush()

    if not raw_fragments:
        return None
    alnum = sum(c.isalnum() for _, text in raw_fragments for c in text)
    if alnum == 0:
        return None
    if alnum < NATIVE_TEXT_MIN_ALNUM_WITH_RASTER and _has_full_page_raster(
        page, page_width, page_height
    ):
        return None
    items = [
        (_pdf_rect_to_box(page, bitmap_width, bitmap_height, rect), text, 1.0)
        for rect, text in raw_fragments
    ]
    return _order_blocks(items) or None


def load_pages(
    content: bytes, filename: str, settings: Settings, *, include_blocks: bool = False
) -> list:
    extension = Path(filename).suffix.lower()
    if not content:
        raise DocumentError("O arquivo está vazio.")
    if len(content) > settings.max_bytes:
        raise DocumentError("O arquivo excede o limite de 10 MB.", 413)
    if extension not in {".png", ".jpg", ".jpeg", ".pdf"}:
        raise DocumentError("Envie um arquivo PNG, JPEG ou PDF.", 415)

    if extension == ".pdf":
        if not content.lstrip().startswith(b"%PDF-"):
            raise DocumentError("O conteúdo do arquivo não é um PDF válido.")
        try:
            with PDF_LOCK, pdfium.PdfDocument(content) as document:
                if not 1 <= len(document) <= settings.max_pages:
                    raise DocumentError("O PDF deve ter entre uma e cinco páginas.")
                pages = []
                for index in range(len(document)):
                    with closing(document[index]) as page:
                        width, height = page.get_size()
                        if not (
                            math.isfinite(width)
                            and math.isfinite(height)
                            and width > 0
                            and height > 0
                        ):
                            raise DocumentError("O PDF contém uma página com dimensões inválidas.")
                        scale = min(200 / 72, settings.max_side / max(width, height))
                        with closing(page.render(scale=scale)) as bitmap:
                            image = np.array(bitmap.to_pil().convert("RGB"))
                        if include_blocks:
                            native_blocks = _extract_pdf_blocks(
                                page, width, height, image.shape[1], image.shape[0]
                            )
                            pages.append((image, native_blocks))
                        else:
                            pages.append(image)
                return pages
        except pdfium.PdfiumError as exc:
            raise DocumentError(
                "Não foi possível ler o PDF. Verifique se está corrompido ou protegido por senha."
            ) from exc

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(content), formats=["PNG", "JPEG"]) as image:
                expected = "PNG" if extension == ".png" else "JPEG"
                if image.format != expected:
                    raise DocumentError("A extensão não corresponde ao conteúdo da imagem.")
                if image.width * image.height > settings.max_pixels:
                    raise DocumentError("A imagem excede o limite de 25 megapixels.", 413)
                if getattr(image, "n_frames", 1) > 1:
                    raise DocumentError("Imagens animadas não são aceitas. Envie um PNG estático.")
                image = ImageOps.exif_transpose(image)
                if "A" in image.getbands() or "transparency" in image.info:
                    rgba = image.convert("RGBA")
                    image = Image.alpha_composite(
                        Image.new("RGBA", rgba.size, "white"), rgba
                    ).convert("RGB")
                else:
                    image = image.convert("RGB")
                image.thumbnail((settings.max_side, settings.max_side))
                rgb = np.array(image)
                return [(rgb, None)] if include_blocks else [rgb]
    except (
        UnidentifiedImageError,
        OSError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as exc:
        raise DocumentError(
            "Não foi possível ler a imagem. Verifique se o arquivo é válido."
        ) from exc


def preprocess_image(image: np.ndarray) -> np.ndarray:
    """Contraste local e deskew por linhas. A prévia usa ESTE espaço de coordenadas."""
    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
    enhanced = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    edges = cv2.Canny(enhanced, 50, 150)
    lines = cv2.HoughLinesP(
        edges,
        1,
        np.pi / 180,
        threshold=80,
        minLineLength=max(50, image.shape[1] // 8),
        maxLineGap=20,
    )
    angles = []
    if lines is not None:
        for x1, y1, x2, y2 in lines[:, 0]:
            angle = float(np.degrees(np.arctan2(y2 - y1, x2 - x1)))
            if abs(angle) <= 10:
                angles.append(angle)
    angle = float(np.median(angles)) if angles else 0
    if abs(angle) >= 0.3:
        height, width = gray.shape
        matrix = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1)
        enhanced = cv2.warpAffine(
            enhanced,
            matrix,
            (width, height),
            flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=255,
        )
    return cv2.cvtColor(enhanced, cv2.COLOR_GRAY2RGB)


def recognize(image: np.ndarray, reader) -> list[dict]:
    raw = reader.readtext(image, detail=1, paragraph=False, workers=0, batch_size=1)
    return _order_blocks(raw)
