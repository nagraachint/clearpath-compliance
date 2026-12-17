"""check_upload and check_text, from SPEC "Files and web security" → Upload checks."""
import hashlib
import io
import uuid

import pytest
from PIL import Image
from pypdf import PdfWriter

from app import files
from app.files import UploadError, check_text, check_upload
from app.models import Submission, db

MiB = 1024 * 1024
IMAGE_LIMIT = 10 * MiB  # SPEC: "images up to 10 MB"; files.MAX_IMAGE_BYTES is 10 * 1024 * 1024
TEXT_LIMIT = 20_000


def image_bytes(fmt, size=(120, 90), noisy=False, **save):
    image = Image.effect_noise(size, 64).convert("RGB") if noisy else Image.new("RGB", size, (200, 40, 40))
    buf = io.BytesIO()
    image.save(buf, format=fmt, **save)
    return buf.getvalue()


def pdf_bytes(pages):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_limits_match_spec():
    assert files.MAX_IMAGE_BYTES == IMAGE_LIMIT
    assert files.MAX_PDF_PAGES == 5
    assert files.MAX_TEXT_CHARS == TEXT_LIMIT


# ─── type from the first bytes ──────────────────────────────────────────────────────────────

def test_png_is_detected():
    data = image_bytes("PNG")
    upload = check_upload(data)
    assert (upload.content_type, upload.mime, upload.ext) == ("image", "image/png", "png")
    assert upload.page_count == 1
    assert upload.data == data
    assert upload.sha256 == hashlib.sha256(data).hexdigest()


def test_jpeg_is_detected():
    data = image_bytes("JPEG", quality=90)
    upload = check_upload(data)
    assert (upload.content_type, upload.mime, upload.ext) == ("image", "image/jpeg", "jpg")
    assert upload.page_count == 1
    assert upload.sha256 == hashlib.sha256(data).hexdigest()


def test_pdf_is_detected():
    data = pdf_bytes(1)
    upload = check_upload(data)
    assert (upload.content_type, upload.mime, upload.ext) == ("pdf", "application/pdf", "pdf")
    assert upload.page_count == 1
    assert upload.data == data
    assert upload.sha256 == hashlib.sha256(data).hexdigest()


NOT_ALLOWED = {
    "empty": b"",
    "plain text": b"Guaranteed approval for everyone!",
    "html": b"<!doctype html><html><body>Apply now</body></html>",
    "gif": image_bytes("GIF"),
    "bmp": image_bytes("BMP"),
    "zip": b"PK\x03\x04" + b"\x00" * 100,
    "pdf signature not at the start": b"  " + pdf_bytes(1),
    "png signature not at the start": b"\x00" + image_bytes("PNG"),
}


@pytest.mark.parametrize("data", NOT_ALLOWED.values(), ids=NOT_ALLOWED.keys())
def test_bytes_that_are_not_png_jpeg_or_pdf_are_rejected(data):
    with pytest.raises(UploadError):
        check_upload(data)


def _truncated_png():
    data = image_bytes("PNG", size=(200, 150), noisy=True)
    return data[: int(len(data) * 0.6)]


NOT_DECODABLE = {
    "png signature then junk": b"\x89PNG\r\n\x1a\n" + b"\x00junk" * 60,
    "jpeg signature then junk": b"\xff\xd8\xff\xe0" + b"not a jpeg" * 30,
    "truncated png": _truncated_png(),
}


@pytest.mark.parametrize("data", NOT_DECODABLE.values(), ids=NOT_DECODABLE.keys())
def test_image_signature_that_is_not_a_decodable_image_is_rejected(data):
    with pytest.raises(UploadError):
        check_upload(data)


# SPEC-GAP: the SPEC doesn't name broken PDFs. A PDF whose pages can't be counted can't pass the
# page limit, so assumes it's refused with UploadError (not a raw pypdf exception, which would 500).
def test_pdf_signature_that_is_not_a_readable_pdf_is_rejected():
    with pytest.raises(UploadError):
        check_upload(b"%PDF-1.4\nthis is not really a pdf\n")


# ─── size and page limits ───────────────────────────────────────────────────────────────────

