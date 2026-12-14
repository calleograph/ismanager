"""SQLite queue for documents produced after recognition."""

import hashlib

ANALYSIS_REVISION = 2
_REJECTED_DRAFT_010 = (
    "Модель не подтвердила содержание протокола по стенограмме. Повторите обработку или выберите другую модель."
)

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
        analysis_revision INTEGER NOT NULL DEFAULT 0,
        watch_output_name TEXT NOT NULL DEFAULT '',
        protocol_file TEXT NOT NULL DEFAULT '',
        protocol_sha TEXT NOT NULL DEFAULT '',
        map_file TEXT NOT NULL DEFAULT '',
        map_sha TEXT NOT NULL DEFAULT '',
        CHECK((transcript_id IS NULL) != (watch_id IS NULL))
    );
    CREATE INDEX IF NOT EXISTS meeting_queue ON meeting_outputs(due,id) WHERE state='queued';
"""


def migrate(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(meeting_outputs)")}
        for name, definition in (
            ("analysis_revision", "INTEGER NOT NULL DEFAULT 0"),
            ("watch_output_name", "TEXT NOT NULL DEFAULT ''"),
            ("protocol_file", "TEXT NOT NULL DEFAULT ''"),
            ("protocol_sha", "TEXT NOT NULL DEFAULT ''"),
            ("map_file", "TEXT NOT NULL DEFAULT ''"),
            ("map_sha", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in columns:
                db.execute(f"ALTER TABLE meeting_outputs ADD COLUMN {name} {definition}")
        # The previous release stopped on this error before it could publish a protocol.
        db.execute("""
            UPDATE meeting_outputs SET state='queued',due=unixepoch(),attempts=0,error='',
                protocol_html=NULL,map_html=NULL
            WHERE state='failed' AND error=? AND source!='' AND (
                transcript_id IN (SELECT id FROM transcripts WHERE status='done') OR EXISTS (
                    SELECT 1 FROM watch_files f JOIN watch_rules r ON r.id=f.rule_id
                    WHERE f.id=meeting_outputs.watch_id AND f.stamp=meeting_outputs.stamp
                        AND f.state='done' AND f.result_stamp=f.stamp AND r.enabled=1 AND r.kind='transcription'
                )
            )
            """, (_REJECTED_DRAFT_010,))


def settings(db):
    return db.execute("SELECT * FROM meeting_settings WHERE id=1").fetchone()


def enqueue(db, *, transcript_id=None, watch_id=None, stamp="", transcript):
    db.execute("""
        INSERT INTO meeting_outputs(transcript_id,watch_id,stamp,source,map_enabled,due)
        VALUES(?,?,?,?,(SELECT map_enabled FROM meeting_settings WHERE id=1),unixepoch())
        ON CONFLICT(watch_id) DO UPDATE SET stamp=excluded.stamp, source=excluded.source,
            map_enabled=excluded.map_enabled, state='queued', due=excluded.due, attempts=0, error='',
            protocol_html=NULL,map_html=NULL,analysis_revision=0
        WHERE meeting_outputs.stamp!=excluded.stamp
        ON CONFLICT(transcript_id) DO NOTHING
        """, (transcript_id, watch_id, stamp, transcript))


def request_watch(db, rule_id, watch_id):
    row = db.execute("""
        SELECT f.stamp,f.timed_text,f.output_name FROM watch_files f JOIN watch_rules r ON r.id=f.rule_id
        WHERE f.id=? AND f.rule_id=? AND r.enabled=1 AND r.kind='transcription'
            AND f.state='done' AND f.stamp=f.result_stamp AND f.timed_text!=''
        """, (watch_id, rule_id)).fetchone()
    if row is None:
        return False
    queued = db.execute("""
        INSERT INTO meeting_outputs(watch_id,stamp,source,map_enabled,due)
        VALUES(?,?,?,(SELECT map_enabled FROM meeting_settings WHERE id=1),unixepoch())
        ON CONFLICT(watch_id) DO UPDATE SET
            source=excluded.source, state='queued', due=excluded.due, attempts=0, error='',
            map_enabled=CASE WHEN analysis_revision=? AND protocol_html IS NOT NULL
                THEN meeting_outputs.map_enabled ELSE excluded.map_enabled END
        WHERE meeting_outputs.stamp=excluded.stamp
            AND (state='failed' OR (state='done' AND analysis_revision<?))
        """, (watch_id, row["stamp"], row["timed_text"], ANALYSIS_REVISION, ANALYSIS_REVISION)).rowcount == 1
    if queued:
        previous = db.execute("""
            SELECT protocol_html,map_html FROM meeting_outputs WHERE watch_id=?
                AND analysis_revision=0 AND watch_output_name='' AND protocol_html IS NOT NULL
            """, (watch_id,)).fetchone()
        if previous:
            # These releases kept the HTML bytes but did not record its path.
            hashes = [hashlib.sha256(html.encode("utf-8")).hexdigest() if html is not None else "" for html in previous]
            db.execute("UPDATE meeting_outputs SET watch_output_name=?,protocol_sha=?,map_sha=? WHERE watch_id=?",
                       (row["output_name"], *hashes, watch_id))
    return queued


def restore_watch(db, watch_id, stamp):
    with db:
        db.execute("""
            UPDATE meeting_outputs SET state='queued',due=unixepoch(),attempts=0,error=''
            WHERE watch_id=? AND stamp=? AND state='done' AND analysis_revision=?
            """, (watch_id, stamp, ANALYSIS_REVISION))


def track_watch_file(db, watch_id, stamp, output_name, kind, filename, sha):
    other = "map" if kind == "protocol" else "protocol"
    with db:
        db.execute(f"""
            UPDATE meeting_outputs SET {kind}_file=?,{kind}_sha=?,watch_output_name=?,
                {other}_file=CASE WHEN watch_output_name=? THEN {other}_file ELSE '' END,
                {other}_sha=CASE WHEN watch_output_name=? THEN {other}_sha ELSE '' END
            WHERE watch_id=? AND stamp=? AND state IN ('queued','running')
            """, (filename, sha, output_name, output_name, output_name, watch_id, stamp))


def request(db, transcript_id, *, regenerate=False):
    # Snapshot text and revision together. An empty stamp denotes the initial timed ASR text.
    db.execute("""
        INSERT INTO meeting_outputs(transcript_id,stamp,source,map_enabled,due)
        SELECT id,coalesce(nullif(revision,0),''),coalesce(nullif(body,''),original),
               (SELECT map_enabled FROM meeting_settings WHERE id=1),unixepoch()
        FROM transcripts WHERE id=? AND status='done' AND (body!='' OR original!='')
        ON CONFLICT(transcript_id) DO UPDATE SET
            source=CASE WHEN state='failed' AND stamp=excluded.stamp AND source!=''
                        THEN source ELSE excluded.source END,
            stamp=excluded.stamp, map_enabled=excluded.map_enabled,
            state='queued',due=excluded.due,attempts=0,error='',analysis_revision=0
        WHERE state='failed' OR (? AND state='done' AND (analysis_revision<? OR stamp!=excluded.stamp))
        """, (transcript_id, regenerate, ANALYSIS_REVISION))


def find(db, transcript_id):
    return db.execute("""SELECT m.state,m.error,m.map_html IS NOT NULL AS has_map,
                                m.protocol_html IS NOT NULL AS has_protocol,
                                m.state='done' AND m.analysis_revision<? AS legacy,
                                CAST(m.stamp AS INTEGER)!=t.revision AS edited
                         FROM meeting_outputs m JOIN transcripts t ON t.id=m.transcript_id
                         WHERE m.transcript_id=?""", (ANALYSIS_REVISION, transcript_id)).fetchone()


def download(db, transcript_id, kind):
    if kind not in ("protocol", "map"):
        return None
    # A failed rebuild keeps the previous protocol available.
    row = db.execute(f"SELECT {kind}_html FROM meeting_outputs WHERE transcript_id=? AND state IN ('done','failed')",
                     (transcript_id,)).fetchone()
    return row[0] if row else None


def claim(db):
    queued = """
        SELECT m.id FROM meeting_outputs m WHERE m.state='queued' AND m.due<=unixepoch()
        AND (m.transcript_id IS NOT NULL OR EXISTS (
            SELECT 1 FROM watch_files f JOIN watch_rules r ON r.id=f.rule_id
            WHERE f.id=m.watch_id AND f.stamp=m.stamp AND f.result_stamp=m.stamp
                AND f.state='done' AND r.enabled=1 AND r.kind='transcription'
        )) ORDER BY m.due,m.id LIMIT 1
    """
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
