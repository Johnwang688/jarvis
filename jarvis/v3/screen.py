"""Pictures and window coordinates for the voice screen tools."""

import base64
from dataclasses import dataclass, field
from io import BytesIO

from PIL import Image

from .computer import ComputerError


_PICTURE_SIDE = 1280
_BRIDGE_SIDE = 16_384
_BRIDGE_PIXELS = 40_000_000  # above an 8K screen; bounds the decoded image before it is loaded
_INVALID_SCREENSHOT = "The desktop bridge returned an invalid screenshot."


@dataclass(frozen=True)
class Picture:
    image_b64: str = field(repr=False)
    width: int
    height: int
    window_width: int
    window_height: int
    shot: str
    app: str
    title: str


def picture(shot: dict) -> Picture:
    try:
        width, height = shot["size"]
        if (any(type(side) is not int or not 1 <= side <= _BRIDGE_SIDE for side in (width, height))
                or width * height > _BRIDGE_PIXELS):
            raise ComputerError(_INVALID_SCREENSHOT)
        with Image.open(BytesIO(base64.b64decode(shot["image_b64"], validate=True))) as source:
            if source.size != (width, height):
                raise ComputerError(_INVALID_SCREENSHOT)
            mode = "RGBA" if "A" in source.getbands() or "transparency" in source.info else "RGB"
            image = source.convert(mode)
        image.info.clear()
        image.thumbnail((_PICTURE_SIDE, _PICTURE_SIDE), Image.Resampling.LANCZOS, reducing_gap=None)
        buffer = BytesIO()
        image.save(buffer, "PNG")
        return Picture(base64.b64encode(buffer.getvalue()).decode("ascii"), *image.size,
                       width, height, shot["shot"], shot["app"], shot["title"])
    except (KeyError, OSError, SyntaxError, TypeError, ValueError, Image.DecompressionBombError):
        raise ComputerError(_INVALID_SCREENSHOT) from None


def window_point(picture: Picture, x: int, y: int) -> tuple[int, int]:
    pw, ph = picture.width, picture.height
    if type(x) is not int or type(y) is not int or not (0 <= x < pw and 0 <= y < ph):
        raise ComputerError("Use whole-number coordinates inside the latest picture.")
    width, height = picture.window_width, picture.window_height
    return (min(width - 1, (2 * x + 1) * width // (2 * pw)),
            min(height - 1, (2 * y + 1) * height // (2 * ph)))
