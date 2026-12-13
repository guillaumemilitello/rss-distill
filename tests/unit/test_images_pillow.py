"""Unit tests for PillowImageProcessor."""

import io

import pytest
from PIL import Image

from rss_distill.adapters.images_pillow import PillowImageProcessor


def test_pillow_image_processor_resizes_and_converts_to_webp() -> None:
    buf = io.BytesIO()
    Image.new("RGB", (1200, 800), color=(20, 120, 220)).save(buf, format="PNG")
    raw = buf.getvalue()

    res = PillowImageProcessor(max_dimension=480, quality=78).process(raw, "image/png")
    assert res is not None
    ct, out = res
    assert ct == "image/webp"
    with Image.open(io.BytesIO(out)) as result:
        assert result.format == "WEBP"
        assert max(result.size) == 480
        assert result.size == (480, 320)


def test_pillow_image_processor_returns_none_on_invalid_bytes() -> None:
    assert PillowImageProcessor().process(b"not-an-image", "image/png") is None


def test_pillow_image_processor_catches_decompression_bomb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raise_bomb(*_args: object, **_kwargs: object) -> object:
        raise Image.DecompressionBombError("too many pixels")

    monkeypatch.setattr(Image, "open", raise_bomb)
    proc = PillowImageProcessor()
    assert proc.process(b"fake", "image/png") is None
    assert proc.process_article_image(b"fake", "image/png") is None


def test_pillow_image_processor_respects_max_dimension_and_palette_alpha() -> None:
    buf = io.BytesIO()
    img = Image.new("RGBA", (256, 256), color=(10, 20, 30, 0))
    pal = img.convert("P")
    pal.save(buf, format="PNG", transparency=0)
    raw = buf.getvalue()

    res = PillowImageProcessor(max_dimension=480, quality=78).process(
        raw, "image/png", max_dimension=64
    )
    assert res is not None
    ct, out = res
    assert ct == "image/webp"
    with Image.open(io.BytesIO(out)) as result:
        assert result.format == "WEBP"
        assert result.size == (64, 64)
        assert result.mode == "RGBA"


def test_process_article_image_filters_small_and_computes_dhash() -> None:
    proc = PillowImageProcessor(article_max_dimension=800, quality=78)

    tiny_buf = io.BytesIO()
    Image.new("RGB", (32, 32), color=(255, 0, 0)).save(tiny_buf, format="PNG")
    assert proc.process_article_image(tiny_buf.getvalue(), "image/png", min_dimension=80) is None

    # Gradient image at two different resolutions should yield identical/near-identical dHash
    large = Image.new("RGB", (1200, 900))
    for x in range(1200):
        for y in range(900):
            large.putpixel((x, y), ((x * 255) // 1200, (y * 255) // 900, 128))
    buf_large = io.BytesIO()
    large.save(buf_large, format="PNG")

    small = large.resize((400, 300), Image.Resampling.LANCZOS)
    buf_small = io.BytesIO()
    small.save(buf_small, format="JPEG")

    res_large = proc.process_article_image(buf_large.getvalue(), "image/png", min_dimension=80)
    res_small = proc.process_article_image(buf_small.getvalue(), "image/jpeg", min_dimension=80)
    assert res_large is not None
    assert res_small is not None
    assert res_large.width == 800
    assert res_large.height == 600
    assert len(res_large.phash) == 16
    assert (int(res_large.phash, 16) ^ int(res_small.phash, 16)).bit_count() <= 2
