"""Render one private document page in an isolated, short-lived subprocess.

Input is bounded document bytes on stdin. Output is a page count followed by
a JPEG image. Never persist identity evidence or use network access here.
"""
import io
import math
import sys
import resource
from contextlib import closing

MAX_INPUT = 20 * 1024 * 1024
MAX_SIDE = 2600
MAX_PIXELS = 4_000_000
MAX_SOURCE_PIXELS = 25_000_000
MAX_OUTPUT = 4 * 1024 * 1024
MAX_PAGES = 200


def render(mime: str, page_number: int, data: bytes):
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = MAX_SOURCE_PIXELS
    if mime == "application/pdf":
        import pypdfium2 as pdfium

        with pdfium.PdfDocument(data) as pdf:
            pdf.init_forms()
            pages = len(pdf)
            if not 1 <= pages <= MAX_PAGES or not 1 <= page_number <= pages:
                raise ValueError("Page outside preview limit")
            with closing(pdf[page_number - 1]) as page:
                width, height = page.get_size()
                if not (math.isfinite(width) and math.isfinite(height) and width > 0 and height > 0):
                    raise ValueError("Invalid PDF dimensions")
                scale = min(3.0, MAX_SIDE / max(width, height),
                            math.sqrt(MAX_PIXELS / (width * height)))
                # Guard against malicious dimensions that produce a zero-size bitmap.
                if scale <= 0 or min(width, height) * scale < 1:
                    raise ValueError("Invalid PDF dimensions")
                # A little rounding headroom keeps the actual pixel count bounded.
                with closing(page.render(scale=scale * 0.995, may_draw_forms=True, draw_annots=True, limit_image_cache=True)) as bitmap:
                    image = bitmap.to_pil().convert("RGB")
    else:
        if page_number != 1:
            raise ValueError("An image has only one page")
        pages = 1
        with Image.open(io.BytesIO(data)) as source:
            width, height = source.size
            if width <= 0 or height <= 0 or width * height > MAX_SOURCE_PIXELS:
                raise ValueError("Image too large to preview")
            source.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
            image = ImageOps.exif_transpose(source).convert("RGBA")
            background = Image.new("RGB", image.size, "white")
            background.paste(image, mask=image.getchannel("A"))
            image = background

    # Save only new pixels, with no original metadata, scripts, or attachments.
    width, height = image.size
    if width * height > MAX_PIXELS:
        scale = math.sqrt(MAX_PIXELS / (width * height))
        image.thumbnail((max(1, int(width * scale)), max(1, int(height * scale))),
                        Image.Resampling.LANCZOS)
    result = io.BytesIO()
    image.save(result, format="JPEG", quality=92, optimize=True)
    jpeg = result.getvalue()
    if not jpeg or len(jpeg) > MAX_OUTPUT:
        raise ValueError("Rendered page exceeds preview limit")
    return pages, jpeg


def main():
    # A subprocess and resource limits isolate parser failures and bound render
    # time/memory. The parent enforces an additional wall-clock deadline.
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        mime, page = sys.argv[1], int(sys.argv[2])
        if mime not in {"application/pdf", "image/jpeg", "image/png", "image/webp"}:
            raise ValueError("Unsupported file type")
        data = sys.stdin.buffer.read(MAX_INPUT + 1)
        if not data or len(data) > MAX_INPUT:
            raise ValueError("Invalid file size")
        pages, jpeg = render(mime, page, data)
        sys.stdout.buffer.write(str(pages).encode("ascii") + b"\n" + jpeg)
    except ImportError:
        sys.exit(3)
    except Exception:
        # Do not print document bytes, names, or parser diagnostics.
        sys.exit(2)


if __name__ == "__main__":
    main()
