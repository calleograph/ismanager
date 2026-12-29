#!/usr/bin/env python3
"""Retake every README and wiki screenshot from a disposable instance with invented data. Run before each release.

PYTHONPATH=. PRIVACY_NLP_DIR="$PWD/.venv/nlp" .venv/bin/python scripts/screenshots.py
"""
import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from app import create_app, redaction_batch
from app.db import get_db

ROOT = Path(__file__).resolve().parent.parent
IMG = ROOT / "wiki/img"


def run(control):
    version = (ROOT / "VERSION").read_text().strip()
    control.joinpath("release.json").write_text(json.dumps({"version": f"v{version}"}))
    control.joinpath("autoupdate-status.json").write_text(json.dumps({"enabled": True, "next": "2030-01-16T01:00+03:00"}))
    events = ["Команда принята", "Проверка опубликованных версий в GitHub", f"Установлена актуальная версия v{version}."]
    control.joinpath("operation.json").write_text(json.dumps(
        {"id": "sample", "action": "check", "state": "done", "message": events[-1], "events": [{"message": m} for m in events]}))

    with tempfile.TemporaryDirectory() as data:
        app = create_app(dict(DATA_DIR=data, SECRET_KEY=secrets.token_hex(32), ACCESS_MODE="http"))
        password = app.test_cli_runner().invoke(args=["admin-password"]).output.strip()
        with app.app_context(), get_db() as db:
            owner = db.execute("SELECT id FROM users WHERE admin=1").fetchone()[0]
            db.execute("UPDATE users SET must_change=0 WHERE id=?", (owner,))
            db.execute("INSERT INTO transcripts(id,owner,filename,status,body) VALUES(?,?,?,?,?)",
                       ("sample", owner, "Учебная запись совещания.wav", "done",
                        "[00:00:02] Добрый день. Сегодня мы проверяем запись звука.\n"
                        "[00:00:09] После проверки можно сохранить текст."))
            db.execute("INSERT INTO watch_resources(name,kind,path) VALUES ('Архив записей','local','records')")
            db.execute("INSERT INTO watch_rules(name,input_resource,viewer_groups) VALUES ('Планёрки отдела',1,'Секретари')")
            for number, (name, state) in enumerate((("Планёрка 21 декабря.mp3", "done"), ("Совещание по проекту.m4a", "done"),
                                                    ("Обзор за неделю.ogg", "running"), ("Учебное интервью.wav", "queued")), 1):
                db.execute("""INSERT INTO watch_files(rule_id,name,stamp,state,seen_since,updated,output_name,output_key,timed_text)
                              VALUES(1,?,'s',?,0,unixepoch()-?,?,?,?)""",
                           (name, state, number * 5000, name + ".txt", str(number), "Учебный текст." if state == "done" else ""))
        stop = threading.Event()

        def worker():
            with app.app_context():
                directory = redaction_batch.temp_directory()
            db = redaction_batch.connect_temp(directory)
            while not stop.is_set():
                if not redaction_batch.work(db, directory):
                    time.sleep(.3)

        server = make_server("127.0.0.1", 0, app, threaded=True)
        threads = [threading.Thread(target=server.serve_forever, daemon=True), threading.Thread(target=worker, daemon=True)]
        for thread in threads:
            thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        files = [dict(name=name, mimeType="text/plain",
                      buffer=f"Заявитель Петров Пётр Петрович, телефон +7 900 000-00-0{i}, почта user{i}@example.com".encode())
                 for i, name in enumerate(("Обращения за декабрь.txt", "Отчёт по заявкам.txt", "Вопросы к встрече.txt"), 1)]
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH") or None)
                page = browser.new_page(viewport=dict(width=1366, height=768), color_scheme="light")
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))

                def shot(path, target=page, **options):
                    page.evaluate("document.fonts.ready.then(() => true)")
                    target.screenshot(path=str(path), animations="disabled", **options)

                page.goto(origin + "/")
                shot(ROOT / "docs/img/ux/overview.png")
                page.get_by_role("button", name="РКН № 140").click()
                shot(IMG / "rkn-140.png")

                page.goto(origin + "/passwords/")
                expect(page.locator(".pass-copy").first).to_be_visible()
                shot(IMG / "passwords.png")
                page.goto(origin + "/threats/")
                shot(IMG / "threat-model.png")

                page.goto(origin + "/redaction/")
                page.locator("#redaction-form input[type=file]").set_input_files(files)
                shot(IMG / "redaction-file-selection.png")
                page.get_by_role("button", name="Замаскировать 3 файла").click()
                expect(page.locator("#batch-results")).to_have_attribute("data-pending", "0", timeout=120000)
                shot(IMG / "redaction-batch.png")

                page.goto(origin + "/login")
                page.get_by_label("Имя пользователя").fill("admin")
                page.get_by_label("Пароль", exact=True).fill(password)
                page.get_by_role("button", name="Войти").click()
                page.goto(origin + "/transcription/sample")
                shot(IMG / "recording.png")
                page.goto(origin + "/transcription/folders/")
                shot(IMG / "folder-transcripts.png")
                page.goto(origin + "/admin/")
                expect(page.locator("#maintenance [data-message]")).to_contain_text(version)
                page.get_by_text("Ход операции", exact=True).click()
                shot(IMG / "update-panel.png", page.locator("#maintenance"))
                shot(IMG / "load-schedule.png", page.locator("#load"))
                browser.close()
                assert not errors, errors
                (IMG / "version.txt").write_text(version + "\n")
        finally:
            stop.set()
            server.shutdown()
            for thread in threads:
                thread.join()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, CONTROL_DIR=directory), \
            patch("app.admin.operator_request", return_value=b"ready"):
        run(Path(directory))
    print("Screenshots updated.")
