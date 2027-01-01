"""Share of the processor that speech recognition may use, by time of day.

The limit binds only the processes of watched folders, and they exist only while there is a folder queue. An upload
from the site has its own process in the worker, is never limited by the schedule, and folders make room for it.
"""
import contextlib
import os
import re
import time
from functools import cache

from . import telemetry

SCHEMA = """CREATE TABLE IF NOT EXISTS asr_schedule (
    id INTEGER PRIMARY KEY CHECK(id=1), day_share INTEGER NOT NULL DEFAULT 50,
    night_share INTEGER NOT NULL DEFAULT 90, day_from TEXT NOT NULL DEFAULT '07:00',
    night_from TEXT NOT NULL DEFAULT '20:00');
INSERT OR IGNORE INTO asr_schedule(id) VALUES (1);
"""
THREADS_PER_LANE = 4  # usual threads of an upload; one recording gains little beyond this
# Measured on 21 cores: 21 processes with one thread recognise 1.5 times faster than 8 with four.
MAX_LANES = 32  # they all write to one SQLite database
LANE_MEMORY_MIB = 2000  # model, activations and ffmpeg of one process; the measured peak is 1600
CLOCK = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


def settings(db):
    return db.execute("SELECT * FROM asr_schedule WHERE id=1").fetchone()


def is_night(row, clock=None):
    clock = clock or time.strftime("%H:%M")
    start, end = row["night_from"], row["day_from"]
    return start <= clock < end if start < end else clock >= start or clock < end


def core_budget(row, cores, clock=None):
    share = row["night_share"] if is_night(row, clock) else row["day_share"]
    return max(1, int(cores * share / 100))


def lanes_for(budget, total_mib, device="cpu"):
    """How many recordings to recognise at once: one per core of the share, leaving at least half of the memory alone."""
    if device != "cpu":
        return 1
    memory = (total_mib or 0) // 2 // LANE_MEMORY_MIB
    return max(1, min(MAX_LANES, budget, memory or 1))


@cache
def processors():
    """Read once, before pin() narrows what this process sees."""
    return tuple(sorted(os.sched_getaffinity(0)))


@cache
def cores():
    processors()
    return telemetry.cpu_cores(telemetry.cgroup_directory())


def folder_budget(db):
    """Cores left to folders: their share, less what a running upload takes."""
    budget = core_budget(settings(db), cores())
    if db.execute("SELECT 1 FROM transcripts WHERE status='running' LIMIT 1").fetchone():
        budget -= THREADS_PER_LANE
    return max(1, budget)


def memory_for_another():
    """Checked before one more process starts: other services may have taken the memory since the limit was counted."""
    return telemetry.meminfo().get("MemAvailable", 2 * LANE_MEMORY_MIB) >= 2 * LANE_MEMORY_MIB


def pin(db):
    """The hard ceiling of a folder process: its threads run only on the processors of the current share."""
    chosen = processors()[:folder_budget(db)]
    for task in os.listdir("/proc/self/task"):
        with contextlib.suppress(OSError):  # the thread may have just ended
            os.sched_setaffinity(int(task), chosen)


def lane_limit(db):
    return lanes_for(core_budget(settings(db), cores()), telemetry.meminfo().get("MemTotal"),
                     os.getenv("ASR_DEVICE", "cpu"))


def pending_files(db):
    return db.execute("""SELECT COUNT(*) FROM watch_files f JOIN watch_rules r ON r.id=f.rule_id
        WHERE r.enabled AND r.kind='transcription' AND (f.state IN ('queued','running')
            OR (f.state='publishing' AND f.retry_at<=unixepoch()))""").fetchone()[0]


def wanted_lanes(db):
    return min(lane_limit(db), pending_files(db))


def unpublished(db):
    """Recognised texts that still have to be written out. A surplus process does that before it stops."""
    return db.execute("""SELECT 1 FROM watch_files f JOIN watch_rules r ON r.id=f.rule_id
        WHERE r.enabled AND r.kind='transcription' AND f.state='publishing' AND f.retry_at=0 LIMIT 1""").fetchone() is not None


def _capped(threads):
    configured = os.getenv("ASR_THREADS", "")
    if configured.isdecimal() and int(configured):
        threads = min(threads, int(configured))
    return max(1, threads)


def lane_threads(db):
    running = db.execute("""SELECT COUNT(*) FROM watch_files f JOIN watch_rules r ON r.id=f.rule_id
        WHERE r.kind='transcription' AND f.state='running'""").fetchone()[0]
    # A thread is busy about 5/8 of the time, so ask for more threads than the cores to be filled. pin() keeps
    # the ceiling, including files started at night that are finished within the day share.
    return _capped(min(2 * THREADS_PER_LANE, int(folder_budget(db) * 1.6 / max(1, running))))


def save(db, form):
    try:
        day, night = int(form.get("day_share", "")), int(form.get("night_share", ""))
    except ValueError:
        raise ValueError("Укажите долю процессора целым числом процентов.") from None
    if not (10 <= day <= 95 and 10 <= night <= 95):
        raise ValueError("Доля процессора задаётся от 10 до 95 процентов: часть сервера остаётся сайту.")
    day_from, night_from = form.get("day_from", ""), form.get("night_from", "")
    if not (CLOCK.fullmatch(day_from) and CLOCK.fullmatch(night_from)) or day_from == night_from:
        raise ValueError("Укажите разные часы начала дневного и ночного режима.")
    db.execute("UPDATE asr_schedule SET day_share=?,night_share=?,day_from=?,night_from=? WHERE id=1",
               (day, night, day_from, night_from))
