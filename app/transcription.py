"""Authenticated recording uploads, transcript editor and exports."""
from io import BytesIO
from pathlib import Path
import re
import time
from datetime import datetime, timezone
from uuid import uuid4

from flask import (
    Blueprint, Response, abort, current_app, flash, g, redirect,
    render_template, request, send_file, url_for,
)
from werkzeug.exceptions import RequestEntityTooLarge

from . import folder_access, meeting_store
from .asr_store import init_db, model_status, source_path
from .db import get_db
from .personal_history import history_page
from .telemetry import public_counters, worker_info

bp = Blueprint("transcription", __name__, url_prefix="/transcription")
STATUS = {"queued": "В очереди", "running": "Идёт распознавание",
          "done": "Готово", "failed": "Ошибка", "canceled": "Отменено"}
MEETING_STATUS = {
    "queued": "Протокол в очереди",
    "running": "Формируем протокол",
    "done": "Протокол готов",
    "failed": "Не удалось сформировать протокол",
}
MEETING_FILES = {"protocol": "meeting-protocol.html", "map": "meeting-map.html"}
MAX_UPLOAD = 512 * 1024 * 1024
MAX_TEXT = 2_000_000
UPLOAD_TOKEN = re.compile(r"[a-f0-9]{32}")
UPLOAD_RECEIPT_TTL = 86400
UPLOAD_CANCELED = "Загрузка записи отменена."
ALREADY_FINISHED = "Обработка уже завершилась. Откройте запись, чтобы посмотреть результат."
UPLOAD_ERRORS = {
    "missing": "В поле «Аудио или видео» выберите запись, затем нажмите «Расшифровать запись».",
    "empty": "В выбранном файле 0 байт. Выберите копию записи со звуком.",
    "large": "Запись больше 512 МиБ. Разделите её на части до 512 МиБ и загрузите каждую отдельно.",
}


@bp.app_template_filter("local_time")
def local_time(value):
    """A UTC stamp from the database as the server's own date and time."""
    try:
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).astimezone().strftime("%d.%m.%Y %H:%M")
    except (TypeError, ValueError):
        return value


@bp.before_app_request
def limit_upload():
    if request.endpoint == "transcription.index" and request.method == "POST":
        request.max_content_length = MAX_UPLOAD + 1024 * 1024


def _data():
    return Path(current_app.config["DATA_DIR"])


def _job(job_id):
    row = get_db().execute("SELECT * FROM transcripts WHERE id=? AND owner=?",
                           (job_id, g.user["id"])).fetchone()
    if row is None:
        abort(404)
    return row


def _receipt(db, token):
    return db.execute("SELECT job_id FROM transcript_uploads WHERE owner=? AND token=? AND expires>unixepoch()",
                      (g.user["id"], token)).fetchone()


def _store_receipt(db, token, job_id=None):
    db.execute("INSERT INTO transcript_uploads(owner,token,job_id,expires) VALUES (?,?,?,unixepoch()+?)",
               (g.user["id"], token, job_id, UPLOAD_RECEIPT_TTL))


def _upload_response(job_id):
    if job_id is None:
        return {"state": "canceled", "error": UPLOAD_CANCELED}, 409
    location = url_for(".detail", job_id=job_id)
    if request.accept_mimetypes.best == "application/json":
        return {"location": location}, 201
    return redirect(location)


def upload_page(error=None, status=200):
    if error and request.accept_mimetypes.best == "application/json":
        return {"error": error}, status
    history = history_page("""SELECT t.id,t.filename,t.status,t.created,m.state AS meeting_state,
            CAST(m.stamp AS INTEGER)!=t.revision AS edited
        FROM transcripts t LEFT JOIN meeting_outputs m ON m.transcript_id=t.id
        WHERE t.owner=? AND instr(casefold(t.filename),?)>0 ORDER BY t.rowid DESC LIMIT 51 OFFSET ?""")
    return render_template("transcription/index.html", history=history, status=STATUS,
                           meeting_status=MEETING_STATUS, model_status=model_status(_data()), upload_errors=UPLOAD_ERRORS,
                           upload_error=error, folders=folder_link()), status


def folder_link():
    """'open' for those who may read folder transcripts, 'login' for others when some folder is shared."""
    if folder_access.rules(get_db(), g.get("reader")):
        return "open"
    return "login" if g.get("reader") is None and folder_access.shared(get_db()) else ""


