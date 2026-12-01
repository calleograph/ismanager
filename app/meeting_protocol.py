"""Generate grounded meeting documents from an anonymized transcript."""
from dataclasses import dataclass
import re
import time

from .meeting_analysis import MeetingAnalysisError, analyze
from .meeting_render import render

TIMED_LINE = re.compile(
    r"^\[(\d{1,3}:\d{2}:\d{2}(?:[.,]\d{1,3})?)\s*[–—-]\s*"
    r"(\d{1,3}:\d{2}:\d{2}(?:[.,]\d{1,3})?)\]\s*(.*)$"
)
SENTENCE = re.compile(r"(?<=[.!?…])\s+(?=[А-ЯЁA-Z0-9«(])")
SPEAKER = re.compile(r"^(?:участник|говорящий|спикер|speaker)\s+\d+\s*[:—-]\s*", re.I)
TASK_NAMES = {"protocol": "протокол", "summary": "резюме", "map": "карта встречи"}
REQUEST_LIMITS = {"protocol": 6000, "summary": 600, "map": 500}


class MeetingProtocolError(ValueError):
    """A fixed, user-facing error without provider data or transcript excerpts."""


@dataclass(frozen=True)
class Line:
    position: int
    text: str
    start: float | None = None
    end: float | None = None


def seconds(stamp):
    hours, minutes, secs = stamp.replace(",", ".").split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(secs)


def clean(text):
    return " ".join(SPEAKER.sub("", text.strip()).split())


def lines_from(text):
    lines = []
    for raw in text.splitlines():
        match = TIMED_LINE.fullmatch(raw.strip())
        start, end = (seconds(match[1]), seconds(match[2])) if match else (None, None)
        for part in SENTENCE.split(clean(match[3] if match else raw)):
            if part and any(char.isalnum() for char in part):
                lines.append(Line(len(lines), part, start, end))
    return lines


def anonymized(lines, timeout=180):
    if not lines:
        return []
    # Anonymize the whole source before chunking external requests to keep cross-line masks consistent.
    from .privacy.processing import analyze_document, policy_for
    try:
        masked, _, _ = analyze_document("\n".join(line.text for line in lines), policy_for("faceless"), timeout=timeout)
    except Exception:
        raise MeetingProtocolError("Не удалось проверить обезличивание стенограммы. Запрос к модели не отправлен.") from None
    parts = masked.split("\n")
    if len(parts) != len(lines):
        raise MeetingProtocolError("После обезличивания не удалось сопоставить фрагменты. Запрос к модели не отправлен.")
    return [Line(line.position, clean(part), line.start, line.end) for line, part in zip(lines, parts) if clean(part)]


def generate(transcript, include_map=False, *, include_summary=True, profiles=None, request=None,
             instruction="", job_limit=420, warnings=()):
    profiles = profiles or {}
    profile = profiles.get("protocol")
    if profile is None or request is None:
        raise MeetingProtocolError("Для протокола назначьте модель в «Администрирование → Языковая модель (LLM)».")

    deadline = time.monotonic() + job_limit
    original_lines = lines_from(transcript)
    lines = anonymized(original_lines, min(180, job_limit))
    try:
        analysis = analyze(lines, profile, request, deadline=deadline, instruction=instruction,
                           summary_profile=profiles.get("summary") if include_summary else None,
                           map_profile=profiles.get("map") if include_map else None)
    except MeetingAnalysisError as exc:
        raise MeetingProtocolError(str(exc)) from None
    if analysis.get("limited"):
        warnings = (*warnings, "Протокол сформирован по доступным материалам. Выдержки и необобщённые части приведены для сверки.")
    return render(analysis, lines, include_map, include_summary=include_summary, warnings=warnings,
                  original_lines=original_lines)
