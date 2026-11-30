import io
import re
import secrets
from pathlib import Path

import pytest

from app import create_app, redaction
from app.db import get_db


@pytest.fixture
def browser(tmp_path):
    app = create_app(dict(TESTING=True, SECRET_KEY=secrets.token_hex(32), DATA_DIR=tmp_path))
    client = app.test_client()
    html = client.get("/redaction/").get_data(as_text=True)
    csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)[1]
    return app, client, csrf


def document():
    return {"file": (io.BytesIO(b"field;value\nexample;private"), "example.csv")}


def test_missing_and_stale_upload_tokens_reject_before_processing(browser, monkeypatch):
    app, client, old_token = browser

    def forbid(*args, **kwargs):
        raise AssertionError("The upload must be rejected first")

    monkeypatch.setattr(redaction, "extract_isolated", forbid)
    no_token = client.post("/redaction/", data=document())
    assert no_token.status_code == 400
    assert "Не удалось подтвердить сеанс загрузки" in no_token.get_data(as_text=True)
    assert "private" not in no_token.get_data(as_text=True)

    client.delete_cookie(app.config["SESSION_COOKIE_NAME"])
    stale = client.post("/redaction/", data=document(),
                        headers={"X-CSRF-Token": old_token, "Accept": "application/json"})
    assert stale.status_code == 400
    assert stale.headers["X-IS-Error"] == "request"
    assert "выберите файлы ещё раз" in stale.json["error"]
    with app.app_context():
        assert get_db().execute("SELECT count(*) FROM redactions").fetchone()[0] == 0


def test_native_and_header_uploads_use_same_validation_and_deduplicate(browser, monkeypatch):
    app, client, csrf = browser
    seen = []

    def extract(name, ext, **options):
        seen.append((ext, Path(name).read_bytes()))
        return "исходник", "", {}

    monkeypatch.setattr(redaction, "extract_isolated", extract)
    monkeypatch.setattr(redaction, "analyze_document", lambda *args, **kwargs: ("Проверено", {}, []))
    nonce = secrets.token_hex(16)
    native = client.post("/redaction/", data={**document(), "csrf_token": csrf, "nonce": nonce})
    assert native.status_code == 200
    assert "Проверено" in native.get_data(as_text=True)
    enhanced = {"X-CSRF-Token": csrf, "X-IS-Fragment": "redaction-form",
                "Accept": "application/json, text/html;q=0.9"}
    for upload_nonce in (nonce, secrets.token_hex(16)):
        response = client.post("/redaction/", data={**document(), "nonce": upload_nonce}, headers=enhanced)
        assert response.status_code == 200
        assert response.headers["X-IS-Fragment"] == "redaction-form"
        assert "Проверено" in response.get_data(as_text=True)
    assert seen == [("csv", b"field;value\nexample;private")] * 2
    with app.app_context():
        assert get_db().execute("SELECT count(*) FROM redactions").fetchone()[0] == 2


def test_incomplete_request_has_recovery_message(browser):
    _, client, csrf = browser
    failed = client.post("/redaction/", data=b"--input\r\n", content_type="multipart/form-data; boundary=input",
                         environ_overrides={"CONTENT_LENGTH": "1000"},
                         headers={"X-CSRF-Token": csrf, "Accept": "application/json"})
    assert failed.status_code == 400
    assert "Проверьте соединение" in failed.json["error"]
    lost_file = client.post("/redaction/", headers={"X-CSRF-Token": csrf, "Accept": "application/json",
                                                   "X-IS-Fragment": "redaction-form"})
    assert lost_file.status_code == 400
    assert "Файл не получен." in lost_file.json["error"]
