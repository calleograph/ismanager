"""Generate meeting documents in a queue independent from speech recognition."""
import fcntl
import logging
import os
from pathlib import Path
import sqlite3
import sys
import time

from cryptography.fernet import InvalidToken

from . import folder_watch, llm_catalog, meeting_store
from .llm_client import LlmError, complete
from .meeting_protocol import TASK_NAMES, MeetingProtocolError, generate

LOG = logging.getLogger(__name__)
RETRYABLE_LLM_ERRORS = {"transport", "timeout", "rate_limited", "http_500", "http_502", "http_503", "http_504"}


def meeting_documents(db, item, secret):
    config = llm_catalog.settings(db)
    include_map = bool(item["map_enabled"])
    profiles, warnings = {}, []
    for task in TASK_NAMES:
        if task == "map" and not include_map or task == "summary" and config["summary"] == "off":
            continue
        try:
            profile = llm_catalog.resolve(db, secret=secret, task=task)
        except (InvalidToken, ValueError):
            if task == "protocol":
                raise MeetingProtocolError(f"Проверьте настройку модели для задачи «{TASK_NAMES[task]}».") from None
            warnings.append(f"Модель для задачи «{TASK_NAMES[task]}» недоступна. Использовано назначение протокола.")
            continue
        if profile is not None:
            profiles[task] = profile

    def request(profile, purpose, system, user, schema, deadline, max_tokens):
        started = time.monotonic()
        try:
            response = complete(profile, system, user, purpose=purpose, schema=schema, max_tokens=max_tokens,
                                ca_pem=profile.get("ca_pem", ""), deadline=deadline)
        except LlmError as exc:
            llm_catalog.record_event(db, profile["id"], purpose, ok=False, error=exc.code,
                                     latency_ms=round((time.monotonic() - started) * 1000))
            raise
        llm_catalog.record_event(db, profile["id"], purpose, ok=True,
                                 latency_ms=response.elapsed_ms, input_tokens=response.input_tokens,
                                 output_tokens=response.output_tokens)
        return response.text

    return generate(item["source"], include_map, include_summary=config["summary"] != "off",
                    profiles=profiles, request=request,
                    instruction=config["instruction"] if config["mode"] == "instruction" else "",
                    job_limit=config["job_limit_s"], warnings=warnings)


def work(db, secret, root=None):
    with db:
        item = meeting_store.claim(db)
    if item is None:
        return False
    try:
        protocol, meeting_map = item["protocol_html"], item["map_html"]
        if protocol is None or item["analysis_revision"] != meeting_store.ANALYSIS_REVISION:
            protocol, meeting_map = meeting_documents(db, item, secret)
            if item["watch_id"] is not None and not meeting_store.complete(
                    db, item, protocol_html=protocol, map_html=meeting_map,
                    analysis_revision=meeting_store.ANALYSIS_REVISION):
                return True
        if item["watch_id"] is not None:
            if not folder_watch.publish_meeting(db, item, protocol, meeting_map, secret, root):
                # The administrator can pause the rule while the model is responding.
                if db.execute("""SELECT 1 FROM watch_files f JOIN watch_rules r ON r.id=f.rule_id
                                 WHERE f.id=? AND f.stamp=? AND r.enabled=0""",
                              (item["watch_id"], item["stamp"])).fetchone():
                    meeting_store.complete(db, item, state="queued", attempts=0)
                    return True
                meeting_store.complete(db, item, state="failed", source="", protocol_html=None, map_html=None,
                                       error="Запись или правило папки изменились. Новый документ будет создан после следующей обработки.")
                return True
        meeting_store.complete(db, item, state="done", source="", protocol_html=protocol, map_html=meeting_map,
                               analysis_revision=meeting_store.ANALYSIS_REVISION)
    except sqlite3.Error:
        raise
    except MeetingProtocolError as exc:
        meeting_store.complete(db, item, state="failed", error=str(exc))
    except LlmError as exc:
        retry = item["watch_id"] is not None and item["attempts"] < 3 and exc.code in RETRYABLE_LLM_ERRORS
        meeting_store.complete(db, item, state="queued" if retry else "failed", due=int(time.time()) + 30,
                               error=str(exc))
    except FileExistsError:
        meeting_store.complete(db, item, state="failed",
                               error="Имя HTML уже занято. Освободите имя выходного файла или измените папку результата.")
    except OSError:
        retry = item["watch_id"] is not None and item["attempts"] < 4
        meeting_store.complete(db, item, state="queued" if retry else "failed", due=int(time.time())+30,
                               error="Не удалось записать HTML. Проверьте доступ к папке и свободное место.")
    except Exception as exc:
        LOG.error("Meeting output %d failed (%s)", item["id"], type(exc).__name__)
        meeting_store.complete(db, item, state="failed",
                               error="Не удалось сформировать протокол. Повторите обработку или обратитесь к администратору.")
    return True


def main():
    data = Path(os.getenv("DATA_DIR", "/data"))
    path = data / "meeting-worker.lock"
    if sys.argv[1:] == ["health"]:
        try:
            with path.open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        except OSError:
            pass
        return 1
    if sys.argv[1:]:
        return 2
    logging.basicConfig(level=logging.INFO)
    secret = os.environ["SECRET_KEY"]
    with path.open("a+b") as lock, folder_watch.connect(os.getenv("DATABASE") or data / "ismanager.sqlite3") as db:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with db:
            # attempts grows with every claim: a job that keeps killing the process ends up failed
            db.execute("""UPDATE meeting_outputs SET state=CASE WHEN attempts<4 THEN 'queued' ELSE 'failed' END,
                          error=CASE WHEN attempts<4 THEN error ELSE 'Формирование повторно прервалось. Проверьте журнал сервиса и повторите.' END,
                          due=0 WHERE state='running'""")
        while True:
            try:
                if not work(db, secret):
                    time.sleep(1)
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", 0) & 255 not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                db.rollback()
                with db:
                    db.execute("UPDATE meeting_outputs SET state='queued',due=0 WHERE state='running'")
                time.sleep(2)


if __name__ == "__main__":
    sys.exit(main())
