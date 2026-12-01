import json
import os
import re
import shutil
from pathlib import Path

import pytest

from app.meeting_protocol import Line
from app.meeting_render import SECTIONS, render


def sample():
    lines = [
        Line(0, "Запуск разрешён только после испытаний."),
        Line(2, "Согласовали использовать испытательный макет."),
        Line(4, "Предстоит подготовить перечень испытаний до пятницы."),
        Line(5, "Есть сомнения в точности измерений."),
        Line(6, "Предлагается сравнить показания двух приборов."),
        Line(7, "Кто согласует методику измерений?"),
        Line(8, "Один образец уже готов."),
        Line(9, "</script><img src=x onerror=alert(1)> & условия освещения."),
    ]
    analysis = {
        "title": "Подготовка испытаний",
        "summary": "Испытания проведут на макете. До запуска требуется проверить методику.",
        "topics": [
            {"id": "pilot", "title": "Испытательный этап", "summary": "Определены условия для начала испытаний.",
             "sources": [1, 3], "phase": "Общее обсуждение", "parent": "", "related": ["method"]},
            {"id": "method", "title": "Методика измерений", "summary": "Нужно проверить точность показаний.",
             "sources": [6, 7, 8, 10], "phase": "Рабочие вопросы", "parent": "pilot", "related": []},
        ],
        "items": [
            {"kind": kind, "topic": topic, "text": message, "due": due, "assignee": "",
             "sources": sources} for kind, topic, message, due, sources in [
                ("requirement", "pilot", "Разрешение на запуск зависит от испытаний.", "", [1]),
                ("decision", "pilot", "Использовать испытательный макет.", "", [3]),
                ("action", "pilot", "Подготовить перечень испытаний.", "до пятницы", [5]),
                ("risk", "method", "Результат может зависеть от точности приборов.", "", [6, 7]),
                ("proposal", "method", "Сверить данные двух приборов.", "", [7]),
                ("question", "method", "Уточнить порядок согласования методики.", "", [8]),
                ("fact", "pilot", "Один образец готов.", "", [9]),
                ("constraint", "", "Учесть освещение.", "", [10]),
            ]
        ],
    }
    return analysis, lines


def embedded(html):
    return json.loads(re.search(r'id="ismanager-map-data">(.*?)</script>', html)[1])


def test_protocol_and_map_preserve_the_verified_facts_and_references():
    analysis, lines = sample()
    protocol, meeting_map = render(analysis, lines, True)
    data = embedded(meeting_map)["data"]
    assert analysis["title"] in protocol and data["meeting"]["title"] == analysis["title"]
    assert analysis["summary"] in protocol and data["outcome"]["text"] == analysis["summary"]
    for item in analysis["items"]:
        key, title, _ = SECTIONS[item["kind"]]
        group = next((topic for topic in data["topics"] if topic["id"] == item["topic"]), data["unassigned"])
        mapped = next(entry for entry in group[key] if entry["text"] == item["text"])
        assert title in protocol and item["text"] in protocol
        assert mapped["deadline"] == item["due"] and mapped["assignee"] == item["assignee"]
        assert [source["num"] for source in mapped["sources"]] == item["sources"]
    assert 'href="#source-5"' in protocol and 'id="source-5"' in protocol
    assert "Ответственный — требует уточнения. Срок — до пятницы." in protocol
    assert "<h3>Общее обсуждение</h3>" in protocol and "<h3>Рабочие вопросы</h3>" in protocol
    assert data["topics"][0]["related"] == ["method"]
    assert data["topics"][1]["parent"] == "pilot"
    assert data["meeting"]["timed"] is False
    assert all(topic["segments"] == [] for topic in data["topics"])
    assert "00:00:00" not in protocol
    assert "<img src=x" not in protocol and "<img src=x" not in meeting_map
    assert "default-src 'none'" in protocol and "default-src 'none'" in meeting_map
    assert data["topics"][1]["sources"][-1]["quote"] == lines[-1].text


def test_timed_fragments_keep_noncontiguous_intervals_and_untimed_evidence():
    analysis, lines = sample()
    lines[0] = Line(0, lines[0].text, 5.5, 8.3)
    lines[1] = Line(2, lines[1].text, 12, 17)
    protocol, meeting_map = render(analysis, lines, True)
    data = embedded(meeting_map)["data"]
    assert data["meeting"]["timed"] is True
    assert data["meeting"]["duration_s"] == 17
    assert data["topics"][0]["segments"] == [{"start_s": 5.5, "end_s": 8.3}, {"start_s": 12, "end_s": 17}]
    assert not data["topics"][1]["segments"]
    assert "Фрагмент 1 · 00:00:05–00:00:08" in protocol
    assert "Фрагмент 5 ·" not in protocol


