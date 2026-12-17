"""Upload checks, image prep for the model, storage, signed links. Step 3 fills in the rest."""
import io

from PIL import Image

MODEL_MAX_EDGE = 2576
MODEL_MAX_BYTES = 5 * 1024 * 1024
MAX_TALL_RATIO = 3


class UploadError(ValueError):
    pass


def prepare_for_model(data):
    """Resize an image for the API; the original stays as uploaded for display."""
    img = Image.open(io.BytesIO(data))
    img.load()
    if img.height > MAX_TALL_RATIO * img.width:
        raise UploadError("This image is very tall. Upload long pages as a PDF.")
    if max(img.size) > MODEL_MAX_EDGE:
        img.thumbnail((MODEL_MAX_EDGE, MODEL_MAX_EDGE))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    if out.tell() <= MODEL_MAX_BYTES:
        return out.getvalue(), "image/png"
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85)
    return out.getvalue(), "image/jpeg"