FOLDER_STATE = {"settling": "Ожидается окончание записи", "queued": "В очереди", "running": "Идёт распознавание",
                "publishing": "Сохраняется текст", "done": "Готово", "existing": "Текст уже был в папке",
                "conflict": "Требует внимания администратора", "failed": "Ошибка", "missing": "Файл убран из папки"}


@bp.get("/folders/")
def folders():
    if g.get("reader") is None:
        return redirect(url_for("auth.login"))
    db = get_db()
    allowed = folder_access.rules(db, g.get("reader"))
    query = request.args.get("q", "").strip()[:256]
    page = request.args.get("page", 1, type=int)
    chosen = request.args.get("folder", type=int)
    if not 1 <= page <= 10_000_000:
        abort(400)
    ids = [rule["id"] for rule in allowed if chosen is None or rule["id"] == chosen]
    rows = db.execute(f"""SELECT f.id,f.name,f.state,f.timed_text!='' AS ready,r.name AS folder,
               strftime('%d.%m.%Y %H:%M',f.updated,'unixepoch','localtime') AS changed
        FROM watch_files f JOIN watch_rules r ON r.id=f.rule_id
        WHERE f.rule_id IN ({",".join("?" * len(ids))}) AND instr(casefold(f.name),?)>0
        ORDER BY f.updated DESC,f.id DESC LIMIT 51 OFFSET ?""",
                      (*ids, query.casefold(), (page - 1) * 50)).fetchall() if ids else []
    return render_template("transcription/folders.html", rows=rows[:50], more=len(rows) > 50, page=page, query=query,
                           rules=allowed, chosen=chosen, states=FOLDER_STATE)


def _folder_file(file_id):
    """A recognised file of a folder this reader may open. Everything else does not exist for them."""
    if g.get("reader") is None:
        abort(404)
    db = get_db()
    ids = {rule["id"] for rule in folder_access.rules(db, g.get("reader"))}
    row = db.execute("""SELECT f.id,f.rule_id,f.name,f.stamp,f.timed_text,f.processing_note,r.name AS folder
        FROM watch_files f JOIN watch_rules r ON r.id=f.rule_id WHERE f.id=? AND f.timed_text!=''""",
                     (file_id,)).fetchone() if 0 < file_id < 2**63 else None
    if row is None or row["rule_id"] not in ids:
        abort(404)
    return row


def _folder_documents(row):
    return get_db().execute("""SELECT protocol_html,map_html FROM meeting_outputs
        WHERE watch_id=? AND stamp=? AND state='done'""", (row["id"], row["stamp"])).fetchone()


@bp.get("/folders/<int:file_id>")
def folder_file(file_id):
    row = _folder_file(file_id)
    documents = _folder_documents(row)
    return render_template("transcription/folder_file.html", file=row,
                           protocol=bool(documents and documents["protocol_html"]),
                           meeting_map=bool(documents and documents["map_html"]))


@bp.get("/folders/<int:file_id>/<kind>")
def folder_export(file_id, kind):
    row = _folder_file(file_id)
    stem = Path(row["name"]).stem
    if kind == "text":
        body, name, mimetype = row["timed_text"], f"{stem}.txt", "text/plain"
    elif kind in ("protocol", "map"):
        documents = _folder_documents(row)
        body = documents and documents[f"{kind}_html"]
        if not body:
            abort(404)
        name, mimetype = f"{stem}.{'Протокол' if kind == 'protocol' else 'Карта встречи'}.html", "text/html"
    else:
        abort(404)
    return send_file(BytesIO(body.encode()), mimetype=mimetype, as_attachment=True, download_name=name, max_age=0)


