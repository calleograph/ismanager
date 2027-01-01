"""Durable folder jobs shared by the speech and document workers."""
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import time
import unicodedata
from pathlib import Path, PurePosixPath

from . import meeting_store, watch_storage

LOG = logging.getLogger("watch")
INTERVAL = 15
RETRY_DELAY = 30
MAX_BYTES = 512 * 1024**2
PUBLISH_LEASE = 600
LANE = 0  # set by each folder recognition process so their temporary recordings do not collide
REDACTION_REVISION = 1
DEFAULT_FOLDER = "Тексты IS Manager"
REDACTION_FOLDER = "Маскировано IS Manager"
REDACTED_OUTPUT = re.compile(r"ismanager-redacted-[0-9a-f]{32}(?:\.previous-[0-9a-f]{12}-[0-9a-f]{10})?\.txt", re.I)
BLOCKED_OUTPUT = "Имя TXT занято другим объектом. Переименуйте его для записи результата."
EXTRACTION_NOTES = {
    "Использован OCR. Проверьте имена и цифры.",
    "Текст распознан локально. Проверьте чтение имён и цифр.",
    "Изображения внутри офисного документа опущены.",
    "Извлечены значения ячеек и названия листов.",
}


class ProcessingError(ValueError):
    """A message that can be shown in the job journal without exposing document contents."""


def signature(snap):
    return json.dumps([snap.size, snap.mtime_ns, snap.file_id], separators=(",", ":"))


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def output_location(rule):
    if rule["output_resource"] is not None:
        return rule["output_resource"], rule["output_folder"]
    default = REDACTION_FOLDER if rule["kind"] == "redaction" else DEFAULT_FOLDER
    return rule["input_resource"], str(PurePosixPath(rule["input_folder"]) / default)


def storage_location(resource, folder):
    """Canonical directory across named resources that address the same share or local path."""
    path = str(PurePosixPath(resource["path"], folder))
    if resource["kind"] == "local":
        return ("local", path)
    return ("smb", resource["server"].lower(), resource["port"], resource["share"].casefold(),
            unicodedata.normalize("NFC", path).casefold())


def storage(db, rule, secret, root, *, output=False):
    resource_id, folder = output_location(rule) if output else (rule["input_resource"], rule["input_folder"])
    row = db.execute("SELECT * FROM watch_resources WHERE id=?", (resource_id,)).fetchone()
    if row is None:
        raise OSError("Ресурс удалён.")
    limit = watch_storage.MAX_REDACTED_TXT if output and rule["kind"] == "redaction" else watch_storage.MAX_TXT
    return watch_storage.open_storage(row, secret, root, folder=folder, create=output, text_limit=limit)


def output_slot(db, rule, name, version=""):
    resource_id, folder = output_location(rule)
    resource = db.execute("SELECT * FROM watch_resources WHERE id=?", (resource_id,)).fetchone()
    directory = storage_location(resource, folder)
    stem = Path(name).stem
    # A second format with the same stem gets its extension in the TXT name.
    # Reserve names case-insensitively even when the source lives on Linux.
    index = 0
    while True:
        suffix = f".{version[:12]}" if version else ""
        if index > 1:
            suffix += f".{index}"
        base = stem if index == 0 else name
        suffix += ".txt"
        base = base.encode("utf-8")[:240 - len(suffix)].decode("utf-8", "ignore")
        filename = ("ismanager-redacted-" + secrets.token_hex(16) + ".txt"
                    if rule["kind"] == "redaction" else base + suffix)
        key = json.dumps([*directory, unicodedata.normalize("NFC", filename).casefold()])
        if not db.execute("SELECT 1 FROM watch_files WHERE output_key=?", (key,)).fetchone():
            return filename, key
        index += 1


def change(db, item, now, *, meeting=False, **values):
    """Ignore stale work if the scanner has discovered a newer version or the rule was removed."""
    values["updated"] = now
    columns = ",".join(key + "=?" for key in values)
    with db:
        changed = db.execute(f"UPDATE watch_files SET {columns} WHERE id=? AND stamp=? AND state=?",
                             (*values.values(), item["id"], item["stamp"], item["state"])).rowcount == 1
        if changed and meeting:
            meeting_store.enqueue(db, watch_id=item["id"], stamp=item["stamp"], transcript=item["timed_text"])
        return changed


