import pytest

from app.privacy import names, processing
from app.privacy.engine import Result
from app.privacy.secrets import Found, credential_cells, mask_explicit_fields, shadow
from app.privacy.known_values import MASK, mask_known_values
from app.privacy.patterns import find_structured
from app.privacy.verify import OMITTED, clean_residuals, independent_check


def test_ticket_fields_repeats_and_structured_values():
    text = ('before: corrected horse\nTicket HD-4\nПароль: corrected horse\n'
            'OTP: 18\n"client_secret": "escaped\\"secret", "status": "closed"\n'
            'secret: |\n  first-private-line\n  second-private-line\n'
            'public: preserved\nPIN: 0\n')
    masked, count = mask_explicit_fields(text)
    assert count == 6
    for value in ('corrected horse', '18', 'escaped', 'private-line', ': 0'):
        assert value not in masked
    assert '"status": "closed"' in masked and 'public: preserved' in masked
    assert mask_explicit_fields(masked) == (masked, 0)


def test_compact_fields_keep_offsets_across_quotes_numbers_and_newlines():
    line = '{"token":"small example","pin":1023,"status":"ok"}'
    clean = '{"token":"' + MASK + '","pin":' + MASK + ',"status":"ok"}'
    text = ",".join([line] * 1000) + "\npassword=short;mode=plain\n" + line
    expected = ",".join([clean] * 1000) + "\npassword=" + MASK + ";mode=plain\n" + clean
    assert mask_explicit_fields(text) == (expected, 2003)
    assert mask_explicit_fields(expected) == (expected, 0)


def test_sections_preserve_every_character_and_reject_unbroken_overlimit():
    for text in ('ticket a ' * 5000, 'Заявка закрыта.\n' * 5000):
        chunks = list(processing.sections(text))
        assert len(chunks) > 1 and ''.join(chunks) == text
    with pytest.raises(processing.PrivacyError):
        list(processing.sections('x' * 60001))


def test_large_credential_dictionary_respects_longest_value_and_boundaries():
    values = {f"blue cedar {i:04d}" for i in range(3000)}
    values.update(("blue cedar", "blue cedar 2961 moon", "line\nwrapped"))
    text = f"preblue cedar 2961x; blue cedar 2961 moon; blue cedar; {MASK}; line\nwrapped; blue cedar 0255."
    assert mask_known_values(text, values) == (
        f"preblue cedar 2961x; {MASK}; {MASK}; {MASK}; {MASK}; {MASK}.", 4
    )


def test_credential_cell_offsets_preserve_crlf_and_unicode_linebreaks():
    text = "Status\r\n  key=monochromelabel\u2028  uuudddd     Summary\rReport complete."
    assert [[text[start:end] for start, end in group] for group in credential_cells(text)] == [
        ["monochromelabel", "uuudddd"]
    ]


def test_document_progress_reports_verified_parts_in_order(monkeypatch):
    text = "Проверено.\n" * 4300
    verified, progress = [], []

    def verify(engine, part):
        verified.append(part)
        return Result(part, [])

    monkeypatch.setattr(processing, "verified", verify)
    monkeypatch.setattr(processing, "independent_findings", lambda *args: [])

    def advanced(percent):
        assert percent <= 95 * sum(map(len, verified)) // len(text)
        progress.append(percent)

    result, _, _ = processing.analyze_document(text, processing.policy_for("basic"), on_progress=advanced)
    assert result == text
    assert len(progress) > 1 and progress == sorted(set(progress)) and progress[-1] == 95


def test_wrapped_credentials_in_pdf_columns_and_free_text():
    source = ("        key=demo_api_b51b46e68359\n"
              "        f49a931c         Summary\n"
              "TKT-8   zz_demo_5c2d894b237a88    Signing secret\n"
              "        d602b44          Notes\n"
              "Other report: zz_demo_5c2d894b237a88d602b44.\n")
    result, count = mask_explicit_fields(source)
    assert count == 5 and "Summary" in result and "Notes" in result
    for fragment in ("b51b46e6", "f49a931c", "5c2d894", "d602b44"):
        assert fragment not in result
    policy = processing.policy_for("faceless")
    assert "secret" in independent_check(source, policy)
    assert independent_check(result, policy) == []


@pytest.mark.parametrize("suffix", ["uuudddd", "3987284"])
def test_wrapped_letter_or_digit_only_key_fragment(suffix):
    text = f"  key=monochromelabel\n  {suffix}     Summary\n  Report complete."
    result, _ = mask_explicit_fields(text)
    assert suffix not in result and "monochromelabel" not in result
    assert "Summary" in result and "Report complete." in result


