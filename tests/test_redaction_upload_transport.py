from contextlib import closing
import io
import re
import secrets

import pytest

from app import create_app, redaction, redaction_batch
from app.db import get_db
from app.privacy.files import ProjectionLimitError


@pytest.fixture
def browser(tmp_path):
    app = create_app(dict(TESTING=True, SECRET_KEY=secrets.token_hex(32), DATA_DIR=tmp_path))
    client = app.test_client()
    html = client.get("/redaction/").get_data(as_text=True)
    csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)[1]
    return app, client, csrf


def document(ext="csv", body=b"field;value\nexample;private"):
    return {"file": (io.BytesIO(body), f"example.{ext}")}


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
    assert "выберите файлы и повторите отправку" in stale.json["error"]
    with app.app_context():
        assert not get_db().execute("SELECT 1 FROM sqlite_schema WHERE name='redactions'").fetchone()


def test_native_and_header_uploads_return_verifiable_results_without_storage(browser, monkeypatch):
    app, client, csrf = browser
    seen = []

    def extract(descriptor, ext, **options):
        assert isinstance(descriptor, int)
        text, note, masks = real_extract(descriptor, ext, **options)
        seen.append((ext, text))
        return text, note, masks

    real_extract = redaction.extract_isolated
    monkeypatch.setattr(redaction, "extract_isolated", extract)
    monkeypatch.setattr(redaction, "analyze_document", lambda *args, **kwargs: ("Проверено", {}, []))
    nonce = secrets.token_hex(16)
    native = client.post("/redaction/", data={**document("txt"), "csrf_token": csrf, "nonce": nonce})
    assert native.status_code == 200
    assert "Проверено" in native.get_data(as_text=True)
    enhanced = {"X-CSRF-Token": csrf, "X-IS-Fragment": "redaction-form",
                "Accept": "application/json, text/html;q=0.9"}
    for upload_nonce in (nonce, secrets.token_hex(16)):
        response = client.post("/redaction/", data={**document("txt"), "nonce": upload_nonce}, headers=enhanced)
        assert response.status_code == 200
        assert response.headers["X-IS-Fragment"] == "redaction-form"
        assert "Проверено" in response.get_data(as_text=True)
    assert seen == [("txt", "field;value\nexample;private")] * 3
    with app.app_context():
        assert not get_db().execute("SELECT 1 FROM sqlite_schema WHERE name='redactions'").fetchone()


def test_inline_progress_is_owner_scoped_and_deleted_after_response(browser, monkeypatch):
    app, client, csrf = browser
    observer, other = app.test_client(), app.test_client()
    cookie = app.config["SESSION_COOKIE_NAME"]
    observer.set_cookie(cookie, client.get_cookie(cookie).value)
    other.get("/redaction/")
    nonce = secrets.token_hex(16)
    url = f"/redaction/progress/{nonce}"
    assert observer.get(url).status_code == 204

    def extract(*args, **kwargs):
        state = observer.get(url).json
        assert state["phase"] == "reading" and state["progress"] is None
        assert other.get(url).status_code == 204
        return "исходник", "", 0

    def analyze(*args, on_progress, **kwargs):
        assert observer.get(url).json["phase"] == "checking"
        on_progress(78)
        assert observer.get(url).json["progress"] == 78
        assert other.get(url).status_code == 204
        return "Проверено", {}, []

    monkeypatch.setattr(redaction, "extract_isolated", extract)
    monkeypatch.setattr(redaction, "analyze_document", analyze)
    response = client.post("/redaction/", data={**document("txt"), "nonce": nonce}, headers={
        "X-CSRF-Token": csrf, "X-IS-Fragment": "redaction-form",
    })
    assert response.status_code == 200 and observer.get(url).status_code == 204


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
    assert "Файл или текст не получен." in lost_file.json["error"]


@pytest.mark.parametrize(("ext", "body"), [("csv", b"header;value\nrow;private"), ("txt", b"a" * 257)])
def test_single_background_upload_works_in_both_modes_without_rendering_result(browser, monkeypatch, ext, body):
    app, client, csrf = browser
    monkeypatch.setattr(redaction_batch, "INLINE_FILE_BYTES", 256)
    nonce = secrets.token_hex(16)
    native = client.post("/redaction/", data={**document(ext, body), "csrf_token": csrf, "nonce": nonce})
    assert native.status_code == 303
    where = native.location
    enhanced = client.post("/redaction/", data={**document(ext, body), "nonce": nonce}, headers={
        "X-CSRF-Token": csrf, "X-IS-Fragment": "redaction-form", "Accept": "application/json",
    })
    assert enhanced.status_code == 202 and enhanced.json["url"] == where
    assert enhanced.headers["X-IS-Fragment"] == "redaction-queued"
    initial = client.get(where).get_data(as_text=True)
    assert "Обезличивание файла" in initial and "В очереди" in initial
    assert 'id="batch-upload"' not in initial
    assert client.post(where + "/files", data={**document(), "csrf_token": csrf}).status_code == 409
    large_text = "Проверенный результат.\n" * 125_000

    def redact(path, extension, *, on_extracted, on_progress, check_active):
        assert path.read_bytes() == body and extension == ext
        assert db.execute("SELECT state,extracted FROM redaction_batch_files").fetchone()[:] == ("running", 0)
        reading = client.get(where, headers={"X-IS-Fragment": "batch-results"}).get_data(as_text=True)
        assert "Извлечение текста" in reading and 'max="100"></progress>' in reading
        on_extracted()
        assert db.execute("SELECT state,extracted FROM redaction_batch_files").fetchone()[:] == ("running", 1)
        on_progress(78)
        checking = client.get(where, headers={"X-IS-Fragment": "batch-results"}).get_data(as_text=True)
        assert "Обезличивание и проверка — 78%" in checking and 'max="100" value="78"' in checking
        return large_text, {"secret": 2}, []

    monkeypatch.setattr(redaction_batch, "redact_file", redact)
    with app.app_context():
        directory = redaction_batch.temp_directory()
        assert not get_db().execute("SELECT 1 FROM sqlite_schema WHERE name='redactions'").fetchone()
    with closing(redaction_batch.connect_temp(directory)) as db:
        assert db.execute("SELECT count(*) FROM redaction_batches").fetchone()[0] == 1
        assert redaction_batch.work(db, directory)
    result = client.get(where).get_data(as_text=True)
    assert "Скачать TXT" in result and "Замен 2" in result
    assert "Скачать готовые TXT в ZIP" not in result and "Проверенный результат" not in result
    assert where not in client.get("/redaction/").get_data(as_text=True)
    with client.get(where + "/files/1/download", buffered=False) as download:
        assert download.is_streamed and download.status_code == 200
        assert b"".join(download.response).decode() == large_text
    assert client.get(where + "/files/1/download").status_code == 404


def test_custom_table_processing_never_stores_the_glossary(browser, monkeypatch):
    app, client, csrf = browser

    def too_big(*args, inline, **kwargs):
        assert inline
        raise ProjectionLimitError("test projection limit")

    monkeypatch.setattr(redaction, "extract_isolated", too_big)
    response = client.post("/redaction/", data={**document(), "csrf_token": csrf, "glossary": "internal name"})
    assert response.status_code == 422
    body = response.get_data(as_text=True)
    assert "по полному профилю" in body and "internal name" not in body
    with app.app_context():
        assert redaction_batch.get_temp_db().execute("SELECT count(*) FROM redaction_batches").fetchone()[0] == 0
