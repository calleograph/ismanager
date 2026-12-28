#!/usr/bin/env python3
"""Restricted host helper. The web container never has access to the Docker socket."""
import fcntl
import hashlib
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta

from manage import ROOT, STATE, active_work, replace, settings

SCHEDULE = STATE / "control" / "autoupdate.json"
SCHEDULE_STATUS = STATE / "control" / "autoupdate-status.json"
SCHEDULE_REQUEST = re.compile(r"schedule:([01]):([01]\d|2[0-3]):([0-5]\d):([A-Za-z0-9_+/-]{0,64})")
WINDOW = timedelta(hours=2)
STARTED = time.time()
restart = False


def status(text):
    replace(STATE / "control" / "status.json", json.dumps({"message": text}, ensure_ascii=False), 0o644)


def manager_busy():
    """Share the CLI lock so multiple tabs and host commands see the same activity."""
    with (STATE / "operation.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        path = STATE / "control/operation.json"
        try:
            report = json.loads(path.read_text())
        except (OSError, ValueError):
            return False
        if isinstance(report, dict) and report.get("state") == "running":
            report.update(state="error", message="Команда прервана. Проверьте сервисы и журнал помощника на сервере.")
            replace(path, json.dumps(report, ensure_ascii=False), 0o644)
        return False


def schedule():
    """Nightly update settings. Without a saved choice the update runs at 01:00 server time."""
    try:
        cfg = json.loads(SCHEDULE.read_text())
    except (OSError, ValueError):
        cfg = {}
    cfg = cfg if isinstance(cfg, dict) else {}
    hour, minute = (cfg.get("time") if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(cfg.get("time"))) else "01:00").split(":")
    zone, note = None, ""
    if cfg.get("timezone"):
        try:
            from zoneinfo import ZoneInfo
            zone = ZoneInfo(cfg["timezone"])
        except (ImportError, ValueError, OSError):
            note = "Часовой пояс не найден на сервере. Используется время сервера. "
    return cfg.get("enabled", True) is not False, int(hour), int(minute), zone, note


def slots(hour, minute, zone):
    """The latest planned moment that has come and the next one."""
    now = datetime.now(zone) if zone else datetime.now().astimezone()
    today = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    last = today if today <= now else today - timedelta(days=1)
    return now, last, last + timedelta(days=1)


def scheduled_status(update):
    try:
        current = json.loads(SCHEDULE_STATUS.read_text())
    except (OSError, ValueError):
        current = {}
    current = current if isinstance(current, dict) else {}
    if {**current, **update} != current:
        replace(SCHEDULE_STATUS, json.dumps({**current, **update}, ensure_ascii=False), 0o644)
    return current


def scheduled_update(busy):
    """Returns True when the nightly update should start now. Records why it waits or was skipped."""
    if (STATE / "control" / "operator-disabled").exists():
        return False
    enabled, hour, minute, zone, note = schedule()
    now, last, upcoming = slots(hour, minute, zone)
    slot = last.isoformat(timespec="minutes")
    current = scheduled_status({"enabled": enabled, "next": upcoming.isoformat(timespec="minutes")})
    if not enabled or current.get("slot") == slot and current.get("state") in ("running", "done", "error", "skipped"):
        return False
    # timestamps, not wall clock: the window keeps its length on a daylight saving night
    if now.timestamp() - last.timestamp() >= WINDOW.total_seconds():
        if current.get("slot") == slot and current.get("state") == "waiting":
            scheduled_status({"state": "skipped", "time": int(time.time()),
                              "message": "Обновление отложено до следующей ночи: задачи не завершились за два часа."})
        return False
    if busy:
        reason = "Помощник выполняет другую команду."
    else:
        try:
            active = active_work()
            reason = f"Ожидается завершение задач: {active}." if active else ""
        except (OSError, ValueError, subprocess.SubprocessError):
            reason = "Не удалось проверить активные задачи. Проверьте работу веб-сервиса."
    if reason:
        scheduled_status({"slot": slot, "state": "waiting", "time": int(time.time()), "message": note + reason})
        return False
    scheduled_status({"slot": slot, "state": "running", "time": int(time.time()), "message": note + "Выполняется плановое обновление."})
    return True


