"""Remove web redaction history used by earlier releases."""

import shutil
from pathlib import Path


_TABLES = ("redaction_batch_receipts", "redaction_batch_files", "redaction_batches",
           "redaction_requests", "redactions")


def purge(db, data_dir):
    present = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    tables = [table for table in _TABLES if table in present]
    watched = db.execute("""
        SELECT 1 FROM watch_files f JOIN watch_rules r ON r.id=f.rule_id
        WHERE r.kind='redaction' AND f.timed_text<>'' LIMIT 1
    """).fetchone()
    if tables or watched:
        db.execute("PRAGMA secure_delete=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            for table in tables:
                db.execute(f"DROP TABLE {table}")
            if watched:
                db.execute("""
                    UPDATE watch_files SET timed_text=''
                    WHERE timed_text<>'' AND rule_id IN (SELECT id FROM watch_rules WHERE kind='redaction')
                """)
        db.execute("VACUUM")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    spool = Path(data_dir) / "redaction-batch"
    if spool.is_symlink():
        spool.unlink()
    elif spool.exists():
        shutil.rmtree(spool)
