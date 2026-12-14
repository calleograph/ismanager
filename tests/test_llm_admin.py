import json
import secrets
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from app import create_app, llm_catalog
from app.db import get_db
from test_platform import first_login, token


@contextmanager
def gateway(*answers):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append((self.path, dict(self.headers), None))
            payload = json.dumps({"data": [
                {"id": "sample-B"}, {"id": "sample-A"}, {"id": "sample-A"}, {"id": "bad\nname"},
                {"id": "other", "type": "embedding"}, {"id": "test-api-key"}, {"id": "test-header-value"},
            ]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, dict(self.headers), body))
            answer = answers[min(len(calls) - 1, len(answers) - 1)] if answers else '{"status":"ok"}'
            payload = json.dumps({
                "choices": [{"message": {"content": answer}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 25, "completion_tokens": 6},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        runner = Thread(target=server.serve_forever, daemon=True)
        runner.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", calls
        finally:
            server.shutdown()
            runner.join()


def fields(base):
    return {
        "name": "Учебное подключение", "api_type": "openai_compatible", "base_url": base,
        "model": "synthetic-v1", "api_key": "test-api-key", "reasoning": "model", "enabled": "on",
        "allow_http": "on", "send_temperature": "on", "temperature": "0.25", "supports_json": "on",
        "supports_system": "on", "timeout_s": "10", "context_window": "32000", "pinned_provider": "synthetic",
        "summary_max_tokens": "510", "protocol_max_tokens": "360", "map_max_tokens": "280",
        "header_name": ["X-Project-ID", ""], "header_value": ["test-header-value", ""],
    }


def test_model_list_uses_form_without_saving_or_forwarding_secrets_on_address_change(tmp_path):
    app = create_app(dict(TESTING=True, DATA_DIR=tmp_path, SECRET_KEY=secrets.token_hex(32)))
    client, _ = first_login(app)
    path = "/admin/llm/connections/new/"
    csrf = token(client.get(path))
    with gateway() as (base, calls):
        form = fields(base) | {"action": "models", "name": "", "model": ""}
        assert client.post(path, data=form).status_code == 400
        assert not calls
        form["csrf_token"] = csrf
        response = client.post(path, data=form)
        assert response.json == {"models": ["sample-A", "sample-B"]}
        assert calls[0][0] == "/v1/models"
        assert calls[0][1]["Authorization"] == "Bearer test-api-key"
        with app.app_context():
            assert get_db().execute("SELECT 1 FROM audit WHERE event='llm.models_listed'").fetchone()
        with app.app_context():
            assert not llm_catalog.list_profiles(get_db())
        assert client.post(path, data=fields(base) | {"csrf_token": csrf}).status_code == 303
        path = "/admin/llm/connections/1/"
        form.update(api_key="", header_value=["", ""], base_url=base + "/chat/completions")
        assert client.post(path, data=form).status_code == 200
        assert calls[-1][1]["X-Project-ID"] == "test-header-value"
        assert calls[-1][1]["Authorization"] == "Bearer test-api-key"
        form.update(base_url=base + "/another")
        assert client.post(path, data=form).status_code == 200
        assert calls[-1][0] == "/v1/another/models"
        assert "Authorization" not in calls[-1][1] and "X-Project-ID" not in calls[-1][1]


def test_llm_admin_catalog_assignments_and_diagnostics(tmp_path):
    app = create_app(dict(TESTING=True, DATA_DIR=tmp_path, SECRET_KEY=secrets.token_hex(32)))
    anonymous = app.test_client()
    assert anonymous.get("/admin/llm/").location.endswith("/login")
    client, _ = first_login(app)
    for tab in ("assignments", "connections", "generation", "stats", "diagnostics"):
        page = client.get(f"/admin/llm/?tab={tab}")
        assert page.status_code == 200
        assert "Языковая модель".encode() in page.data
    csrf = token(page)
    creation = "/admin/llm/connections/new/"
    assert client.post(creation).status_code == 400

    with gateway() as (base, seen):
        initial = fields(base)
        assert client.post(creation, data=initial | {"csrf_token": csrf}).status_code == 303
        edit = client.get("/admin/llm/connections/1/")
        assert b"test-api-key" not in edit.data and b"test-header-value" not in edit.data
        assert b"X-Project-ID" in edit.data
        check = client.post("/admin/llm/connections/1/check", data={"csrf_token": csrf},
                            headers={"Accept": "application/json"}).json
        assert check["ok"] and "контрольный ответ" in check["message"]
        [exchange] = seen
        assert exchange[0] == "/v1/chat/completions"
        assert exchange[1]["Authorization"] == "Bearer test-api-key"
        assert exchange[1]["X-Project-ID"] == "test-header-value"
        assert exchange[2]["provider"] == {"only": ["synthetic"]}
        assert exchange[2]["max_tokens"] == 64 and exchange[2]["response_format"]["type"] == "json_schema"
        assert [message["content"] for message in exchange[2]["messages"]] == [
            "Это тестовое сообщение IS Manager.", 'Верни объект {"status":"ok"} по заданной схеме.',
        ]
        post = {"csrf_token": csrf}
        assignment = post | {"tab": "assignments", "protocol": "1", "summary": "same", "map": "local", "fallback": "unavailable"}
        assert client.post("/admin/llm/settings", data=assignment).status_code == 303
        generation = post | {"tab": "generation", "protocol_max_tokens": "1000", "summary_max_tokens": "800",
                             "map_max_tokens": "", "mode": "instruction", "instruction": "Выделяй подтверждённые сроки",
                             "job_limit_s": "800"}
        assert client.post("/admin/llm/settings", data=generation).status_code == 303
        response = client.post("/admin/llm/diagnostics", data=post | {"target": "task:summary"})
        assert "Модель вернула контрольный ответ" in response.get_data(as_text=True)
        assert b"test-api-key" not in response.data and b"test-header-value" not in response.data
        assert len(seen) == 2

    stats = client.get("/admin/llm/?tab=stats&task=diagnostic&days=7").get_data(as_text=True)
    assert "Учебное подключение" in stats and "Токены выхода" in stats
    assert "<td>50</td><td>12</td>" in stats
    with app.app_context():
        db = get_db()
        stored = db.execute("SELECT api_key,headers FROM llm_profiles").fetchone()
        assert "test-api-key" not in stored[0] and "test-header-value" not in stored[1]
        assert llm_catalog.settings(db)["protocol"] == 1
        assert llm_catalog.settings(db)["job_limit_s"] == 800
        assert llm_catalog.resolve(db, app.secret_key, "summary")["max_tokens"] == 510
    with app.app_context(), get_db() as db:
        db.execute("UPDATE llm_profiles SET api_key='unreadable' WHERE id=1")
    broken = client.post("/admin/llm/connections/1/check", data=post, headers={"Accept": "application/json"})
    assert broken.status_code == 422 and "Не удалось открыть секреты" in broken.json["message"]
    broken = client.post("/admin/llm/diagnostics", data=post | {"target": "task:summary"})
    assert broken.status_code == 422 and b"unreadable" not in broken.data
    assert client.post("/admin/llm/connections/1/delete", data=post).status_code == 400
    assert client.post("/admin/llm/connections/1/delete", data=post | {"confirm": "yes"}).status_code == 303
    with app.app_context():
        assert llm_catalog.settings(get_db())["protocol"] == "local"
        assert llm_catalog.list_profiles(get_db()) == []
    assert "Учебное подключение" in client.get("/admin/llm/?tab=stats").get_data(as_text=True)


def test_llm_admin_errors_preserve_settings_but_clear_secrets(tmp_path):
    app = create_app(dict(TESTING=True, DATA_DIR=tmp_path, SECRET_KEY=secrets.token_hex(32)))
    client, _ = first_login(app)
    path = "/admin/llm/connections/new/"
    csrf = token(client.get(path))
    form = fields("https://model.example.invalid/v1") | {
        "csrf_token": csrf, "header_name": ["Authorization", ""],
    }
    error = client.post(path, data=form)
    assert error.status_code == 422
    assert "Учебное подключение" in error.get_data(as_text=True)
    assert b"test-api-key" not in error.data and b"test-header-value" not in error.data


def test_non_strict_probe_reads_fenced_json_and_reports_format_separately(tmp_path):
    app = create_app(dict(TESTING=True, DATA_DIR=tmp_path, SECRET_KEY=secrets.token_hex(32)))
    client, _ = first_login(app)
    csrf = token(client.get("/admin/llm/connections/new/"))
    with gateway('```json\n{"status":"ok"}\n```', "Обычный текст") as (base, seen):
        form = fields(base) | {"csrf_token": csrf}
        del form["supports_json"]
        assert client.post("/admin/llm/connections/new/", data=form).status_code == 303
        path = "/admin/llm/connections/1/check"
        response = client.post(path, data={"csrf_token": csrf}, headers={"Accept": "application/json"})
        assert response.json["ok"] and response.json["connected"]
        assert "response_format" not in seen[0][2]
        assert seen[0][2]["messages"][-1]["content"] == 'Ответь только объектом JSON {"status":"ok"}.'
        response = client.post(path, data={"csrf_token": csrf}, headers={"Accept": "application/json"})
        assert not response.json["ok"] and response.json["connected"]
        assert response.json["message"] == "API ответил. Контрольный JSON не распознан."
        assert "Обычный текст" not in response.text
    page = client.get("/admin/llm/?tab=connections").text
    assert 'class="">API ответил. Контрольный JSON не распознан.' in page
