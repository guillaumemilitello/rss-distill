"""Pillow-backed ImageProcessor adapter for resizing and WebP compression."""

import io

from PIL import Image, ImageOps, UnidentifiedImageError


class PillowImageProcessor:
    """Resizes images to fit within max_dimension and encodes as lossy WebP."""

    def __init__(self, *, max_dimension: int = 480, quality: int = 78) -> None:
        self._max_dimension = max_dimension
        self._quality = quality

    def process(
        self,
        data: bytes,
        content_type: str,
        *,
        max_dimension: int | None = None,
    ) -> tuple[str, bytes]:
        """Resize and encode image bytes as WebP; fall back to original on decode error."""
        limit = max_dimension if max_dimension is not None else self._max_dimension
        try:
            with Image.open(io.BytesIO(data)) as img:
                oriented = ImageOps.exif_transpose(img)
                if oriented.mode not in {"RGB", "RGBA"}:
                    has_alpha = "A" in oriented.getbands() or "transparency" in oriented.info
                    oriented = oriented.convert("RGBA" if has_alpha else "RGB")
                oriented.thumbnail(
                    (limit, limit),
                    Image.Resampling.LANCZOS,
                )
                buf = io.BytesIO()
                oriented.save(buf, format="WEBP", quality=self._quality, method=4)
                return "image/webp", buf.getvalue()
        except (UnidentifiedImageError, OSError, ValueError):
            return content_type, data
