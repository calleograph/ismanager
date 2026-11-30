"""Generate meeting documents in a queue independent from speech recognition."""
import fcntl
import logging
import os
from pathlib import Path
import sqlite3
import sys
import time

from . import folder_watch, meeting_store
from .credentials import credential_cipher
from .meeting_protocol import MeetingProtocolError, generate

LOG = logging.getLogger(__name__)


def work(db, secret, root=None):
    with db:
        item = meeting_store.claim(db)
    if item is None:
        return False
    try:
        protocol, meeting_map = item["protocol_html"], item["map_html"]
        if protocol is None:
            config = meeting_store.settings(db)
            key = credential_cipher(secret).decrypt(config["api_key"].encode()).decode() if config["api_key"] else ""
            protocol, meeting_map = generate(item["source"], bool(item["map_enabled"]),
                                             endpoint=config["endpoint"], model=config["model"], api_key=key)
            if item["watch_id"] is not None and not meeting_store.complete(db, item, protocol_html=protocol, map_html=meeting_map):
                return True
        if item["watch_id"] is not None:
            if not folder_watch.publish_meeting(db, item, protocol, meeting_map, secret, root):
                meeting_store.complete(db, item, state="failed", source="", protocol_html=None, map_html=None,
                                       error="Запись или правило папки изменились. Новый документ будет создан после следующей обработки.")
                return True
        meeting_store.complete(db, item, state="done", source="", protocol_html=protocol, map_html=meeting_map)
    except sqlite3.Error:
        raise
    except MeetingProtocolError as exc:
        meeting_store.complete(db, item, state="failed", error=str(exc))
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
            db.execute("UPDATE meeting_outputs SET state='queued',due=0 WHERE state='running'")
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
