"""Pillow-backed ImageProcessor adapter for resizing, WebP compression, and dHash."""

import hashlib
import io

from PIL import Image, ImageOps, UnidentifiedImageError

from rss_distill.domain import ProcessedImage

Image.MAX_IMAGE_PIXELS = 25_000_000


def _compute_dhash(img: Image.Image) -> str:
    """Compute a 64-bit difference hash (dHash) as a 16-char lowercase hex string."""
    gray = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    pixels = gray.tobytes()
    bits = 0
    for row in range(8):
        row_offset = row * 9
        for col in range(8):
            if pixels[row_offset + col] > pixels[row_offset + col + 1]:
                bits = (bits << 1) | 1
            else:
                bits <<= 1
    return f"{bits:016x}"


class PillowImageProcessor:
    """Resizes images to fit within max_dimension and encodes as lossy WebP."""

    def __init__(
        self,
        *,
        max_dimension: int = 480,
        article_max_dimension: int = 800,
        quality: int = 78,
    ) -> None:
        self._max_dimension = max_dimension
        self._article_max_dimension = article_max_dimension
        self._quality = quality

    def process(
        self,
        data: bytes,
        content_type: str,
        *,
        max_dimension: int | None = None,
    ) -> tuple[str, bytes] | None:
        """Resize and encode image bytes as WebP; return None on decode/bomb error."""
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
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
            return None

    def process_article_image(
        self,
        data: bytes,
        content_type: str,
        *,
        max_dimension: int | None = None,
        min_dimension: int = 80,
    ) -> ProcessedImage | None:
        """Filter tiny images, compute dHash/SHA-256, resize, and encode as WebP."""
        limit = max_dimension if max_dimension is not None else self._article_max_dimension
        try:
            with Image.open(io.BytesIO(data)) as img:
                oriented = ImageOps.exif_transpose(img)
                if min_dimension > 0 and (
                    oriented.width < min_dimension or oriented.height < min_dimension
                ):
                    return None
                phash = _compute_dhash(oriented)
                if oriented.mode not in {"RGB", "RGBA"}:
                    has_alpha = "A" in oriented.getbands() or "transparency" in oriented.info
                    oriented = oriented.convert("RGBA" if has_alpha else "RGB")
                oriented.thumbnail((limit, limit), Image.Resampling.LANCZOS)
                width, height = oriented.size
                buf = io.BytesIO()
                oriented.save(buf, format="WEBP", quality=self._quality, method=4)
                encoded = buf.getvalue()
                content_hash = hashlib.sha256(encoded).hexdigest()
                return ProcessedImage(
                    content_type="image/webp",
                    data=encoded,
                    width=width,
                    height=height,
                    content_hash=content_hash,
                    phash=phash,
                )
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
            return None
