"""Check visible actions, background results and restored workspaces in a disposable browser."""
import os
import re
import secrets
import tempfile
import threading

from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from app import create_app, meeting_store, redaction_batch
from app.db import get_db


PUBLIC_ACTIONS = {
    "/": ".record-action", "/transcription/": "[data-asr-upload] button[type=submit]",
    "/redaction/": "#redaction-form button[type=submit]", "/passwords/": ".pass-copy",
    "/threats/": ".threat-actions button[value=next]", "/login": "main form button[type=submit]",
}
ADMIN_ACTIONS = {
    "/admin/": ".admin-nav a", "/admin/directories/": ".admin-head .btn",
    "/admin/directory/": ".admin-save button", "/admin/users/": "main form button[type=submit]",
    "/admin/journal/": "main form button", "/admin/storage/": "main .actions .btn",
    "/admin/storage/new?kind=smb": "button[value=save]", "/admin/watches/": "main .actions .btn",
    "/admin/watches/new": "button[value=save]",
}


def first_screen(page, origin, actions):
    for width, height in ((1366, 768), (1280, 800), (390, 844)):
        page.set_viewport_size(dict(width=width, height=height))
        for path, selector in actions.items():
            assert page.goto(origin + path).ok
            control = page.locator(selector).first
            expect(control).to_be_visible()
            page.evaluate("document.fonts.ready.then(() => true)")
            assert control.evaluate("""el => {
                const r=el.getBoundingClientRect();
                return r.top>=0 && r.bottom<=innerHeight+1 && r.left>=0 && r.right<=innerWidth+1;
            }"""), (width, height, path)


def check_file_drop(browser, origin):
    with browser.new_context() as context:
        page = context.new_page()
        page.goto(origin + "/redaction/")

        def drag(files):
            return page.evaluate_handle("""files => {
                const transfer = new DataTransfer();
                for (const [name, type] of files)
                    transfer.items.add(new File(['sample ' + name], name, {type}));
                if (!files.length) transfer.setData('text/plain', 'selected text');
                return transfer;
            }""", files)

        def dispatch(event, data):
            return page.evaluate("""([type, dataTransfer]) => document.querySelector('footer a').dispatchEvent(
                new DragEvent(type, {bubbles: true, cancelable: true, dataTransfer})
            )""", [event, data])

        overlay = page.locator(".file-drop-overlay")
        selected = page.locator("[data-file-drop]")
        text = drag([])
        assert dispatch("dragover", text)
        assert dispatch("drop", text)
        expect(overlay).to_be_hidden()
        assert selected.evaluate("input => input.files.length") == 0
        text.dispose()

        documents = drag([("first.txt", "text/plain"), ("extra.txt", "text/plain"), ("second.txt", "text/plain")])
        assert not dispatch("dragenter", documents)
        expect(overlay).to_contain_text("выбрать файлы")
        assert dispatch("dragleave", documents)
        expect(overlay).to_be_hidden()
        assert not dispatch("dragover", documents)
        assert not dispatch("drop", documents)
        expect(overlay).to_be_hidden()
        expect(page.locator(".file-selection")).to_contain_text("Файлов — 3")
        page.get_by_role("button", name="Убрать extra.txt").click()
        expect(page.get_by_role("button", name="Убрать second.txt")).to_be_focused()
        assert selected.evaluate("input => [...input.files].map(file => file.name)") == ["first.txt", "second.txt"]
        assert page.url == origin + "/redaction/"
        documents.dispose()
        page.get_by_role("button", name="Замаскировать").click()
        expect(page.get_by_role("heading", name="Маскирование файлов", level=1)).to_be_visible()
        expect(page.locator("#batch-results")).to_contain_text("Всего 2")
        extra = drag([("extra.txt", "text/plain")])
        assert not dispatch("drop", extra)
        expect(selected).to_be_visible()
        assert selected.evaluate("input => input.files[0].name") == "extra.txt"
        extra.dispose()
        page.get_by_role("button", name="Добавить в пакет").click()
        expect(page.locator("#batch-results")).to_contain_text("Всего 3")

        page.goto(origin + "/transcription/")
        recording = drag([("record.wav", "audio/wav")])
        assert not dispatch("dragenter", recording)
        expect(overlay).to_contain_text("выбрать запись")
        assert not dispatch("drop", recording)
        assert selected.evaluate("input => input.files[0].name") == "record.wav"
        recording.dispose()
        page.get_by_role("button", name="Снять выбор").click()
        expect(selected).to_be_focused()
        expect(page.locator(".file-selection")).to_be_hidden()
        assert selected.evaluate("input => input.files.length") == 0
        recording = drag([("record.wav", "audio/wav")])
        assert not dispatch("drop", recording)
        recording.dispose()

        busy = drag([("after.wav", "audio/wav")])
        selected.evaluate("input => { input.disabled = true; }")
        assert not dispatch("dragover", busy)
        expect(overlay).to_be_hidden()
        assert not dispatch("drop", busy)
        assert selected.evaluate("input => input.files[0].name") == "record.wav"
        selected.evaluate("input => { input.disabled = false; }")
        busy.dispose()

        multiple = drag([("one.wav", "audio/wav"), ("two.wav", "audio/wav")])
        assert not dispatch("drop", multiple)
        expect(page.get_by_role("alert")).to_contain_text("Перетащите одну аудио- или видеозапись.")
        assert selected.evaluate("input => input.files[0].name") == "record.wav"
        assert page.url == origin + "/transcription/"
        multiple.dispose()
        page.get_by_role("button", name="Расшифровать запись").click()
        expect(page.get_by_role("heading", name="record.wav", level=1)).to_be_visible()