@bp.route("/", methods=["GET", "POST"])
def index():
    db = get_db()
    if request.method == "POST":
        token = request.form.get("upload_token")
        if token:
            if not UPLOAD_TOKEN.fullmatch(token):
                return upload_page("Откройте форму загрузки заново и выберите запись.", 422)
            if receipt := _receipt(db, token):
                return _upload_response(receipt["job_id"])
        media = request.files.get("media")
        if media is None or not media.filename or not media.filename.strip():
            return upload_page(UPLOAD_ERRORS["missing"], 422)
        name = media.filename.replace("\\", "/").split("/")[-1].strip()[:200]
        job_id = uuid4().hex
        dest = source_path(_data(), job_id)
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        size = 0
        created = retained = False
        check_at = time.monotonic() + .25
        try:
            with dest.open("xb") as out:
                created = True
                while chunk := media.stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_UPLOAD:
                        raise RequestEntityTooLarge()
                    if token and time.monotonic() >= check_at:
                        if receipt := _receipt(db, token):
                            return _upload_response(receipt["job_id"])
                        check_at = time.monotonic() + .25
                    out.write(chunk)
            if not size:
                return upload_page(UPLOAD_ERRORS["empty"], 422)
            with db:
                if token:
                    db.execute("DELETE FROM transcript_uploads WHERE expires<=unixepoch()")
                    if receipt := _receipt(db, token):
                        return _upload_response(receipt["job_id"])
                db.execute("INSERT INTO transcripts(id, owner, filename, accepted_at) VALUES (?,?,?,unixepoch())",
                           (job_id, g.user["id"], name or "Запись"))
                if token:
                    _store_receipt(db, token, job_id)
            retained = True
        except RequestEntityTooLarge:
            return upload_page(UPLOAD_ERRORS["large"], 413)
        finally:
            if created and not retained:
                dest.unlink(missing_ok=True)
        return _upload_response(job_id)

    return upload_page()


@bp.get("/<job_id>")
def detail(job_id):
    return render_detail(_job(job_id))


def meeting_report(job_id):
    item = meeting_store.find(get_db(), job_id)
    if item is None:
        return None
    return dict(state=item["state"], stage=MEETING_STATUS[item["state"]], error=item["error"],
                has_map=bool(item["has_map"]), has_protocol=bool(item["has_protocol"]), legacy=bool(item["legacy"]), edited=bool(item["edited"]))


def render_detail(job, **context):
    meeting = meeting_report(job["id"]) if job["status"] == "done" else None
    return render_template("transcription/detail.html", job=job, status=STATUS, report=job_report(job),
                           meeting=meeting, **context)


def job_report(job):
    state = job["status"]
    events = []
    for field, label in (("accepted_at", "Запись принята в очередь"), ("started_at", "Проверка звуковой дорожки"),
                         ("recognizing_at", "Распознавание русской речи"), ("finished_at", STATUS[state])):
        if job[field]:
            stamp = datetime.fromtimestamp(job[field]).strftime("%H:%M:%S")
            events.append(f"{stamp} · {label}")
    stage = STATUS[state]
    if state == "running":
        stage = "Распознавание русской речи" if job["recognizing_at"] else "Проверка звуковой дорожки"
    active = state in {"queued", "running"}
    until = int(time.time()) if active else job["finished_at"]
    elapsed = max(0, until - job["accepted_at"]) if until and job["accepted_at"] else None
    percent = job["progress"] if job["progress"] >= 0 and (job["recognizing_at"] or state == "done") else None
    progress_age = max(0, until - job["progress_at"]) if state == "running" and job["progress_at"] else None
    counters = public_counters(worker_info(_data())) if active else {}
    return dict(state=state, stage=stage, events=events, elapsed=elapsed, seconds=job["seconds"],
                percent=percent, progress_age=progress_age, resources=counters)


@bp.get("/<job_id>/status")
def job_status(job_id):
    row = get_db().execute("""SELECT status,accepted_at,started_at,recognizing_at,finished_at,seconds,progress,progress_at
                              FROM transcripts WHERE id=? AND owner=?""", (job_id, g.user["id"])).fetchone()
    if row is None:
        abort(404)
    report = job_report(row)
    if row["status"] == "done":
        report["meeting"] = meeting_report(job_id)
    return report


def _cancel_recording(db, job_id):
    db.execute("""UPDATE transcripts SET status='canceled',finished_at=unixepoch(),error=''
                  WHERE id=? AND owner=? AND status IN ('queued','running')""",
               (job_id, g.user["id"]))
    return _job(job_id)


