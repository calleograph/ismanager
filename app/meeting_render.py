"""Render the same meeting analysis as a protocol and an offline interactive map."""

import json
from html import escape
from pathlib import Path
import re


ASSETS = Path(__file__).resolve().parent / "static" / "meeting-map"
SECTIONS = {
    "decision": ("decisions", "Принятые решения", "ok"),
    "action": ("tasks", "Дальнейшие действия", "ok"),
    "requirement": ("requirements", "Требования", "info"),
    "constraint": ("constraints", "Условия и ограничения", "warn"),
    "fact": ("facts", "Существенные факты", "info"),
    "risk": ("risks", "Риски", "warn"),
    "proposal": ("proposals", "Предложения к обсуждению", "info"),
    "question": ("questions", "Открытые вопросы", "warn"),
}
_JSON_ESCAPES = str.maketrans({char: f"\\u{ord(char):04x}" for char in "<>&\u2028\u2029"})
_NUMBERED_ALIAS = re.compile(
    r"(?<!\w)(организаци(?:я|и|ю|ей|ею)|лиц(?:о|а|у|ом|е)|мест(?:о|а|у|ом|е)|"
    r"участник(?:а|у|ом|е)?|проект(?:а|у|ом|е)?)\s+(\d+)(?![\w/-]|\.\d)", re.I
)
_MASK_LABEL = re.compile(
    r"\[(?:секрет удал[её]н|фрагмент скрыт|имя|адрес|телефон|почта|IP|сервер|ссылка|"
    r"уч[её]тная запись|идентификатор|реквизит|сведения о здоровье|гриф|номер|сумма|скрыто)(?:\s+\d+)?\]",
    re.I,
)


def _display_text(text, original_labels):
    def unnumber(match):
        if (match[1].casefold(), match[2]) in original_labels:
            return match[0]
        prefix = match.string[:match.start()].rstrip()
        return match[1].lower() if prefix and prefix[-1] not in ".!?…:;" else match[1]

    text = _NUMBERED_ALIAS.sub(unnumber, text)
    if _MASK_LABEL.search(text):
        text = _MASK_LABEL.sub("", text)
        text = re.sub(r"(?<=[.!?…])\s+[.,;:]+(?=\s|$)", "", text)
        text = re.sub(r"[ \t]+([,.;!?])", r"\1", " ".join(text.split())).strip()
        if not any(char.isalnum() for char in text):
            return ""
    return text


def _asset(name):
    return (ASSETS / name).read_text(encoding="utf-8")


def _page(title, body, css, script=""):
    policy = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'"
    if script:
        policy += "; script-src 'unsafe-inline'"
    return f"""<!doctype html>
<html lang="ru" class="gd gd-html" data-gd-theme="light">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{policy}">
<title>{escape(title)} · IS Manager</title><style>{css}</style></head>
<body>{body}{script}</body></html>
"""


def _clock(seconds):
    seconds = int(seconds)
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def _source(line):
    return {"num": line.position + 1, "sec": line.start, "end": line.end, "quote": line.text}


def _citations(numbers, sources):
    refs = []
    for number in numbers:
        source = sources[number]
        timestamp = f" · {_clock(source['sec'])}" if source["sec"] is not None else ""
        refs.append(f'<a class="gd-src" href="#source-{number}">Фрагмент {number}{timestamp}</a>')
    return f'<p class="citations">{" ".join(refs)}</p>' if refs else ""