def check_rkn_note(browser, origin):
    with browser.new_context(java_script_enabled=False, viewport=dict(width=390, height=844)) as context:
        page = context.new_page()
        page.goto(origin + "/")
        note = page.get_by_role("dialog")
        expect(note).to_be_hidden()
        page.get_by_role("button", name="РКН № 140").click()
        expect(note).to_contain_text("12. Рассматривать сервис как технический инструмент процесса")
        page.get_by_role("button", name="Закрыть").click()
        expect(note).to_be_hidden()
        page.get_by_role("button", name="РКН № 140").click()
        page.keyboard.press("Escape")
        expect(note).to_be_hidden()


def check_redaction_upload(browser, origin):
    for javascript in (True, False):
        with browser.new_context(java_script_enabled=javascript) as context:
            page = context.new_page()
            page.goto(origin + "/redaction/")
            form = page.locator("#redaction-form")
            files = form.locator('input[type="file"][name="file"][multiple]')
            expect(page.locator('input[type="file"]')).to_have_count(1)
            submit = form.get_by_role("button", name="Замаскировать")
            submit.click()
            expect(form.locator("#redaction-error")).to_contain_text("Исходный текст")
            expect(page.locator('main a[href*="/redaction/batches/"]')).to_have_count(0)
            first = {"name": "first.txt", "mimeType": "text/plain", "buffer": b"first sample"}
            second = {"name": "second.txt", "mimeType": "text/plain", "buffer": b"second sample"}
            files.set_input_files(first)
            if javascript:
                rejected = []

                def reject_with_proxy_message(route):
                    rejected.append(route.request.headers.get("x-csrf-token"))
                    route.fulfill(status=403, content_type="text/plain", body="CSRF token is not provided")

                page.route(origin + "/redaction/", reject_with_proxy_message, times=1)
                submit.click()
                expect(form.locator("#redaction-error")).to_contain_text("Сервер не подтвердил обработку")
                expect(page.get_by_role("heading", name="Маскирование")).to_be_visible()
                assert rejected == [form.locator('[name="csrf_token"]').input_value()]
                assert files.evaluate("field => field.files.length") == 1
            submit.click()
            expect(page.get_by_role("heading", name="Замаскированный результат")).to_be_visible(timeout=15000)
            expect(page.locator("#redacted-text")).to_have_value("first sample", timeout=15000)
            with page.expect_download() as download:
                page.get_by_role("button", name="Скачать", exact=True).click()
            assert download.value.path().read_text() == "first sample"
            if javascript:
                files.set_input_files(second)
                submit.click()
                expect(page.locator("#redacted-text")).to_have_value("second sample")
                expect(page.locator(".redact-result")).to_have_count(1)
                page.evaluate("dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}))")
                expect(page.locator("#redacted-text")).to_have_count(0)
            page.goto(origin + "/redaction/")
            expect(page.locator("#redacted-text")).to_have_count(0)
            files.set_input_files([first, second])
            if javascript:
                attempts = []

                def fail_second_upload(route):
                    attempts.append(route.request.post_data_buffer)
                    if len(attempts) == 2:
                        route.abort()
                    else:
                        route.continue_()

                page.route(re.compile(r"/redaction/batches/\d+/files\?ext=txt$"), fail_second_upload)
                submit.click()
                expect(form.locator("#redaction-error")).to_contain_text("Проверьте соединение")
                assert files.evaluate("field => field.files.length") == 2
            submit.click()
            expect(page.get_by_role("heading", name="Маскирование файлов", level=1, exact=True)).to_be_visible()
            results = page.locator("#batch-results")
            expect(results).to_contain_text("Всего 2")
            if javascript:
                expect(results).to_contain_text("first.txt")
                assert "first.txt" not in context.request.get(page.url).text()
                assert attempts == [first["buffer"], second["buffer"], second["buffer"]]
            else:
                expect(results).not_to_contain_text("first.txt")
                page.get_by_text("Добавить файлы", exact=True).click()
                page.locator('#batch-upload input[type="file"]').set_input_files([
                    {"name": "third.txt", "mimeType": "text/plain", "buffer": b"third sample"},
                    {"name": "fourth.txt", "mimeType": "text/plain", "buffer": b"fourth sample"},
                ])
                page.get_by_role("button", name="Добавить в пакет").click()
                expect(results).to_contain_text("Всего 4")

            batch_url = page.url
            page.goto(origin + "/redaction/")
            assert batch_url.removeprefix(origin) not in page.content()
            if javascript:
                assert context.request.get(batch_url).status == 404
            files.set_input_files(dict(name="one.csv", mimeType="text/csv", buffer=b"title;value\none;example"))
            submit.click()
            expect(page.get_by_role("heading", name="Маскирование файла", level=1, exact=True)).to_be_visible()
            expect(page.locator("#batch-results")).to_contain_text("В очереди")
            expect(page.get_by_text("Добавить файлы", exact=True)).to_be_hidden()
            batch_url = page.url
            page.get_by_role("button", name="Завершить и удалить данные").click()
            page.wait_for_url(origin + "/redaction/")
            assert context.request.get(batch_url).status == 404
            expect(page.locator('a[href*="/redaction/batches/"]')).to_have_count(0)


