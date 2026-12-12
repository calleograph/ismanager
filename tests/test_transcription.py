import io
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from flask import Flask, g
from jinja2 import DictLoader

from app import asr_store, folder_watch, meeting_worker, transcription, worker
from app.db import close_db, get_db


class RecordingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.app = Flask(__name__)
        self.app.config.update(DATA_DIR=self.folder, DATABASE=self.folder / "queue.sqlite3",
                               SECRET_KEY="test", TESTING=True)
        self.app.jinja_loader = DictLoader({"base.html": "{% macro icon(name) %}{% endmacro %}{% block content %}{% endblock %}"})
        self.app.jinja_env.globals["csrf_token"] = lambda: "test"
        self.app.register_blueprint(transcription.bp)
        # The production package supplies the templates and global authentication.
        from jinja2 import ChoiceLoader, FileSystemLoader
        self.app.jinja_loader = ChoiceLoader([self.app.jinja_loader,
            FileSystemLoader(Path(transcription.__file__).parent / "templates")])
        self.app.teardown_appcontext(close_db)
        self.owner = 1

        @self.app.before_request
        def identify():
            g.user = {"id": self.owner}

        with self.app.app_context():
            db = get_db()
            db.executescript("CREATE TABLE users (id INTEGER PRIMARY KEY); INSERT INTO users VALUES (1),(2);")
            asr_store.init_db(db)
        self.db = sqlite3.connect(self.app.config["DATABASE"])
        self.addCleanup(self.db.close)
        self.client = self.app.test_client()

    def upload(self, content=b"synthetic recording"):
        response = self.client.post("/transcription/", data={"media": (io.BytesIO(content), "../../sample.wav")})
        self.assertEqual(response.status_code, 302)
        return response.location

    def test_owner_retry_save_conflict_export_delete(self):
        page = self.upload()
        job_id = page.rsplit("/", 1)[1]
        self.assertTrue(asr_store.source_path(self.folder, job_id).exists())
        self.assertIn("sample.wav", self.client.get(page).get_data(as_text=True))
        self.owner = 2
        for verb, path in (("get", ""), ("get", "/export"), ("post", "/retry"), ("post", "/delete"), ("post", "/save")):
            self.assertEqual(getattr(self.client, verb)(page + path).status_code, 404)
        self.owner = 1
        with patch.object(worker, "transcribe", side_effect=worker.RecordingError("Ошибка записи")):
            self.assertTrue(worker.work(self.db, self.folder, None))
        self.assertIn("Ошибка записи", self.client.get(page).get_data(as_text=True))
        self.assertEqual(self.client.post(page + "/retry").status_code, 302)
        with patch.object(worker, "transcribe", return_value="Исходный текст."):
            self.assertTrue(worker.work(self.db, self.folder, None))
        save_data = {"revision": "0", "body": "Правка."}
        self.assertEqual(self.client.post(page + "/save", data=save_data).status_code, 302)
        conflict = self.client.post(page + "/save", data={"revision": "0", "body": "Вариант из старой вкладки."})
        self.assertEqual(conflict.status_code, 409)
        self.assertIn("Вариант из старой вкладки.", conflict.text)
        self.assertIn("Правка.</textarea>", conflict.text)
        empty_edit = self.client.post(page + "/save", data={"revision": "1", "body": " "})
        self.assertEqual(empty_edit.status_code, 422)
        self.assertIn('aria-describedby="asr-edit-error"', empty_edit.text)
        self.assertEqual(self.client.get(page + "/export").get_data(as_text=True), "Правка.\n")
        self.assertIn("Исходный текст.", self.client.get(page).get_data(as_text=True))
        self.assertEqual(self.client.post(page + "/delete").status_code, 302)
        self.assertFalse(asr_store.source_path(self.folder, job_id).exists())

    def test_history_search_paginates_only_owner_recordings(self):
        with self.db:
            self.db.executemany("INSERT INTO transcripts(id,owner,filename) VALUES (?,?,?)",
                                [(f"record-{i}", 1, f"Запись {i}") for i in range(52)] +
                                [("private", 2, "Запись другого пользователя")])
        first = self.client.get("/transcription/?q=зАпИсЬ").text
        second = self.client.get("/transcription/?q=запись&page=2").text
        self.assertIn("Следующие 50", first)
        self.assertNotIn("Запись 0<", first)
        self.assertIn("Запись 0<", second)
        self.assertNotIn("другого пользователя", first + second)
        self.assertIn("не найдено", self.client.get("/transcription/?q=никаких").text)

    def test_meeting_protocol_and_map_respect_owner_and_readiness(self):
        page = self.upload()
        job_id = page.rsplit("/", 1)[1]
        protocol, meeting_map = page + "/meeting/protocol.html", page + "/meeting/map.html"
        self.assertEqual(self.client.post(page + "/meeting").status_code, 409)
        with self.db:
            self.db.execute("UPDATE meeting_settings SET map_enabled=1")
        with patch.object(worker, "transcribe", return_value="Обсудили график. Договорились перенести демонстрацию."):
            self.assertTrue(worker.work(self.db, self.folder, None))
        self.assertEqual(self.client.get(protocol).status_code, 404)
        self.assertIn("Протокол в очереди", self.client.get(page).text)
        self.owner = 2
        self.assertEqual(self.client.post(page + "/meeting").status_code, 404)
        self.assertEqual(self.client.get(protocol).status_code, 404)
        self.assertEqual(self.client.get(meeting_map).status_code, 404)
        self.assertEqual(self.client.get(page + "/status").status_code, 404)
        self.owner = 1
        with self.db:
            self.db.execute("UPDATE meeting_outputs SET state='failed',error=? WHERE transcript_id=?",
                            ("Не удалось подготовить документ.", job_id))
        self.assertIn("Повторить формирование", self.client.get(page).text)
        self.assertEqual(self.client.post(page + "/meeting").status_code, 302)
        self.assertEqual(self.client.get(page + "/status").json["meeting"]["state"], "queued")
        with self.db:
            self.db.execute("UPDATE meeting_outputs SET state='done',protocol_html=?,map_html=? WHERE transcript_id=?",
                            ("<h1>Протокол</h1>", "<h1>Карта</h1>", job_id))
        self.assertTrue(self.client.get(page + "/status").json["meeting"]["has_map"])
        for path, label in ((protocol, "Протокол"), (meeting_map, "Карта")):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "text/html")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertTrue(response.headers["Content-Disposition"].startswith("attachment;"))
            self.assertIn(label, response.text)
        self.assertEqual(self.client.post(page + "/delete").status_code, 302)
        self.assertIsNone(self.db.execute("SELECT 1 FROM meeting_outputs WHERE transcript_id=?", (job_id,)).fetchone())

    def test_protocol_rebuild_uses_the_saved_revision_even_after_concurrent_edits_and_retries(self):
        page = self.upload()
        with patch.object(worker, "transcribe", return_value="Начальная версия."):
            self.assertTrue(worker.work(self.db, self.folder, None))
        self.db.row_factory = sqlite3.Row
        protocol = page + "/meeting/protocol.html"

        def save(revision, text):
            response = self.client.post(page + "/save", data={"revision": revision, "body": text})
            self.assertEqual(response.status_code, 302)

        def first_response(db, item, secret):
            save(0, "Исправлено во время анализа.")
            self.client.post(page + "/meeting", data={"regenerate": "1"})
            return "Первый протокол", None

        with patch.object(meeting_worker, "meeting_documents", side_effect=first_response):
            self.assertTrue(meeting_worker.work(self.db, ""))
        self.assertTrue(self.client.get(page + "/status").json["meeting"]["edited"])
        self.assertEqual(self.client.get(protocol).text, "Первый протокол")
        self.client.post(page + "/meeting")
        self.assertFalse(meeting_worker.work(self.db, ""))
        self.client.post(page + "/meeting", data={"regenerate": "1"})
        self.client.post(page + "/meeting", data={"regenerate": "1"})
        with patch.object(meeting_worker, "meeting_documents",
                          side_effect=meeting_worker.MeetingProtocolError("Недоступно")) as model:
            self.assertTrue(meeting_worker.work(self.db, ""))
            self.assertEqual(model.call_args.args[1]["source"], "Исправлено во время анализа.")
            self.assertFalse(meeting_worker.work(self.db, ""))
        save(1, "Новая правка.")
        self.client.post(page + "/meeting")
        with patch.object(meeting_worker, "meeting_documents", return_value=("Обновлённый протокол", None)) as model:
            self.assertTrue(meeting_worker.work(self.db, ""))
            self.assertEqual(model.call_args.args[1]["source"], "Новая правка.")
        self.assertFalse(self.client.get(page + "/status").json["meeting"]["edited"])
        self.assertEqual(self.client.get(protocol).text, "Обновлённый протокол")
        self.client.post(page + "/meeting", data={"regenerate": "1"})
        self.assertFalse(meeting_worker.work(self.db, ""))

    def test_missing_empty_and_oversize_upload_errors(self):
        missing = self.client.post("/transcription/", data={})
        self.assertEqual(missing.status_code, 422)
        self.assertIn('aria-invalid="true" autofocus', missing.text)
        self.assertIn("затем нажмите «Расшифровать запись»", missing.text)
        headers = {"Accept": "application/json"}
        self.assertEqual(self.client.post("/transcription/", headers=headers).json["error"], transcription.UPLOAD_ERRORS["missing"])
        empty = self.client.post("/transcription/", data={"media": (io.BytesIO(b""), "empty.wav")}, headers=headers)
        self.assertEqual(empty.status_code, 422)
        self.assertEqual(empty.json["error"], transcription.UPLOAD_ERRORS["empty"])
        self.assertIsNone(self.db.execute("SELECT id FROM transcripts").fetchone())
        with patch.object(transcription, "MAX_UPLOAD", 5):
            response = self.client.post("/transcription/", data={"media": (io.BytesIO(b"oversize"), "f")})
        self.assertEqual(response.status_code, 413)
        self.assertIn(transcription.UPLOAD_ERRORS["large"], response.text)
        self.assertFalse(list((self.folder / "media").iterdir()))

    def test_cancel_upload_before_and_after_acceptance_without_recreating_it(self):
        token = "a" * 32
        headers = {"Accept": "application/json"}
        cancel_url = "/transcription/cancel-upload"

        def send():
            return self.client.post("/transcription/", headers=headers, data={
                "upload_token": token, "media": (io.BytesIO(b"sample"), "test.wav"),
            })

        def cancel():
            return self.client.post(cancel_url, headers=headers, data={"upload_token": token})

        self.assertEqual(cancel().json, {"state": "canceled"})
        self.assertEqual(send().status_code, 409)
        self.assertFalse((self.folder / "media").exists())
        self.owner = 2
        accepted = send()
        self.assertEqual(accepted.status_code, 201)
        page = accepted.json["location"]
        job_id = page.rsplit("/", 1)[1]
        self.assertEqual(send().json, {"location": page})
        self.owner = 1
        self.assertEqual(self.client.post(page + "/cancel").status_code, 404)
        self.assertTrue(asr_store.source_path(self.folder, job_id).exists())
        self.owner = 2
        self.assertEqual(cancel().json, {"state": "canceled"})
        self.assertEqual(self.client.get(page + "/status").json["state"], "canceled")
        self.assertFalse(asr_store.source_path(self.folder, job_id).exists())
        self.assertFalse(worker.work(self.db, self.folder, None))
        self.assertEqual(self.client.post(page + "/delete").status_code, 302)
        self.assertEqual(send().status_code, 409)

    def test_cancel_running_job_blocks_late_progress_and_results(self):
        page = self.upload()
        job_id = page.rsplit("/", 1)[1]
        observations = []

        def inference(_path, _engine, progress, *, timestamps, check_active):
            progress(7, 23)
            result = self.client.post(page + "/cancel", headers={"Accept": "application/json"})
            observations.append((result.status_code, result.json["state"]))
            for operation in (check_active, lambda: progress(8, 24)):
                try:
                    operation()
                except worker.RecordingCanceled:
                    observations.append("stopped")
            timestamps.append("Поздний результат.")
            return "Поздний результат."

        with patch.object(worker, "transcribe", side_effect=inference):
            self.assertTrue(worker.work(self.db, self.folder, None))
        self.assertEqual(observations, [(200, "canceled"), "stopped", "stopped"])
        self.assertEqual(self.db.execute("SELECT status,body,seconds,progress FROM transcripts").fetchone(),
                         ("canceled", "", 7, 23))
        self.assertFalse(asr_store.source_path(self.folder, job_id).exists())
        self.assertIsNone(self.db.execute("SELECT 1 FROM meeting_outputs").fetchone())
        self.assertEqual(self.client.post(page + "/retry").status_code, 409)

    def test_restart_reclaims_once_and_protects_active_recording(self):
        page = self.upload()
        with self.db:
            self.assertIsNotNone(asr_store.claim(self.db))
        self.assertEqual(self.client.post(page + "/delete").status_code, 409)
        worker.recover(self.db)
        self.assertEqual(self.db.execute("SELECT status FROM transcripts").fetchone()[0], "queued")
        with self.db:
            self.assertIsNotNone(asr_store.claim(self.db))
        worker.recover(self.db)
        self.assertEqual(self.db.execute("SELECT status FROM transcripts").fetchone()[0], "failed")
        self.assertEqual(self.client.post(page + "/retry").status_code, 302)
        self.assertEqual(self.db.execute("SELECT recoveries FROM transcripts").fetchone()[0], 0)

    def test_idle_worker_reads_queue_while_another_connection_writes(self):
        with sqlite3.connect(self.app.config["DATABASE"], timeout=0) as polling:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.assertFalse(worker.work(polling, self.folder, None))
                for kind in ("transcription", "redaction"):
                    self.assertFalse(folder_watch.work(polling, self.folder, None, "", kind=kind))
            finally:
                self.db.rollback()

    def test_model_cache_accepts_only_pinned_contents(self):
        import hashlib

        digest = hashlib.sha256(b"model").hexdigest()
        with patch.object(worker, "MODEL_FILES", {"weights": digest}):
            (self.folder / "weights").write_bytes(b"corrupt")
            with patch("urllib.request.urlopen", return_value=io.BytesIO(b"broken")):
                with self.assertRaises(ValueError):
                    worker.prepare_models(self.folder, lambda _: None)
            with patch("urllib.request.urlopen", return_value=io.BytesIO(b"model")):
                worker.prepare_models(self.folder, lambda _: None)
            with patch("urllib.request.urlopen", side_effect=AssertionError("network used")):
                worker.prepare_models(self.folder, lambda _: None)

    def test_resumes_partial_model_after_interrupt(self):
        import hashlib

        (self.folder / "weights.part").write_bytes(b"mo")
        response = io.BytesIO(b"del")
        response.status = 206
        with patch.object(worker, "MODEL_FILES", {"weights": hashlib.sha256(b"model").hexdigest()}):
            with patch("urllib.request.urlopen", return_value=response) as fetch:
                worker.prepare_models(self.folder, lambda _: None)
        self.assertEqual(fetch.call_args.args[0].get_header("Range"), "bytes=2-")
        self.assertEqual((self.folder / "weights").read_bytes(), b"model")

    def test_probe_invalid_or_no_audio(self):
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, b'{"streams":[]}')):
            with self.assertRaisesRegex(worker.RecordingError, "нет звуковой"):
                worker.probe(self.folder / "dummy")
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("ffprobe", 30)):
            with self.assertRaises(worker.RecordingError):
                worker.probe(self.folder / "dummy")

    def test_ffmpeg_stops_when_decode_is_waiting_for_audio(self):
        with patch.object(worker.subprocess, "Popen") as start, patch.object(worker.select, "select") as select:
            process = start.return_value.__enter__.return_value
            process.poll.return_value = None
            select.return_value = ([], [], [])
            check = Mock(side_effect=[None, worker.RecordingCanceled])
            with self.assertRaises(worker.RecordingCanceled):
                next(worker.decode(self.folder / "dummy", check))
            process.kill.assert_called_once()

    def test_worker_restart_removes_source_left_after_cancellation(self):
        page = self.upload()
        job_id = page.rsplit("/", 1)[1]
        with self.db:
            self.db.execute("UPDATE transcripts SET status='canceled' WHERE id=?", (job_id,))
        worker.recover(self.db, self.folder)
        self.assertFalse(asr_store.source_path(self.folder, job_id).exists())
        self.assertEqual(self.client.get(page + "/status").json["state"], "canceled")


    def test_status_owner_isolated_and_real_milestones(self):
        index = "/transcription/"
        response = self.client.post(index, data={"media": (io.BytesIO(b"audio"), "demo.wav")},
                                     headers={"Accept": "application/json"})
        assert response.status_code == 201
        page = response.json["location"]
        queued = self.client.get(page + "/status")
        assert queued.json["state"] == "queued" and queued.json["percent"] is None

        def inference(path, engine, progress, *, timestamps, check_active):
            progress(0, -1)
            assert self.client.get(page + "/status").json["percent"] is None
            progress(0, 0)
            assert self.client.get(page + "/status").json["percent"] == 0
            progress(5, 50)
            state = self.client.get(page + "/status").json
            assert state["state"] == "running" and state["stage"] == "Распознавание русской речи"
            assert state["seconds"] == 5 and state["percent"] == 50
            assert 0 <= state["progress_age"] <= 3
            timestamps.append("[00:00:00.000 – 00:00:05.000] Результат.\n")
            return "Результат."

        with patch.object(worker, "transcribe", side_effect=inference):
            worker.work(self.db, self.folder, None)
        result = self.client.get(page + "/status").json
        assert result["state"] == "done" and result["percent"] == 100 and len(result["events"]) == 4
        assert result["meeting"]["state"] == "queued"
        assert self.db.execute("SELECT source FROM meeting_outputs").fetchone()[0].startswith("[00:00:00.000")
        assert "Результат" not in str(result)
        self.owner = 2
        assert self.client.get(page + "/status").status_code == 404


if __name__ == "__main__":
    unittest.main()