def _protocol(analysis, sources, warnings, include_summary, css):
    topics = analysis["topics"]
    topic_numbers = {topic["id"]: number for number, topic in enumerate(topics, 1)}
    topic_titles = {topic["id"]: topic["title"] for topic in topics}
    label = "IS Manager · Протокол встречи" if analysis["title"] else "IS Manager"
    title = analysis["title"] or "Протокол встречи"
    content = ['<main class="gd-page"><div class="gd-wrap protocol"><header class="gd-hero">'
               f'<p class="gd-kicker">{label}</p><h1 class="gd-title">{escape(title)}</h1></header>']
    for warning in warnings:
        content.append(f'<p class="gd-notice">{escape(warning)}</p>')
    if include_summary and analysis["summary"]:
        content.append('<section class="gd-sec summary"><h2>Главное за встречу</h2>'
                       f'<p>{escape(analysis["summary"])}</p></section>')
    if not (analysis["summary"] or topics or analysis["items"]):
        content.append('<p class="gd-notice">В стенограмме недостаточно сведений для протокола.</p>')
    if topics:
        content.append('<section class="gd-sec"><h2>Темы обсуждения</h2>')
        phases = {}
        for topic in topics:
            phases.setdefault(topic["phase"], []).append(topic)
        for phase, phase_topics in phases.items():
            if phase or len(phases) > 1:
                content.append(f'<h3>{escape(phase or "Обсуждение")}</h3>')
            content.append('<div class="gd-cards">')
            for topic in phase_topics:
                heading = "h4" if phase or len(phases) > 1 else "h3"
                content.append(f'<article class="gd-card" id="topic-{topic_numbers[topic["id"]]}">'
                               f'<{heading} class="topic-title">{escape(topic["title"])}</{heading}>')
                if topic["summary"]:
                    content.append(f'<p>{escape(topic["summary"])}</p>')
                if topic["parent"]:
                    content.append('<p class="gd-where">Часть темы '
                                   f'<a href="#topic-{topic_numbers[topic["parent"]]}">'
                                   f'{escape(topic_titles[topic["parent"]])}</a></p>')
                content.append(_citations(topic["sources"], sources))
                content.append("</article>")
            content.append("</div>")
        content.append("</section>")
    grouped = {kind: [] for kind in SECTIONS}
    for item in analysis["items"]:
        grouped[item["kind"]].append(item)
    for kind, (_, heading, css_class) in SECTIONS.items():
        if not grouped[kind]:
            continue
        content.append(f'<section class="gd-sec {css_class}"><h2>{heading}</h2><ul class="protocol-items">')
        for item in grouped[kind]:
            content.append("<li>")
            if item["topic"]:
                content.append(f'<a class="gd-where" href="#topic-{topic_numbers[item["topic"]]}">'
                               f'{escape(topic_titles[item["topic"]])}</a>')
            content.append(f'<p>{escape(item["text"])}</p>')
            metadata = []
            if kind == "action":
                metadata.append(f'Ответственный — {escape(item["assignee"] or "требует уточнения")}.')
            if kind == "action" or item["due"]:
                metadata.append(f'Срок — {escape(item["due"] or "не указан")}.')
            if metadata:
                content.append(f'<p class="gd-where">{" ".join(metadata)}</p>')
            content.append(_citations(item["sources"], sources))
            content.append("</li>")
        content.append("</ul></section>")
    if sources:
        content.append('<section class="gd-sec sources"><h2>Фрагменты стенограммы</h2>')
        for number, source in sources.items():
            timestamp = ""
            if source["sec"] is not None:
                timestamp = f' · {_clock(source["sec"])}'
                if source["end"] is not None and source["end"] > source["sec"]:
                    timestamp += f'–{_clock(source["end"])}'
            quote = f'<blockquote>{escape(source["quote"])}</blockquote>' if source["quote"] else ""
            content.append(f'<figure id="source-{number}"><figcaption>Фрагмент {number}{timestamp}</figcaption>'
                           f'{quote}</figure>')
        content.append("</section>")
    content.append('<footer class="gd-foot">IS Manager</footer></div></main>')
    css += """
.protocol .gd-hero,.protocol .gd-sec{overflow-wrap:anywhere}
.protocol .topic-title{margin:0 0 .4rem;font-size:1rem;line-height:1.35;color:inherit;letter-spacing:normal;text-transform:none}
.protocol .protocol-items{list-style:none;padding:0;margin:0}
.protocol-items li+li{border-top:1px solid var(--gd-line);padding-top:.65rem;margin-top:.65rem}
.protocol .gd-where{color:var(--gd-muted);font-size:.85rem;margin-top:.25rem}
.protocol .citations{display:flex;flex-wrap:wrap;gap:.3rem;margin-top:.4rem}
.protocol .citations a{text-decoration:none}
.protocol figure{margin:.9rem 0;scroll-margin-top:1rem}
.protocol figcaption{font-weight:600;color:var(--gd-muted)}
.protocol :target{outline:2px solid var(--gd-accent);outline-offset:4px}
@media print{.protocol figure,.protocol-items li{break-inside:avoid}}
"""
    return _page("Протокол встречи", "".join(content), css)


