"""Administrative UI checks on a temporary installation: python -m tests.live_admin_ux."""
import json
import os
import secrets
import tempfile
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from app import create_app
from app.db import get_db


def check_bookmark(page, origin, password):
    page.goto(origin + "/admin/watches/new?kind=redaction&q=private-label")
    expect(page.get_by_role("heading", name="Вход администратора")).to_be_visible()
    page.get_by_label("Имя пользователя").fill("admin")
    page.get_by_label("Пароль", exact=True).fill(password)
    page.get_by_role("button", name="Войти").click()
    new = secrets.token_urlsafe(32) + "Aa1"
    page.get_by_label("Текущий пароль").fill(password)
    page.get_by_label("Новый пароль", exact=True).fill(new)
    page.get_by_label("Повторите новый пароль").fill(new)
    page.get_by_role("button", name="Сохранить пароль").click()
    expect(page).to_have_url(origin + "/admin/watches/new?kind=redaction")


def check_folder_form(page):
    box = page.get_by_role("searchbox", name="Поиск входного ресурса")
    select = page.locator("select[name=input_resource]")
    expect(select.locator("option")).to_have_count(51)
    box.fill("089")
    expect(select.locator("option")).to_have_count(2)
    select.select_option(label="Учебная папка 089")
    chosen = select.input_value()
    page.route("**/admin/storage/options*", lambda route: route.abort())
    box.fill("090")
    expect(box.locator("..").locator("..").get_by_role("status")).to_contain_text("Текущий выбор сохранён")
    expect(select).to_have_value(chosen)
    name = page.get_by_label("Название правила")
    name.click()
    name.fill("Проверка сохранности ввода")
    with page.expect_event("dialog") as reload_prompt:
        page.evaluate("setTimeout(() => location.reload(), 0)")
    assert reload_prompt.value.type == "beforeunload"
    reload_prompt.value.dismiss()
    expect(name).to_have_value("Проверка сохранности ввода")
    page.get_by_role("button", name="Сохранить правило").click()
    expect(page.get_by_role("heading", name="Проверка сохранности ввода")).to_be_visible()
    page.reload()
    expect(select).to_have_value(chosen)


def check_schedule(page, origin, operations):
    page.goto(origin + "/admin/")
    form = page.locator("form.admin-schedule")
    expect(form.get_by_role("checkbox", name="Устанавливать новые выпуски автоматически")).to_be_checked()
    expect(form.get_by_label("Время")).to_have_value("01:00")
    expect(form).to_contain_text("Следующая проверка: 16.12 в 01:00 (UTC+03:00)")
    form.get_by_label("Время").fill("02:30")
    form.get_by_label("Часовой пояс").fill("Europe/Moscow")
    form.get_by_role("button", name="Сохранить расписание").click()
    expect(page.get_by_text("Расписание обновлений сохранено.")).to_be_visible()
    assert "schedule:1:02:30:Europe/Moscow" in operations
    if os.environ.get("SCHEDULE_SHOT"):
        page.locator("#maintenance").screenshot(path=os.environ["SCHEDULE_SHOT"])


def check_maintenance(page, origin, operations):
    # Trigger the real confirmation dialog, Flask authorization and audit event.
    # A stand-in for the host operator accepts the request in this isolated test.
    page.goto(origin + "/admin/")
    page.once("dialog", lambda dialog: dialog.dismiss())
    page.get_by_role("button", name="Откатить версию").click()
    assert "rollback" not in operations
    navigation = []
    page.on("framenavigated", lambda frame: navigation.append(frame.url) if frame == page.main_frame else None)
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response(lambda r: r.url.endswith("/admin/maintenance") and r.status == 202):
        page.get_by_role("button", name="Создать копию").click()
    assert operations.count("backup") == 1
    expect(page.locator("#maintenance [data-message]")).to_contain_text("Команда принята")
    path = Path(os.environ["CONTROL_DIR"]) / "operation.json"
    events = [{"message": "Создание резервной копии"}]
    report = dict(id="fixture", action="backup", state="running", events=events, message=events[0]["message"])
    path.write_text(json.dumps(report))
    expect(page.locator("#maintenance [data-message]")).to_have_text(events[0]["message"])
    expect(page.get_by_role("button", name="Создать копию")).to_be_disabled()
    page.get_by_text("Ход операции", exact=True).click()
    flag = {"offline": True}

    def network(route):
        if flag["offline"]:
            route.fulfill(status=503, body="Service unavailable")
        else:
            route.continue_()
    page.route("**/admin/maintenance/status", network)
    expect(page.locator("[data-connection]")).to_contain_text("Связь с сервисом временно прервана")
    flag["offline"] = False
    path.write_text(json.dumps(dict(report, state="done", message="Копия готова")))
    expect(page.locator("#maintenance [data-message]")).to_have_text("Копия готова", timeout=9000)
    expect(page.get_by_role("button", name="Создать копию")).to_be_enabled()
    assert operations.count("backup") == 1 and not navigation
    assert page.locator("[data-history]").evaluate("el => el.open")
    # The previous release has an admin panel and health endpoint but no progress endpoint.
    page.unroute("**/admin/maintenance/status", network)
    polls = []
    def old_server(route):
        polls.append(True)
        route.fulfill(status=404, body="Not found")
    page.route("**/admin/maintenance/status", old_server)
    page.route("**/healthz", lambda route: route.fulfill(json={"status":"ok","version":"0.5.0"}))
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Откатить версию").click()
    expect(page.get_by_role("link", name="Открыть панель установленной версии")).to_be_visible()
    expect(page.locator("[data-installed]")).to_have_text("0.5.0")
    assert len(polls) == 1 and not navigation


