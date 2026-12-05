"""Render verified redaction results once, without a server history."""
from contextlib import suppress
import hashlib
from os import SEEK_END
import re
import secrets
import sqlite3
import tempfile
import time
from zipfile import is_zipfile

from flask import Blueprint, Response, abort, current_app, render_template, request, session
from itsdangerous import BadSignature, URLSafeSerializer

from . import redaction_batch
from .privacy.engine import CATEGORIES, PrivacyError
from .privacy.export import MIMES, export
from .privacy.files import BATCH_MAX_BYTES, LARGE_TABLE_FORMATS, MAX_TEXT, OFFICE, SUPPORTED, ProjectionLimitError, extract_isolated
from .privacy.names import NlpUnavailable
from .privacy.processing import EMPTY_SOURCE, GROUPS, LONG_SOURCE, PROFILES, SettingsError, analyze, analyze_document, policy_for

bp = Blueprint("redaction", __name__, url_prefix="/redaction")
redaction_batch.register(bp)
MAX_INLINE_RESULT = 8 * 1024**2

INPUT_HINTS = {
    "empty": EMPTY_SOURCE, "long": LONG_SOURCE,
    "conflict": "Чтобы обезличить файлы, очистите поле «Исходный текст». Чтобы обработать текст, снимите выбор файлов.",
    "format": "Этот формат не поддерживается. Сохраните документ в TXT, DOCX или PDF и выберите его снова.",
    "empty_file": "Выбранный файл пуст. Выберите документ с текстом или сканом.",
    "large_file": "Файл больше 64 МиБ. Разделите его на части размером до 64 МиБ.",
    "background_settings": "Большой файл обрабатывается в фоне по полному профилю со всеми категориями. Восстановите эти настройки и очистите список слов.",
}


def page(*, record=None, error="", error_field="", status=200, ticket=""):
    return render_template("redaction/index.html", record=record, ticket=ticket,
                           error=error, error_field=error_field, hints=INPUT_HINTS, text_limit=MAX_TEXT,
                           file_limit=BATCH_MAX_BYTES, profiles=PROFILES, formats=SUPPORTED,
                           categories=CATEGORIES, groups=GROUPS, nonce=secrets.token_hex(16)), status, {
                               "X-IS-Fragment": "redaction-form",
                           }