def test_exports_suppress_privacy_markers_and_preserve_numbered_source_terms():
    analysis, lines = sample()
    analysis["summary"] = "За запуск отвечает Организация 7. Обсудили Проект 1."
    analysis["items"][2].update(assignee="Участник 4", text="Подготовить перечень для Организации 7.")
    analysis["items"][3]["text"] = "[секрет удалён]"
    lines[0] = Line(0, "Согласование с Организацией 7. [почта]. Проект 1 подтверждён.", 5, 8)
    lines[2] = Line(4, "Назначение: Участник 4. [почта].")
    original_lines = list(lines)
    original_lines[0] = Line(0, "Согласование с контрагентом. Проект 1 подтверждён.", 5, 8)
    original_lines[2] = Line(4, "Назначение исполнителя.", None, None)

    protocol, meeting_map = render(analysis, lines, True, original_lines=original_lines)
    for document in (protocol, meeting_map):
        assert all(marker not in document for marker in (
            "Организация 7", "Организации 7", "Организацией 7", "Участник 4", "[секрет удалён]", "[почта]",
            "имена и другие персональные данные заменены обозначениями",
        ))
        assert "Проект 1" in document
    assert 'id="source-1"' in protocol and "00:00:05" in protocol
    assert "Согласование с организацией. Проект 1 подтверждён." in protocol
    assert "<h2>Риски</h2>" not in protocol
    assert analysis["items"][2]["assignee"] == "Участник 4"


def test_protocol_omits_empty_sections_and_optional_summary():
    analysis, lines = sample()
    analysis["items"] = [analysis["items"][0]]
    protocol, meeting_map = render(analysis, lines, False, include_summary=False)
    assert meeting_map is None
    assert analysis["summary"] not in protocol
    assert "<h2>Требования</h2>" in protocol
    assert "<h2>Принятые решения</h2>" not in protocol
    assert "<h2>Дальнейшие действия</h2>" not in protocol
    empty, _ = render({"title": "", "summary": "", "topics": [], "items": []}, [], False)
    assert "недостаточно сведений" in empty


def test_exported_documents_work_in_browser(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    analysis, lines = sample()
    protocol, meeting_map = render(analysis, lines, True)
    protocol_path = tmp_path / "protocol.html"
    map_path = tmp_path / "map.html"
    protocol_path.write_text(protocol, encoding="utf-8")
    map_path.write_text(meeting_map, encoding="utf-8")

    with playwright.sync_playwright() as pw:
        executable = os.getenv("CHROMIUM_PATH") or shutil.which("google-chrome") or shutil.which("chromium")
        if not executable and not Path(pw.chromium.executable_path).is_file():
            pytest.skip("Chromium is not installed")
        browser = pw.chromium.launch(executable_path=executable)
        page = browser.new_page(viewport={"width": 390, "height": 844})
        errors, network = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        def record_network(request):
            if request.url.startswith(("http:", "https:")):
                network.append(request.url)

        page.on("request", record_network)

        page.goto(protocol_path.as_uri())
        playwright.expect(page.get_by_role("heading", name=analysis["title"])).to_be_visible()
        page.get_by_role("link", name="Фрагмент 5", exact=True).click()
        playwright.expect(page.locator("#source-5")).to_contain_text(lines[2].text)

        page.goto(map_path.as_uri())
        playwright.expect(page.get_by_role("heading", name="Испытательный этап")).to_be_visible()
        playwright.expect(page.get_by_role("heading", name="Фрагменты по времени")).to_have_count(0)
        playwright.expect(page.get_by_role("option", name="Сначала долгие")).to_have_count(0)
        playwright.expect(page.locator("#app")).not_to_contain_text("00:00:00")
        page.get_by_role("searchbox").fill("пятницы")
        playwright.expect(page.get_by_role("option", name="Испытательный этап", exact=False)).to_have_count(1)
        playwright.expect(page.locator("button.topic")).to_have_count(1)
        page.get_by_role("button", name="Сбросить фильтры").click()

        page.get_by_role("button", name="Рабочие вопросы", exact=False).first.click()
        playwright.expect(page.locator("button.topic")).to_have_count(1)
        page.get_by_role("option", name="Методика измерений", exact=False).click()
        playwright.expect(page.get_by_role("heading", name="Методика измерений")).to_be_visible()
        page.get_by_text("Фрагменты 6, 7", exact=True).click()
        playwright.expect(page.locator("details[open] blockquote").filter(has_text=lines[3].text)).to_be_visible()
        page.get_by_role("button", name="Часть темы «Испытательный этап»").click()
        playwright.expect(page.get_by_role("heading", name="Испытательный этап")).to_be_visible()

        page.get_by_role("button", name="Сбросить фильтры").click()
        page.get_by_role("tab", name="Результаты").click()
        playwright.expect(page.get_by_text("Ответственный — требует уточнения")).to_be_visible()
        playwright.expect(page.get_by_text("Срок — до пятницы")).to_be_visible()
        playwright.expect(page.get_by_role("heading", name="Условия и ограничения", exact=False)).to_be_visible()
        playwright.expect(page.locator("body img")).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")

        lines[0] = Line(0, lines[0].text, 5, 8)
        lines[1] = Line(2, lines[1].text, 12, 17)
        _, timed_map = render(analysis, lines, True)
        timed_map_path = tmp_path / "timed-map.html"
        timed_map_path.write_text(timed_map, encoding="utf-8")
        page.set_viewport_size({"width": 1280, "height": 900})
        page.goto(timed_map_path.as_uri())
        playwright.expect(page.get_by_role("group", name="Шкала времени встречи").locator("button")).to_have_count(2)
        page.get_by_role("option", name="Методика измерений", exact=False).click()
        playwright.expect(page.get_by_role("heading", name="Методика измерений")).to_be_visible()
        playwright.expect(page.get_by_role("heading", name="Время фрагментов")).to_have_count(0)
        assert not errors and not network
        browser.close()
