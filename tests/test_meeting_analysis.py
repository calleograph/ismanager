import copy
import json
import time
from types import SimpleNamespace

import pytest

from app import meeting_analysis


def _lines(*texts):
    return [SimpleNamespace(position=position, text=text) for position, text in enumerate(texts)]


def test_long_utterance_keeps_the_source_and_only_measures_bounded_tails(monkeypatch):
    source = ("Проверим график работ " * 12000).strip()
    dump = meeting_analysis._dump

    def bounded_dump(row):
        assert len(row["text"]) <= 800
        return dump(row)

    monkeypatch.setattr(meeting_analysis, "_dump", bounded_dump)
    parts = list(meeting_analysis._split_rows([{"id": 8, "text": source}], 800))
    assert all(part["id"] == 8 and len(dump(part)) <= 800 for part in parts)
    assert " ".join(part["text"] for part in parts) == source


def _run(lines, request, *, profile=None, **options):
    return meeting_analysis.analyze(
        lines, profile or {"id": 1}, request, deadline=time.monotonic() + 10, **options,
    )


def _record():
    return {
        "title": "Подготовка музейной выставки",
        "summary": "Срок для подачи заявки установлен площадкой. Состав экспозиции пока обсуждается.",
        "topics": [
            {"id": "exhibition", "title": "Условия площадки", "summary": "Площадка объявила срок подачи заявки.",
             "phase": "Сообщение площадки", "sources": [2]},
            {"id": "layout", "title": "Состав экспозиции", "summary": "Рассматривается уменьшенный формат.",
             "phase": "Внутреннее обсуждение", "parent": "exhibition", "sources": [3, 4]},
        ],
        "items": [
            {"kind": "requirement", "topic": "exhibition", "text": "Подать заявку не позднее срока площадки.",
             "due": "до 12.08.2026", "sources": [2]},
            {"kind": "question", "topic": "layout", "text": "Уточнить, откуда появилась дата 14.08.2026.",
             "sources": [3]},
            {"kind": "proposal", "topic": "layout", "text": "Уменьшить число стендов.", "sources": [4]},
        ],
    }


def test_ungrouped_dialogue_uses_editorial_semantics_and_reviews_corrections():
    calls = []

    def model(profile, purpose, system, raw, schema, deadline, max_tokens):
        payload = json.loads(raw)
        calls.append((purpose, system, payload))
        if "record" in payload:
            report = payload["record"]
            return json.dumps({"issues": ["Уменьшение экспозиции предложено, решения о нём нет."]
                               if report["items"][-1]["kind"] == "decision" else []})
        report = _record()
        if "review_notes" not in payload:
            report["items"][-1]["kind"] = "decision"
        return json.dumps(report)

    result = _run(_lines(
        "Слышно? Добрый день.",
        "Площадка: заявку нужно подать до 12.08.2026.",
        "Мы остались своей командой. Почему в заметке стоит 14.08.2026? Нужно уточнить.",
        "Можно сократить число стендов, но пока ничего не утверждаем. Всем пока.",
    ), model)

    assert [row["kind"] for row in result["items"]] == ["requirement", "question", "proposal"]
    assert result["items"][0]["due"] == "до 12.08.2026"
    assert result["items"][1]["due"] == result["items"][2]["assignee"] == ""
    assert result["topics"][1]["parent"] == "exhibition"
    assert len(calls) == 4
    assert calls[0][2]["sources"][1]["id"] == 2
    assert "Удаляй повторы, слова-паразиты и технический шум" in calls[0][1]
    assert calls[1][2]["record"]["items"][2]["review_index"] == 3
    assert calls[1][2]["record"]["items"][2]["sources"] == [4]
    assert "Пустой срок или ответственный допустимы" in calls[1][1]
    assert "нет" in calls[2][2]["review_notes"][0]