def reserve_alternate(db, item, rule, now, sha, **values):
    with db:
        db.execute("BEGIN IMMEDIATE")
        filename, key = output_slot(db, rule, item["name"], sha)
        return change(db, item, now, output_name=filename, output_key=key, fallback_sha=sha,
                      published_sha="", output_stamp="", publish_intent=0, **{"retry_at": 0, **values})


def current_rule(db, rule_id):
    return db.execute("SELECT * FROM watch_rules WHERE id=? AND enabled=1", (rule_id,)).fetchone()


def same_route(first, second):
    return second is not None and all(first[key] == second[key] for key in (
        "kind", "input_resource", "input_folder", "output_resource", "output_folder"))


def observe_one(db, rule, name, stamp, now, interval):
    item = db.execute("""SELECT id,stamp,state,replaced,seen_since,output_stamp FROM watch_files
                         WHERE rule_id=? AND name=?""", (rule["id"], name)).fetchone()
    if item is None:
        filename, key = output_slot(db, rule, name)
        db.execute("""INSERT INTO watch_files(rule_id,name,stamp,seen_since,updated,output_name,output_key)
                      VALUES (?,?,?,?,?,?,?)""", (rule["id"], name, stamp, now, now, filename, key))
    elif item["stamp"] != stamp or item["state"] == "missing":
        replaced = item["replaced"] or item["output_stamp"] or item["state"] in {"existing", "conflict"}
        db.execute("""UPDATE watch_files SET stamp=?,state='settling',seen_since=?,updated=?,
                      error='',retry_at=0,remove_after=0,publish_intent=0,recoveries=0,replaced=? WHERE id=?""",
                   (stamp, now, now, int(bool(replaced)), item["id"]))
    elif item["state"] == "settling" and now - item["seen_since"] >= interval:
        db.execute("UPDATE watch_files SET state='queued',updated=?,remove_after=? WHERE id=?",
                   (now, rule["delete_source"], item["id"]))


def batches(items):
    for offset in range(0, len(items), 128):
        yield items[offset:offset + 128]


def observe(db, rule, snapshots, now, interval):
    snapshots.sort(key=lambda file: file.name)
    seen = {snap.name for snap in snapshots}
    if not same_route(rule, current_rule(db, rule["id"])):
        return
    for batch in batches(snapshots):
        placeholders = ",".join("?" for _ in batch)
        existing = {
            row["name"]: row for row in db.execute(
                f"SELECT name,stamp,state,seen_since FROM watch_files WHERE rule_id=? AND name IN ({placeholders})",
                (rule["id"], *(snap.name for snap in batch)),
            )
        }
        changed = []
        for snap in batch:
            stamp = signature(snap)
            row = existing.get(snap.name)
            if (row is None or row["stamp"] != stamp or row["state"] == "missing"
                    or (row["state"] == "settling" and now - row["seen_since"] >= interval)):
                changed.append((snap.name, stamp))
        if not changed:
            continue
        with db:
            # Release SQLite's single writer between batches in large archives.
            db.execute("BEGIN IMMEDIATE")
            current = current_rule(db, rule["id"])
            if not same_route(rule, current):
                return
            for name, stamp in changed:
                observe_one(db, current, name, stamp, now, interval)
    rows = db.execute("""SELECT id,name FROM watch_files WHERE rule_id=?
                         AND state IN ('settling','queued','failed','existing')""", (rule["id"],))
    missing = [row["id"] for row in rows if row["name"] not in seen]
    for batch in batches(missing):
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not same_route(rule, current_rule(db, rule["id"])):
                return
            db.executemany("""UPDATE watch_files SET state='missing',updated=?,error='' WHERE id=?
                              AND state IN ('settling','queued','failed','existing')""",
                           ((now, item_id) for item_id in batch))
    return seen


