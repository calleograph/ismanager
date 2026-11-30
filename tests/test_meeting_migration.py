from contextlib import closing

from app import asr_store, db as platform_db, folder_watch, llm_catalog, meeting_store, meeting_worker
from app.llm_client import Completion


def test_upgrade_requeues_rejected_drafts_once_and_preserves_timed_sources(tmp_path, monkeypatch):
    old_error = "Модель не подтвердила содержание протокола по стенограмме. Повторите обработку или выберите другую модель."
    timed = "[00:00:02.000 – 00:00:07.000] Согласовали дату демонстрации."
    with closing(folder_watch.connect(tmp_path / "queue.db")) as db:
        platform_db.init_db(db)
        asr_store.init_db(db)
        llm_catalog.init_db(db)
        with db:
            db.execute("INSERT INTO users(id,identity,username,display_name,admin) VALUES(1,'fixture','','',0)")
            db.executemany("""INSERT INTO transcripts(id,owner,filename,status,body)
                              VALUES(?,1,'fixture.wav','done','Сохранённый текст')""",
                           [("retry",), ("unconfigured",), ("published",)])
            db.execute("INSERT INTO watch_resources(name,kind,path) VALUES ('Обмен','local','Вход')")
            db.execute("INSERT INTO watch_rules(name,input_resource) VALUES ('Правило',1)")
            db.executemany("""
                INSERT INTO watch_files(id,rule_id,name,stamp,state,seen_since,updated,output_name,output_key,result_stamp)
                VALUES(?,1,?,'current','done',0,0,?,?, 'current')
                """, [(1, "Сохранённый.wav", "Сохранённый.txt", "current:1"),
                      (2, "Изменённый.wav", "Изменённый.txt", "current:2")])
            db.executemany("""
                INSERT INTO meeting_outputs(transcript_id,source,map_enabled,state,attempts,error,protocol_html)
                VALUES(?,?,1,?,2,?,?)
                """, [("retry", timed, "failed", old_error, "<h1>Прежний черновик</h1>"),
                      ("unconfigured", timed, "failed", "Назначьте модель", None),
                      ("published", "", "done", "", "<h1>Готовый документ</h1>")])
            db.executemany("""
                INSERT INTO meeting_outputs(watch_id,stamp,source,map_enabled,state,attempts,error,
                                            watch_output_name,protocol_file,protocol_sha)
                VALUES(?,?,?,1,'failed',2,?,'Сохранённый.txt','Сохранённый.Протокол.html','previous-sha')
                """, [(1, "current", timed, old_error), (2, "older", timed, old_error)])

        asr_store.init_db(db)
        rows = db.execute("""SELECT * FROM meeting_outputs WHERE state='queued' ORDER BY id""").fetchall()
        assert [(row["transcript_id"], row["watch_id"]) for row in rows] == [("retry", None), (None, 1)]
        assert all(row["source"] == timed and row["error"] == "" and row["attempts"] == 0
                   and row["map_enabled"] == 1 and row["protocol_html"] is None for row in rows)
        assert rows[1]["protocol_file"] == "Сохранённый.Протокол.html" and rows[1]["protocol_sha"] == "previous-sha"
        assert meeting_store.download(db, "published", "protocol") == "<h1>Готовый документ</h1>"
        assert meeting_store.find(db, "unconfigured")["state"] == "failed"
        assert db.execute("SELECT state FROM meeting_outputs WHERE watch_id=2").fetchone()[0] == "failed"

        secret = "meeting-migration-test"
        profile = llm_catalog.save_profile(db, secret, {
            "name": "Тестовое подключение", "model": "fixture", "base_url": "https://llm.example.org/v1",
        })
        llm_catalog.save_settings(db, {"protocol": profile})
        monkeypatch.setattr(meeting_worker, "complete", lambda *args, **kwargs: Completion("{}", 5, 5, 10, "stop", 100))
        assert meeting_worker.work(db, secret)
        asr_store.init_db(db)
        assert meeting_store.find(db, "retry")["state"] == "done"
        for kind in ("protocol", "map"):
            document = meeting_store.download(db, "retry", kind)
            assert "Согласовали дату демонстрации." in document
            assert "Протокол сформирован по доступным материалам" in document
        assert "00:00:02" in meeting_store.download(db, "retry", "protocol")
        assert db.execute("SELECT count(*) FROM meeting_outputs WHERE state='queued'").fetchone()[0] == 1
