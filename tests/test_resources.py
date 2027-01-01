import secrets
import sqlite3
import time

import pytest

from app import create_app, resources
from app.db import get_db
from test_platform import first_login, token


def test_share_follows_the_clock_across_midnight():
    row = dict(day_share=50, night_share=90, day_from="07:00", night_from="20:00")
    assert [resources.core_budget(row, 24, clock) for clock in ("07:00", "19:59", "20:00", "23:59", "06:59")] == [12, 12, 21, 21, 21]
    assert resources.core_budget(row, 1, "12:00") == 1


def test_parallel_recordings_are_limited_by_processor_and_memory():
    assert resources.lanes_for(12, 86_000) == 12
    assert resources.lanes_for(21, 86_000) == 21
    assert resources.lanes_for(120, 512_000) == resources.MAX_LANES
    assert resources.lanes_for(21, 8_000) == 2
    assert resources.lanes_for(2, 4_000) == 1
    assert resources.lanes_for(21, 86_000, "cuda") == 1


def test_administrator_changes_the_schedule(tmp_path):
    app = create_app(dict(TESTING=True, DATA_DIR=tmp_path, SECRET_KEY=secrets.token_hex(32)))
    admin, _ = first_login(app)
    assert "Нагрузка распознавания из папок" in admin.get("/admin/").get_data(as_text=True)
    assert "ничего не зарезервировано" in admin.get("/admin/").get_data(as_text=True)
    form = dict(day_from="08:00", day_share="40", night_from="21:00", night_share="85")

    def save(**values):
        return admin.post("/admin/load-schedule", data=values | {"csrf_token": token(admin.get("/admin/"))})

    assert save(**form).status_code == 302
    assert save(**(form | {"night_share": "100"})).status_code == 302
    assert save(**(form | {"day_from": "25:00"})).status_code == 302
    with app.app_context():
        row = resources.settings(get_db())
        assert (row["day_share"], row["night_share"], row["day_from"]) == (40, 85, "08:00")


def test_two_processes_never_take_the_same_file(tmp_path, monkeypatch):
    from app import asr_store, folder_watch

    db = folder_watch.connect(tmp_path / "queue.db")
    asr_store.init_db(db)
    with db:
        db.execute("INSERT INTO watch_resources(name,kind) VALUES ('Папка','local')")
        db.execute("INSERT INTO watch_rules(name,input_resource) VALUES ('Записи',1)")
        for number, state in enumerate(("publishing", "queued"), 1):
            db.execute("""INSERT INTO watch_files(rule_id,name,stamp,state,seen_since,updated,output_name,output_key)
                          VALUES (1,?,'s',?,0,?,'o.txt',?)""", (f"{number}.mp3", state, number, str(number)))
    taken = []

    def other_process(lane):
        monkeypatch.setattr(folder_watch, "LANE", lane)
        folder_watch.work(db, tmp_path, None, "", now=int(time.time()))

    monkeypatch.setattr(folder_watch, "publish", lambda db, item, *args: (taken.append(item["id"]), other_process(1)))
    monkeypatch.setattr(folder_watch, "stage", lambda db, item, *args: taken.append(item["id"]))
    other_process(0)
    assert taken == [1, 2]
    assert resources.pending_files(db) == 1  # the leased publication is not a reason to start another process
    folder_watch.recover(db, tmp_path, lane=0)
    with db:
        db.execute("UPDATE watch_files SET state='running',recoveries=1,lane=0 WHERE id=2")
    folder_watch.recover(db, tmp_path, lane=0, counted=False)  # a busy database, not a fault of the file
    assert tuple(db.execute("SELECT state,recoveries,error FROM watch_files WHERE id=2").fetchone()) == ("queued", 1, "")
    assert db.execute("SELECT retry_at FROM watch_files WHERE id=1").fetchone()[0] == 0