@bp.post("/cancel-upload")
def cancel_upload():
    token = request.form.get("upload_token", "")
    if not UPLOAD_TOKEN.fullmatch(token):
        return {"error": "Не удалось определить загрузку. Откройте «Мои записи»."}, 422
    db = get_db()
    with db:
        db.execute("DELETE FROM transcript_uploads WHERE expires<=unixepoch()")
        receipt = _receipt(db, token)
        if receipt is None:
            # A buffering proxy can deliver the original upload after this request.
            _store_receipt(db, token)
            return {"state": "canceled"}
        job_id = receipt["job_id"]
        if job_id is None:
            return {"state": "canceled"}
        job = _cancel_recording(db, job_id)
    if job["status"] != "canceled":
        return {"state": job["status"], "location": url_for(".detail", job_id=job_id),
                "error": ALREADY_FINISHED}, 409
    source_path(_data(), job_id).unlink(missing_ok=True)
    return {"state": "canceled"}


@bp.post("/<job_id>/cancel")
def cancel(job_id):
    db = get_db()
    with db:
        job = _cancel_recording(db, job_id)
    stopped = job["status"] == "canceled"
    if stopped:
        source_path(_data(), job_id).unlink(missing_ok=True)
    if request.accept_mimetypes.best == "application/json":
        report = job_report(job)
        if not stopped:
            report["error"] = ALREADY_FINISHED
        return report, 200 if stopped else 409
    if not stopped:
        flash(ALREADY_FINISHED, "error")
    return redirect(url_for(".detail", job_id=job_id))


@bp.post("/<job_id>/meeting")
def request_meeting(job_id):
    if _job(job_id)["status"] != "done":
        abort(409, "Дождитесь готовности стенограммы.")
    db = get_db()
    with db:
        meeting_store.request(db, job_id, regenerate=request.form.get("regenerate") == "1")
    return redirect(url_for(".detail", job_id=job_id, _anchor="asr-meeting"))


@bp.get("/<job_id>/meeting/<kind>.html")
def export_meeting(job_id, kind):
    if kind not in MEETING_FILES or _job(job_id)["status"] != "done":
        abort(404)
    document = meeting_store.download(get_db(), job_id, kind)
    if not document:
        abort(404)
    return Response(document, mimetype="text/html",
                    headers={"Content-Disposition": f'attachment; filename="{MEETING_FILES[kind]}"',
                             "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@bp.post("/<job_id>/retry")
def retry(job_id):
    _job(job_id)
    db = get_db()
    with db:
        changed = db.execute("UPDATE transcripts SET status='queued',progress=0,seconds=0,recoveries=0,error='',"
                             "accepted_at=unixepoch(),started_at=NULL,recognizing_at=NULL,finished_at=NULL,progress_at=NULL "
                             "WHERE id=? AND owner=? AND status='failed'", (job_id, g.user["id"])).rowcount
    if not changed:
        abort(409)
    return redirect(url_for(".detail", job_id=job_id))


@bp.post("/<job_id>/save")
def save(job_id):
    job = _job(job_id)
    if job["status"] != "done":
        abort(409, "Дождитесь готовности стенограммы и снова откройте запись.")
    submitted = request.form.get("body", "")
    body = submitted.strip()
    if not body or len(body) > MAX_TEXT:
        error = ("Введите текст стенограммы и нажмите «Сохранить правки»." if not body else
                 "В стенограмме больше 2 млн знаков. Сократите текст и сохраните правки ещё раз.")
        return render_detail(job, edited_body=submitted, edit_error=error), 422
    db = get_db()
    with db:
        changed = db.execute("UPDATE transcripts SET body=?,revision=revision+1 "
                             "WHERE id=? AND owner=? AND status='done' AND revision=?",
                             (body, job_id, g.user["id"], request.form.get("revision", type=int))).rowcount
    if not changed:
        current = _job(job_id)
        return render_detail(current, conflict_body=submitted), 409
    flash("Правки сохранены.", "success")
    return redirect(url_for(".detail", job_id=job_id))


@bp.get("/<job_id>/export")
def export(job_id):
    job = _job(job_id)
    if job["status"] != "done":
        abort(409)
    return Response(job["body"] + "\n", mimetype="text/plain",
                    headers={"Content-Disposition": 'attachment; filename="transcript.txt"'})


@bp.post("/<job_id>/delete")
def delete(job_id):
    _job(job_id)
    db = get_db()
    with db:
        changed = db.execute("DELETE FROM transcripts WHERE id=? AND owner=? AND status!='running'",
                             (job_id, g.user["id"])).rowcount
    if not changed:
        abort(409, "Дождитесь завершения обработки.")
    source_path(_data(), job_id).unlink(missing_ok=True)
    return redirect(url_for(".index"))