def check_asr_cancellation(browser, page, origin):
    upload_url = origin + "/transcription/"
    page.goto(upload_url)
    file = page.get_by_label("Аудио или видео")
    submit = page.get_by_role("button", name="Расшифровать запись")
    stop_upload = page.get_by_role("button", name="Отменить загрузку")
    navigation = []
    accepted = []

    def hold_upload_response(route):
        response = route.fetch()
        assert response.status == 201
        accepted.append(response.json()["location"])

    page.route(upload_url, hold_upload_response, times=1)
    page.on("framenavigated", lambda frame: navigation.append(frame.url))
    file.set_input_files(dict(name="Учебная отправка.wav", mimeType="audio/wav", buffer=b"test recording"))
    with page.expect_request(lambda req: req.method == "POST" and req.url == upload_url) as pending:
        submit.click()
    with page.expect_response(lambda res: res.url.endswith("/transcription/cancel-upload")) as stopped:
        stop_upload.click()
    assert stopped.value.ok
    assert pending.value.failure == "net::ERR_ABORTED"
    expect(page.get_by_text("Загрузка отменена.", exact=True)).to_be_visible()
    expect(stop_upload).to_be_hidden()
    expect(submit).to_be_enabled()
    assert file.evaluate("(input) => input.files.length") == 1
    assert not navigation
    assert len(accepted) == 1
    assert page.request.get(origin + accepted[0] + "/status").json()["state"] == "canceled"

    page.goto(origin + "/transcription/cancel-running")
    navigation.clear()
    stop_recognition = page.get_by_role("button", name="Отменить распознавание")
    with page.expect_response(lambda res: res.url.endswith("/cancel-running/cancel")) as stopped:
        stop_recognition.click()
    assert stopped.value.ok
    canceled = page.get_by_role("heading", name="Обработка отменена")
    expect(canceled).to_be_visible(timeout=10000)
    expect(canceled).to_be_focused()
    expect(stop_recognition).to_be_hidden()
    assert not navigation

    with browser.new_context(java_script_enabled=False, storage_state=page.context.storage_state()) as context:
        without_js = context.new_page()
        without_js.goto(origin + "/transcription/cancel-queued")
        without_js.get_by_role("button", name="Отменить распознавание").click()
        expect(without_js.get_by_role("heading", name="Обработка отменена")).to_be_visible()


