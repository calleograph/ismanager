"""Tab-scoped redaction jobs and files on the shared RAM volume."""
from contextlib import closing
import errno
import hashlib
import hmac
import io
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import time
import zipfile

from flask import Response, abort, current_app, g, has_app_context, jsonify, redirect, render_template, request, session, url_for

from .privacy.engine import PrivacyError
from .privacy.files import BATCH_MAX_BYTES, FileError, SUPPORTED
from .privacy.names import NlpUnavailable
from .privacy.processing import EMPTY_SOURCE, redact_file


PAGE_SIZE = 40
CHUNK = 1024 * 1024
INLINE_FILE_BYTES = 8 * CHUNK
FORM_LIMIT = 2 * BATCH_MAX_BYTES + 300_000
FORM_LIMIT_HINT = "Отправляйте файлы частями. Без JavaScript общий объём одной загрузки — до 128 МиБ."
LEASE_SECONDS = 120
TRANSFER_SECONDS = 900
MAX_JOBS = 32
MAX_OWNER_JOBS = 4
MAX_FILES = 200
MAX_QUEUED_BYTES = 192 * CHUNK
MAX_RESULT_BYTES = 192 * CHUNK
MAX_RESULT_FILE_BYTES = 128 * CHUNK
EXPIRED = "Временная обработка завершена. Откройте форму обезличивания и выберите файлы снова."
STATES = {"queued":"В очереди", "running":"Обрабатывается", "done":"Готов", "failed":"Ошибка", "downloaded":"Скачан"}
ERRORS = {
    "extension":"Формат не поддерживается. Сохраните документ в TXT, DOCX или PDF и добавьте его в пакет.",
    "size":f"Файл превышает предел {BATCH_MAX_BYTES//1048576} МиБ. Разделите его на части.",
    "empty":"Файл пуст. Проверьте, что в документе есть текст или скан, сохраните его и добавьте снова.",
    "format":"Не удалось извлечь текст. Проверьте формат, целостность документа и качество скана.",
    "large_text":"Превышен предел обработки документа. Разделите его на части.",
    "timeout":"Обработка заняла слишком много времени. Разделите документ на части и добавьте их по очереди.",
    "locked":"Снимите защиту документа или сохраните копию без шифрования.",
    "verification":"Не удалось завершить автоматическую проверку. Повторите обработку.",
    "capacity":"Временная память обезличивания занята. Скачайте готовые результаты или повторите немного позже.",
    "model":"Модель обезличивания недоступна. Попросите администратора проверить её установку и повторите обработку.",
    "interrupted":"Обработка была прервана. Добавьте файл повторно.",
    "missing":"Временный оригинал отсутствует. Добавьте файл повторно.",
    "internal":"Обработчик не завершил задачу. Добавьте файл повторно или обратитесь к администратору.",
}

ADD_EMPTY = "Выберите файл в поле «Файлы для обезличивания», затем нажмите «Добавить в пакет»."


class BatchCancelled(Exception):
    pass