def check_outputs(db, rule, seen, secret, root, now):
    items = db.execute("""
        SELECT f.id,f.state,f.name,f.stamp,f.output_stamp,f.published_sha,f.result_stamp,
            f.output_name,f.error,f.source_sha,m.protocol_file,
            CASE WHEN m.map_html IS NOT NULL THEN m.map_file END AS map_file
        FROM watch_files f LEFT JOIN meeting_outputs m ON m.watch_id=f.id
            AND m.stamp=f.stamp AND m.state='done' AND m.analysis_revision=? AND m.watch_output_name=f.output_name
        WHERE f.rule_id=? AND f.state IN ('done','existing','conflict')
        ORDER BY f.id
        """, (meeting_store.ANALYSIS_REVISION, rule["id"])).fetchall()
    if not items:
        return
    with storage(db, rule, secret, root, output=True) as destination:
        html_names = None
        for item in items:
            try:
                output = destination.stat(item["output_name"])
            except FileNotFoundError:
                output = None
            except ValueError:
                if rule["kind"] == "redaction" and item["result_stamp"] == item["stamp"]:
                    reserve_alternate(db, item, rule, now, item["source_sha"], state="publishing", retry_at=0, error="")
                    continue
                if item["state"] != "conflict" or item["error"] != BLOCKED_OUTPUT:
                    change(db, item, now, state="conflict", remove_after=0, error=BLOCKED_OUTPUT)
                continue
            except PermissionError:
                continue
            if output is None or (output.size == 0 and rule["kind"] == "transcription"):
                # Restore the exact saved TXT even after configured source removal.
                if item["result_stamp"] == item["stamp"]:
                    change(db, item, now, state="publishing", error="", retry_at=0)
                elif item["name"] in seen:
                    change(db, item, now, state="queued", remove_after=rule["delete_source"], error="", retry_at=0)
                continue
            if item["state"] != "done":
                continue
            out_stamp = signature(output)
            if out_stamp != item["output_stamp"]:
                try:
                    unchanged = destination.output_hash(item["output_name"]) == item["published_sha"]
                except (ValueError, FileExistsError):
                    unchanged = False
                except FileNotFoundError:
                    continue  # The next scan will schedule recovery for a removed result.
                except PermissionError:
                    continue
                if not unchanged:
                    if rule["kind"] == "redaction":
                        reserve_alternate(db, item, rule, now, item["source_sha"], state="publishing", retry_at=0, error="")
                        continue
                    change(db, item, now, state="conflict",
                           error="TXT изменён вне IS Manager. Для восстановления переименуйте или удалите его.")
                    continue
                change(db, item, now, output_stamp=out_stamp)
            if item["protocol_file"]:
                if html_names is None:
                    html_names = destination.html_names()
                if any(item[key] and item[key].casefold() not in html_names for key in ("protocol_file", "map_file")):
                    meeting_store.restore_watch(db, item["id"], item["stamp"])


def scan_once(db, secret, root=None, *, now=None, interval=INTERVAL, kind="transcription"):
    now = int(time.time()) if now is None else now
    rules = db.execute("""SELECT * FROM watch_rules WHERE enabled=1 AND kind=? AND
                          (last_scan=0 OR last_scan<=? OR last_scan>?) ORDER BY last_scan,id""",
                       (kind, now - interval, now)).fetchall()
    for rule in rules:
        with db:
            db.execute("UPDATE watch_rules SET last_scan=? WHERE id=?", (now, rule["id"]))
        try:
            with storage(db, rule, secret, root) as source:
                if kind == "redaction":
                    from .privacy.files import SUPPORTED
                    extensions = {"." + ext for ext in SUPPORTED}
                    snapshots = [s for s in source.list_files(extensions) if not REDACTED_OUTPUT.fullmatch(s.name)]
                else:
                    snapshots = list(source.list_media())
            seen = observe(db, rule, snapshots, now, interval)
            if seen is None:
                continue
            check_outputs(db, rule, seen, secret, root, now)
            error = ""
        except (OSError, ValueError) as exc:
            LOG.warning("Watch rule %s scan failed (%s)", rule["id"], type(exc).__name__)
            error = "Не удалось проверить папку. Проверьте подключение и права учётной записи."
        with db:
            db.execute("UPDATE watch_rules SET error=? WHERE id=?", (error, rule["id"]))


