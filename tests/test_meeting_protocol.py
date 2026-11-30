import json
import re
from dataclasses import replace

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


def test_assigned_models_receive_only_verified_text_and_keep_evidence(monkeypatch):
    calls = []

    def mask(lines, timeout):
        return [replace(line, text=line.text.replace("fixture@example.org", "EMAIL_1")) for line in lines]

    def request(profile, purpose, system, user, schema, deadline, max_tokens):
        assert 64 <= max_tokens <= 2400
        calls.append((purpose, profile["id"], system, user, schema))
        if purpose == "summary":
            return json.dumps({"quotes": ["Нужна резервная копия для восстановления", "Неразрешённая выдуманная фраза"]})
        if purpose == "map":
            return json.dumps({"topics": [{"title": "Схемы доступа", "quote": "Обсудили схемы доступа к базе"}]})
        return json.dumps({
            "topics": [
                {"title": "Доступ к базе", "quote": "Обсудили схемы доступа к базе"},
                {"title": "Несуществующая миграция", "quote": "Обсудили схемы доступа к базе"},
            ],
            "facts": [
                {"kind": "tasks", "quote": "Нужна резервная копия для восстановления"},
                {"kind": "decisions", "quote": "Можно попробовать ночную миграцию"},
                {"kind": "decisions", "quote": "Не согласовали порядок обновления"},
            ],
        })

    monkeypatch.setattr(engine, "anonymized", mask)
    source = ("Обсудили схемы доступа к базе, адрес fixture@example.org. "
              "Нужна резервная копия для восстановления. Можно попробовать ночную миграцию. "
              "Не согласовали порядок обновления.")
    profiles = {purpose: {"id": i} for i, purpose in enumerate(engine.TASK_NAMES, 1)}
    protocol, meeting_map = engine.generate(
        source, True, profiles=profiles, request=request, instruction="Сосредоточься на восстановлении.",
    )
    assert [(purpose, identifier) for purpose, identifier, _, _, _ in calls] == [
        ("protocol", 1), ("summary", 2), ("map", 3),
    ]
    assert all("fixture@example.org" not in user and "EMAIL_1" in user for _, _, _, user, _ in calls)
    assert all("Сосредоточься" in system and schema["additionalProperties"] is False for _, _, system, _, schema in calls)
    assert "Доступ к базе" in protocol
    assert "Несуществующая миграция" not in protocol and "Неразрешённая выдуманная фраза" not in protocol
    assert "Главное за встречу" in protocol
    assert "Нужна резервная копия для восстановления." in protocol.split("<h2>Дальнейшие действия</h2>")[1]
    assert "Не согласовали" not in protocol.split("<h2>Зафиксированные решения</h2>")[1].split("</section>")[0]
    assert "Можно попробовать" not in protocol.split("<h2>Зафиксированные решения</h2>")[1].split("</section>")[0]
    data = embedded(meeting_map)["data"]
    assert data["topics"][0]["title"] == "Схемы доступа"
    assert data["highlights"] == ["Нужна резервная копия для восстановления."]


def test_model_fallback_and_failed_privacy_never_send_transcript(monkeypatch):
    source = "Решили закрыть обсуждение после проверки."

    def reject(lines, timeout):
        raise engine.MeetingProtocolError("Не удалось проверить обезличивание.")

    monkeypatch.setattr(engine, "anonymized", reject)
    profiles = {"protocol": {"id": 1}}
    def request(*args):
        pytest.fail("Неверифицированный текст нельзя отправлять.")

    protocol, _ = engine.generate(source, profiles=profiles, request=request)
    assert source in protocol and "сформированы локально" in protocol
    with pytest.raises(engine.MeetingProtocolError, match="обезличивание"):
        engine.generate(source, profiles=profiles, request=request, fallback=False)


def test_model_output_error_respects_fallback_and_disabled_map(monkeypatch):
    monkeypatch.setattr(engine, "anonymized", lambda lines, timeout: lines)
    source = "Договорились проверить сроки поставки."
    calls = []

    def request(profile, purpose, *_):
        calls.append(purpose)
        return "not JSON"

    profiles = {"protocol": {"id": 1}, "map": {"id": 2}}
    protocol, meeting_map = engine.generate(source, profiles=profiles, request=request)
    assert meeting_map is None and calls == ["protocol"]
    assert source in protocol and "выполнена локально" in protocol
    with pytest.raises(engine.MeetingProtocolError, match="параметры JSON"):
        engine.generate(source, profiles=profiles, request=request, fallback=False)


def test_disabled_summary_hides_opening():
    source = "Решили проверить готовность сервера."
    assert "Главное за встречу" not in engine.generate(source, include_summary=False)[0]


def test_long_meeting_keeps_late_decisions_and_api_requests_are_bounded():
    source = "A" * (engine.CHUNK_CHARS + 10) + "\n" + "\n".join(
        f"Обсудили отдельную тему {index}." for index in range(100)
    ) + "\nПриняли решение закрыть обсуждение."
    assert all(len("\n".join(line.text for line in block)) <= engine.CHUNK_CHARS
               for block in engine.chunks(engine.lines_from(source)))
    protocol, _ = engine.generate(source)
    assert "Приняли решение закрыть обсуждение." in protocol
