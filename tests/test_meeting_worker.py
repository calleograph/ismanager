import secrets
from unittest.mock import patch

from app import create_app, meeting_store, meeting_worker, worker
from app.auth import reveal
from app.db import get_db
from test_platform import first_login, token


TRANSCRIPT = "Обсудили резервное копирование базы. Договорились проверить восстановление. Подготовим учебную копию. Когда назначить проверку?"


def app_at(path):
    return create_app({"TESTING": True, "SECRET_KEY": secrets.token_hex(32), "DATA_DIR": path})


def test_uploaded_recording_enqueues_and_generates_both_html_files(tmp_path):
    app = app_at(tmp_path)
    with app.app_context():
        db = get_db()
        with db:
            db.execute("INSERT INTO users(id,identity,username,display_name,admin) VALUES(1,'fixture','','',0)")
            db.execute("INSERT INTO transcripts(id,owner,filename) VALUES('record',1,'test.wav')")
            db.execute("UPDATE meeting_settings SET map_enabled=1")

        def recognized(_file, _engine, _progress, *, timestamps):
            timestamps.append("[00:00:04.000 – 00:00:20.000] " + TRANSCRIPT + "\n")
            return TRANSCRIPT

        with patch.object(worker, "transcribe", recognized):
            assert worker.work(db, tmp_path, None)
        assert dict(meeting_store.find(db, "record")) == {"state": "queued", "error": "", "has_map": 0}
        assert db.execute("SELECT body FROM transcripts").fetchone()[0] == TRANSCRIPT
        assert meeting_worker.work(db, app.secret_key)
        assert not meeting_worker.work(db, app.secret_key)
        assert meeting_store.find(db, "record")["state"] == "done"
        protocol = meeting_store.download(db, "record", "protocol")
        assert "Протокол встречи" in protocol and "00:00:04" in protocol and "восстановление" in protocol
        meeting_map = meeting_store.download(db, "record", "map")
        assert "Карта встречи" in meeting_map
        assert db.execute("SELECT source FROM meeting_outputs").fetchone()[0] == ""


def test_admin_config_is_private_and_preserves_or_revokes_stored_key(tmp_path):
    app = app_at(tmp_path)
    client, _ = first_login(app)
    form = "/admin/meeting-settings"
    values = {"endpoint": "http://localhost:8111/v1", "model": "example", "map_enabled": "on"}
    csrf = token(client.get("/admin/"))
    key = "fixture-" + secrets.token_hex(20)
    assert app.test_client().post(form, data={**values, "api_key": key}).status_code == 302
    assert client.post(form, data={**values, "api_key": key, "csrf_token": csrf}).status_code == 302
    page = client.get("/admin/?meetings=1")
    assert key not in page.text and "Ключ сохранён" in page.text
    with app.app_context():
        row = meeting_store.settings(get_db())
        assert row["map_enabled"] == 1 and row["api_key"] != key and reveal(row["api_key"]) == key
    assert client.post(form, data={**values, "csrf_token": csrf}).status_code == 302
    with app.app_context():
        assert reveal(meeting_store.settings(get_db())["api_key"]) == key
    assert client.post(form, data={**values, "endpoint": "https://other.example/v1", "csrf_token": csrf}).status_code == 302
    with app.app_context():
        assert meeting_store.settings(get_db())["api_key"] == ""
