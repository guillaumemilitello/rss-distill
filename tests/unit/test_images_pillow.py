"""Unit tests for PillowImageProcessor."""

import io

from PIL import Image

from rss_distill.adapters.images_pillow import PillowImageProcessor


def test_pillow_image_processor_resizes_and_converts_to_webp() -> None:
    buf = io.BytesIO()
    Image.new("RGB", (1200, 800), color=(20, 120, 220)).save(buf, format="PNG")
    raw = buf.getvalue()

    ct, out = PillowImageProcessor(max_dimension=480, quality=78).process(raw, "image/png")
    assert ct == "image/webp"
    with Image.open(io.BytesIO(out)) as result:
        assert result.format == "WEBP"
        assert max(result.size) == 480
        assert result.size == (480, 320)


def test_pillow_image_processor_falls_back_on_invalid_bytes() -> None:
    ct, out = PillowImageProcessor().process(b"not-an-image", "image/png")
    assert ct == "image/png"
    assert out == b"not-an-image"


def test_pillow_image_processor_respects_max_dimension_and_palette_alpha() -> None:
    buf = io.BytesIO()
    img = Image.new("RGBA", (256, 256), color=(10, 20, 30, 0))
    pal = img.convert("P")
    pal.save(buf, format="PNG", transparency=0)
    raw = buf.getvalue()

    ct, out = PillowImageProcessor(max_dimension=480, quality=78).process(
        raw, "image/png", max_dimension=64
    )
    assert ct == "image/webp"
    with Image.open(io.BytesIO(out)) as result:
        assert result.format == "WEBP"
        assert result.size == (64, 64)
        assert result.mode == "RGBA"
