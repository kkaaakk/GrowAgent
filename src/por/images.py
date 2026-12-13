"""Validate and identify user-supplied image bytes before admitting a Run."""

from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from typing import Literal

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

MAX_IMAGES = 4
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_IMAGES_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 16_000_000
FORMATS = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}


def encoded_size(size: int) -> int:
    return 4 * ((size + 2) // 3)


class ImageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=180)
    media_type: Literal["image/jpeg", "image/png", "image/webp"]
    data: str = Field(min_length=4, max_length=encoded_size(MAX_IMAGE_BYTES))


class InvalidImage(ValueError):
    """A request image is malformed or exceeds the service limits."""


@dataclass(frozen=True)
class Upload:
    metadata: dict
    content: bytes


def validate_images(images: list[ImageInput]) -> list[Upload]:
    uploads = []
    total = 0
    for index, item in enumerate(images):
        try:
            data = b64decode(item.data, validate=True)
        except (Base64Error, ValueError) as exc:
            raise InvalidImage(f"Image {index + 1} has invalid base64.") from exc
        total += len(data)
        if len(data) > MAX_IMAGE_BYTES or total > MAX_IMAGES_BYTES:
            raise InvalidImage("Images exceed the per-file or total byte limit.")
        try:
            with Image.open(
                BytesIO(data), formats=[FORMATS[item.media_type]]
            ) as decoded:
                if decoded.width * decoded.height > MAX_PIXELS or getattr(
                    decoded, "is_animated", False
                ):
                    raise ValueError("Unsupported dimensions or animation.")
                decoded.verify()
            with Image.open(
                BytesIO(data), formats=[FORMATS[item.media_type]]
            ) as decoded:
                decoded.load()
        except (
            OSError,
            ValueError,
            SyntaxError,
            EOFError,
            Image.DecompressionBombError,
        ) as exc:
            raise InvalidImage(
                f"Image {index + 1} is damaged or has an unsupported format or size."
            ) from exc
        leaf = item.name.replace(chr(92), "/").rsplit("/", 1)[-1]
        name = (
            "".join(ch for ch in leaf if ch.isprintable()).strip()
            or f"image-{index + 1}"
        )
        uploads.append(
            Upload(
                {
                    "position": index,
                    "name": name,
                    "media_type": item.media_type,
                    "size_bytes": len(data),
                    "sha256": sha256(data).hexdigest(),
                },
                data,
            )
        )
    return uploads


def data_url(content: bytes, media_type: str) -> str:
    return f"data:{media_type};base64,{b64encode(content).decode('ascii')}"