@pytest.mark.parametrize("prefix", ["Wi-Fi password: ", "Authorization: Bearer ", "https://portal.invalid/?token="])
def test_completed_marker_does_not_block_verified_release(prefix):
    policy = processing.policy_for("faceless")
    assert independent_check(prefix + MASK, policy) == []
    assert "secret" in independent_check(prefix + "[SYNTHETIC_private_C42]", policy)


def test_internal_ticket_ids_without_number_sign():
    text = "Номер заявки: SKY-2099-0234. Инцидент ORB-ASR-2098-0056."
    observed = {text[f.start:f.end] for f in find_structured(text) if f.category == "doc_number"}
    assert observed == {"SKY-2099-0234", "ORB-ASR-2098-0056"}


def test_independent_detector_filter_preserves_matches_in_order():
    source = ("Адрес: г. Москва, ул. Примерная, д. 5\nuser@example.invalid\n"
              "СНИЛС 102-123-456 77. IP 192.0.2.13. Телефон +7 (901) 555-10-13. "
              "Срок действия 05/27. Паспорт 45 05 123456. Диагноз: астма.")
    complete = find_structured(source)
    assert {f.category for f in complete} >= {"email", "phone", "ip", "id_number", "bank", "health"}
    selected = {"email", "phone", "ip", "id_number", "bank"}
    assert find_structured(source, categories=selected) == [f for f in complete if f.category in selected]


def test_confusable_shadow_preserves_positions_and_abbreviations():
    text = "Иванов английский Password Pаssword рожденuя HTTPПароль КлючAPI"
    expected = "Иванов английский Password Password рождения HTTPПароль КлючAPI"
    assert shadow(text) == expected
    assert len(shadow(text)) == len(text)


@pytest.mark.skipif(not (names.NLP_DIR / names.NER_FILE).is_file(), reason="requires local NLP models")
def test_large_document_credentials_across_boundaries(tmp_path):
    file = tmp_path / 'helpdesk.txt'
    file.write_text('давний секрет описан как blue otter.\n' + 'Заявка обработана.\n' * 3300
                    + 'Пароль: blue otter\n'
                    + '-----BEGIN PRIVATE KEY-----\n' + 'UNPUBLISHED\n' * 1350
                    + '-----END PRIVATE KEY-----\nПользователь: Иван Петров.\n'
                    + 'Ответить по адресу example@sample.invalid.\nЗавершено.')
    result, stats, _ = processing.redact_file(file, 'txt')
    assert result.endswith('Завершено.')
    assert stats['secret'] >= 3 and 'example@' not in result and 'Петров' not in result
    assert not any(x in result for x in ('blue otter', 'UNPUBLISHED', 'PRIVATE KEY'))


def test_persistent_detection_omits_the_suspect_line_and_keeps_other_lines():
    source = "Оставить начало.\r\nПоле: fixture-value\r\nОставить окончание."

    def detect(text):
        if (start := text.find("Поле: ")) == -1:
            return []
        return [Found(start + len("Поле: "), text.index("\r\n", start), "secret", "fixture")]

    result, changes, omitted = clean_residuals(source, detect)
    assert result == f"Оставить начало.\r\n{OMITTED}\r\nОставить окончание."
    assert omitted and changes and not detect(result)


def test_document_repairs_sensitive_span_across_verified_fragments(monkeypatch):
    source = "Этап завершён.\nКонтакт alice@fixture.invalid.\nОтчёт проверен."
    midpoint = source.index(".invalid")
    original_sections = processing.sections

    def split(text, engine=None):
        return iter((source[:midpoint], source[midpoint:])) if text == source else original_sections(text, engine)

    monkeypatch.setattr(processing, "sections", split)
    monkeypatch.setattr(processing, "verified", lambda engine, text: Result(text, []))
    policy = processing.policy_for("faceless")
    policy.use_ner = False
    assert not independent_check(source[:midpoint], policy)
    assert not independent_check(source[midpoint:], policy)
    result, counts, notes = processing.analyze_document(source, policy)
    assert "alice@fixture.invalid" not in result
    assert result.startswith("Этап завершён.") and result.endswith("Отчёт проверен.")
    assert counts["email"] == 1 and notes and not independent_check(result, policy)