def connect(database):
    db = sqlite3.connect(database, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def scan_loop(database, secret, interval, *, kind="transcription"):
    # A long recording must not delay discovery in other folders.
    db = connect(database)
    while True:
        try:
            scan_once(db, secret, interval=interval, kind=kind)
        except Exception as exc:
            db.rollback()
            LOG.error("Folder discovery failed (%s)", type(exc).__name__)
        time.sleep(1)


def scratch_path(data_dir, kind):
    if kind == "transcription":
        return Path(data_dir) / (f"watch-source-{LANE}.tmp" if LANE else "watch-source.tmp")
    if kind != "redaction":
        raise ValueError("Неизвестное назначение правила.")
    # Raw documents stay outside /data and its backups. Restrict access before opening a source.
    root = Path(os.getenv("REDACTION_TMP_DIR") or "/dev/shm")
    private = root / f"ismanager-watch-{os.geteuid()}-{digest(str(Path(data_dir).resolve()))[:16]}"
    private.mkdir(mode=0o700, exist_ok=True)
    info = private.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("Недоступен закрытый временный каталог.")
    return private / "document.tmp"


def recover(db, data_dir, *, kind="transcription", lane=None, counted=True):
    """Return interrupted files to the queue: all of them at startup, or those of one stopped process."""
    if kind == "transcription":
        pattern = "watch-source*.tmp" if lane is None else f"watch-source-{lane}.tmp" if lane else "watch-source.tmp"
        for path in Path(data_dir).glob(pattern):
            path.unlink(missing_ok=True)
    else:
        scratch_path(data_dir, kind).unlink(missing_ok=True)
    with db:
        # A busy database is no fault of the file, so such a return is not counted against it.
        db.execute("""UPDATE watch_files SET state=CASE WHEN recoveries=0 OR NOT ?1 THEN 'queued' ELSE 'failed' END,
                      error=CASE WHEN recoveries=0 OR NOT ?1 THEN '' ELSE 'Обработка повторно прервалась. Проверьте журнал сервиса и повторите.' END,
                      recoveries=recoveries+?1,retry_at=0,updated=unixepoch() WHERE state='running'
                      AND (?2 IS NULL OR lane=?2) AND rule_id IN (SELECT id FROM watch_rules WHERE kind=?3)""",
                   (int(counted), lane, kind))
        db.execute("""UPDATE watch_files SET retry_at=0 WHERE state='publishing' AND (? IS NULL OR lane=?)
                      AND rule_id IN (SELECT id FROM watch_rules WHERE kind=?)""", (lane, lane, kind))


def stat_or_none(store, name):
    try:
        return store.stat(name)
    except FileNotFoundError:
        return None


def mark_changed(db, item, now):
    change(db, item, now, state="settling", seen_since=now, retry_at=0, error="")


def process_source(scratch, ext, kind, data_dir, engine, check_active=None):
    if kind == "redaction":
        from .privacy.files import FileError
        from .privacy.processing import redact_file
        try:
            result, _, notes = redact_file(scratch, ext.removeprefix("."), scratch_dir=scratch.parent)
        except FileError:
            raise ProcessingError("Не удалось извлечь текст. Проверьте формат, объём и защиту документа.") from None
        except Exception:
            # Parser/model exceptions may contain personal data or fragments of the source.
            raise ProcessingError("Не удалось подтвердить маскирование документа. Проверьте модели и повторите.") from None
        limit = watch_storage.MAX_REDACTED_TXT
        if not result or len(result) > limit or (
            len(result) * 4 > limit and len(result.encode("utf-8")) > limit
        ):
            raise ProcessingError("Замаскированный текст пуст или превышает допустимый размер результата.")
        return result, " ".join(note for note in notes if note in EXTRACTION_NOTES)
    from . import worker

    def progress(seconds, percent):
        worker.status(Path(data_dir), "GigaAM обрабатывает запись из папки", True)

    try:
        return worker.transcribe(scratch, engine, progress, timed=True, check_active=check_active), ""
    except worker.RecordingError as exc:
        raise ProcessingError(str(exc)) from None


def stage(db, item, rule, data_dir, engine, secret, root, now, check_active=None):
    kind = rule["kind"]
    limit = MAX_BYTES
    if kind == "redaction":
        from .privacy.files import BATCH_MAX_BYTES
        limit = BATCH_MAX_BYTES

    blocked = False
    with storage(db, rule, secret, root, output=True) as destination:
        output_id = destination.identity() if kind == "redaction" else None
        try:
            existing = stat_or_none(destination, item["output_name"])
        except ValueError:
            if not item["replaced"] and kind == "transcription":
                change(db, item, now, state="conflict", remove_after=0, error=BLOCKED_OUTPUT)
                return
            existing = None
            blocked = True
    if kind == "transcription" and existing and existing.size and not item["published_sha"] and not item["replaced"]:
        change(db, item, now, state="existing", output_stamp=signature(existing),
               remove_after=0, error="TXT с таким именем уже существует.")
        return
    scratch = scratch_path(data_dir, kind)
    try:
        with storage(db, rule, secret, root) as source:
            if output_id is not None and source.identity() == output_id:
                raise ProcessingError("Вход и выход открывают один физический каталог. Выберите другую выходную папку.")
            snap = stat_or_none(source, item["name"])
            if snap is None:
                change(db, item, now, state="missing")
                return
            if signature(snap) != item["stamp"]:
                mark_changed(db, item, now)
                return
            if not 0 < snap.size <= limit:
                raise ProcessingError(f"Пустой файл или размер больше {limit // 1048576} МиБ.")
            sha = source.copy_source(snap, scratch, max_bytes=limit)
        # Only consult the cache after this resource's account has read and verified the entire file.
        ext = Path(item["name"]).suffix.lower()
        cached = None
        if kind == "transcription":
            cached = db.execute("""SELECT f.timed_text,f.processing_note FROM watch_files f
                                   JOIN watch_rules r ON r.id=f.rule_id
                                   WHERE r.kind='transcription' AND f.source_sha=? AND f.source_sha!='' LIMIT 1""",
                                (sha,)).fetchone()
        if cached:
            timed, note = cached
        else:
            timed, note = process_source(scratch, ext, kind, data_dir, engine, check_active)
        result = dict(state="publishing", result_stamp=item["stamp"], source_sha=sha,
                      timed_text=timed if kind == "transcription" else "",
                      processing_note=note, retry_at=0, error="")
        if kind == "redaction":
            result["redaction_revision"] = REDACTION_REVISION
        foreign = existing and not item["published_sha"] and (
            not item["publish_intent"] if kind == "redaction" else existing.size and item["replaced"]
        )
        if blocked or foreign:
            changed = reserve_alternate(db, item, rule, now, sha, **result)
        else:
            changed = change(db, item, now, **result)
    finally:
        scratch.unlink(missing_ok=True)
    if kind == "redaction" and changed:
        ready = db.execute("SELECT * FROM watch_files WHERE id=? AND stamp=? AND state='publishing'",
                           (item["id"], item["stamp"])).fetchone()
        if ready:
            item.update(ready)
            publish(db, item, rule, secret, root, now, redacted_text=timed)


def publish(db, item, rule, secret, root, now, *, redacted_text=None):
    redact = rule["kind"] == "redaction"
    with storage(db, rule, secret, root) as source:
        snap = stat_or_none(source, item["name"])
        if snap is not None and signature(snap) != item["stamp"]:
            mark_changed(db, item, now)
            return
        with storage(db, rule, secret, root, output=True) as destination:
            if not same_route(rule, current_rule(db, rule["id"])):
                return
            if redact:
                output_id = destination.identity()
                if output_id is not None and source.identity() == output_id:
                    raise ProcessingError("Вход и выход открывают один физический каталог. Выберите другую выходную папку.")
            name = item["output_name"]
            try:
                try:
                    before = stat_or_none(destination, name)
                except ValueError:
                    raise FileExistsError(BLOCKED_OUTPUT) from None
                previous = item["published_sha"] or None
                if redact:
                    replay = bool(previous or item["publish_intent"])
                    if before is not None and not replay:
                        raise FileExistsError(BLOCKED_OUTPUT)
                    if not item["publish_intent"] and not change(db, item, now, publish_intent=1):
                        return
                    expected_document = None
                    if previous:
                        if not item["output_stamp"]:
                            raise FileExistsError(BLOCKED_OUTPUT)
                        expected_document = watch_storage.Snapshot(name, *json.loads(item["output_stamp"]))
                    expected = destination.publish_text(name, redacted_text, previous_sha256=previous,
                                                        allow_identical=replay, previous_document=expected_document)
                else:
                    if before is not None and before.size == 0:
                        previous = digest("")
                    expected = destination.publish_text(name, item["timed_text"], previous_sha256=previous)
            except FileExistsError:
                # Keep a user's TXT intact. Publish the changed source under a stable versioned name.
                if redact or (item["replaced"] and item["fallback_sha"] != item["source_sha"]):
                    reserve_alternate(db, item, rule, now, item["source_sha"])
                else:
                    change(db, item, now, state="conflict", remove_after=0,
                           error="В папке вывода другой TXT. Для восстановления переименуйте или удалите его.")
                return
            out_stamp = signature(destination.stat(name))
            if destination.output_hash(name) != expected:
                raise OSError("TXT не прошёл проверку записи.")
            if not change(db, item, now, published_sha=expected, output_stamp=out_stamp):
                return
            current = current_rule(db, rule["id"])
            message = ""
            if not redact and same_route(rule, current) and current["delete_source"] and item["remove_after"]:
                # On POSIX a previous process may have died after moving the inode
                # into recovery but before unlinking it. Resume using the exact saved identity.
                expected_source = watch_storage.Snapshot(item["name"], *json.loads(item["stamp"]))
                try:
                    source.delete_source(expected_source, item["source_sha"])
                except watch_storage.SourceRetainedError:
                    message = "TXT сохранён. Для безопасного удаления исходника недостаточно прав или возможностей ресурса."
            change(db, item, now, meeting=not redact, state="done", remove_after=0,
                   publish_intent=0, retry_at=0, error=message)


def publish_meeting(db, item, protocol_html, map_html, secret, root=None):
    """Write companions for the exact version of the TXT still owned by this rule."""
    watch_id, stamp = item["watch_id"], item["stamp"]
    recording = db.execute("SELECT * FROM watch_files WHERE id=? AND stamp=? AND result_stamp=?",
                           (watch_id, stamp, stamp)).fetchone()
    if recording is None:
        return False
    rule = current_rule(db, recording["rule_id"])
    if rule is None or rule["kind"] != "transcription":
        return False
    if recording["state"] == "conflict":
        return False
    if recording["state"] != "done":
        raise OSError("Ожидается сохранение актуальной стенограммы.")
    with storage(db, rule, secret, root) as source:
        snap = stat_or_none(source, recording["name"])
        if snap is not None and signature(snap) != stamp:
            return False
    name = recording["output_name"]
    stem = Path(name).stem
    tracked = db.execute("""SELECT protocol_file,protocol_sha,map_file,map_sha FROM meeting_outputs
                           WHERE watch_id=? AND stamp=? AND watch_output_name=?""", (watch_id, stamp, name)).fetchone()
    with storage(db, rule, secret, root, output=True) as destination:
        saved = destination.stat(name)
        if signature(saved) != recording["output_stamp"] and digest(destination.read_text(name)) != recording["published_sha"]:
            return False
        for kind, label, html in (("protocol", "Протокол", protocol_html), ("map", "Карта встречи", map_html)):
            if html is None:
                continue
            if not same_route(rule, current_rule(db, rule["id"])) or not db.execute(
                "SELECT 1 FROM watch_files WHERE id=? AND stamp=? AND result_stamp=? AND state='done'"
                " AND output_name=? AND published_sha=?",
                (watch_id, stamp, stamp, name, recording["published_sha"]),
            ).fetchone():
                return False
            current_sha = digest(html)

            def html_name(token=""):
                suffix = f".{label}{token}.html"
                base = stem.encode("utf-8")[:240 - len(suffix.encode("utf-8"))].decode("utf-8", "ignore")
                return base + suffix

            version = digest(f"{watch_id}:{stamp}:{current_sha}")[:12]
            candidates = {html_name(): "", html_name("." + version): ""}
            if tracked and (previous_sha := tracked[f"{kind}_sha"]):
                previous_name = tracked[f"{kind}_file"]
                if not previous_name:
                    legacy_name = html_name("." + digest(f"{watch_id}:{stamp}")[:12])
                    try:
                        previous_name = legacy_name if destination.output_hash(legacy_name) == previous_sha else html_name()
                    except (FileNotFoundError, FileExistsError):
                        previous_name = html_name()
                candidates = {previous_name: previous_sha, **{key: "" for key in candidates if key != previous_name}}
            for filename, previous_sha in candidates.items():
                try:
                    previous = None
                    if previous_sha and previous_sha != current_sha:
                        try:
                            previous = stat_or_none(destination, filename)
                        except ValueError:
                            continue
                        if previous and destination.output_hash(filename) != previous_sha:
                            previous = None
                    sha = destination.publish_html(
                        filename, html, previous_sha256=previous_sha if previous else None,
                        previous_document=previous,
                    )
                    meeting_store.track_watch_file(db, watch_id, stamp, name, kind, filename, sha)
                    break
                except FileExistsError:
                    continue
            else:
                raise FileExistsError("Место для HTML занято другими файлами.")
    return True


def work(db, data_dir, engine, secret, root=None, *, now=None, kind="transcription", check_active=None):
    now = int(time.time()) if now is None else now
    available = """
        FROM watch_files f JOIN watch_rules r ON r.id=f.rule_id
        WHERE r.enabled AND r.kind=? AND f.state IN ('publishing','queued') AND f.retry_at<=?
    """
    if not db.execute("SELECT 1 " + available + " LIMIT 1", (kind, now)).fetchone():
        return False
    with db:
        db.execute("BEGIN IMMEDIATE")
        # A recognised text is written out before the next recording starts, not after the whole backlog.
        item = db.execute("SELECT f.* " + available + " ORDER BY f.state='publishing' DESC,f.updated,f.id LIMIT 1",
                          (kind, now)).fetchone()
        if item is None:
            return False
        if item["state"] == "queued" or kind == "redaction":
            db.execute("UPDATE watch_files SET state='running',lane=?,updated=? WHERE id=?", (LANE, now, item["id"]))
            item = db.execute("SELECT * FROM watch_files WHERE id=?", (item["id"],)).fetchone()
        else:
            # Several processes share the queue: the lease keeps a second one from writing the same TXT.
            db.execute("UPDATE watch_files SET retry_at=?,lane=? WHERE id=?", (now + PUBLISH_LEASE, LANE, item["id"]))
        item = dict(item)
        rule = current_rule(db, item["rule_id"])
    try:
        if item["state"] == "running":
            stage(db, item, rule, data_dir, engine, secret, root, now, check_active)
        else:
            publish(db, item, rule, secret, root, now)
    except watch_storage.SourceChangedError:
        mark_changed(db, item, now)
    except ProcessingError as exc:
        change(db, item, now, state="failed", error=str(exc))
    except sqlite3.OperationalError:
        db.rollback()
        with db:  # give the publication back at once, otherwise it waits for the lease to expire
            db.execute("UPDATE watch_files SET retry_at=0 WHERE id=? AND state='publishing'", (item["id"],))
        raise
    except (OSError, ValueError) as exc:
        LOG.warning("Watch job %s storage error (%s)", item["id"], type(exc).__name__)
        state = "queued" if item["state"] == "running" else "publishing"
        change(db, item, now, state=state, retry_at=now + RETRY_DELAY,
               error="Проверьте доступ к ресурсу и свободное место. Повтор через 30 секунд.")
    except Exception as exc:
        LOG.error("Watch job %s failed (%s)", item["id"], type(exc).__name__)
        change(db, item, now, state="failed", error="Сбой обработки. Проверьте worker и повторите.")
    return True
