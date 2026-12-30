"""Tiny whole images for upload fixtures, including header/type validation."""

import base64
import io

from PIL import Image


def raster(width=1, height=1, fmt="PNG", color="red"):
    with Image.new("RGB", (width, height), color) as image:
        data = io.BytesIO()
        image.save(data, format=fmt)
        return data.getvalue()


PNG = raster()
PNG_URI = "data:image/png;base64," + base64.b64encode(PNG).decode("ascii")
