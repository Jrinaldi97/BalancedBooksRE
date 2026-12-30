"""Bound evidence processing at the upload, image, OCR and PDF boundaries."""

import asyncio
import io
import threading
from types import SimpleNamespace

import pytest
from PIL import Image
from starlette.datastructures import UploadFile

from app.routes import attachments, uploads
from app.services import (
    ocr_engines,
    ocr_regions,
    ocr_service,
    pdf_raster,
    upload_limits,
)
from tests.test_pdf_raster import _fake_winrt
from tests.upload_images import PNG, raster


def test_logo_and_attachment_never_request_an_entire_oversized_body(
    client, monkeypatch
):
    original = UploadFile.read
    reads = []

    async def measured(self, size=-1):
        reads.append(size)
        return await original(self, size)

    monkeypatch.setattr(UploadFile, "read", measured)
    monkeypatch.setattr(attachments, "_MAX_ATTACHMENT_BYTES", len(PNG))
    monkeypatch.setattr(uploads, "_LOGO_MAX_BYTES", len(PNG))
    for path, ok in [("/api/uploads/logo", 200), ("/api/attachments/bill/1", 201)]:
        for data, status in [(PNG, ok), (PNG * 3, 400)]:
            response = client.post(
                path, files={"file": ("test.png", data, "image/png")}
            )
            assert response.status_code == status, response.text
            if status == 400:
                assert "too large" in response.json()["detail"].lower()
    assert reads == [len(PNG) + 1] * 4


def test_bad_logo_does_not_replace_an_existing_one(client, monkeypatch):
    def send(content):
        return client.post(
            "/api/uploads/logo", files={"file": ("logo.png", content, "image/png")}
        )

    path = send(PNG).json()["path"]
    monkeypatch.setattr(upload_limits, "MAX_IMAGE_PIXELS", 100)
    for data in [PNG[:-12], raster(fmt="BMP"), raster(fmt="JPEG"), raster(11, 10)]:
        refused = send(data)
        assert refused.status_code == 400, refused.text
        assert client.get("/api/uploads/logo").json()["path"] == path
        assert client.get(path).content == PNG


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "GIF", "WEBP"])
def test_supported_raster_logo_at_the_boundary(client, monkeypatch, fmt):
    monkeypatch.setattr(upload_limits, "MAX_IMAGE_PIXELS", 100)
    data = raster(10, 10, fmt)
    result = client.post(
        "/api/uploads/logo",
        files={"file": ("logo", data, "image/" + fmt.lower())},
    )
    assert result.status_code == 200, result.text
    assert client.get(result.json()["path"]).content == data


def test_large_scan_refused_before_ocr_or_region_read(client, monkeypatch):
    monkeypatch.setattr(upload_limits, "MAX_IMAGE_PIXELS", 100)
    monkeypatch.setattr(
        ocr_engines, "get_engine", lambda *_: pytest.fail("OCR started")
    )
    too_large = raster(11, 10)
    for data, status in [
        (too_large, 413),
        (raster(fmt="BMP"), 400),
        (raster(fmt="JPEG"), 400),
    ]:
        result = client.post(
            "/api/ocr/receipt", files={"file": ("receipt.png", data, "image/png")}
        )
        assert result.status_code == status, result.text
    with pytest.raises(ocr_service.OCRRuntimeError, match="11 x 10"):
        ocr_service.preprocess_page(too_large)
    with pytest.raises(ocr_regions.RegionError, match="11 x 10"):
        ocr_regions._load_image(too_large)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1)
    with pytest.raises(upload_limits.ImageTooLarge):
        upload_limits.open_image(too_large, upload_limits.SCAN_IMAGE_FORMATS)


def test_page_and_crop_keep_whole_number_scale_within_budget(monkeypatch):
    data = raster(40, 20)
    with ocr_regions._load_image(data) as image:
        for limit, desired_page, desired_crop in [
            (500_000, 16, 3),
            (3200, 2, 2),
            (100, 1, 1),
        ]:
            monkeypatch.setattr(upload_limits, "MAX_ENLARGED_PIXELS", limit)
            page, scale = ocr_service.preprocess_page(data)
            assert scale == desired_page
            region = ocr_regions._prepare_region(image, 0, 0, *image.size)
            for prepared, factor in [(page, scale), (region, desired_crop)]:
                with Image.open(io.BytesIO(prepared)) as loaded:
                    assert loaded.size == (40 * factor, 20 * factor)