def check_batch_progress(app, page, batch_id):
    with app.app_context(), redaction_batch.get_temp_db() as db:
        db.execute("""UPDATE redaction_batch_files SET state='running',extracted=1,progress=78,activity=unixepoch()
                      WHERE batch_id=? AND ordinal=1""", (batch_id,))
    page.get_by_role("link", name="Обновить состояние").click()
    meter = page.locator("#redaction-file-progress-1")
    expect(meter).to_have_attribute("value", "78")
    expect(page.locator("#batch-results")).to_contain_text("Маскирование и проверка — 78%")
    expect(page.locator("#batch-state-message")).to_have_text("Состояние обновлено.")
    with app.app_context(), redaction_batch.get_temp_db() as db:
        db.execute("UPDATE redaction_batch_files SET progress=91,activity=unixepoch() WHERE batch_id=? AND ordinal=1", (batch_id,))
    expect(meter).to_have_attribute("value", "91", timeout=10000)
    with app.app_context(), redaction_batch.get_temp_db() as db:
        db.execute("UPDATE redaction_batch_files SET state='queued' WHERE batch_id=? AND ordinal=1", (batch_id,))


def check_results(app, page, origin):
    navigations = []
    page.goto(origin + "/transcription/example")
    page.on("framenavigated", lambda frame: navigations.append(frame.url))
    progress = page.locator("[data-asr-console] progress")
    assert progress.get_attribute("value") is None
    with app.app_context(), get_db() as db:
        db.execute("""UPDATE transcripts SET progress=78,seconds=40,progress_at=unixepoch(),
                      recognizing_at=unixepoch() WHERE id='example'""")
    expect(progress).to_have_attribute("value", "78", timeout=10000)
    expect(page.locator("[data-asr-percent]")).to_contain_text("Распознавание русской речи · 78%")
    expect(page.locator("[data-asr-update]")).to_contain_text("Последний отчёт обработчика")
    back = page.get_by_role("link", name="← Мои записи")
    back.focus()
    with app.app_context():
        db = get_db()
        db.execute("UPDATE transcripts SET status='done',body='Учебная стенограмма' WHERE id='example'")
        meeting_store.enqueue(db, transcript_id="example", transcript="Учебная стенограмма")
        db.commit()
    field = page.get_by_label("Текст записи")
    expect(field).to_have_value("Учебная стенограмма", timeout=10000)
    expect(back).to_be_focused()
    field.fill("Учебная правка")
    expect(page.get_by_role("button", name="Сохранить правки")).to_be_enabled()
    expect(page.get_by_text("Протокол в очереди", exact=True)).to_be_visible()
    field.focus()
    with app.app_context(), get_db() as db:
        db.execute("UPDATE meeting_outputs SET state='done',protocol_html=? WHERE transcript_id='example'",
                   ("<h1>Учебный протокол</h1>",))
    protocol = page.get_by_role("link", name="Скачать протокол (HTML)")
    expect(protocol).to_be_visible()
    expect(page.get_by_role("link", name="Скачать карту встречи (HTML)")).to_be_hidden()
    expect(field).to_be_focused()
    with page.expect_download() as download:
        protocol.click()
    assert download.value.suggested_filename == "meeting-protocol.html"
    expect(field).to_have_value("Учебная правка")
    with page.expect_event("dialog") as prompt:
        page.evaluate("setTimeout(() => location.reload(), 0)")
    assert prompt.value.type == "beforeunload"
    prompt.value.dismiss()
    expect(field).to_have_value("Учебная правка")
    assert not navigations
    with page.context.new_page() as history:
        history.goto(origin + "/transcription/")
        expect(history.get_by_role("link", name="Скачать протокол · Учебная запись")).to_be_visible()
    page.get_by_role("button", name="Сохранить правки").click()
    expect(page.locator("[data-meeting-edited]")).to_be_visible()
    page.get_by_role("button", name="Сформировать по правкам").click()
    expect(page.locator("[data-meeting-stage]")).to_have_text("Протокол в очереди")
    with app.app_context():
        assert get_db().execute("SELECT source FROM meeting_outputs WHERE transcript_id='example'").fetchone()[0] == "Учебная правка"
    with app.app_context(), get_db() as db:
        db.execute("UPDATE meeting_outputs SET state='failed',error='Модель не ответила.' WHERE transcript_id='example'")
    expect(page.locator("[data-meeting-previous]")).to_be_visible(timeout=10000)
    expect(page.get_by_role("link", name="Скачать протокол (HTML)")).to_be_visible()
    expect(page.get_by_role("button", name="Повторить формирование")).to_be_visible()
    if os.environ.get("MEETING_SHOT"):
        page.locator("#asr-meeting").screenshot(path=os.environ["MEETING_SHOT"])

    page.goto(origin + "/redaction/")
    page.locator('#redaction-form input[type=file]').set_input_files([
        dict(name="sample.txt", mimeType="text/plain", buffer=b"Test"),
        dict(name="other.txt", mimeType="text/plain", buffer=b"Second test"),
    ])
    page.get_by_role("button", name="Замаскировать 2 файла", exact=True).click()
    expect(page.get_by_role("heading", name="Маскирование файлов", level=1)).to_be_visible()
    batch_url = page.url
    navigations.clear()
    check_batch_progress(app, page, int(batch_url.rsplit("/", 1)[-1]))
    page.get_by_text("Добавить файлы", exact=True).click()
    field = page.locator('#batch-upload input[type=file]')
    field.focus()
    with app.app_context(), patch.object(redaction_batch, "redact_file", return_value=("sample", {}, [])):
        while redaction_batch.work(redaction_batch.get_temp_db(), redaction_batch.temp_directory()):
            pass
    link = page.get_by_role("link", name="Скачать готовые TXT в ZIP")
    expect(link).to_be_visible(timeout=12000)
    expect(field).to_be_focused()
    assert not navigations
    with page.expect_download() as saved:
        link.click()
    assert saved.value.path().read_bytes()[:2] == b"PK"
    expect(link).to_have_count(0, timeout=10000)
    page.close()
    observer = page.context.new_page()
    assert observer.goto(batch_url).status == 404
    observer.close()