def temp_directory(configured=None):
    if configured is None:
        configured = current_app.config.get("REDACTION_TMP_DIR") if has_app_context() else None
    if not configured:
        configured = os.getenv("REDACTION_TMP_DIR")
    if not configured:
        instance = current_app.config["DATA_DIR"] if has_app_context() else os.getenv("DATA_DIR", "/data")
        namespace = hashlib.sha256(str(Path(instance).resolve()).encode()).hexdigest()[:16]
        configured = f"/dev/shm/ismanager-redaction-{os.geteuid()}-{namespace}"
    directory = Path(configured)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def init_db(db):
    db.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS redaction_batches (
            id INTEGER PRIMARY KEY, owner TEXT NOT NULL,
            nonce TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            single_file INTEGER NOT NULL CHECK(single_file IN (0,1)), expires INTEGER NOT NULL,
            UNIQUE(owner,nonce)
        );
        CREATE INDEX IF NOT EXISTS redaction_batch_expiry ON redaction_batches(expires);
        CREATE TABLE IF NOT EXISTS redaction_batch_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER NOT NULL REFERENCES redaction_batches(id) ON DELETE CASCADE,
            ordinal INTEGER NOT NULL, ext TEXT NOT NULL, fingerprint TEXT NOT NULL,
            source TEXT, source_size INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
            result TEXT, result_size INTEGER NOT NULL DEFAULT 0, replacements INTEGER NOT NULL DEFAULT 0,
            warnings INTEGER NOT NULL DEFAULT 0, extracted INTEGER NOT NULL DEFAULT 0 CHECK(extracted IN (0,1)),
            progress INTEGER, activity INTEGER,
            transfer TEXT, transfer_until INTEGER,
            UNIQUE(batch_id,ordinal), UNIQUE(batch_id,ext,fingerprint)
        );
        CREATE INDEX IF NOT EXISTS redaction_batch_queue ON redaction_batch_files(state,id);
        CREATE TABLE IF NOT EXISTS redaction_batch_receipts (
            batch_id INTEGER NOT NULL REFERENCES redaction_batches(id) ON DELETE CASCADE,
            token TEXT NOT NULL, file_id INTEGER NOT NULL REFERENCES redaction_batch_files(id) ON DELETE CASCADE,
            PRIMARY KEY(batch_id,token)
        );
        CREATE TABLE IF NOT EXISTS redaction_inline_progress (
            owner TEXT NOT NULL, nonce TEXT NOT NULL, phase TEXT NOT NULL, progress INTEGER, activity INTEGER NOT NULL,
            PRIMARY KEY(owner,nonce)
        );
        COMMIT;
    """)
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(redaction_batch_files)")}
        for column in ("progress", "activity"):
            if column not in columns:
                db.execute(f"ALTER TABLE redaction_batch_files ADD COLUMN {column} INTEGER")
        db.execute("PRAGMA user_version=1")


def connect_temp(directory=None):
    db = sqlite3.connect(temp_directory(directory) / "queue.sqlite3", timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    if not db.execute("PRAGMA user_version").fetchone()[0]:
        init_db(db)
    return db


def get_temp_db():
    if "redaction_db" not in g:
        g.redaction_db = connect_temp()
    return g.redaction_db


def close_temp_db(_error):
    db = g.pop("redaction_db", None)
    if db is not None:
        db.close()


def owner():
    token = session.get("csrf")
    if not token:
        abort(404)
    return hashlib.sha256(token.encode()).hexdigest()


def active(db, batch_id):
    return db.execute("SELECT 1 FROM redaction_batches WHERE id=? AND expires>unixepoch()", (batch_id,)).fetchone()


def expire(db, directory):
    if db.execute("SELECT 1 FROM redaction_batches WHERE expires<=unixepoch() LIMIT 1").fetchone():
        with db:
            db.execute("DELETE FROM redaction_batches WHERE expires<=unixepoch()")
    if db.execute("SELECT 1 FROM redaction_inline_progress WHERE activity<=unixepoch()-180 LIMIT 1").fetchone():
        with db:
            db.execute("DELETE FROM redaction_inline_progress WHERE activity<=unixepoch()-180")
    existing = {str(row[0]) for row in db.execute("SELECT id FROM redaction_batches")}
    # Inline parsers run for at most 63 seconds. A killed web process cannot remove
    # its staging directory or the named upload created by older releases.
    stale_before = time.time() - 180
    for path in directory.iterdir():
        if re.fullmatch(r"ismanager-(upload|extract)-[a-z0-9_]{8}", path.name):
            try:
                if path.lstat().st_mtime < stale_before:
                    if path.name.startswith("ismanager-extract-"):
                        shutil.rmtree(path, ignore_errors=True)
                    else:
                        path.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
            continue
        if re.fullmatch(r"[1-9][0-9]{0,14}", path.name) and path.name not in existing:
            # Recheck after any concurrent reservation has committed its new directory.
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM redaction_batches WHERE id=?", (int(path.name),)).fetchone():
                    shutil.rmtree(path, ignore_errors=True)


def expiration_loop(directory):
    with closing(connect_temp(directory)) as db:
        while True:
            try:
                expire(db, directory)
            except (sqlite3.Error, OSError):
                logging.getLogger(__name__).warning("Temporary redaction cleanup will be retried")
            time.sleep(5)


def recover(db, directory):
    directory = Path(directory)
    expire(db, directory)
    with db:
        pending = db.execute("""SELECT id,batch_id,source,state,attempts FROM redaction_batch_files
                                WHERE source IS NOT NULL AND state IN ('running','queued')""").fetchall()
        for item in pending:
            source = directory / str(item["batch_id"]) / item["source"]
            if item["state"] == "running":
                source.with_suffix(".txt").unlink(missing_ok=True)
            if not source.is_file():
                db.execute("UPDATE redaction_batch_files SET state='failed',error='missing',source=NULL,source_size=0 WHERE id=?",
                           (item["id"],))
            elif item["state"] == "queued":
                continue
            elif item["attempts"] < 2:
                db.execute("UPDATE redaction_batch_files SET state='queued' WHERE id=?", (item["id"],))
            else:
                source.unlink(missing_ok=True)
                db.execute("UPDATE redaction_batch_files SET state='failed',error='interrupted',source=NULL,source_size=0 WHERE id=?",
                           (item["id"],))


def parser_warnings(notes):
    # Only fixed messages reach SQLite. Never persist arbitrary per-document diagnostics.
    flags = 0
    for note in notes:
        lowered = note.casefold()
        if "ocr" in lowered:
            flags |= 1
        if "изображения внутри офисного документа" in lowered and "опущены" in lowered:
            flags |= 2
        if "при дополнительной проверке" in lowered:
            flags |= 4
    return flags


def failure(error):
    if isinstance(error, FileError):
        message = str(error).casefold()
        if "зашифрован" in message or "парол" in message:
            return "locked"
        if any(term in message for term in ("предел", "превыс", "лимит", "слишком")):
            return "large_text"
        return "format"
    if isinstance(error, PrivacyError):
        return {"record_size": "large_text", "verification_timeout": "timeout"}.get(error.code, "verification")
    if isinstance(error, NlpUnavailable):
        return "model"
    if isinstance(error, FileNotFoundError):
        return "missing"
    return "internal"


def work(db, directory):
    queue = """SELECT f.id FROM redaction_batch_files f JOIN redaction_batches b ON b.id=f.batch_id
               WHERE f.state='queued' AND b.expires>unixepoch() ORDER BY f.id LIMIT 1"""
    if not db.execute(queue).fetchone():
        return False
    with db:
        item = db.execute(f"""UPDATE redaction_batch_files SET state='running',attempts=attempts+1,extracted=0,
                                progress=NULL,activity=unixepoch()
                            WHERE id=({queue}) RETURNING id,ext,source,batch_id""").fetchone()
    if item is None:
        return False
    folder = Path(directory) / str(item["batch_id"])
    path = folder / item["source"]
    output = folder / (item["source"] + ".txt")
    checked, activity_at = 0, time.monotonic()

    def report_progress(progress=None):
        nonlocal activity_at
        activity_at = time.monotonic()
        with db:
            db.execute("""UPDATE redaction_batch_files SET activity=unixepoch(),progress=coalesce(?,progress)
                          WHERE id=? AND state='running'""", (progress,item["id"]))

    def check_active():
        nonlocal checked
        now = time.monotonic()
        if now - checked >= 1:
            checked = now
            if not active(db, item["batch_id"]):
                raise BatchCancelled
            if now - activity_at >= 5:
                report_progress()

    def mark_extracted():
        with db:
            db.execute("UPDATE redaction_batch_files SET extracted=1,activity=unixepoch() WHERE id=?", (item["id"],))

    try:
        result, stats, notes = redact_file(path, item["ext"], on_extracted=mark_extracted,
                                          on_progress=report_progress, check_active=check_active)
        # The raw upload can be discarded before publishing any derived result.
        path.unlink(missing_ok=True)
        if not active(db, item["batch_id"]):
            return True
        size = 0
        with output.open("wb") as stream:
            for chunk in text_chunks(result):
                check_active()
                size += len(chunk)
                if size > MAX_RESULT_FILE_BYTES:
                    raise PrivacyError("record_size", "Превышен допустимый размер результата.")
                stream.write(chunk)
        del result
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not active(db, item["batch_id"]):
                output.unlink(missing_ok=True)
                return True
            used = db.execute("SELECT coalesce(sum(result_size),0) FROM redaction_batch_files").fetchone()[0]
            if used + size > MAX_RESULT_BYTES:
                output.unlink(missing_ok=True)
                db.execute("""UPDATE redaction_batch_files SET state='failed',error='capacity',source=NULL,source_size=0
                              WHERE id=?""", (item["id"],))
            else:
                db.execute("""UPDATE redaction_batch_files SET state='done',result=?,result_size=?,replacements=?,warnings=?,
                              source=NULL,source_size=0 WHERE id=?""",
                           (output.name,size,sum(stats.values()),parser_warnings(notes),item["id"]))
    except BatchCancelled:
        output.unlink(missing_ok=True)
    except Exception as exc:
        output.unlink(missing_ok=True)
        error = failure(exc)
        # Parser diagnostics can contain sensitive input.
        logging.getLogger(__name__).warning("Temporary redaction failed: %s", error)
        with db:
            db.execute("UPDATE redaction_batch_files SET state='failed',error=?,source=NULL,source_size=0 WHERE id=?",
                       (error,item["id"]))
    finally:
        path.unlink(missing_ok=True)
    return True


def register(bp):
    bp.add_url_rule("/batches", view_func=create_batch, methods=["POST"])
    bp.add_url_rule("/batches/<int:batch_id>", view_func=batch)
    bp.add_url_rule("/batches/<int:batch_id>/delete", view_func=delete_batch, methods=["POST"])
    bp.add_url_rule("/batches/<int:batch_id>/keepalive", view_func=batch_keepalive, methods=["POST"])
    bp.add_url_rule("/batches/<int:batch_id>/files", view_func=upload_file, methods=["POST"])
    bp.add_url_rule("/batches/<int:batch_id>/files/<int:ordinal>/download", view_func=batch_download)
    bp.add_url_rule("/batches/<int:batch_id>/archive.zip", view_func=batch_archive)
    bp.before_app_request(limit_request)
    bp.teardown_app_request(close_temp_db)


def limit_request():
    if request.method != "POST":
        return
    if request.endpoint == "redaction.index":
        request.max_content_length = FORM_LIMIT
    elif request.endpoint in {"redaction.create_batch", "redaction.upload_file"}:
        if request.mimetype == "multipart/form-data":
            request.max_content_length = FORM_LIMIT
        else:
            request.max_content_length = 8192 if request.is_json else BATCH_MAX_BYTES + 300_000


def owned_batch(batch_id, *, renew=False):
    db = get_temp_db()
    identity = owner()
    if renew:
        with db:
            row = db.execute("""UPDATE redaction_batches SET expires=unixepoch()+?
                                WHERE id=? AND owner=? AND expires>unixepoch() RETURNING id,created,single_file""",
                             (LEASE_SECONDS,batch_id,identity)).fetchone()
    else:
        row = db.execute("""SELECT id,created,single_file FROM redaction_batches
                            WHERE id=? AND owner=? AND expires>unixepoch()""", (batch_id,identity)).fetchone()
    if row is None:
        abort(404,description=EXPIRED)
    return row


def batch_keepalive(batch_id):
    owned_batch(batch_id, renew=True)
    return "", 204


def create_batch():
    if request.accept_mimetypes.best != "application/json":
        files = selected_files()
        if files:
            return add_selected_files(reserve_batch(), files)
        from .redaction import page
        return page(error=EMPTY_SOURCE, error_field="file", status=422)
    batch_id = reserve_batch()
    return jsonify(batch_address(batch_id))


def batch_address(batch_id):
    return {"id": batch_id, "url": url_for(".batch",batch_id=batch_id),
            "upload": url_for(".upload_file",batch_id=batch_id),
            "keepalive": url_for(".batch_keepalive",batch_id=batch_id),
            "cancel": url_for(".delete_batch",batch_id=batch_id)}


def selected_files():
    return [item for item in request.files.getlist("file") if item.filename]


def reserve_batch(*, single_file=False, nonce=None):
    token = nonce if nonce is not None else request.form.get("nonce", "")
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        abort(400)
    db = get_temp_db()
    identity = owner()
    directory = temp_directory()
    expire(db, directory)
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT id,single_file FROM redaction_batches WHERE owner=? AND nonce=?",
                         (identity,token)).fetchone()
        if row:
            if bool(row["single_file"]) != single_file:
                abort(409,description="Запрос уже связан с другим режимом загрузки. Откройте форму заново.")
            db.execute("UPDATE redaction_batches SET expires=unixepoch()+? WHERE id=?", (LEASE_SECONDS,row["id"]))
            return row["id"]
        total, mine = db.execute("SELECT count(*), coalesce(sum(owner=?),0) FROM redaction_batches", (identity,)).fetchone()
        if total >= MAX_JOBS or mine >= MAX_OWNER_JOBS:
            abort(429,description="Слишком много открытых задач обезличивания. Закройте лишние вкладки и повторите.")
        while True:
            batch_id = secrets.randbits(48) + 1
            if db.execute("SELECT 1 FROM redaction_batches WHERE id=?", (batch_id,)).fetchone():
                continue
            try:
                (directory / str(batch_id)).mkdir(mode=0o700)
            except FileExistsError:
                continue
            break
        db.execute("""INSERT INTO redaction_batches(id,owner,nonce,single_file,expires)
                      VALUES(?,?,?,?,unixepoch()+?)""", (batch_id,identity,token,single_file,LEASE_SECONDS))
        return batch_id


def add_selected_files(batch_id, files, *, inline=False, nonce=None):
    nonce = nonce if nonce is not None else request.form.get("nonce", "")
    if not re.fullmatch(r"[0-9a-f]{32}", nonce):
        abort(400)
    owned_batch(batch_id, renew=True)
    for index, upload in enumerate(files):
        key = nonce if index == 0 else hashlib.sha256(f"{nonce}:{index}".encode()).hexdigest()[:32]
        filename = upload.filename.replace("\\", "/").rsplit("/", 1)[-1]
        ext = filename.rpartition(".")[2].lower() if "." in filename else ""
        store_file(batch_id, key, ext, upload.stream, filename=filename)
    location = url_for(".batch", batch_id=batch_id)
    if inline:
        return jsonify(batch_address(batch_id)), 202, {"X-IS-Fragment": "redaction-queued"}
    return redirect(location, 303)


def batch(batch_id, *, error=""):
    info = owned_batch(batch_id, renew=True)
    if request.method == "HEAD":
        return ""
    db = get_temp_db()
    counts = {row["state"]: row["n"] for row in db.execute(
        "SELECT state,count(*) AS n FROM redaction_batch_files WHERE batch_id=? GROUP BY state", (batch_id,))}
    total = sum(counts.values())
    last_page = max(1,(total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(last_page,max(1,request.args.get("page",1,type=int)))
    files = db.execute("""SELECT ordinal,ext,state,error,replacements,warnings,extracted,progress,
                            unixepoch()-activity AS activity_age FROM redaction_batch_files
                          WHERE batch_id=? AND ordinal>? ORDER BY ordinal LIMIT ?""",
                       (batch_id,(page-1)*PAGE_SIZE,PAGE_SIZE)).fetchall()
    template = "redaction/batch_results.html" if request.headers.get("X-IS-Fragment") == "batch-results" else "redaction/batch.html"
    return render_template(template, batch=info, counts=counts, legacy=False, total=total, states=STATES,
                           errors=ERRORS, files=files, page=page, last_page=last_page, formats=SUPPORTED,
                           batch_limit=BATCH_MAX_BYTES, empty_hint=ADD_EMPTY, batch_error=error, nonce=secrets.token_hex(16),
                           lease=url_for(".batch_keepalive", batch_id=batch_id),
                           expire=url_for(".delete_batch", batch_id=batch_id))


def delete_batch(batch_id):
    db = get_temp_db()
    with db:
        deleted = db.execute("DELETE FROM redaction_batches WHERE id=? AND owner=? RETURNING id",
                             (batch_id,owner())).fetchone()
    if not deleted:
        abort(404,description=EXPIRED)
    shutil.rmtree(temp_directory() / str(batch_id), ignore_errors=True)
    if request.accept_mimetypes.best == "application/json":
        return jsonify(url=url_for(".index"))
    return redirect(url_for(".index"),303)


def record(db, batch_id, key, ext, fingerprint, source, size, error):
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not active(db, batch_id):
            abort(404,description=EXPIRED)
        receipt = db.execute("""SELECT f.id,f.ordinal,f.ext,f.fingerprint,f.state,f.error FROM redaction_batch_receipts r JOIN redaction_batch_files f ON f.id=r.file_id
                                WHERE r.batch_id=? AND r.token=?""", (batch_id,key)).fetchone()
        if receipt and (receipt["ext"] != ext or receipt["fingerprint"] != fingerprint):
            abort(409, description="Этот запрос уже относится к другому файлу.")
        row = receipt or db.execute("SELECT id,ordinal,ext,fingerprint,state,error FROM redaction_batch_files WHERE batch_id=? AND ext=? AND fingerprint=?",
                                    (batch_id,ext,fingerprint)).fetchone()
        keep = False
        if row is None and db.execute("SELECT count(*) FROM redaction_batch_files WHERE batch_id=?", (batch_id,)).fetchone()[0] >= MAX_FILES:
            abort(413,description=f"В одном наборе можно обработать до {MAX_FILES} файлов.")
        if source and (row is None or row["state"] == "failed"):
            used = db.execute("SELECT coalesce(sum(source_size),0) FROM redaction_batch_files").fetchone()[0]
            if used + size > MAX_QUEUED_BYTES:
                abort(503,description=ERRORS["capacity"])
        if row is None:
            ordinal = db.execute("SELECT coalesce(max(ordinal),0)+1 FROM redaction_batch_files WHERE batch_id=?",
                                 (batch_id,)).fetchone()[0]
            row = db.execute("""INSERT INTO redaction_batch_files(batch_id,ordinal,ext,fingerprint,source,source_size,state,error)
                                VALUES(?,?,?,?,?,?,?,?) RETURNING *""",
                             (batch_id,ordinal,ext,fingerprint,source,size,"failed" if error else "queued",error)).fetchone()
            keep = bool(source)
        elif source and row["state"] == "failed" and (not receipt or row["error"] in ("missing","interrupted")):
            row = db.execute("""UPDATE redaction_batch_files SET source=?,source_size=?,state='queued',attempts=0,error=''
                                WHERE id=? RETURNING *""", (source,size,row["id"])).fetchone()
            keep = True
        if not receipt:
            db.execute("INSERT INTO redaction_batch_receipts VALUES(?,?,?)", (batch_id,key,row["id"]))
    return row["ordinal"], keep


def upload_file(batch_id):
    if owned_batch(batch_id, renew=True)["single_file"]:
        abort(409, description="Для обработки другого файла откройте форму обезличивания.")
    if request.mimetype == "multipart/form-data":
        files = selected_files()
        if not files:
            return batch(batch_id, error=ADD_EMPTY), 422
        return add_selected_files(batch_id, files)
    return receive_file(batch_id)


def receive_file(batch_id):
    key = request.headers.get("X-Upload-Key", "")
    if not re.fullmatch(r"[0-9a-f]{32}",key):
        abort(400)
    if request.mimetype == "application/octet-stream":
        ordinal, error = store_file(batch_id, key, request.args.get("ext", "").lower(), request.stream, request.content_length)
    else:
        metadata = request.get_json() if request.is_json else None
        if not isinstance(metadata, dict) or not isinstance(metadata.get("size"), int) or not isinstance(metadata.get("ext"), str):
            abort(400)
        ordinal, error = store_file(batch_id, key, metadata["ext"].lower(), None, metadata["size"], hint=str(metadata.get("hint", ""))[:32])
    return jsonify(ordinal=ordinal, error=ERRORS.get(error, ""))


def store_file(batch_id, key, ext, stream, declared=None, *, filename=None, hint=""):
    db = get_temp_db()
    error = "extension" if ext not in SUPPORTED else "size" if declared and declared>BATCH_MAX_BYTES else ""
    ext = ext if ext in SUPPORTED else ""
    secret = current_app.secret_key
    mac = hmac.new(secret.encode() if isinstance(secret,str) else secret, f"batch:{batch_id}\0".encode(), hashlib.sha256)
    path = temp_directory() / str(batch_id) / secrets.token_hex(16)
    keep = False
    size = 0
    try:
        if not error:
            if stream is None:
                abort(400,description="Для обработки требуется содержимое файла.")
            with os.fdopen(os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),"wb") as out:
                for chunk in iter(lambda: stream.read(CHUNK), b""):
                    if not active(db, batch_id):
                        abort(404,description=EXPIRED)
                    size += len(chunk)
                    if size > BATCH_MAX_BYTES:
                        error = "size"
                        break
                    mac.update(chunk)
                    out.write(chunk)
                if size == 0:
                    error = "empty"
        if error:
            # Invalid submissions have no retained content. Hash only metadata supplied for retries.
            if filename is not None:
                hint = filename[:512]
            elif not re.fullmatch(r"[0-9a-f]{16}",hint):
                hint = key if error != "empty" else ""
            mac.update(json.dumps([error,hint,declared,ext],ensure_ascii=False).encode())
        ordinal, keep = record(db,batch_id,key,ext,mac.hexdigest(),None if error else path.name,0 if error else size,error)
    except FileNotFoundError:
        abort(404,description=EXPIRED)
    except OSError as exc:
        if exc.errno != errno.ENOSPC:
            raise
        abort(503,description=ERRORS["capacity"])
    finally:
        if not keep:
            path.unlink(missing_ok=True)
    return ordinal, error


def reserve_download(batch_id, ordinal=None):
    owned_batch(batch_id, renew=True)
    db = get_temp_db()
    token = secrets.token_hex(16)
    where = "" if ordinal is None else " AND ordinal=?"
    args = (batch_id,) if ordinal is None else (batch_id,ordinal)
    with db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(f"""SELECT id,ordinal,result,result_size FROM redaction_batch_files
                              WHERE batch_id=? AND state='done'{where} ORDER BY ordinal""", args).fetchall()
        if not rows:
            abort(404,description="Готовый результат уже скачан или ещё обрабатывается.")
        if request.method == "HEAD":
            return None, rows
        if db.execute(f"""SELECT 1 FROM redaction_batch_files
                          WHERE batch_id=? AND state='done' AND transfer_until>unixepoch(){where}""", args).fetchone():
            abort(409,description="Результат уже передаётся. Дождитесь завершения загрузки.")
        db.executemany("UPDATE redaction_batch_files SET transfer=?,transfer_until=unixepoch()+? WHERE id=?",
                       ((token,TRANSFER_SECONDS,row["id"]) for row in rows))
    return token, rows


def release_download(directory, batch_id, token, *, consumed):
    with closing(connect_temp(directory)) as db, db:
        if consumed:
            paths = db.execute("SELECT result FROM redaction_batch_files WHERE batch_id=? AND transfer=?",
                               (batch_id,token)).fetchall()
            db.execute("""UPDATE redaction_batch_files SET state='downloaded',result=NULL,result_size=0,
                          transfer=NULL,transfer_until=NULL WHERE batch_id=? AND transfer=?""", (batch_id,token))
        else:
            paths = []
            db.execute("UPDATE redaction_batch_files SET transfer=NULL,transfer_until=NULL WHERE batch_id=? AND transfer=?",
                       (batch_id,token))
    for item in paths:
        (directory / str(batch_id) / item["result"]).unlink(missing_ok=True)


def download_response(batch_id, token, content, mimetype, filename):
    directory = temp_directory()
    folder = directory / str(batch_id)
    complete = False

    def chunks():
        nonlocal complete
        last_activity = time.monotonic()
        with closing(connect_temp(directory)) as db:
            for chunk in content(folder):
                if time.monotonic() - last_activity >= 30:
                    with db:
                        renewed = db.execute("""UPDATE redaction_batches SET expires=unixepoch()+?
                                               WHERE id=? AND expires>unixepoch()""",
                                             (LEASE_SECONDS,batch_id)).rowcount
                        reserved = db.execute("""UPDATE redaction_batch_files SET transfer_until=unixepoch()+?
                                                WHERE batch_id=? AND transfer=?""",
                                              (TRANSFER_SECONDS,batch_id,token)).rowcount
                    if not (renewed and reserved):
                        return
                    last_activity = time.monotonic()
                yield chunk
        release_download(directory,batch_id,token,consumed=True)
        complete = True

    response = Response(chunks() if token else (), mimetype=mimetype,
                        headers={"Content-Disposition":f'attachment; filename="{filename}"'})
    if token:
        response.call_on_close(lambda: None if complete else release_download(directory,batch_id,token,consumed=False))
    return response


def batch_download(batch_id, ordinal):
    token, rows = reserve_download(batch_id, ordinal)
    result = rows[0]["result"]

    def chunks(folder):
        with (folder / result).open("rb") as stream:
            yield from iter(lambda: stream.read(CHUNK), b"")

    response = download_response(batch_id,token,chunks,"text/plain",f"redacted-{ordinal:06d}.txt")
    response.content_length = rows[0]["result_size"]
    return response


def text_chunks(text):
    for start in range(0, len(text), 65_536):
        yield text[start:start + 65_536].encode("utf-8")


class ZipBuffer(io.RawIOBase):
    def __init__(self):
        self.data = bytearray()

    def write(self, value):
        self.data.extend(value)
        return len(value)

    def flush(self):
        pass

    def take(self):
        value = bytes(self.data)
        self.data.clear()
        return value


def batch_archive(batch_id):
    token, rows = reserve_download(batch_id)

    def chunks(folder):
        sink = ZipBuffer()
        with zipfile.ZipFile(sink,"w",compression=zipfile.ZIP_DEFLATED,compresslevel=3) as archive:
            for row in rows:
                with (folder / row["result"]).open("rb") as source, archive.open(
                    f"redacted-{row['ordinal']:06d}.txt","w"
                ) as member:
                    for chunk in iter(lambda: source.read(CHUNK), b""):
                        member.write(chunk)
                        if sink.data:
                            yield sink.take()
        if sink.data:
            yield sink.take()

    return download_response(batch_id,token,chunks,"application/zip",f"redacted-batch-{batch_id}.zip")