def test_native_page_limit_stops_before_quartz_and_prevents_fallback(monkeypatch):
    size = SimpleNamespace(width=612, height=792)
    quartz = SimpleNamespace(
        CGDataProviderCreateWithCFData=lambda data: data,
        CGPDFDocumentCreateWithProvider=lambda data: data,
        CGPDFDocumentGetNumberOfPages=lambda doc: 1,
        CGPDFDocumentGetPage=lambda doc, i: i,
        CGPDFPageGetBoxRect=lambda page, box: SimpleNamespace(size=size),
        kCGPDFMediaBox=0,
        CGColorSpaceCreateDeviceRGB=lambda: pytest.fail("bitmap allocation reached"),
    )
    foundation = SimpleNamespace(
        NSData=SimpleNamespace(dataWithBytes_length_=lambda data, size: data)
    )
    monkeypatch.setattr(upload_limits, "MAX_IMAGE_PIXELS", 1000)
    monkeypatch.setattr(pdf_raster, "_quartz_bridge", lambda: (quartz, foundation))
    monkeypatch.setattr(pdf_raster, "windows_available", lambda: False)
    monkeypatch.setattr(pdf_raster, "macos_available", lambda: True)
    monkeypatch.setattr(
        pdf_raster, "_poppler_render", lambda *_: pytest.fail("retried")
    )
    with pytest.raises(upload_limits.ImageTooLarge, match="2,550 x 3,300"):
        pdf_raster.rasterize(b"page", poppler_ok=True)


def test_windows_page_limit_stops_before_rendering(monkeypatch):
    calls = []
    monkeypatch.setattr(upload_limits, "MAX_IMAGE_PIXELS", 1000)
    monkeypatch.setattr(pdf_raster, "_winrt_bridge", _fake_winrt(calls, []))
    monkeypatch.setattr(
        ocr_engines, "_run_winrt_coroutine", lambda factory: asyncio.run(factory())
    )
    with pytest.raises(upload_limits.ImageTooLarge):
        pdf_raster._windows_render(b"page", 300)
    assert not calls


def test_poppler_media_box_is_checked_even_with_a_small_crop(monkeypatch):
    def measure(cmd, **kwargs):
        assert cmd[0] == "pdfinfo" and "-box" in cmd
        return SimpleNamespace(
            returncode=0,
            stdout="Pages: 1\nPage 1 MediaBox: -2 0 610 792\nPage 1 CropBox: 0 0 1 1\n",
        )

    monkeypatch.setattr(upload_limits, "MAX_IMAGE_PIXELS", 1000)
    monkeypatch.setattr(pdf_raster.subprocess, "run", measure)
    with pytest.raises(upload_limits.ImageTooLarge):
        pdf_raster._poppler_render(b"page", 300)


def test_upload_workers_use_a_shared_bound_per_loop():
    async def check():
        owner = threading.get_ident()
        release = threading.Event()

        def run(*, value):
            assert threading.get_ident() != owner
            assert release.wait(10)
            return value

        jobs = [
            asyncio.create_task(upload_limits.read_in_worker(run, value=n))
            for n in range(4)
        ]
        try:
            for _ in range(500):
                await asyncio.sleep(0.005)
                limiter = upload_limits._reads_at_once.get()
                if limiter.statistics().tasks_waiting == 2:
                    break
            assert limiter.borrowed_tokens == 2
            assert limiter.statistics().tasks_waiting == 2
        finally:
            release.set()
        assert await asyncio.gather(*jobs) == list(range(4))
        return limiter

    assert asyncio.run(check()) is not asyncio.run(check())


def test_photo_orientation_is_retained_by_page_and_region():
    data = io.BytesIO()
    with Image.new("RGB", (60, 30), "white") as image:
        orientation = Image.Exif()
        orientation[274] = 6
        image.save(data, "JPEG", exif=orientation)
    with ocr_regions._load_image(data.getvalue()) as image:
        assert image.size == (30, 60)
    page, factor = ocr_service.preprocess_page(data.getvalue())
    with Image.open(io.BytesIO(page)) as prepared:
        assert prepared.size == (30 * factor, 60 * factor)


def test_large_pdf_never_reaches_ocr_or_intake(client, db_session, monkeypatch):
    from app.models.stored_files import StoredFile

    def oversized(_):
        raise upload_limits.ImageTooLarge("The page is too large")

    files = db_session.query(StoredFile).filter_by(kind="receipt_scan")
    before = files.count()
    monkeypatch.setattr(ocr_service, "rasterize_pdf", oversized)
    monkeypatch.setattr(
        ocr_engines,
        "get_engine",
        lambda *_: SimpleNamespace(
            unavailable_reason=lambda: None,
            recognize=lambda _: pytest.fail("oversized page reached OCR"),
        ),
    )
    response = client.post(
        "/api/ocr/receipt",
        files={"file": ("receipt.pdf", b"%PDF-1.4 sample", "application/pdf")},
    )
    assert response.status_code == 413
    assert files.count() == before
