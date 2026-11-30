import json
import re
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

from app import meeting_protocol as engine


TIMED = """[00:00:05.500 – 00:00:15.050] Обсудили перенос базы. Решили принять второй вариант миграции базы.
[00:00:18.000 – 00:00:24.000] Следующий шаг — подготовить резервную копию базы.
[00:00:25.000 – 00:00:30.000] Предлагаю перенести тестирование на вечер.
[00:00:31.000 – 00:00:35.000] Не согласовали схему доступа. Как проверим права доступа?
"""


def embedded(page):
    return json.loads(re.search(r'id="ismanager-map-data">(.*?)</script>', page)[1])


def test_timed_protocol_and_interactive_map_share_facts():
    protocol, meeting_map = engine.generate(TIMED, include_map=True)
    data = embedded(meeting_map)["data"]
    assert data["meeting"]["timed"] is True
    assert data["meeting"]["duration_s"] == 35
    assert data["speakers"] == []
    intervals = [part for topic in data["topics"] for part in topic["segments"]]
    assert min(part["start_s"] for part in intervals) == 5.5
    assert max(part["end_s"] for part in intervals) == 35
    facts = {kind: [item for topic in data["topics"] for item in topic[kind]] for kind in engine.LABELS}
    for kind, phrase in {
        "decisions": "Решили принять второй вариант миграции базы.",
        "tasks": "Следующий шаг — подготовить резервную копию базы.",
        "proposals": "Предлагаю перенести тестирование на вечер.",
        "questions": "Как проверим права доступа?",
    }.items():
        assert [item["text"] for item in facts[kind]] == [phrase]
        assert phrase in protocol
    assert not any("Не согласовали" in item["text"] for group in facts.values() for item in group)
    assert "00:00:31" in protocol


def test_untimed_and_empty_documents_stay_self_contained():
    source = "Участник 2: Обсудили тестовый текст </script><img src=x onerror=alert(1)>."
    protocol, meeting_map = engine.generate(source, include_map=True)
    assert "Участник 2" not in protocol
    assert "&lt;/script&gt;&lt;img" in protocol
    assert "<img src=x" not in meeting_map
    assert "<script src=" not in meeting_map
    assert "default-src 'none'" in meeting_map
    data = embedded(meeting_map)["data"]
    assert data["meeting"]["timed"] is False
    assert data["topics"] and data["topics"][0]["sources"][0]["sec"] is None
    empty, optional = engine.generate("Хорошо. Спасибо.")
    assert "недостаточно сведений" in empty
    assert optional is None


def test_explicit_speaker_labels_are_removed_and_meeting_outcome_is_classified():
    source = "Анна: Обсудили план работ.\nИван: по итогам встречи договорились провести дополнительную проверку."
    protocol, meeting_map = engine.generate(source, include_map=True)
    data = embedded(meeting_map)["data"]
    assert not any(name in protocol or name in meeting_map for name in ("Анна", "Иван"))
    assert [item["text"] for topic in data["topics"] for item in topic["decisions"]] == [
        "по итогам встречи договорились провести дополнительную проверку."
    ]


def test_api_uses_only_verified_text_and_grounds_titles(monkeypatch):
    requests = []

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            content = json.loads(self.rfile.read(int(self.headers["content-length"])))
            requests.append((self.path, self.headers.get("Authorization"), content))
            if self.path.startswith("/redirect"):
                self.send_response(307)
                self.send_header("Location", "/v1/chat/completions")
                self.end_headers()
                return
            answer = {"topics": [
                {"title": "Доступ к базе", "quote": "обсудили доступ к базе"},
                {"title": "Доступ к секретам", "quote": "миграция в несуществующую систему"},
            ]}
            response = {"choices": [{"message": {"content": json.dumps(answer)}}]}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())

        def log_message(self, *args):
            pass

    def mask(lines):
        return [engine.Line(0, lines[0].text.replace("test@example.org", "EMAIL_1"))]

    monkeypatch.setattr(engine, "anonymized", mask)
    with HTTPServer(("127.0.0.1", 0), Gateway) as gateway:
        thread = Thread(target=gateway.serve_forever, daemon=True)
        thread.start()
        host = f"http://127.0.0.1:{gateway.server_port}"
        try:
            source = "Обсудили доступ к базе и адрес test@example.org."
            protocol, meeting_map = engine.generate(source, True, endpoint=host + "/v1", model="test", api_key="example")
            with pytest.raises(engine.MeetingProtocolError, match="Модель не вернула"):
                engine.generate(source, endpoint=host + "/redirect", model="test")
        finally:
            gateway.shutdown()
            thread.join()
    assert [path for path, _, _ in requests] == ["/v1/chat/completions", "/redirect/chat/completions"]
    assert requests[0][1] == "Bearer example"
    assert requests[0][2]["messages"][1]["content"] == "Обсудили доступ к базе и адрес EMAIL_1."
    assert "test@example.org" not in protocol
    assert [topic["title"] for topic in embedded(meeting_map)["data"]["topics"]] == ["Доступ к базе"]


@pytest.mark.parametrize("endpoint", [
    "ftp://gateway", "http://example.com", "https://user:pass@api.local",
    "https://api.local/?token=test", "http://169.254.169.254", "http://127.0.0.1:0",
])
def test_bad_endpoint_has_safe_validation_error(endpoint):
    with pytest.raises(engine.MeetingProtocolError):
        engine.validate_endpoint(endpoint)


def test_long_meeting_keeps_late_decisions_and_api_requests_are_bounded():
    source = "A" * (engine.CHUNK_CHARS + 10) + "\n" + "\n".join(
        f"Обсудили отдельную тему {index}." for index in range(100)
    ) + "\nПриняли решение закрыть обсуждение."
    assert all(len("\n".join(line.text for line in block)) <= engine.CHUNK_CHARS
               for block in engine.chunks(engine.lines_from(source)))
    protocol, _ = engine.generate(source)
    assert "Приняли решение закрыть обсуждение." in protocol
