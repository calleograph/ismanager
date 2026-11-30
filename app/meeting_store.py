"""SQLite queue for documents produced after recognition."""

SCHEMA = """
    CREATE TABLE IF NOT EXISTS meeting_settings (
        id INTEGER PRIMARY KEY CHECK(id=1),
        map_enabled INTEGER NOT NULL DEFAULT 0,
        endpoint TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        api_key TEXT NOT NULL DEFAULT ''
    );
    INSERT OR IGNORE INTO meeting_settings(id) VALUES(1);
    CREATE TABLE IF NOT EXISTS meeting_outputs (
        id INTEGER PRIMARY KEY,
        transcript_id TEXT UNIQUE REFERENCES transcripts(id) ON DELETE CASCADE,
        watch_id INTEGER UNIQUE REFERENCES watch_files(id) ON DELETE CASCADE,
        stamp TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL,
        map_enabled INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','running','done','failed')),
        due INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        error TEXT NOT NULL DEFAULT '',
        protocol_html TEXT,
        map_html TEXT,
        CHECK((transcript_id IS NULL) != (watch_id IS NULL))
    );
    CREATE INDEX IF NOT EXISTS meeting_queue ON meeting_outputs(due,id) WHERE state='queued';
"""


def settings(db):
    return db.execute("SELECT * FROM meeting_settings WHERE id=1").fetchone()


def enqueue(db, *, transcript_id=None, watch_id=None, stamp="", transcript):
    db.execute("""
        INSERT INTO meeting_outputs(transcript_id,watch_id,stamp,source,map_enabled,due)
        VALUES(?,?,?,?,(SELECT map_enabled FROM meeting_settings WHERE id=1),unixepoch())
        ON CONFLICT(watch_id) DO UPDATE SET stamp=excluded.stamp, source=excluded.source,
            map_enabled=excluded.map_enabled, state='queued', due=excluded.due, attempts=0, error='',
            protocol_html=NULL,map_html=NULL
        WHERE meeting_outputs.stamp!=excluded.stamp
        ON CONFLICT(transcript_id) DO NOTHING
        """, (transcript_id, watch_id, stamp, transcript))


def request(db, transcript_id):
    row = db.execute("SELECT original,body FROM transcripts WHERE id=? AND status='done'", (transcript_id,)).fetchone()
    if row and (source := row["body"] or row["original"]):
        enqueue(db, transcript_id=transcript_id, transcript=source)
        db.execute("""UPDATE meeting_outputs SET state='queued',due=unixepoch(),attempts=0,error=''
                      WHERE transcript_id=? AND state='failed'""", (transcript_id,))


def find(db, transcript_id):
    return db.execute("""SELECT state,error,map_html IS NOT NULL AS has_map
                         FROM meeting_outputs WHERE transcript_id=?""", (transcript_id,)).fetchone()


def download(db, transcript_id, kind):
    if kind not in ("protocol", "map"):
        return None
    row = db.execute(f"SELECT {kind}_html FROM meeting_outputs WHERE transcript_id=? AND state='done'",
                     (transcript_id,)).fetchone()
    return row[0] if row else None


def claim(db):
    queued = "SELECT id FROM meeting_outputs WHERE state='queued' AND due<=unixepoch() ORDER BY due,id LIMIT 1"
    if not db.execute(queued).fetchone():
        return None
    return db.execute(f"""UPDATE meeting_outputs SET state='running',attempts=attempts+1,error=''
                          WHERE id=({queued}) RETURNING *""").fetchone()


def complete(db, item, **fields):
    guard = "id=? AND stamp=? AND state='running'"
    values = ", ".join(f"{name}=?" for name in fields)
    with db:
        return db.execute(f"UPDATE meeting_outputs SET {values} WHERE {guard}",
                          (*fields.values(), item["id"], item["stamp"])).rowcount == 1
