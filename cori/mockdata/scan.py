"""Turn a generated PDF into an image-only "scan" so the OCR path is exercised."""
from __future__ import annotations

import io
import random

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas


def degrade_to_scan(pdf_bytes: bytes, seed: str, dpi: int = 90, angle: float = 4.5,
                    noise_divisor: int = 25) -> bytes:
    """Render every page to a greyscale image, rotate, add noise, and wrap as an
    image-only PDF (no text layer)."""
    import pymupdf as fitz
    from PIL import Image, ImageFilter
    from reportlab.lib.utils import ImageReader

    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        pages = []
        for page in doc:
            pix = page.get_pixmap(dpi=dpi)
            pages.append(Image.frombytes("RGB", (pix.width, pix.height), pix.samples).convert("L"))
    rng = random.Random(seed)
    out = io.BytesIO()
    c = canvas.Canvas(out, pagesize=A4, invariant=1)
    for img in pages:
        img = img.rotate(angle, expand=True, fillcolor=235, resample=Image.BICUBIC)
        px = img.load()
        for _ in range(img.width * img.height // noise_divisor):
            x, y = rng.randrange(img.width), rng.randrange(img.height)
            px[x, y] = rng.choice((0, 90, 255))
        img = img.filter(ImageFilter.GaussianBlur(0.8))
        c.drawImage(ImageReader(img), 0, 0, width=A4[0], height=A4[1])
        c.showPage()
    c.save()
    return out.getvalue()
