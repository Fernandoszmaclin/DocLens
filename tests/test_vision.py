import numpy as np
import pytest

from doclens.api import create_app
from doclens.config import Settings
from doclens.service import DocumentService
from doclens.vision import recognize
from tests.support import FakeModels, FakeReader
from tests.support import LocalTestClient as TestClient


def digital_pdf_bytes(pages_spec, width=595, height=842, rotate=0):
    """Gera um PDF-1.4 válido com texto nativo e/ou imagem raster em página inteira."""
    objects: list[bytes] = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj",
        b"",  # placeholder para /Pages
        (
            b"3 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
            b"/Encoding /WinAnsiEncoding >> endobj"
        ),
    ]
    next_id = 4
    page_ids = []
    for spec in pages_spec:
        lines = spec.get("lines", [])
        raster = spec.get("raster", False)
        stream_parts = []
        xobject_entry = b""
        if raster:
            img_id = next_id
            next_id += 1
            raw_pixels = bytes([210, 210, 210] * (10 * 10))
            objects.append(
                f"{img_id} 0 obj << /Type /XObject /Subtype /Image /Width 10 /Height 10 "
                f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Length {len(raw_pixels)} >> "
                f"stream\n".encode("ascii")
                + raw_pixels
                + b"\nendstream endobj"
            )
            xobject_entry = f"/XObject << /Im1 {img_id} 0 R >> ".encode("ascii")
            stream_parts.append(f"q {width} 0 0 {height} 0 0 cm /Im1 Do Q".encode("ascii"))
        if lines:
            stream_parts.append(b"BT")
            for x, y, size, text in lines:
                escaped = (
                    text.encode("cp1252")
                    .replace(b"\\", b"\\\\")
                    .replace(b"(", b"\\(")
                    .replace(b")", b"\\)")
                )
                stream_parts.append(
                    f"/F1 {size} Tf 1 0 0 1 {x} {y} Tm (".encode("ascii") + escaped + b") Tj"
                )
            stream_parts.append(b"ET")
        stream = b"\n".join(stream_parts)
        content_id = next_id
        next_id += 1
        objects.append(
            f"{content_id} 0 obj << /Length {len(stream)} >> stream\n".encode("ascii")
            + stream
            + b"\nendstream endobj"
        )
        page_id = next_id
        next_id += 1
        page_ids.append(page_id)
        objects.append(
            f"{page_id} 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
            f"/Rotate {rotate} /Resources << /Font << /F1 3 0 R >> ".encode("ascii")
            + xobject_entry
            + f">> /Contents {content_id} 0 R >> endobj".encode("ascii")
        )
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[1] = f"2 0 obj << /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >> endobj".encode(
        "ascii"
    )
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj + b"\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets:
        out.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.extend(
        (
            f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(out)


def test_reading_order_groups_fragments_on_same_line():
    class Reader:
        def readtext(self, image, **kwargs):
            return [
                ([[100, 9], [180, 9], [180, 28], [100, 28]], "direita", 0.9),
                ([[10, 11], [80, 11], [80, 30], [10, 30]], "esquerda", 0.9),
                ([[10, 55], [180, 55], [180, 75], [10, 75]], "linha seguinte", 0.9),
            ]

    blocks = recognize(np.zeros((100, 200, 3), dtype=np.uint8), Reader())
    assert [block["text"] for block in blocks] == ["esquerda", "direita", "linha seguinte"]


def test_digital_pdf_extracts_native_text_and_geometry_without_ocr(tmp_path):
    class ForbidReadtext:
        def readtext(self, image, **kwargs):
            raise AssertionError("PDF digital não deve acionar o OCR.")

    class ApiNoOcrModels(FakeModels):
        reader = ForbidReadtext()

    class ServiceNoReaderModels(FakeModels):
        @property
        def reader(self):
            raise AssertionError("PDF digital não deve carregar o leitor de OCR.")

    pdf = digital_pdf_bytes(
        [
            {
                "lines": [
                    (60, 760, 22, "Manutenção de computadores"),
                    (60, 720, 12, "Primeira linha bem colada."),
                    (60, 709, 12, "Segunda linha espaçada em 11pt."),
                    (60, 660, 12, "Coluna esquerda"),
                    (320, 660, 12, "Coluna direita"),
                ]
            }
        ]
    )
    service = DocumentService(
        Settings(data_dir=tmp_path / "svc", model_dir=tmp_path / "models", preprocess=True),
        ServiceNoReaderModels(),
    )
    svc_doc = service.ingest(pdf, "digital.pdf")
    assert not svc_doc["preprocess"]

    settings = Settings(data_dir=tmp_path / "data", model_dir=tmp_path / "models", preprocess=True)
    with TestClient(create_app(settings, ApiNoOcrModels())) as client:
        response = client.post("/documents", files={"file": ("digital.pdf", pdf)})
        assert response.status_code == 201, response.text
        document = response.json()
        assert document["preprocess"] is False
        page = document["pages"][0]
        texts = [block["text"] for block in page["blocks"]]
        assert texts == [
            "Manutenção de computadores",
            "Primeira linha bem colada.",
            "Segunda linha espaçada em 11pt.",
            "Coluna esquerda",
            "Coluna direita",
        ]
        assert all(
            0 <= x <= page["width"] and 0 <= y <= page["height"]
            for block in page["blocks"]
            for x, y in block["box"]
        )
        hits = client.post("/search", json={"query": "11pt", "method": "tfidf"}).json()["results"]
        assert hits and hits[0]["text"] == "Segunda linha espaçada em 11pt."
        assert hits[0]["boxes"]


@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
def test_rotated_digital_pdf_keeps_boxes_within_rendered_dimensions(tmp_path, rotate):
    class ForbidReadtext:
        def readtext(self, image, **kwargs):
            raise AssertionError("PDF digital rotacionado não deve acionar o OCR.")

    class NoOcrModels(FakeModels):
        reader = ForbidReadtext()

    pdf = digital_pdf_bytes(
        [{"lines": [(60, 760, 14, "Comunicado oficial de manutenção preventiva.")]}],
        rotate=rotate,
    )
    settings = Settings(data_dir=tmp_path / "data", model_dir=tmp_path / "models", preprocess=False)
    with TestClient(create_app(settings, NoOcrModels())) as client:
        response = client.post("/documents", files={"file": ("rot.pdf", pdf)})
        assert response.status_code == 201, response.text
        page = response.json()["pages"][0]
        assert "Comunicado oficial" in page["text"]
        for block in page["blocks"]:
            for x, y in block["box"]:
                assert 0 <= x <= page["width"]
                assert 0 <= y <= page["height"]


def test_scanned_pdf_with_small_watermark_falls_back_to_ocr(tmp_path):
    class CountingReader(FakeReader):
        def __init__(self):
            self.calls = 0

        def readtext(self, image, **kwargs):
            self.calls += 1
            return super().readtext(image, **kwargs)

    class CountingModels(FakeModels):
        def __init__(self):
            self.reader_instance = CountingReader()

        @property
        def reader(self):
            return self.reader_instance

    pdf = digital_pdf_bytes(
        [
            {"raster": True, "lines": [(60, 40, 10, "Página 1")]},
        ]
    )
    models = CountingModels()
    settings = Settings(data_dir=tmp_path / "data", model_dir=tmp_path / "models", preprocess=False)
    with TestClient(create_app(settings, models)) as client:
        response = client.post("/documents", files={"file": ("scan.pdf", pdf)})
        assert response.status_code == 201, response.text
        assert models.reader_instance.calls == 1


def test_mixed_pdf_uses_ocr_only_on_scanned_pages(tmp_path):
    class CountingReader(FakeReader):
        def __init__(self):
            self.calls = 0

        def readtext(self, image, **kwargs):
            self.calls += 1
            return super().readtext(image, **kwargs)

    class CountingModels(FakeModels):
        def __init__(self):
            self.reader_instance = CountingReader()

        @property
        def reader(self):
            return self.reader_instance

    pdf = digital_pdf_bytes(
        [
            {"lines": [(60, 760, 16, "Página digital sobre infraestrutura de rede.")]},
            {"raster": True},
        ]
    )
    models = CountingModels()
    settings = Settings(data_dir=tmp_path / "data", model_dir=tmp_path / "models", preprocess=True)
    with TestClient(create_app(settings, models)) as client:
        response = client.post("/documents", files={"file": ("misto.pdf", pdf)})
        assert response.status_code == 201, response.text
        document = response.json()
        assert models.reader_instance.calls == 1
        assert document["preprocess"] is True
        assert "infraestrutura de rede" in document["pages"][0]["text"]
        assert "Manutenção dos computadores" in document["pages"][1]["text"]