def _segments(refs):
    intervals = []
    for start, end in sorted({(ref["sec"], ref["end"]) for ref in refs
                              if ref["sec"] is not None and ref["end"] is not None}):
        if intervals and start <= intervals[-1]["end_s"]:
            intervals[-1]["end_s"] = max(end, intervals[-1]["end_s"])
        else:
            intervals.append({"start_s": start, "end_s": end})
    return intervals


def _map(analysis, lines, sources, warnings, css):
    # Use existing palette slots for model-derived phase labels.
    palette = ("infra", "dev", "security", "org", "finance", "process", "data",
               "product", "sales", "people", "legal")
    phases = dict.fromkeys(topic["phase"] for topic in analysis["topics"] if topic["phase"])
    categories = [{"id": palette[number] if number < len(palette) else f"phase-{number}", "label": phase}
                  for number, phase in enumerate(phases)]
    ids = {category["label"]: category["id"] for category in categories}
    if any(not topic["phase"] for topic in analysis["topics"]):
        categories.append({"id": "general", "label": "Обсуждение"})

    topics = {}
    all_items = {}
    by_topic = {}
    for item in analysis["items"]:
        by_topic.setdefault(item["topic"], []).append(item)
    for topic in analysis["topics"]:
        refs = [sources[number] for number in topic["sources"]]
        topic_items = by_topic.get(topic["id"], [])
        positions = sorted(set(topic["sources"]).union(*(item["sources"] for item in topic_items)))
        segments = _segments([sources[number] for number in positions])
        topics[topic["id"]] = dict(
            topic, category=ids.get(topic["phase"], "general"), sources=refs, segments=segments,
            position=positions[0] if positions else None,
            total_s=sum(seg["end_s"] - seg["start_s"] for seg in segments),
        )
    for item in analysis["items"]:
        refs = [sources[number] for number in item["sources"]]
        bucket = topics.get(item["topic"], all_items)
        data = {**item, "sources": refs, "deadline": item["due"], "sec": refs[0]["sec"] if refs else None}
        bucket.setdefault(SECTIONS[item["kind"]][0], []).append(data)

    duration = max((line.end or line.start or 0 for line in lines), default=0)
    encoded = json.dumps({
        "data": {
            "schema": 2,
            "meeting": {"title": analysis["title"], "timed": bool(duration), "duration_s": duration},
            "topics": list(topics.values()), "categories": categories,
            "unassigned": all_items, "outcome": {"text": analysis["summary"], "basis": "analysis"},
        },
        "meta": {"warnings": list(warnings)},
    }, ensure_ascii=False, separators=(",", ":")).translate(_JSON_ESCAPES)
    script = (f'<script type="application/json" id="ismanager-map-data">{encoded}</script>'
              f'<script>{_asset("viewer.js")}</script>')
    return _page("Карта встречи", '<main id="app"></main>', css + "\n" + _asset("viewer.css"), script)


def render(analysis, lines, include_map, *, include_summary=True, warnings=(), original_lines=None):
    """Present normalized analysis and its referenced transcript fragments."""
    if original_lines is not None:
        original_labels = {(match[1].casefold(), match[2])
                           for line in original_lines for match in _NUMBERED_ALIAS.finditer(line.text)}

        def display(text):
            return _display_text(text, original_labels)

        topics = [topic | {"title": display(topic["title"]) or "Обсуждение", "summary": display(topic["summary"]),
                           "phase": display(topic["phase"])} for topic in analysis["topics"]]
        items = [item | {field: display(item[field]) for field in ("text", "due", "assignee")}
                 for item in analysis["items"]]
        analysis = analysis | {"title": display(analysis["title"]), "summary": display(analysis["summary"]),
                               "topics": topics, "items": [item for item in items if item["text"]]}
    numbers = {number for entry in [*analysis["topics"], *analysis["items"]] for number in entry["sources"]}
    sources = {line.position + 1: _source(line) for line in lines if line.position + 1 in numbers}
    if original_lines is not None:
        for source in sources.values():
            source["quote"] = display(source["quote"])
    css = _asset("document.css")
    protocol = _protocol(analysis, sources, warnings, include_summary, css)
    return protocol, _map(analysis, lines, sources, warnings, css) if include_map else None