def check_llm(page, origin):
    page.goto(origin + "/admin/llm/")
    expect(page.get_by_role("heading", name="Языковая модель (LLM)")).to_be_visible()
    page.get_by_role("link", name="Подключения", exact=True).click()
    page.get_by_role("link", name="Добавить подключение").click()
    page.get_by_label("Название", exact=True).fill("Контрольная модель")
    page.get_by_label("Адрес API (Base URL)").fill("https://synthetic.example.invalid/v1")
    page.get_by_label("Ключ API", exact=True).fill("fixture-llm-key")
    with patch("app.llm_admin.list_models", return_value=["fixture-model", "another-model"]):
        page.get_by_role("button", name="Получить список").click()
        page.get_by_label("Модели провайдера").select_option("fixture-model")
        expect(page.get_by_label("Идентификатор модели")).to_have_value("fixture-model")
    page.get_by_text("Дополнительные заголовки запроса", exact=True).click()
    page.get_by_role("button", name="Добавить заголовок").click()
    expect(page.get_by_label("Заголовок", exact=True)).to_have_count(2)
    page.get_by_label("Заголовок", exact=True).last.fill("X-Validation")
    page.get_by_label("Значение", exact=True).last.fill("fixture-header-value")
    page.get_by_role("button", name="Сохранить", exact=True).click()
    expect(page.get_by_text("Контрольная модель", exact=True)).to_be_visible()
    data = SimpleNamespace(text='{"status":"ok"}', input_tokens=15, output_tokens=6, max_tokens=64)
    with patch("app.llm_admin.complete", return_value=data) as complete:
        start_url = page.url
        page.get_by_role("button", name="Проверить", exact=True).click()
        expect(page.locator(".llm-probe-status")).to_contain_text("Модель вернула контрольный ответ")
        assert page.url == start_url
        profile, _, prompt = complete.call_args.args
        assert profile["headers"] == {"X-Validation": "fixture-header-value"} and "status" in prompt
    page.get_by_role("link", name="Изменить", exact=True).click()
    expect(page.get_by_label("Ключ API", exact=True)).to_have_value("")
    expect(page.get_by_label("Значение", exact=True).first).to_have_value("")
    page.get_by_role("link", name="Назначения", exact=True).click()
    page.get_by_label("Протокол", exact=True).select_option(label="Контрольная модель")
    page.get_by_label("Резюме", exact=False).select_option("same")
    page.get_by_role("button", name="Сохранить назначения").click()
    page.get_by_role("link", name="Параметры генерации", exact=True).click()
    expect(page.get_by_role("heading", name="Пределы генерации")).to_be_visible()
    expect(page.get_by_text("Протокол · Контрольная модель", exact=True)).to_be_visible()
    page.set_viewport_size(dict(width=390, height=844))
    page.get_by_role("link", name="Статистика", exact=True).click()
    expect(page.get_by_role("heading", name="Запросы к моделям")).to_be_visible()
    expect(page.get_by_role("cell", name="Контрольная модель", exact=True)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    page.set_viewport_size(dict(width=1280, height=800))


def check_system_polling(page, origin):
    requests = []
    page.on("request", lambda req: requests.append(req.url) if req.url.endswith("/admin/system-metrics") else None)
    page.clock.install()
    page.goto(origin + "/admin/")
    page.clock.run_for(6100)
    assert not requests
    summary = page.locator("#technical summary")
    summary.click()
    with page.expect_response("**/admin/system-metrics") as update:
        page.clock.run_for(3100)
    assert update.value.ok
    summary.click()
    completed = len(requests)
    page.clock.run_for(6100)
    assert len(requests) == completed


def run(directory):
    app = create_app(dict(DATA_DIR=directory, SECRET_KEY=secrets.token_hex(32), ACCESS_MODE="http"))
    password = app.test_cli_runner().invoke(args=["admin-password"]).output.strip()
    with app.app_context():
        db = get_db()
        db.executemany("INSERT INTO watch_resources(name,kind,path) VALUES(?,'local',?)",
                       ((f"Учебная папка {n:03}", f"folder/{n}") for n in range(120)))
        db.commit()
    operations = []

    def helper(operation):
        operations.append(operation)
        return b"ready" if operation == "ping" else b"ok"

    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with patch("app.admin.operator_request", side_effect=helper), sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH") or None)
            page = browser.new_page(viewport=dict(width=1280, height=800))
            origin = f"http://127.0.0.1:{server.server_port}"
            check_bookmark(page, origin, password)
            check_folder_form(page)
            check_schedule(page, origin, operations)
            check_maintenance(page, origin, operations)
            check_llm(page, origin)
            with browser.new_context(storage_state=page.context.storage_state()) as metrics:
                check_system_polling(metrics.new_page(), origin)
            plain = browser.new_context(java_script_enabled=False, storage_state=page.context.storage_state())
            native = plain.new_page()
            native.goto(origin + "/admin/")
            native.get_by_role("button", name="Создать копию").click()
            assert operations.count("backup") == 1
            native.get_by_role("button", name="Проверить", exact=True).click()
            expect(native).to_have_url(origin + "/admin/#maintenance")
            assert operations.count("check") == 1
            native.get_by_role("checkbox", name="Подтверждаю временную остановку").check()
            native.get_by_role("button", name="Создать копию").click()
            expect(native).to_have_url(origin + "/admin/#maintenance")
            assert operations.count("backup") == 2
            plain.close()
            browser.close()
    finally:
        server.shutdown()
        thread.join()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, CONTROL_DIR=directory):
        # A 0.13 helper reports the nightly schedule as soon as it starts.
        Path(directory, "autoupdate-status.json").write_text(json.dumps({"enabled": True, "next": "2026-12-16T01:00+03:00"}))
        run(directory)
    print("Admin bookmark, unsaved choices, interrupted search, maintenance confirmations, metrics polling, and LLM settings passed.")
