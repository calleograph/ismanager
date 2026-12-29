import io
import re
import secrets
import shutil
import tempfile
import time
import unittest
from html import unescape
from pathlib import Path
from unittest.mock import patch

from app import create_app, passwords, redaction_batch
from app.auth import digest
from app.db import get_db
from app.privacy import names
from app.privacy.engine import PrivacyError
from app.privacy.export import export
from app.privacy.faceless import rules
from app.privacy.files import extract
from app.redaction import analyze


class PasswordTests(unittest.TestCase):
    def test_four_modes(self):
        options = [
            {"mode": "random", "random_length": "24", "upper": "on", "lower": "on", "digits": "on",
             "special": "on", "specials": "+", "exclude": "on"},
            {"mode": "custom", "phrase": "парус маячок волна", "position": "start"},
            {"mode": "dictionary", "word_length": "12"},
            {"mode": "dictionary", "word_length": "18"},
            {"mode": "story"},
        ]
        for opt in options:
            for _ in range(14):
                item = passwords.make_password(opt)
                pwd = item["password"]
                if opt["mode"] == "random":
                    self.assertEqual(len(pwd), 24)
                    for regex in ("[A-Z]", "[a-z]", "[2-9]", r"\+"):
                        self.assertRegex(pwd, regex)
                    self.assertNotRegex(pwd, "[Il1O0|]")
                elif opt["mode"] == "custom":
                    self.assertRegex(pwd, r"^[2-9!@#$%+]{2,3}ParusMayachokVolna$")
                elif opt["mode"] == "dictionary":
                    self.assertLessEqual(len(pwd), int(opt["word_length"]))
                    self.assertEqual(len(set(item["words"])), 2 if opt["word_length"] == "12" else 3)
                else:
                    self.assertEqual(len(item["words"]), 4)
        for opt in [{"mode":"custom","phrase":"дом дом дом"}, {"mode":"random","random_length":"4"},
                    {"mode":"dictionary","word_length":"42"}, {"mode":"invalid"}]:
            with self.assertRaises(ValueError):
                passwords.make_password(opt)


class TextTests(unittest.TestCase):
    def test_rules_and_package_roundtrip(self):
        self.assertEqual(len(rules()), 241)
        from openpyxl import load_workbook
        for ext in ("docx", "odt", "xlsx", "ods"):
            with patch("openpyxl.worksheet._writer.create_temporary_file", side_effect=AssertionError("Пишет на диск")):
                blob = export(ext, "=A1\tИмя\nстрока")
            text, _ = extract(ext, blob)
            self.assertIn("=A1", text)
            self.assertIn("строка", text)
            if ext == "xlsx":
                workbook = load_workbook(io.BytesIO(blob))
                self.assertEqual(workbook.active["A1"].data_type, "s")
                workbook.close()
        with self.assertRaises(ValueError):
            extract("png", b"wrong format")
        with self.assertRaises(ValueError):
            extract("txt", b"AB\x00")
        with self.assertRaises(ValueError):
            export("xlsx", "x" * 32768)

    @unittest.skipUnless((names.NLP_DIR / names.NER_FILE).exists(), "Install NLP models as documented")
    def test_detection_and_controls(self):
        sample = "Full name: Alice Winters\nИван Петров. x@example.org\nПароль: NeverUse88!X\nВерсия 8.3.24.1559"
        for profile in ("basic", "strict", "faceless"):
            result = analyze(sample, profile)
            self.assertNotIn("Winters", result.text)
            self.assertNotIn("Петров", result.text)
            self.assertNotIn("example.org", result.text)
            self.assertNotIn("NeverUse", result.text)
            self.assertIn("8.3.24.1559", result.text)
        self.assertEqual(analyze("На встрече обсудили итоги.", "faceless").text, "На встрече обсудили итоги.")
        self.assertNotIn("Wintermark", analyze("Проект Wintermark завершён.", "faceless", "Wintermark").text)
        with self.assertRaises(ValueError):
            analyze(sample, "strict", "re:.*")

    def test_missing_model_fails_closed(self):
        with patch.object(names, "models", side_effect=names.NlpUnavailable("model unavailable")):
            with self.assertRaises((names.NlpUnavailable, PrivacyError)) as e:
                analyze("Имя: Иван Петров", "faceless")
            self.assertIn("model", str(e.exception))

    @unittest.skipUnless(shutil.which("tesseract"), "Install Tesseract rus+eng for OCR")
    def test_real_ocr(self):
        from PIL import Image, ImageDraw, ImageFont
        image = Image.new("RGB",(1100,150),"white")
        font = ImageFont.load_default(size=54)
        ImageDraw.Draw(image).text((20,25),"Mail: sample@example.org",font=font,fill="black")
        raw = io.BytesIO()
        image.save(raw, "PNG")
        text, _ = extract("png", raw.getvalue())
        self.assertIn("example",text.lower())
        pdf = io.BytesIO()
        image.save(pdf, "PDF")
        text, info = extract("pdf", pdf.getvalue())
        self.assertIn("example", text.lower())
        self.assertIn("OCR", info)


class RouteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = create_app({"DATA_DIR":temp.name,"TESTING":True,"SECRET_KEY":secrets.token_hex(32)})
        self.client = self.app.test_client()
        with self.app.app_context(), get_db() as db:
            db.executemany("INSERT INTO users(identity,username,display_name,admin) VALUES(?,?,?,0)",
                           [(u,u,u) for u in ("one", "two")])
        self.login("one")

    def login(self, user):
        sid = secrets.token_hex(24)
        self.csrf = secrets.token_hex(24)
        with self.app.app_context(), get_db() as db:
            db.execute("INSERT INTO sessions SELECT ?,id,? FROM users WHERE identity=?", (digest(sid),int(time.time())+600,user))
        with self.client.session_transaction() as session:
            session["sid"], session["csrf"] = sid, self.csrf

    def post(self, url, **fields):
        return self.client.post(url,data={"csrf_token":self.csrf, **fields})

    def test_server_passwords_and_invalid_files(self):
        self.assertEqual(self.client.get("/passwords/").status_code, 200)
        response = self.post("/passwords/generate",mode="story")
        self.assertEqual(len(response.json["results"]),7)
        self.assertIn("no-store",response.headers["Cache-Control"])
        self.assertEqual(self.post("/passwords/generate",mode="invalid").status_code,422)
        self.assertEqual(self.post("/redaction/",file=(io.BytesIO(b"invalid"),"test.xlsx")).status_code,422)

    def test_redaction_distinguishes_missing_text_file_and_size_errors(self):
        for fields, message in [
            ({"text": " \n "}, "Вставьте текст в поле «Исходный текст»"),
            ({"text": "я"*60001}, "В тексте больше 60 000 знаков"),
            ({"file": (io.BytesIO(b"unknown"), "example.bin")}, "Этот формат не поддерживается"),
            ({"file": (io.BytesIO(), "example.txt")}, "Выбранный файл пуст"),
            ({"text": "text", "file": (io.BytesIO(b"x"), "x.txt")}, "Чтобы замаскировать файлы"),
        ]:
            with self.subTest(message=message):
                response = self.post("/redaction/", **fields)
                self.assertEqual(response.status_code, 422)
                body = response.get_data(as_text=True)
                self.assertIn('id="redaction-error">'+message, body)
                self.assertIn('aria-invalid="true" autofocus', body)

    def test_unified_upload_routes_multiple_documents_to_one_owned_batch(self):
        def files():
            return [(io.BytesIO(b"first file"), "private-first.txt"),
                    (io.BytesIO(b"second file"), "private-second.txt")]

        for fields in ({}, {"file": files(), "text": "Typed content"}):
            response = self.post("/redaction/", nonce=secrets.token_hex(16), **fields)
            self.assertEqual(response.status_code, 422)
            self.assertIn('id="redaction-error"', response.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(redaction_batch.get_temp_db().execute("SELECT count(*) FROM redaction_batches").fetchone()[0], 0)

        nonce = secrets.token_hex(16)
        for _ in range(2):
            result = self.post("/redaction/", file=files(), nonce=nonce)
            self.assertRegex(result.location, r"^/redaction/batches/\d+$")
        batch = self.client.get(result.location).get_data(as_text=True)
        self.assertIn("Всего 2", batch)
        self.assertNotIn("private-first", batch)
        self.assertNotIn("private-second", batch)
        with self.app.app_context():
            db = redaction_batch.get_temp_db()
            self.assertEqual(db.execute("SELECT count(*) FROM redaction_batches").fetchone()[0], 1)
            self.assertIsNone(get_db().execute("SELECT 1 FROM sqlite_schema WHERE name='redactions'").fetchone())
        self.login("two")
        self.assertEqual(self.client.get(result.location).status_code, 404)

    @unittest.skipUnless((names.NLP_DIR / names.NER_FILE).exists(), "Install NLP models as documented")
    def test_single_document_accepts_more_text_than_the_paste_field(self):
        payload = ("synthetic line\n" * 4500 + "Mailbox: redaction@example.org").encode()
        response = self.post("/redaction/", file=(io.BytesIO(payload), "long.txt"))
        self.assertEqual(response.status_code, 200)
        result = self.result_text(response)
        self.assertGreater(len(result), 60000)
        self.assertNotIn("redaction@example.org", result)
        self.assertNotIn("synthetic line", self.client.get("/redaction/").get_data(as_text=True))

    def result_text(self, response):
        return unescape(re.search(r'id="redacted-text"[^>]*>(.*?)</textarea>', response.get_data(as_text=True), re.S)[1])

    def test_verified_export_binds_session_content_and_version(self):
        from app.privacy.engine import Result

        text = "Проверенный результат.\nВторая строка."
        with patch("app.redaction.analyze", return_value=Result(text, [])):
            result = self.post("/redaction/", text="Исходный пример")
        body = result.get_data(as_text=True)
        ticket = re.search(r'name="ticket" value="([^"]+)"', body)[1]
        self.assertNotIn("Исходный пример", body)
        download = "/redaction/export"
        self.assertEqual(self.post(download, ticket=ticket, result="Другое значение").status_code, 422)
        self.assertEqual(self.post(download, ticket=ticket + "x", result=text).status_code, 422)
        with patch.dict(self.app.config, VERSION="different"):
            self.assertEqual(self.post(download, ticket=ticket, result=text).status_code, 422)
        with patch("app.redaction.analyze", side_effect=AssertionError("Проверка уже прошла")):
            first = self.post(download, ticket=ticket, result=text.replace("\n", "\r\n"))
            repeated = self.post(download, ticket=ticket, result=text)
        self.assertEqual(first.get_data(as_text=True), text)
        self.assertEqual(repeated.get_data(as_text=True), text)
        self.assertIn("attachment;", first.headers["Content-Disposition"])
        self.assertIn("no-store", first.headers["Cache-Control"])
        self.assertNotIn(text, self.client.get("/redaction/").get_data(as_text=True))
        self.login("two")
        self.assertEqual(self.post(download, ticket=ticket, result=text).status_code, 404)

    def test_legacy_redaction_history_and_routes_are_unavailable(self):
        for url in ("/redaction/1", "/redaction/1/download", "/redaction/1/download?format=docx"):
            self.assertEqual(self.client.get(url).status_code, 404)
        for url in ("/redaction/1/delete", "/redaction/preview/save"):
            self.assertEqual(self.post(url).status_code, 404)
        self.assertNotIn("История обработки", self.client.get("/redaction/").get_data(as_text=True))

    @unittest.skipUnless((names.NLP_DIR / names.NER_FILE).exists(), "Install NLP models as documented")
    def test_inline_text_and_files_mask_without_rendering_original(self):
        data = "Mailbox: test@example.org\nПароль: KeepPrivate123!"
        for fields in ({"text": data}, {"file": (io.BytesIO(data.encode()), "notes.txt")}):
            result = self.post("/redaction/", **fields)
            self.assertEqual(result.status_code, 200)
            body = result.get_data(as_text=True)
            self.assertNotIn("test@example.org", body)
            self.assertNotIn("KeepPrivate", body)
            ticket = re.search(r'name="ticket" value="([^"]+)"', body)[1]
            export_response = self.post("/redaction/export", ticket=ticket, result=self.result_text(result), format="docx")
            self.assertEqual(export_response.status_code, 200)
            self.assertEqual(export_response.data[:2], b"PK")