@bp.route("/", methods=["GET", "POST"])
def index():
    if request.method == "HEAD":
        return ""
    if request.method == "GET":
        return page()
    source = request.form.get("text", "").replace("\r\n", "\n")
    files = redaction_batch.selected_files()
    inline_upload = request.headers.get("X-IS-Fragment") == "redaction-form"
    if inline_upload and not files and not source.strip():
        abort(400, description="Файл или текст не получен. Проверьте соединение и повторите отправку.")
    if files and source.strip():
        return page(error=INPUT_HINTS["conflict"], error_field="text", status=422)
    nonce = request.form.get("nonce") or secrets.token_hex(16)
    if not re.fullmatch("[0-9a-f]{32}", nonce):
        abort(400)
    if len(files) > 1:
        return redaction_batch.add_selected_files(redaction_batch.reserve_batch(nonce=nonce), files,
                                                  inline=inline_upload, nonce=nonce)
    profile = request.form.get("profile", "faceless")
    glossary = request.form.get("glossary", "")
    groups = request.form.getlist("groups") if request.form.get("groups_shown") else None
    custom = profile != "faceless" or bool(glossary.strip()) or (groups is not None and set(groups) != GROUPS.keys())
    field = "file" if files else "text"
    identity = redaction_batch.owner() if inline_upload and files else None
    last_progress = 0

    def report(phase, progress=None):
        nonlocal last_progress
        if not identity:
            return
        last_progress = time.monotonic()
        with suppress(sqlite3.OperationalError), redaction_batch.get_temp_db() as db:
            db.execute("""INSERT INTO redaction_inline_progress(owner,nonce,phase,progress,activity)
                          VALUES(?,?,?,?,unixepoch()) ON CONFLICT(owner,nonce) DO UPDATE SET
                          phase=excluded.phase,progress=excluded.progress,activity=excluded.activity""",
                       (identity,nonce,phase,progress))

    def reading_activity():
        if time.monotonic() - last_progress >= 5:
            report("reading")

    try:
        if files:
            upload = files[0]
            ext = upload.filename.rpartition(".")[2].lower() if "." in upload.filename else ""
            if ext not in SUPPORTED:
                raise ValueError(INPUT_HINTS["format"])
            size = upload.stream.seek(0, SEEK_END)
            upload.stream.seek(0)
            if size > BATCH_MAX_BYTES:
                raise ValueError(INPUT_HINTS["large_file"])
            if not size:
                raise ValueError(INPUT_HINTS["empty_file"])
            if size > redaction_batch.INLINE_FILE_BYTES and custom:
                return page(error=INPUT_HINTS["background_settings"], error_field="profile", status=422)
            if size > redaction_batch.INLINE_FILE_BYTES or (ext in LARGE_TABLE_FORMATS and not custom):
                if ext in OFFICE:
                    if not is_zipfile(upload.stream):
                        return page(error=redaction_batch.ERRORS["format"], error_field="file", status=422)
                    upload.stream.seek(0)
                return redaction_batch.add_selected_files(
                    redaction_batch.reserve_batch(single_file=True, nonce=nonce), [upload], inline=inline_upload, nonce=nonce,
                )
            policy = policy_for(profile, glossary, groups)
            report("reading")
            with tempfile.NamedTemporaryFile(prefix="ismanager-upload-", dir=redaction_batch.temp_directory()) as local:
                while chunk := upload.stream.read(redaction_batch.CHUNK):
                    local.write(chunk)
                local.flush()
                source, note, table_secrets = extract_isolated(
                    local.name, ext, with_counts=True, timeout=63, inline=True, scratch_dir=redaction_batch.temp_directory(),
                    check_active=reading_activity if identity else None,
                )
            report("checking")
            result, stats, notes = analyze_document(
                source, policy, table_secrets, note, timeout=65,
                on_progress=(lambda percent: report("checking", percent)) if identity else None,
            )
        else:
            analyzed = analyze(source, profile, glossary, groups)
            result, stats, notes = analyzed.text, analyzed.stats(), analyzed.warnings
    except (ProjectionLimitError, TimeoutError) as exc:
        if files and custom and ext in LARGE_TABLE_FORMATS:
            return page(error=INPUT_HINTS["background_settings"], error_field="profile", status=422)
        hint = "Обработка превысила время ожидания. Разделите материал на части и обработайте их по очереди."
        return page(error=hint if isinstance(exc, TimeoutError) else str(exc), error_field=field, status=422)
    except NlpUnavailable:
        return page(error=redaction_batch.ERRORS["model"], status=422)
    except PrivacyError as exc:
        return page(error=redaction_batch.ERRORS[redaction_batch.failure(exc)], status=422)
    except SettingsError as exc:
        return page(error=str(exc), error_field=exc.field, status=422)
    except ValueError as exc:
        return page(error=str(exc), error_field=field, status=422)
    finally:
        if last_progress:
            with suppress(sqlite3.OperationalError), redaction_batch.get_temp_db() as db:
                db.execute("DELETE FROM redaction_inline_progress WHERE owner=? AND nonce=?", (identity, nonce))
    if len(result.encode("utf-8")) > MAX_INLINE_RESULT:
        return page(error="Слишком большой результат для одной страницы. Загрузите файл для фоновой обработки.",
                    error_field=field, status=422)
    record = {"profile": profile, "stats": stats, "notes": notes, "result": result}
    return page(record=record, ticket=export_signer().dumps([export_scope(), result_hash(result)]))


@bp.get("/progress/<nonce>")
def inline_progress(nonce):
    if not re.fullmatch("[0-9a-f]{32}", nonce):
        abort(404)
    row = redaction_batch.get_temp_db().execute(
        """SELECT phase,progress,unixepoch()-activity AS age FROM redaction_inline_progress
           WHERE owner=? AND nonce=? AND activity>unixepoch()-180""", (redaction_batch.owner(),nonce),
    ).fetchone()
    return dict(row) if row else ("", 204)


def export_signer():
    return URLSafeSerializer(current_app.secret_key, salt="verified-redaction-export-" + current_app.config["VERSION"])


def export_scope():
    return hashlib.sha256(session["csrf"].encode("utf-8")).hexdigest()


def normalize_result(text):
    # HTML textareas normalize line endings during form submission.
    return text.replace("\r\n", "\n").replace("\r", "\n")


def result_hash(text):
    return hashlib.sha256(normalize_result(text).encode("utf-8")).hexdigest()


@bp.post("/export")
def export_result():
    try:
        scope, expected = export_signer().loads(request.form.get("ticket", ""))
    except BadSignature:
        abort(422, description="Подпись результата недействительна. Выполните обезличивание заново.")
    if not secrets.compare_digest(scope, export_scope()):
        abort(404)
    result = normalize_result(request.form.get("result", ""))
    if len(result.encode("utf-8")) > MAX_INLINE_RESULT:
        abort(413)
    if not secrets.compare_digest(expected, result_hash(result)):
        abort(422, description="Текст результата изменился. Выполните обезличивание заново.")
    extension = request.form.get("format", "txt")
    if extension == "txt":
        data, mimetype = result, "text/plain"
    elif extension in MIMES:
        try:
            data, mimetype = export(extension, result), MIMES[extension]
        except ValueError as exc:
            abort(422, description=str(exc))
    else:
        abort(404)
    return Response(data, mimetype=mimetype, headers={"Content-Disposition": f"attachment; filename=redacted.{extension}",
                                                     "X-Accel-Buffering": "no"})