def test_independent_review_finishes_an_xls_with_residual_contact(tmp_path, monkeypatch):
    workbook = tmp_path / "fixture.xls"
    workbook.write_text(
        '<Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet" '
        'xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet"><Worksheet ss:Name="Учебный">'
        '<Table><Row><Cell><Data ss:Type="String">Начало проверки.</Data></Cell></Row>'
        '<Row><Cell><Data ss:Type="String">Контакт alice@fixture.invalid.</Data></Cell></Row>'
        '<Row><Cell><Data ss:Type="String">Отчёт проверен.</Data></Cell></Row>'
        '</Table></Worksheet></Workbook>',
        encoding="utf-8",
    )
    # Simulate a value that survived the first pass, then run the real independent detector.
    monkeypatch.setattr(processing.Anonymizer, "process", lambda self, text: Result(text, []))
    result, counts, notes = processing.redact_file(workbook, 'xls')
    assert "alice@fixture.invalid" not in result and counts["email"] == 1
    assert "Начало проверки." in result and result.endswith("Отчёт проверен.")
    assert any("дополнительной проверке" in note for note in notes)
    assert not independent_check(result, processing.policy_for("faceless"))


@pytest.mark.skipif(not (names.NLP_DIR / names.NER_FILE).is_file(), reason="requires local NLP models")
def test_credential_detected_in_later_window_masks_earlier_unlabelled_copy(tmp_path):
    path = tmp_path / "log.txt"
    token = "novemberSyntheticIllustration"
    path.write_text("First occurrence " + token + "\n" + "Report processed.\n" * 850
                    + "Authorization: Bearer " + token + "\nFinal line.")
    result, _, _ = processing.redact_file(path, "txt")
    assert token not in result
    assert result.startswith("First occurrence ") and result.endswith("Final line.")


@pytest.mark.parametrize("text, secret", [
    ("Новый PIN для терминала — 7730", "7730"), ("ПИН-код 0372", "0372"),
    ("код подтверждения 552901", "552901"), ("CVV 417", "417"),
    ("Вход: ivanov_a : Qwerty2024!", "Qwerty2024!"), ("доступ petrov / Spring#2025", "Spring#2025"),
    ("admin:P@ssw0rd123", "P@ssw0rd123"),
])
def test_short_codes_and_account_pairs_without_field_names(text, secret):
    from app.privacy.secrets import find_secrets
    assert any(text[f.start:f.end] == secret for f in find_secrets(text))


@pytest.mark.parametrize("text", [
    "Доступ к сайту http://intranet.example.org:8080/app2 открыт.", "Доступ: отдел / бухгалтерия",
    "Встреча в 14:30, вход: 3 этаж / кабинет 305.", "PIN-диод BAT54 в схеме, 12 штук.",
])
def test_ordinary_text_near_access_words_is_not_a_secret(text):
    from app.privacy.secrets import find_secrets
    assert find_secrets(text) == []


@pytest.mark.parametrize("text, kept", [
    ("image: postgres:16-alpine", "16-alpine"), ("root:x:0:0:root:/root:/bin/bash", "/bin/bash"),
    ("admin/settings2 открыть", "settings2"), ("user: ivanov2", "ivanov2"), ("password: string", "string"),
    ("код подтверждения придёт в 2025 году", "2025"), ("PIN нужен для 500 карт", "500"),
    ("| Секретарь | Иванова2024 |", "Иванова2024"),
])
def test_paths_tags_types_and_prepositions_are_not_secrets(text, kept):
    from app.privacy.secrets import find_secrets
    assert not any(kept in text[f.start:f.end] for f in find_secrets(text))


def test_whole_quoted_field_wins_over_a_pair_inside_it():
    from app.privacy.secrets import find_secrets
    text = 'apiToken: "svc/abc123 хвост"'
    assert any(text[f.start:f.end] == "svc/abc123 хвост" for f in find_secrets(text))


def test_empty_form_field_keeps_the_following_sentence():
    text = "Пароль:\nЗавтра обсудим доступ к серверу и порядок работы.\n"
    assert mask_explicit_fields(text) == (text, 0)
    assert "Qwerty7" not in mask_explicit_fields("Пароль:\nQwerty7\n")[0]


@pytest.mark.parametrize("head", ["пароль", "PIN", "ИНН", "логин", "вход", "github", "curl -u", "otpauth://", ""])
@pytest.mark.parametrize("fill", [" ", "\n ", "а", "a1."])
def test_detectors_stay_linear_on_long_runs(head, fill):
    import time
    from app.privacy.secrets import find_secrets
    text = head + fill * (40000 // len(fill)) + "!"
    started = time.perf_counter()
    find_secrets(text)
    find_structured(text)
    assert time.perf_counter() - started < 2


@pytest.mark.parametrize("text, hidden, kept", [
    ("Ссылка https://intranet.example.ru/a?token=abc123def456 открыта", "abc123def456", " открыта"),
    ("тел 7 916 111 22 33, перезвонить", "916 111", ", перезвонить"),
    ("Ticket 4421: user cannot open CRM", None, "user cannot open CRM"),
])
def test_links_phones_and_english_words_after_user(text, hidden, kept):
    result = processing.analyze(text).text
    assert kept in result and "удалён] открыта" not in result
    assert hidden is None or hidden not in result
