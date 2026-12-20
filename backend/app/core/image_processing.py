"""Image validation and processing utilities for PlantGuard AI."""
from datetime import datetime
import io
import logging
from typing import Tuple
import warnings

from PIL import Image, ImageOps, UnidentifiedImageError

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB
THUMBNAIL_DIMENSIONS = (128, 128)
SUPPORTED_IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"}
SUPPORTED_MIME_TYPES = {
    "image/jpeg": "JPEG",
    "image/png": "PNG",
    "image/webp": "WEBP",
}


class ImageProcessingError(Exception):
    """Base error for image processing operations."""
    pass


class InvalidImageError(ImageProcessingError):
    """Raised when image content is corrupted, empty, or an unsupported type."""
    pass


class ImageSizeTooLargeError(ImageProcessingError):
    """Raised when image bytes exceed the configured maximum size."""
    pass


def validate_image_bytes(image_bytes: bytes, max_bytes: int = MAX_IMAGE_BYTES) -> Tuple[int, int, str]:
    """Validate image bytes for format, corruption, and decompression bomb attacks.

    Returns:
        tuple of (width, height, format_name)
    """
    if not image_bytes:
        raise InvalidImageError("Image content cannot be empty")

    if len(image_bytes) > max_bytes:
        raise ImageSizeTooLargeError(f"Image size {len(image_bytes)} exceeds maximum allowed {max_bytes} bytes")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(image_bytes)) as img:
                fmt = img.format
                if fmt not in SUPPORTED_IMAGE_FORMATS:
                    raise InvalidImageError(f"Unsupported image format: {fmt}. Allowed formats: JPEG, PNG, WEBP")
                img.verify()

            # Re-open to verify loadability and inspect dimensions
            with Image.open(io.BytesIO(image_bytes)) as img:
                img.load()
                return img.width, img.height, fmt
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        OSError,
        SyntaxError,
        ValueError,
    ) as exc:
        raise InvalidImageError(f"Uploaded image is malformed or corrupted: {exc}") from exc


def generate_square_thumbnail(
    image_bytes: bytes,
    target_size: Tuple[int, int] = THUMBNAIL_DIMENSIONS,
    quality: int = 85,
) -> Tuple[bytes, str]:
    """Generate a clean, aspect-ratio-preserved, square cropped thumbnail.

    - Auto-corrects EXIF orientation.
    - Handles alpha/transparency by compositing over clean neutral background.
    - Uses high-quality Lanczos resampling.
    - Returns (thumbnail_jpeg_bytes, 'image/jpeg').
    """
    validate_image_bytes(image_bytes)

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(image_bytes)) as img:
                # Correct EXIF orientation
                transposed = ImageOps.exif_transpose(img)
                if transposed is None:
                    transposed = img

                # Handle transparency
                if transposed.mode in ("RGBA", "LA") or (
                    transposed.mode == "P" and "transparency" in transposed.info
                ):
                    rgba = transposed.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.split()[3])
                    prepared = bg
                elif transposed.mode != "RGB":
                    prepared = transposed.convert("RGB")
                else:
                    prepared = transposed.copy()

                # Aspect-ratio preserving square crop-to-fit
                thumbnail = ImageOps.fit(
                    prepared,
                    target_size,
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.5),
                )

                output_buffer = io.BytesIO()
                thumbnail.save(
                    output_buffer,
                    format="JPEG",
                    quality=quality,
                    optimize=True,
                )
                return output_buffer.getvalue(), "image/jpeg"
    except Exception as exc:
        logger.error("Failed to generate thumbnail: %s", exc)
        raise ImageProcessingError(f"Thumbnail generation failed: {exc}") from exc