def test_upgrade_keeps_the_folder_of_existing_document_rules(tmp_path):
    from app import asr_store, folder_watch

    db = folder_watch.connect(tmp_path / "queue.db")
    asr_store.init_db(db)
    with db:  # the schema of 0.15: no access list, default output folder
        db.execute("ALTER TABLE watch_rules DROP COLUMN viewer_groups")
        db.execute("INSERT INTO watch_resources(name,kind) VALUES ('Папка','local')")
        db.execute("INSERT INTO watch_rules(name,kind,input_resource,input_folder) VALUES ('Заявки','redaction',1,'in')")
        db.execute("INSERT INTO watch_rules(name,kind,input_resource) VALUES ('Корень','redaction',1)")
        db.execute("INSERT INTO watch_rules(name,input_resource,input_folder) VALUES ('Записи',1,'audio')")
    asr_store.init_db(db)
    assert [folder_watch.output_location(rule) for rule in db.execute("SELECT * FROM watch_rules ORDER BY id")] == [
        (1, "in/Обезличено IS Manager"), (1, "Обезличено IS Manager"), (1, "audio/Тексты IS Manager")]


def test_recognised_text_is_written_before_the_next_recording(tmp_path, monkeypatch):
    from app import asr_store, folder_watch

    db = folder_watch.connect(tmp_path / "queue.db")
    asr_store.init_db(db)
    with db:
        db.execute("INSERT INTO watch_resources(name,kind) VALUES ('Папка','local')")
        db.execute("INSERT INTO watch_rules(name,input_resource) VALUES ('Записи',1)")
        for number, state in enumerate(("queued", "publishing"), 1):  # the older one is still waiting
            db.execute("""INSERT INTO watch_files(rule_id,name,stamp,state,seen_since,updated,output_name,output_key)
                          VALUES (1,?,'s',?,0,?,'o.txt',?)""", (f"{number}.mp3", state, number, str(number)))
    taken = []
    monkeypatch.setattr(folder_watch, "publish", lambda db, item, *args: taken.append(item["id"]))
    folder_watch.work(db, tmp_path, None, "", now=int(time.time()))
    assert taken == [2]


def test_folder_process_is_pinned_to_its_share(tmp_path, monkeypatch):
    import os

    pinned = []
    monkeypatch.setattr(os, "sched_setaffinity", lambda task, cpus: pinned.append(cpus))
    monkeypatch.setattr(resources, "processors", lambda: tuple(range(24)))
    monkeypatch.setattr(resources, "cores", lambda: 24)
    monkeypatch.setattr(resources, "settings", lambda db: dict(day_share=50, night_share=50, day_from="07:00", night_from="20:00"))
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE transcripts(status TEXT)")
    resources.pin(db)
    assert pinned and all(cpus == tuple(range(12)) for cpus in pinned)
    db.execute("INSERT INTO transcripts VALUES ('running')")
    assert resources.folder_budget(db) == 8  # an upload from the site takes its part of the share


def test_threads_shrink_as_processes_multiply(tmp_path, monkeypatch):
    from app import asr_store, folder_watch

    db = folder_watch.connect(tmp_path / "queue.db")
    asr_store.init_db(db)
    monkeypatch.setattr(resources, "cores", lambda: 24)
    monkeypatch.setattr(resources, "settings", lambda db: dict(day_share=90, night_share=90, day_from="07:00", night_from="20:00"))
    monkeypatch.delenv("ASR_THREADS", raising=False)
    with db:
        db.execute("INSERT INTO watch_resources(name,kind) VALUES ('Папка','local')")
        db.execute("INSERT INTO watch_rules(name,input_resource) VALUES ('Записи',1)")
    threads = []
    for number in range(1, 22):
        with db:
            db.execute("""INSERT INTO watch_files(rule_id,name,stamp,state,seen_since,updated,output_name,output_key)
                          VALUES (1,?,'s','running',0,0,'o.txt',?)""", (f"{number}.mp3", str(number)))
        threads.append(resources.lane_threads(db))
    assert (threads[0], threads[7], threads[20]) == (8, 4, 1)
    monkeypatch.setattr(resources.telemetry, "meminfo", lambda: {"MemAvailable": 3000})
    assert not resources.memory_for_another()