def scheduled_result():
    try:
        report = json.loads((STATE / "control/operation.json").read_text())
    except (OSError, ValueError):
        report = {}
    done = isinstance(report, dict) and report.get("action") == "auto-update" and report.get("state") == "done"
    message = report.get("message") if isinstance(report, dict) and isinstance(report.get("message"), str) else ""
    scheduled_status({"state": "done" if done else "error", "time": int(time.time()),
                      "message": message or "Плановое обновление не завершено. Подробности в журнале помощника."})


def save_schedule(request):
    enabled, hour, minute, zone = request.groups()
    replace(SCHEDULE, json.dumps({"enabled": enabled == "1", "time": f"{hour}:{minute}", "timezone": zone}), 0o644)
    scheduled_status({"slot": None, "state": None, "message": ""})


def stale():
    return any((ROOT / "scripts" / name).stat().st_mtime > STARTED for name in ("host_helper.py", "manage.py"))


def request_restart(*_):
    global restart
    restart = True


def main():
    if (STATE / "pending.json").exists() or (STATE / "control" / "maintenance").exists():
        subprocess.run([sys.executable, str(ROOT / "scripts/manage.py"), "recover"], cwd=ROOT)
    path = STATE / "control" / "operator.sock"
    path.unlink(missing_ok=True)
    signal.signal(signal.SIGUSR1, request_restart)
    job = kind = None
    tick = 0.0
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        # Write access for the container UID. Requests also require the installation's secret.
        path.chmod(0o666)
        server.listen(5)
        server.settimeout(1)
        while True:
            if job and job.poll() is not None:
                if job.returncode:
                    status("Ошибка операции. Подробности в журнале помощника.")
                else:
                    with (STATE / "operator.log").open("rb") as fd:
                        fd.seek(max(0, fd.seek(0, 2) - 4096))
                        lines = fd.read().decode(errors="replace").splitlines()
                    status(lines[-1][:300] if lines else "Операция завершена.")
                if kind == "auto-update":
                    scheduled_result()
                job = kind = None
            if job is None and (restart or time.monotonic() - tick >= 60 and stale()):
                # Continue with the code of the installed release.
                os.execv(sys.executable, [sys.executable, str(ROOT / "scripts/host_helper.py")])
            if job is None and time.monotonic() - tick >= 60:
                tick = time.monotonic()
                if scheduled_update(manager_busy()):
                    with (STATE / "operator.log").open("wb") as log:
                        job = subprocess.Popen([sys.executable, str(ROOT / "scripts/manage.py"), "auto-update"],
                                               cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
                    kind = "auto-update"
                    status("Выполняется операция: плановое обновление")
            try:
                client, _ = server.accept()
            except TimeoutError:
                continue
            with client:
                client.settimeout(2)
                try:
                    msg = client.makefile("rb").readline(256).decode("ascii").strip().split(" ")
                    token = hashlib.sha256((settings()["SECRET_KEY"] + ":operator").encode()).hexdigest()
                    if len(msg) != 2 or not secrets.compare_digest(msg[0], token):
                        client.sendall(b"no\n")
                        continue
                    if (STATE / "control" / "operator-disabled").exists():
                        client.sendall(b"disabled\n")
                        continue
                    if request := SCHEDULE_REQUEST.fullmatch(msg[1]):
                        save_schedule(request)
                        client.sendall(b"ok\n")
                        continue
                    busy = job is not None or manager_busy()
                    if msg[1] == "ping":
                        client.sendall(b"busy\n" if busy else b"ready\n")
                        continue
                    if busy or msg[1] not in {"backup", "update", "rollback", "check"}:
                        client.sendall(b"no\n")
                        continue
                    with (STATE / "operator.log").open("wb") as log:
                        job = subprocess.Popen([sys.executable, str(ROOT / "scripts/manage.py"), msg[1]],
                                               cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
                    kind = msg[1]
                    status("Выполняется операция: " + msg[1])
                    client.sendall(b"ok\n")
                except (OSError, UnicodeError):
                    continue


if __name__ == "__main__":
    main()
