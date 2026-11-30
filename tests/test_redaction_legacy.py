import secrets
import sqlite3

from app import create_app
from app.db import get_db


def test_upgrade_purges_old_history_and_disk_spool(tmp_path):
    database = tmp_path / "ismanager.sqlite3"
    original = "legacy synthetic redaction marker"
    spool = tmp_path / "redaction-batch"
    spool.mkdir()
    (spool / "synthetic-source").write_text(original)
    with sqlite3.connect(database) as old:
        old.executescript("""
            CREATE TABLE redactions(id INTEGER PRIMARY KEY, result TEXT NOT NULL);
            CREATE TABLE redaction_requests(record_id INTEGER REFERENCES redactions(id));
            CREATE TABLE redaction_batches(id INTEGER PRIMARY KEY);
            CREATE TABLE redaction_batch_files(id INTEGER PRIMARY KEY, batch_id INTEGER REFERENCES redaction_batches(id));
            CREATE TABLE redaction_batch_receipts(file_id INTEGER REFERENCES redaction_batch_files(id));
        """)
        old.execute("INSERT INTO redactions(result) VALUES(?)", (original,))
        old.execute("INSERT INTO redaction_requests(record_id) VALUES(1)")

    app = create_app(dict(TESTING=True, SECRET_KEY=secrets.token_hex(32), DATA_DIR=tmp_path))
    assert not spool.exists()
    with app.app_context():
        db = get_db()
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        assert not any(name.startswith("redaction") for name in names)
        assert {"users", "transcripts", "llm_settings", "watch_files"} <= names
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert original.encode() not in database.read_bytes()
        wal = database.with_name(database.name + "-wal")
        assert not wal.exists() or original.encode() not in wal.read_bytes()
