"""Report files attached to website enquiries: one-time upload pass, content checks, private
storage and admin-only download."""

import json
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient

from app.core.config import settings
from app.core.web_enquiry_auth import compute_signature
from app.models.web_enquiry import WebEnquiry

SECRET = "s" * 48
SUBMIT = "/api/v1/public/web-enquiries"
UPLOAD = "/api/v1/public/web-enquiries/uploads"
SITE = "https://drplasma.in"

PDF = b"%PDF-1.7\n" + b"x" * 200
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 200
ZIP = b"PK\x03\x04" + b"x" * 200
DICOM = b"\x00" * 128 + b"DICM" + b"x" * 200
HEIC = b"\x00\x00\x00\x18ftypheic" + b"x" * 200


@pytest.fixture(autouse=True)
def _settings(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "web_enquiry_signing_secret", SECRET)
    monkeypatch.setattr(settings, "web_enquiry_signing_secret_previous", None)
    monkeypatch.setattr(settings, "web_enquiry_files_dir", str(tmp_path / "files"))
    monkeypatch.setattr(settings, "web_enquiry_upload_origins", [SITE])
    monkeypatch.setattr(settings, "public_base_url", "https://api.example.test")


async def _submit(client: AsyncClient, **overrides) -> dict:
    body = {
        "request_id": uuid.uuid4().hex,
        "form_type": "report_upload",
        "full_name": "Asha Patel",
        "phone_number": "+919876543210",
        "consent": True,
        "files_expected": 2,
    }
    body.update(overrides)
    raw = json.dumps(body).encode()
    ts = str(int(time.time()))
    response = await client.post(
        SUBMIT,
        content=raw,
        headers={"X-Web-Timestamp": ts, "X-Web-Signature": compute_signature(SECRET, ts, raw)},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _upload(client: AsyncClient, ticket: str, name: str, content: bytes, origin: str | None = SITE):
    headers = {"Origin": origin} if origin else {}
    return await client.post(UPLOAD, data={"ticket": ticket}, files={"file": (name, content)}, headers=headers)


# --- Upload pass ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pass_is_returned_only_when_files_are_announced(client: AsyncClient):
    with_files = await _submit(client)
    assert with_files["upload_ticket"] and with_files["upload_expires_at"]
    without = await _submit(client, form_type="contact", files_expected=0)
    assert without["upload_ticket"] is None


@pytest.mark.asyncio
async def test_replayed_submission_returns_no_new_pass(client: AsyncClient):
    body_id = uuid.uuid4().hex
    first = await _submit(client, request_id=body_id)
    second = await _submit(client, request_id=body_id)
    assert first["upload_ticket"] and second["upload_ticket"] is None
    enquiry = await WebEnquiry.find_one()
    assert enquiry.upload_ticket_hash and first["upload_ticket"] not in enquiry.upload_ticket_hash


@pytest.mark.asyncio
async def test_report_form_needs_a_file_and_contact_form_takes_none(client: AsyncClient):
    for overrides in ({"files_expected": 0}, {"form_type": "contact", "files_expected": 1}, {"files_expected": 6}):
        raw = json.dumps(
            {
                "request_id": uuid.uuid4().hex,
                "form_type": "report_upload",
                "full_name": "Asha Patel",
                "phone_number": "+919876543210",
                "consent": True,
                **overrides,
            }
        ).encode()
        ts = str(int(time.time()))
        response = await client.post(
            SUBMIT, content=raw, headers={"X-Web-Timestamp": ts, "X-Web-Signature": compute_signature(SECRET, ts, raw)}
        )
        assert response.status_code == 422, overrides


# --- Uploading ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upload_is_stored_privately_with_admin_access_url(client: AsyncClient, tmp_path):
    accepted = await _submit(client)
    response = await _upload(client, accepted["upload_ticket"], "MRI report.pdf", PDF)
    assert response.status_code == 201, response.text
    assert response.headers["access-control-allow-origin"] == SITE

    enquiry = await WebEnquiry.find_one()
    assert len(enquiry.files) == 1
    stored = enquiry.files[0]
    assert stored.original_name == "MRI report.pdf"
    assert stored.content_type == "application/pdf"
    assert stored.size_bytes == len(PDF)
    assert stored.access_url == f"https://api.example.test/api/v1/web-enquiries/{enquiry.id}/files/{stored.id}"
    assert "MRI" not in stored.stored_name  # random name on disk
    on_disk = tmp_path / "files" / str(enquiry.id) / stored.stored_name
    assert on_disk.read_bytes() == PDF


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,content",
    [("scan.png", PNG), ("study.zip", ZIP), ("image.dcm", DICOM), ("photo.heic", HEIC), ("photo.jpeg", b"\xff\xd8\xff" + b"x" * 50)],
)
async def test_every_allowed_type_is_accepted(client: AsyncClient, name: str, content: bytes):
    accepted = await _submit(client)
    response = await _upload(client, accepted["upload_ticket"], name, content)
    assert response.status_code == 201, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,content",
    [
        ("fake.pdf", b"MZ\x90\x00 this is an exe" + b"x" * 200),  # wrong real type
        ("scan.pdf", PNG),  # name does not match the real type
        ("script.html", b"<html><script>alert(1)</script>"),
        ("empty.pdf", b""),
    ],
)
async def test_unsafe_or_mismatched_files_are_rejected(client: AsyncClient, tmp_path, name: str, content: bytes):
    accepted = await _submit(client)
    response = await _upload(client, accepted["upload_ticket"], name, content)
    assert response.status_code == 422
    enquiry = await WebEnquiry.find_one()
    assert enquiry.files == []


