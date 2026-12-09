"""Isolamento de visitantes e limites do processamento público, sem rede."""

from unittest.mock import patch

import numpy as np
import pytest
import streamlit as st
from PIL import Image, ImageDraw
from streamlit.testing.v1 import AppTest

import streamlit_app
from doclens.cloud import CloudRuntime, CloudSession
from doclens.config import ROOT
from doclens.errors import DocumentError
from tests.support import FakeModels, image_bytes, pdf_bytes


def test_visitors_have_private_libraries_and_cleanup():
    runtime = CloudRuntime(FakeModels())
    first, second = CloudSession(runtime), CloudSession(runtime)
    try:
        document = first.ingest(image_bytes(), "teste.png")
        assert first.service.store.document(document["id"]) is not None
        assert second.service.store.document(document["id"]) is None
        assert second.service.store.list_documents() == []
        assert first.settings.data_dir != second.settings.data_dir
        first.close()
        assert not first.settings.data_dir.exists()
        assert second.settings.data_dir.exists()
    finally:
        first.close()
        second.close()


def test_only_one_heavy_task_and_failure_releases_capacity():
    runtime = CloudRuntime(FakeModels())
    with runtime.gate, pytest.raises(DocumentError) as busy:
        runtime.run(lambda: None)
    assert busy.value.status_code == 409

    def fail():
        raise ValueError("falha de processamento")

    with pytest.raises(ValueError):
        runtime.run(fail)
    assert runtime.run(lambda: "disponível") == "disponível"


def test_streamlit_example_search_and_clear():
    runtime = CloudRuntime(FakeModels())
    with patch("doclens.cloud.CloudRuntime", return_value=runtime):
        app = AppTest.from_file(str(ROOT / "streamlit_app.py"), default_timeout=30).run()
        assert not app.exception
        assert app.title[0].value == "DocLens"
        assert next(
            button for button in app.button if button.label == "Buscar nos documentos"
        ).disabled
        next(
            button for button in app.button if button.label == "Testar com um exemplo"
        ).click().run()
        assert not app.exception
        assert app.success
        app.text_input[0].set_value("Manutenção dos computadores da equipe")
        next(
            button for button in app.button if button.label == "Buscar nos documentos"
        ).click().run()
        assert not app.exception
        assert app.expander[0].label == "Ver trecho destacado na página"
        next(
            button for button in app.button if button.label == "Limpar minha biblioteca"
        ).click().run()
        assert not app.exception
        assert next(
            button for button in app.button if button.label == "Buscar nos documentos"
        ).disabled


def test_bounded_patch_highlight_matches_full_rgba_composite(tmp_path):
    page_path = tmp_path / "1.png"
    rng = np.random.default_rng(42)
    array = rng.integers(0, 256, size=(420, 320, 3), dtype=np.uint8)
    Image.fromarray(array).save(page_path)

    boxes = [[[24.5, 48.2], [210.8, 48.2], [210.8, 86.7], [24.5, 86.7]]]
    rendered = streamlit_app._render_highlighted_image(page_path, boxes)

    with Image.open(page_path) as source:
        full_image = source.convert("RGBA")
    overlay = Image.new("RGBA", full_image.size)
    draw = ImageDraw.Draw(overlay)
    for box in boxes:
        draw.polygon(
            [(float(x), float(y)) for x, y in box],
            fill=(255, 198, 48, 90),
            outline=(207, 135, 0, 230),
            width=2,
        )
    expected = Image.alpha_composite(full_image, overlay).convert("RGB")
    np.testing.assert_array_equal(np.asarray(rendered), np.asarray(expected))


def test_streamlit_renders_only_open_hit_highlights_until_expanded():
    class MultiPageReader:
        calls = 0

        def readtext(self, image, **kwargs):
            self.calls += 1
            return [
                (
                    [[10, 10], [180, 10], [180, 30], [10, 30]],
                    f"Manutenção dos computadores página {self.calls}.",
                    0.9,
                )
            ]

    class MultiPageModels(FakeModels):
        reader = MultiPageReader()

    runtime = CloudRuntime(MultiPageModels())
    session = CloudSession(runtime)
    try:
        session.ingest(pdf_bytes(3), "tres_paginas.pdf")
        composites = []
        original = Image.alpha_composite

        def spy_composite(im1, im2):
            composites.append(im1.size)
            return original(im1, im2)

        st.cache_resource.clear()
        st.cache_data.clear()
        with (
            patch("doclens.cloud.CloudRuntime", return_value=runtime),
            patch("doclens.cloud.CloudSession", return_value=session),
            patch("PIL.Image.alpha_composite", side_effect=spy_composite),
        ):
            app = AppTest.from_file(str(ROOT / "streamlit_app.py"), default_timeout=30).run()
            app.text_input[0].set_value("computadores")
            next(
                button for button in app.button if button.label == "Buscar nos documentos"
            ).click().run()
            assert not app.exception
            assert len(app.expander) == 3
            assert len(composites) == 1
    finally:
        session.close()