def test_image_over_10_mb_is_rejected():
    data = image_bytes("PNG", size=(2000, 1800), compress_level=0)
    assert len(data) > IMAGE_LIMIT
    with pytest.raises(UploadError):
        check_upload(data)


def test_image_just_under_10_mib_is_accepted():
    data = image_bytes("PNG", size=(1900, 1790), compress_level=0)
    assert 10_000_000 < len(data) <= IMAGE_LIMIT
    upload = check_upload(data)
    assert upload.content_type == "image"
    assert upload.data == data


def test_pdf_with_5_pages_is_accepted():
    upload = check_upload(pdf_bytes(5))
    assert upload.content_type == "pdf"
    assert upload.page_count == 5


def test_pdf_with_6_pages_is_rejected():
    with pytest.raises(UploadError):
        check_upload(pdf_bytes(6))


# ─── pasted text ────────────────────────────────────────────────────────────────────────────

def test_text_is_returned_stripped():
    assert check_text("  \n Apply today.\n\n ") == "Apply today."


@pytest.mark.parametrize("text", ["", "   ", "\n\t \n"])
def test_empty_text_is_rejected(text):
    with pytest.raises(UploadError):
        check_text(text)


def test_text_of_exactly_20000_characters_is_accepted():
    text = "a" * TEXT_LIMIT
    assert check_text(text) == text


def test_text_of_20001_characters_is_rejected():
    with pytest.raises(UploadError):
        check_text("a" * (TEXT_LIMIT + 1))


def test_text_limit_counts_characters_not_bytes():
    text = "é" * TEXT_LIMIT  # 40,000 bytes in UTF-8
    assert check_text(text) == text


# SPEC-GAP: assumes the 20,000 limit applies to the stripped text (what gets stored).
def test_text_limit_applies_after_stripping():
    text = "a" * TEXT_LIMIT
    assert check_text(f"   {text}\n\n") == text


# ─── the upload route ignores the filename ──────────────────────────────────────────────────

def post_file(client, title, data, filename, mimetype):
    return client.post("/submissions", data={
        "title": title, "product": "personal_loan", "channel": "social", "affiliate_partner": "",
        "file": (io.BytesIO(data), filename, mimetype),
    }, content_type="multipart/form-data", headers={"HX-Request": "true"})


def submission_titled(session, title):
    session.expire_all()
    return session.scalars(db.select(Submission).filter_by(title=title)).one_or_none()


def test_route_detects_pdf_named_png(client, login, users, session):
    login(users.maya)
    title = f"pdf named png {uuid.uuid4().hex}"
    response = post_file(client, title, pdf_bytes(1), "ad.png", "image/png")
    assert response.status_code < 400
    sub = submission_titled(session, title)
    assert sub is not None
    version = sub.versions[0]
    assert version.content_type == "pdf"
    assert version.file_mime == "application/pdf"


def test_route_detects_png_named_pdf(client, login, users, session):
    login(users.maya)
    title = f"png named pdf {uuid.uuid4().hex}"
    response = post_file(client, title, image_bytes("PNG"), "ad.pdf", "application/pdf")
    assert response.status_code < 400
    sub = submission_titled(session, title)
    assert sub is not None
    version = sub.versions[0]
    assert version.content_type == "image"
    assert version.file_mime == "image/png"
    assert version.file_path.endswith(".png")


def test_route_rejects_text_named_png(client, login, users, session):
    login(users.maya)
    title = f"text named png {uuid.uuid4().hex}"
    response = post_file(client, title, b"Guaranteed approval!", "ad.png", "image/png")
    assert 400 <= response.status_code < 500
    assert submission_titled(session, title) is None


def test_route_rejects_oversized_request_with_413(client, login, users, session):
    # SPEC: MAX_CONTENT_LENGTH of 11 MB, so oversized uploads get a 413 before they're read.
    login(users.maya)
    title = f"oversized {uuid.uuid4().hex}"
    response = post_file(client, title, b"\x89PNG\r\n\x1a\n" + b"\x00" * (12 * MiB), "big.png", "image/png")
    assert response.status_code == 413
    assert submission_titled(session, title) is None