@pytest.mark.asyncio
async def test_too_large_file_is_rejected_and_nothing_left_on_disk(client: AsyncClient, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "web_enquiry_max_file_bytes", 100 * 1024)
    accepted = await _submit(client)
    response = await _upload(client, accepted["upload_ticket"], "big.pdf", b"%PDF-" + b"x" * (200 * 1024))
    assert response.status_code == 413
    enquiry = await WebEnquiry.find_one()
    assert enquiry.files == []
    folder = tmp_path / "files" / str(enquiry.id)
    assert not folder.exists() or list(folder.iterdir()) == []


@pytest.mark.asyncio
async def test_no_more_files_than_announced(client: AsyncClient):
    accepted = await _submit(client, files_expected=1)
    assert (await _upload(client, accepted["upload_ticket"], "a.pdf", PDF)).status_code == 201
    assert (await _upload(client, accepted["upload_ticket"], "b.pdf", PDF)).status_code == 409


@pytest.mark.asyncio
async def test_wrong_or_expired_pass_is_refused(client: AsyncClient):
    accepted = await _submit(client)
    assert (await _upload(client, "not-the-pass", "a.pdf", PDF)).status_code == 401

    enquiry = await WebEnquiry.find_one()
    await enquiry.set({WebEnquiry.upload_ticket_expires_at: datetime.now(UTC) - timedelta(seconds=1)})
    assert (await _upload(client, accepted["upload_ticket"], "a.pdf", PDF)).status_code == 401


@pytest.mark.asyncio
async def test_other_websites_cannot_upload(client: AsyncClient):
    accepted = await _submit(client)
    response = await _upload(client, accepted["upload_ticket"], "a.pdf", PDF, origin="https://evil.example")
    assert response.status_code == 403
    assert "access-control-allow-origin" not in response.headers


# --- Admin-only access --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_files_are_readable_only_by_admins(client: AsyncClient, auth_headers: dict):
    accepted = await _submit(client)
    await _upload(client, accepted["upload_ticket"], "MRI report.pdf", PDF)
    await _upload(client, accepted["upload_ticket"], "study.zip", ZIP)
    enquiry = await WebEnquiry.find_one()
    pdf, zip_file = enquiry.files
    pdf_path = f"/api/v1/web-enquiries/{enquiry.id}/files/{pdf.id}"

    assert (await client.get(pdf_path)).status_code == 401
    assert (await client.get(pdf_path, headers={"Authorization": "Bearer not-a-token"})).status_code == 401

    shown = await client.get(pdf_path, headers=auth_headers)
    assert shown.status_code == 200
    assert shown.content == PDF
    assert shown.headers["content-type"].startswith("application/pdf")
    assert shown.headers["content-disposition"].startswith("inline")
    assert shown.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in shown.headers["cache-control"]

    downloaded = await client.get(f"{pdf_path}?download=true", headers=auth_headers)
    assert downloaded.headers["content-disposition"].startswith("attachment")
    zipped = await client.get(f"/api/v1/web-enquiries/{enquiry.id}/files/{zip_file.id}", headers=auth_headers)
    assert zipped.headers["content-disposition"].startswith("attachment")

    missing = await client.get(f"/api/v1/web-enquiries/{enquiry.id}/files/nope", headers=auth_headers)
    assert missing.status_code == 404

    detail = await client.get(f"/api/v1/web-enquiries/{enquiry.id}", headers=auth_headers)
    files = detail.json()["files"]
    assert [f["original_name"] for f in files] == ["MRI report.pdf", "study.zip"]
    assert "stored_name" not in files[0]
    assert "upload_ticket_hash" not in detail.json()
