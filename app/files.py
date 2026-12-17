"""Upload checks, image prep for the model, private storage, signed links."""
import hashlib
import http.client
import io
import json
import math
import os
import urllib.error
import urllib.request
from dataclasses import dataclass

from PIL import Image, ImageOps
from pypdf import PdfReader

BUCKET = "ad-files"
SIGNED_URL_SECONDS = 300
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 5
MAX_TEXT_CHARS = 20_000
MODEL_MAX_EDGE = 2576
MODEL_MAX_BYTES = 5 * 1024 * 1024
MAX_TALL_RATIO = 3
MAX_IMAGE_PIXELS = 25_000_000  # about 100 MB decoded; the server has 512 MB

# First bytes decide the type; the browser's filename and mimetype are ignored.
MAGIC = {
    b"\x89PNG": ("image", "image/png", "png"),
    b"\xff\xd8\xff": ("image", "image/jpeg", "jpg"),
    b"%PDF-": ("pdf", "application/pdf", "pdf"),
}


class UploadError(ValueError):
    status = 400


class StorageError(RuntimeError):
    pass


@dataclass
class Upload:
    content_type: str
    mime: str
    ext: str
    data: bytes
    sha256: str
    page_count: int


def check_upload(data):
    if not data:
        raise UploadError("The file is empty.")
    kind = next((v for magic, v in MAGIC.items() if data.startswith(magic)), None)
    if kind is None:
        raise UploadError("Upload a PNG, JPG or PDF.")
    content_type, mime, ext = kind
    if content_type == "image":
        if len(data) > MAX_IMAGE_BYTES:
            raise UploadError("Images must be 10 MB or smaller.")
        try:
            with Image.open(io.BytesIO(data)) as img:
                width, height = img.size
                # The header alone gives the size; decode fully so a truncated file fails here,
                # not mid-check. Cap pixels first: a small PNG can decode to gigabytes.
                if width * height > MAX_IMAGE_PIXELS:
                    raise UploadError("This image has too many pixels. Export it at a smaller size.")
                img.load()
        except UploadError:
            raise
        except Exception:
            raise UploadError("We couldn't open this image.")
        if height > MAX_TALL_RATIO * width:
            raise UploadError("This image is very tall. Upload long pages as a PDF.")
        pages = 1
    else:
        try:
            pages = len(PdfReader(io.BytesIO(data)).pages)
        except Exception:
            raise UploadError("We couldn't open this PDF.")
        if pages > MAX_PDF_PAGES:
            raise UploadError(f"PDFs can have at most {MAX_PDF_PAGES} pages. This one has {pages}.")
    return Upload(content_type, mime, ext, data, hashlib.sha256(data).hexdigest(), pages)


def check_text(text):
    text = (text or "").strip()
    if not text:
        raise UploadError("Paste the ad's text.")
    if len(text) > MAX_TEXT_CHARS:
        raise UploadError(f"Pasted text can be at most {MAX_TEXT_CHARS:,} characters.")
    return text


def prepare_for_model(data):
    """Resize an image for the API; the original stays as uploaded for display."""
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))  # phone photos arrive sideways
    if max(img.size) > MODEL_MAX_EDGE:
        img.thumbnail((MODEL_MAX_EDGE, MODEL_MAX_EDGE))
    if img.mode in ("RGBA", "LA", "P"):
        # Flatten onto white: dropping the alpha channel turns transparent pixels black.
        img = img.convert("RGBA")
        flat = Image.new("RGB", img.size, "white")
        flat.paste(img, mask=img.getchannel("A"))
        img = flat
    elif img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    for fmt, options in [("PNG", {"optimize": True}), *[("JPEG", {"quality": q}) for q in (85, 70, 50)]]:
        out = io.BytesIO()
        img.save(out, fmt, **options)
        # Measured as base64, which is 4/3 the size of the bytes, to stay under the API's cap.
        if math.ceil(out.tell() / 3) * 4 <= MODEL_MAX_BYTES:
            break
    return out.getvalue(), "image/" + fmt.lower()


def storage_path(submission_id, version_id, ext):
    return f"submissions/{submission_id}/{version_id}.{ext}"


def _base():
    return os.environ["SUPABASE_URL"].rstrip("/") + "/storage/v1"


def _storage(method, path, data=None, content_type=None):
    key = os.environ.get("SUPABASE_SERVICE_KEY")
    if not key:
        raise StorageError("SUPABASE_SERVICE_KEY is not set")
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(_base() + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        raise StorageError(f"Storage {method} failed: {e.code} {e.read()[:200]!r}") from e
    except (OSError, http.client.HTTPException) as e:
        # URLError only covers sending; a timeout or dropped connection while reading isn't wrapped.
        raise StorageError(f"Storage unreachable: {e}") from e


def store(path, data, mime):
    _storage("POST", f"/object/{BUCKET}/{path}", data, mime)


def fetch(path):
    return _storage("GET", f"/object/{BUCKET}/{path}")


def signed_url(path):
    body = json.dumps({"expiresIn": SIGNED_URL_SECONDS}).encode()
    resp = _storage("POST", f"/object/sign/{BUCKET}/{path}", body, "application/json")
    try:
        return _base() + json.loads(resp)["signedURL"]
    except (ValueError, KeyError) as e:
        raise StorageError(f"Unexpected sign response: {resp[:200]!r}") from e