def run(directory):
    app = create_app(dict(DATA_DIR=directory, SECRET_KEY=secrets.token_hex(32), ACCESS_MODE="http"))
    password = app.test_cli_runner().invoke(args=["admin-password"]).output.strip()
    with app.app_context():
        db = get_db()
        owner = db.execute("SELECT id FROM users WHERE admin=1").fetchone()[0]
        db.execute("UPDATE users SET must_change=0 WHERE id=?", (owner,))
        db.executemany("INSERT INTO watch_resources(name,kind,path) VALUES(?,'local',?)",
                       ((f"Учебная папка {n}", str(n)) for n in range(80)))
        db.execute("INSERT INTO transcripts(id,owner,filename,status) VALUES('example',?,'Учебная запись','running')", (owner,))
        db.executemany("INSERT INTO transcripts(id,owner,filename,status) VALUES (?,?,?,?)",
                       [("cancel-running", owner, "Прерывание распознавания", "running"),
                        ("cancel-queued", owner, "Отмена из очереди", "queued")])
        db.commit()
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        origin = f"http://127.0.0.1:{server.server_port}"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH") or None)
            check_rkn_note(browser, origin)
            check_redaction_upload(browser, origin)
            check_file_drop(browser, origin)
            context = browser.new_context()
            page = context.new_page()
            first_screen(page, origin, PUBLIC_ACTIONS)
            page.get_by_label("Имя пользователя").fill("admin")
            page.get_by_label("Пароль", exact=True).fill(password)
            page.get_by_role("button", name="Войти").click()
            first_screen(page, origin, ADMIN_ACTIONS)
            check_asr_cancellation(browser, page, origin)
            check_results(app, page, origin)
            browser.close()
    finally:
        server.shutdown()
        thread.join()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        run(directory)
    print("45 first-screen actions, file drop, upload and ASR cancellation, stationary results, one-time downloads and session cleanup passed.")
