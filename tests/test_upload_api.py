from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import sheet_data_automation.api.app as api_app
import sheet_data_automation.api.jobs as api_jobs
import sheet_data_automation.oneoff.importers as importers
from sheet_data_automation.api.app import app

ROOT = Path(__file__).resolve().parents[1]
PDFS = {
    "cacmai": ROOT / "Doc13L-108.pdf",
    "ieema-conductor": ROOT / "01-10-2026.pdf",
    "ieema-cables": ROOT / "01-10-2026 (1).pdf",
    "ieema-mvcc": ROOT / "October 2026.pdf",
    "cacmai-nov": ROOT / "Doc13L-109A.pdf",
}
KEY = {"x-api-key": "secret"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("SHEET_DATA_API_KEY", "secret")
    calls: list[bool] = []

    formats: list[tuple] = []

    class FakeSheet:
        def format(self, rng, fmt):
            formats.append((rng, fmt["numberFormat"]["pattern"]))

    def fake_sync(_ws, rows, *, apply, **_kw):
        calls.append(apply)
        return {"dates": len(rows), "rows": 1, "cells": 2, "missing": 0,
                "missing_dates": [], "preview": [{"date": "2026-10-01", "row": 5, "changes": {"C": 1}}]}

    submitted: list[tuple] = []
    form_rows = [["Timestamp", "Email Address", "year", "Month", "Type of Circular", "link attachment"]]

    def fake_submit(_config, form_type, month, filename, data):
        submitted.append((form_type, month, filename))
        return {"ok": True, "url": "https://drive.google.com/open?id=new"}

    monkeypatch.setattr(importers, "open_worksheet", lambda *_a, **_k: FakeSheet())
    monkeypatch.setattr(importers, "load_app_config", lambda: object())
    monkeypatch.setattr(importers, "sync_rows", fake_sync)
    monkeypatch.setattr(importers, "_read_form_rows", lambda _app: form_rows)
    monkeypatch.setattr(importers, "load_archive_config", lambda: object())
    monkeypatch.setattr(importers, "submit_pdf", fake_submit)
    test_client = TestClient(app)
    test_client.sync_calls = calls  # type: ignore[attr-defined]
    test_client.formats = formats  # type: ignore[attr-defined]
    test_client.submitted = submitted  # type: ignore[attr-defined]
    test_client.form_rows = form_rows  # type: ignore[attr-defined]
    return test_client


def _post(client: TestClient, kind: str, data: bytes, apply: bool = False, headers=KEY):
    return client.post(
        f"/api/v1/uploads/{kind}",
        files={"file": ("x.pdf", data, "application/pdf")},
        data={"apply": "true" if apply else "false"},
        headers=headers,
    )


def test_index_served(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "Circular upload" in response.text


def test_no_key_needed(client: TestClient) -> None:
    assert _post(client, "cacmai", b"hello", headers={}).status_code == 422


def test_unknown_kind_404(client: TestClient) -> None:
    assert _post(client, "nope", b"%PDF").status_code == 404


def test_non_pdf_422(client: TestClient) -> None:
    response = _post(client, "cacmai", b"hello")
    assert response.status_code == 422
    assert "not a PDF" in response.json()["error"]


def test_oversize_413(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_app, "MAX_PDF_BYTES", 10)
    assert _post(client, "cacmai", b"%PDF" + b"0" * 20).status_code == 413


def test_busy_409(client: TestClient) -> None:
    with api_jobs.exclusive():
        assert _post(client, "cacmai", b"%PDF").status_code == 409


@pytest.mark.parametrize("kind", PDFS)
def test_valid_pdf_validate_then_apply(client: TestClient, kind: str) -> None:
    if not PDFS[kind].is_file():
        pytest.skip("sample PDF not available")
    data = PDFS[kind].read_bytes()
    kind = "cacmai" if kind == "cacmai-nov" else kind

    check = _post(client, kind, data)
    assert check.status_code == 200, check.text
    assert check.json()["applied"] is False
    assert client.sync_calls == [False]  # type: ignore[attr-defined]
    assert client.formats == []  # type: ignore[attr-defined]

    form = check.json()["form"]
    if kind == "ieema-mvcc":
        assert form is None
    else:
        assert form["status"] == "pending"
    assert client.submitted == []  # type: ignore[attr-defined]  # preview never logs

    done = _post(client, kind, data, apply=True)
    assert done.status_code == 200
    assert client.sync_calls == [False, True]  # type: ignore[attr-defined]
    if kind == "ieema-mvcc":
        assert client.formats == [("AD5:AD5", "0.00")]  # type: ignore[attr-defined]
        assert client.submitted == []  # type: ignore[attr-defined]
    else:
        assert done.json()["form"]["status"] == "added"
        [(form_type, month, filename)] = client.submitted  # type: ignore[attr-defined]
        assert form_type == form["type"]
        assert (month.year, month.strftime("%B"), month.day) == (form["year"], form["month"], 1)
        assert filename == "x.pdf"


@pytest.mark.parametrize(
    ("pdf", "kind", "form_type"),
    [
        ("ieema-conductor", "ieema-conductor", "Ieema Conductor"),
        ("ieema-cables", "ieema-cables", "IEEMA Cable"),
        ("cacmai", "cacmai", None),
        ("cacmai-nov", "cacmai", None),
    ],
)
def test_form_type_read_from_real_pdfs(client: TestClient, pdf, kind, form_type) -> None:
    if not PDFS[pdf].is_file():
        pytest.skip("sample PDF not available")
    form = _post(client, kind, PDFS[pdf].read_bytes()).json()["form"]
    if form_type:
        assert form["type"] == form_type
    else:
        assert form["type"] in ("Cacmai-LOT 1", "Cacmai-LOT 2")


def test_already_logged_is_not_submitted_again(client: TestClient) -> None:
    if not PDFS["ieema-cables"].is_file():
        pytest.skip("sample PDF not available")
    data = PDFS["ieema-cables"].read_bytes()
    form = _post(client, "ieema-cables", data).json()["form"]
    client.form_rows.append(  # type: ignore[attr-defined]
        ["11/23/2026 15:16:24", "", str(form["year"]), form["month"], "IEEMA Cable", "https://x"]
    )
    check = _post(client, "ieema-cables", data).json()["form"]
    assert check["status"] == "already" and check["row"] == 2
    done = _post(client, "ieema-cables", data, apply=True).json()["form"]
    assert done["status"] == "already"
    assert client.submitted == []  # type: ignore[attr-defined]


def test_form_log_failure_keeps_cells(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    if not PDFS["ieema-cables"].is_file():
        pytest.skip("sample PDF not available")

    def broken(*_a, **_k):
        raise importers.FormError("Webhook returned HTTP 500")

    monkeypatch.setattr(importers, "submit_pdf", broken)
    done = _post(client, "ieema-cables", PDFS["ieema-cables"].read_bytes(), apply=True)
    assert done.status_code == 200
    assert client.sync_calls == [True]  # type: ignore[attr-defined]
    assert done.json()["form"]["status"] == "failed"
    assert "HTTP 500" in done.json()["form"]["error"]


def test_wrong_pdf_in_wrong_card(client: TestClient) -> None:
    if not PDFS["ieema-cables"].is_file():
        pytest.skip("sample PDF not available")
    response = _post(client, "ieema-conductor", PDFS["ieema-cables"].read_bytes())
    assert response.status_code == 422
    assert "IEEMA Cables circular" in response.json()["error"]
    assert client.sync_calls == []  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("kind", "pdf_kind", "label"),
    [
        ("ieema-cables", "ieema-mvcc", "IEEMA MVCC circular"),
        ("ieema-mvcc", "ieema-cables", "IEEMA Cables circular"),
    ],
)
def test_cables_and_mvcc_not_interchangeable(client: TestClient, kind, pdf_kind, label) -> None:
    if not PDFS[pdf_kind].is_file():
        pytest.skip("sample PDF not available")
    response = _post(client, kind, PDFS[pdf_kind].read_bytes())
    assert response.status_code == 422
    assert label in response.json()["error"]
