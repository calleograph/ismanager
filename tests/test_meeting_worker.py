import json
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import patch

from app import create_app, llm_catalog, meeting_store, meeting_worker, worker
from app.db import get_db
from app.llm_client import Completion, LlmError
from test_platform import first_login, token


TRANSCRIPT = "Обсудили резервное копирование базы. Договорились проверить восстановление. Подготовим учебную копию. Когда назначить проверку?"


RECORD = {
    "title": "Восстановление базы из резервной копии",
    "summary": "Согласована проверка восстановления, срок пока открыт.",
    "topics": [{"id": "backup", "title": "Резервное копирование", "summary": "Проверят восстановление базы.",
                "phase": "", "parent": "", "related": [], "sources": [1, 2]}],
    "items": [{"kind": "decision", "topic": "backup", "text": "Провести проверку восстановления.",
               "due": "", "assignee": "", "sources": [2]}],
}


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

        def recognized(_file, _engine, _progress, *, timestamps, check_active):
            timestamps.append("[00:00:04.000 – 00:00:20.000] " + TRANSCRIPT + "\n")
            return TRANSCRIPT

        with patch.object(worker, "transcribe", recognized):
            assert worker.work(db, tmp_path, None)
        assert meeting_store.find(db, "record")["state"] == "queued"
        assert db.execute("SELECT body FROM transcripts").fetchone()[0] == TRANSCRIPT
        assert meeting_worker.work(db, app.secret_key)
        failed = meeting_store.find(db, "record")
        assert failed["state"] == "failed" and "назначьте модель" in failed["error"]
        assert meeting_store.download(db, "record", "protocol") is None
        endpoint = "http://127.0.0.1:8888/v1"
        profile = llm_catalog.save_profile(db, app.secret_key, {
            "name": "protocol", "model": "protocol", "base_url": endpoint, "allow_http": True,
        })
        llm_catalog.save_settings(db, {"protocol": profile})
        with db:
            meeting_store.request(db, "record")

        def respond(_profile, _system, prompt, **_options):
            result = {"issues": []} if "record" in json.loads(prompt) else RECORD
            return Completion(json.dumps(result), 10, 20, 33, "stop", 6000)

        with patch.object(meeting_worker, "complete", respond):
            assert meeting_worker.work(db, app.secret_key)
        assert not meeting_worker.work(db, app.secret_key)
        assert meeting_store.find(db, "record")["state"] == "done"
        protocol = meeting_store.download(db, "record", "protocol")
        assert "Протокол встречи" in protocol and "00:00:04" in protocol and "восстановление" in protocol
        meeting_map = meeting_store.download(db, "record", "map")
        assert "Карта встречи" in meeting_map
        assert db.execute("SELECT source FROM meeting_outputs").fetchone()[0] == ""
        with db:
            db.execute("UPDATE transcripts SET revision=revision+1 WHERE id='record'")
            meeting_store.request(db, "record", regenerate=True)
        with patch.object(meeting_worker, "complete", side_effect=LlmError("timeout")):
            assert meeting_worker.work(db, app.secret_key)
        rebuilt = meeting_store.find(db, "record")
        assert rebuilt["state"] == "failed" and rebuilt["has_protocol"]
        assert meeting_store.download(db, "record", "protocol") == protocol


def test_admin_can_enable_map_from_existing_overview(tmp_path):
    app = app_at(tmp_path)
    client, _ = first_login(app)
    form = "/admin/meeting-settings"
    csrf = token(client.get("/admin/"))
    assert app.test_client().post(form, data={"map_enabled": "on"}).status_code == 302
    assert client.post(form, data={"map_enabled": "on", "csrf_token": csrf}).status_code == 302
    page = client.get("/admin/?meetings=1")
    assert "/admin/llm/" in page.text
    with app.app_context():
        assert meeting_store.settings(get_db())["map_enabled"] == 1


def test_worker_uses_three_assignments_and_records_only_request_metadata(tmp_path):
    received = []

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            purpose = body["model"]
            received.append((purpose, body, self.headers.get("Authorization"), self.headers.get("X-Tenant")))
            prompt = json.loads(body["messages"][-1]["content"])
            if "record" in prompt:
                value = {"issues": []}
            elif purpose == "summary":
                value = {"summary": "Согласовано испытание восстановления базы."}
            else:
                value = RECORD
            response = {"choices": [{"message": {"content": json.dumps(value)}}],
                        "usage": {"prompt_tokens": 15, "completion_tokens": 11}}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())

        def log_message(self, *_):
            pass

    app = app_at(tmp_path)
    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as gateway, app.app_context():
        thread = Thread(target=gateway.serve_forever, daemon=True)
        thread.start()
        try:
            db = get_db()
            endpoint = f"http://127.0.0.1:{gateway.server_port}/v1"
            ids = {task: llm_catalog.save_profile(db, app.secret_key, {
                "name": task, "model": task, "base_url": endpoint, "allow_http": True,
                "api_key": "test-key-" + task, "headers": {"X-Tenant": "test-tenant"},
                "supports_json": True, "temperature": 0.2, "context_window": 8192,
                "protocol_max_tokens": 800, "summary_max_tokens": 700, "map_max_tokens": 600,
            }) for task in llm_catalog.TASKS}
            llm_catalog.save_settings(db, ids)
            with db:
                db.execute("INSERT INTO users(id,identity,username,display_name,admin) VALUES(1,'fixture','','',0)")
                db.execute("INSERT INTO transcripts(id,owner,filename) VALUES('api-record',1,'test.wav')")
                db.execute("UPDATE meeting_settings SET map_enabled=1")
                meeting_store.enqueue(db, transcript_id="api-record",
                                      transcript=TRANSCRIPT + " Контакт fixture@example.org. Пароль: otter-example-997.")
            assert meeting_worker.work(db, app.secret_key)
            record = meeting_store.find(db, "api-record")
            assert record["state"] == "done" and record["has_map"]
            protocol, meeting_map = [meeting_store.download(db, "api-record", kind) for kind in ("protocol", "map")]
            assert "Резервное копирование" in protocol and "Главное за встречу" in protocol
            assert "Резервное копирование" in meeting_map
            assert "Согласовано испытание восстановления базы." in protocol and "Согласовано испытание восстановления базы." in meeting_map
            purposes = ["protocol", "map", "summary", "protocol"]
            assert [item[0] for item in received] == purposes
            assert all(value not in json.dumps(received) for value in ("fixture@example.org", "otter-example-997"))
            assert [(auth, header) for _, _, auth, header in received] == [
                ("Bearer test-key-" + purpose, "test-tenant") for purpose in purposes
            ]
            assert [body["max_tokens"] for _, body, _, _ in received] == [800, 500, 600, 500]
            events = db.execute("SELECT task,ok,input_tokens,output_tokens,error FROM llm_events ORDER BY id").fetchall()
            assert [tuple(event) for event in events] == [(purpose, 1, 15, 11, "") for purpose in purposes]
        finally:
            gateway.shutdown()
            thread.join()
