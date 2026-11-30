import json

import pytest

from app import meeting_protocol as engine


def test_source_ids_preserve_real_timestamps_and_meaningful_labels():
    transcript = (
        "[00:00:02.200 – 00:00:05.840] Спикер 1: Привет.\n"
        "[00:00:07.000 – 00:00:11.000] Срок: не позднее 12 августа.\n"
        "Требования: проверить комплект документов."
    )
    lines = engine.lines_from(transcript)
    assert lines[1] == engine.Line(1, "Срок: не позднее 12 августа.", 7.0, 11.0)
    assert lines[2] == engine.Line(2, "Требования: проверить комплект документов.")


def test_anonymization_preserves_terms_timing_and_multi_line_alignment():
    raw = (
        "[00:00:02.200 – 00:00:05.840] Требования ГОСТ Р 57580.1 и 152-ФЗ.\n"
        "-----BEGIN PRIVATE KEY-----\n"
        "SyntheticCredentialValueExampleOnly97\n"
        "-----END PRIVATE KEY-----\n"
        "[00:00:07.000 – 00:00:11.000] Защита серверного сегмента включает ВКС и СКЗИ.\n"
        "Связаться с fixture@example.org."
    )
    lines = engine.anonymized(engine.lines_from(raw))
    masked = " ".join(line.text for line in lines)
    for term in ("ГОСТ Р 57580.1", "152-ФЗ", "ВКС", "СКЗИ"):
        assert term in masked
    assert "SyntheticCredential" not in masked and "fixture@example" not in masked
    assert next(line for line in lines if "серверного" in line.text).start == 7.0


def test_unconfigured_or_unverified_source_never_sends_text(monkeypatch):
    source = "Обсудили сроки проверки."
    with pytest.raises(engine.MeetingProtocolError, match="назначьте модель"):
        engine.generate(source)

    def unavailable(*_):
        raise engine.MeetingProtocolError("Не удалось проверить обезличивание.")

    monkeypatch.setattr(engine, "anonymized", unavailable)
    with pytest.raises(engine.MeetingProtocolError, match="обезличивание"):
        engine.generate(source, profiles={"protocol": {"id": 1}},
                        request=lambda *_: pytest.fail("source sent without verification"))


def test_broken_model_response_still_renders_protocol_and_map_from_actual_evidence():
    response = {"title": "Проверка", "summary": "Срок неизвестен", "topics": [
        {"id": "inspection", "title": "Срок", "summary": "Срок неизвестен", "sources": [99]},
    ], "items": []}
    protocol, diagram = engine.generate("[00:00:04.000 – 00:00:06.000] Обсудили сроки проверки.", True,
                                        profiles={"protocol": {"id": 1}}, request=lambda *_: json.dumps(response))
    for page in (protocol, diagram):
        assert "Протокол сформирован по доступным материалам" in page
        assert "Обсудили сроки проверки." in page
        assert "Срок неизвестен" not in page
    assert "00:00:04" in protocol