@pytest.mark.parametrize("damage", ["invalid json", "missing fields", "unknown citation", "misassigned date", "topic cycle"])
def test_unverifiable_response_recovers_grounded_content_in_bounded_attempts(damage):
    calls = []

    def model(*args):
        calls.append(args)
        if "record" in json.loads(args[3]):
            return '{"issues":[]}'
        report = _record()
        if damage == "invalid json":
            return "{ private provider message"
        if damage == "missing fields":
            return "{}"
        if damage == "unknown citation":
            report["items"][0]["sources"] = [25]
        if damage == "misassigned date":
            report["items"][0]["due"] = "до 14.08.2026"
        if damage == "topic cycle":
            report["topics"][0]["parent"] = "layout"
        return json.dumps(report)

    result = _run(_lines("Привет", "Срок до 12.08.2026.", "В заметке 14.08.2026.", "Кажется, есть другой вариант."), model)
    assert result["limited"]
    if damage in {"invalid json", "missing fields"}:
        assert result["items"] == [] and len(calls) == 2
        assert result["topics"][1]["summary"] == "Срок до 12.08.2026."
    else:
        assert len(calls) == 3
        assert "proposal" in {item["kind"] for item in result["items"]}
        assert all(item["sources"] != [25] and item["due"] != "до 14.08.2026" for item in result["items"])



def test_persistent_scoped_objection_removes_the_disputed_claim_from_both_views():
    def model(profile, purpose, system, raw, schema, deadline, max_tokens):
        if "record" in json.loads(raw):
            return '{"issues":["Пункт 3: предложение ошибочно оформлено решением."]}'
        report = _record()
        report["title"] = report["topics"][1]["summary"] = "Стенды решено убрать"
        report["items"][2]["kind"] = "decision"
        return json.dumps(report)

    result = _run(_lines(
        "Добрый день.", "Площадка: заявку нужно подать до 12.08.2026.",
        "Почему в заметке стоит 14.08.2026?", "Предлагаю убрать стенды.",
    ), model)
    assert result["limited"]
    assert [item["kind"] for item in result["items"]] == ["requirement", "question"]
    assert "решено убрать" not in json.dumps(result, ensure_ascii=False)


def test_empty_outcome_is_confirmed_and_optional_reviewer_failure_uses_primary():
    calls = []

    def model(profile, purpose, system, raw, schema, deadline, max_tokens):
        calls.append((profile["id"], purpose))
        if purpose == "map":
            raise ValueError("connection unavailable")
        if "record" in json.loads(raw):
            return '{"issues":[]}'
        return '{"title":"","summary":"","topics":[],"items":[]}'

    result = _run(_lines("Добрый день. Звука нет. Пока."), model, map_profile={"id": 10})
    assert result == {"title": "", "summary": "", "topics": [], "items": []}
    assert calls == [(1, "protocol"), (10, "map"), (1, "protocol")]


@pytest.mark.parametrize("broken_merge", [False, True])
def test_long_record_includes_context_and_combines_checks_without_losing_parts(broken_merge):
    chunk_sources = []
    merged = []

    def model(profile, purpose, system, raw, schema, deadline, max_tokens):
        payload = json.loads(raw)
        if "record" in payload:
            return '{"issues":[]}'
        sources = payload["sources"]
        if isinstance(sources, dict):
            assert set(sources) == {"before", "main", "after"}
            chunk_sources.append(sources)
            number = sources["main"][0]["id"]
            return json.dumps({
                "title": "Работы на выставке", "summary": f"Обсудили условия секции {number}.",
                "topics": [{"id": f"section-{number}", "title": f"Секция {number}",
                            "summary": f"Секция {number} работает по своему графику.", "sources": [number]}],
                "items": [],
            })
        assert "позднее уточнение" in system
        topics = [copy.deepcopy(topic) for block in sources for topic in block["topics"]]
        merged.append(topics)
        if broken_merge:
            return "{}"
        return json.dumps({"title": "График выставки", "summary": "У секций отдельные графики.", "topics": topics, "items": []})

    lines = _lines(*[f"Обсудили условия секции {i}. " + "Детали подготовки площадки. " * 27 for i in range(1, 27)])
    result = _run(lines, model, profile={"id": 5, "context_window": 8192})
    assert len(chunk_sources) > 2 and merged
    assert chunk_sources[1]["before"] == chunk_sources[0]["main"][-1:]
    assert chunk_sources[0]["after"] == chunk_sources[1]["main"][:1]
    assert {topic["sources"][0] for topic in result["topics"]} == {chunk["main"][0]["id"] for chunk in chunk_sources}
    assert bool(result.get("limited")) == broken_merge
