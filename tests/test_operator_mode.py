import hashlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from app import create_app
from test_platform import first_login, token


ROOT = Path(__file__).resolve().parents[1]


def test_running_v04_helper_survives_web_upgrade(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTROL_DIR", str(tmp_path))
    secret = secrets.token_hex(32)
    signature = hashlib.sha256((secret + ":operator").encode()).hexdigest()
    app = create_app(dict(DATA_DIR=tmp_path / "data", SECRET_KEY=secret, TESTING=True))
    client, _ = first_login(app)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(tmp_path / "operator.sock"))
        server.listen(2)
        server.settimeout(5)

        def v04():
            for expected, response in (("ping", b"no\n"), ("check", b"ok\n")):
                connection, _ = server.accept()
                with connection:
                    assert connection.makefile("rb").readline(128).decode().strip() == f"{signature} {expected}"
                    connection.sendall(response)

        with ThreadPoolExecutor(max_workers=1) as pool:
            calls = pool.submit(v04)
            page = client.get("/admin/")
            assert "помощник предыдущей версии" in page.get_data(as_text=True)
            assert 'name="operation"' in page.get_data(as_text=True)
            assert client.post("/admin/maintenance", data={"csrf_token": token(page), "operation": "check"}).status_code == 302
            calls.result()


def test_operator_only_skips_docker_buildx_and_apt(tmp_path):
    target = tmp_path / "instance"
    (target / "scripts").mkdir(parents=True)
    (target / ".env").touch()
    (target / "scripts/install_operator.py").write_text("print('operator only')")
    result = subprocess.run(["bash", str(ROOT / "install.sh"), "--dir", str(target), "--operator"],
                            capture_output=True, text=True, check=True, env={**os.environ, "PATH": "/usr/bin:/bin"})
    assert result.stdout.strip() == "operator only"


def test_operator_cli_and_live_socket_lifecycle(tmp_path, monkeypatch):
    instance = tmp_path / "server"
    shutil.copytree(ROOT / "scripts", instance / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    control = instance / ".runtime/control"
    control.mkdir(parents=True)
    monkeypatch.setenv("CONTROL_DIR", str(control))
    secret = secrets.token_hex(32)
    (instance / ".env").write_text(f"SECRET_KEY={secret}\nCOMPOSE_PROJECT_NAME=sample\n")
    (instance / "VERSION").write_text("1.0.0")
    def git(*args):
        subprocess.run(["git", "-C", str(instance), *args], check=True, capture_output=True)
    git("init", "-b", "main")
    git("add", "VERSION")
    git("-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-m", "fixture")
    git("tag", "v1.0.0")
    git("remote", "add", "origin", str(instance))
    path = instance / "scripts/manage.py"
    checked = subprocess.run([sys.executable, str(path), "check"], text=True, check=True, capture_output=True)
    assert "v1.0.0" in checked.stdout
    # The nightly update never reinstalls or downgrades the installed release.
    automatic = subprocess.run([sys.executable, str(path), "auto-update"], text=True, check=True, capture_output=True)
    assert "актуальная версия 1.0.0" in automatic.stdout
    app = create_app(dict(DATA_DIR=tmp_path / "data", SECRET_KEY=secret, TESTING=True))
    guest = app.test_client()
    assert guest.get("/admin/system-metrics").location == "/login"
    client, _ = first_login(app)
    assert set(client.get("/admin/system-metrics").json) == {"cpu", "cores", "total", "available", "worker"}
    admin = client.get("/admin/")
    assert 'name="operation"' not in admin.get_data(as_text=True)
    assert "python3 scripts/manage.py update" in admin.get_data(as_text=True)
    (control / "operator-disabled").touch()
    assert "отключено при установке" in client.get("/admin/").get_data(as_text=True)
    (control / "operator-disabled").unlink()
    helper = subprocess.Popen([sys.executable, str(instance / "scripts/host_helper.py")], cwd=instance)
    try:
        until = time.monotonic() + 10
        while not (control / "operator.sock").is_socket() and time.monotonic() < until:
            time.sleep(.05)
        assert (control / "operator.sock").is_socket()
        admin = client.get("/admin/")
        assert 'name="operation"' in admin.get_data(as_text=True)
        until = time.monotonic() + 10
        while not (control / "autoupdate-status.json").exists() and time.monotonic() < until:
            time.sleep(.05)
        assert json.loads((control / "autoupdate-status.json").read_text())["enabled"] is True
        assert "Устанавливать новые выпуски автоматически" in admin.get_data(as_text=True)
        bad = client.post("/admin/maintenance/schedule", data={"csrf_token": token(admin), "enabled": "1", "time": "25:00"})
        assert bad.status_code == 302 and not (control / "autoupdate.json").exists()
        client.post("/admin/maintenance/schedule", data={"csrf_token": token(admin), "enabled": "1", "time": "03:30", "timezone": "UTC"})
        assert json.loads((control / "autoupdate.json").read_text()) == {"enabled": True, "time": "03:30", "timezone": "UTC"}
        client.post("/admin/maintenance", data={"csrf_token": token(admin), "operation": "check"})
        until = time.monotonic() + 10
        while time.monotonic() < until:
            state = control / "status.json"
            if state.exists() and "v1.0.0" in json.loads(state.read_text())["message"]:
                break
            time.sleep(.1)
        assert "v1.0.0" in json.loads(state.read_text())["message"]
        (control / "operator-disabled").touch()
        # An explicitly disabled installation also refuses signed commands on the socket.
        with socket.socket(socket.AF_UNIX) as conn:
            conn.connect(str(control / "operator.sock"))
            signed = hashlib.sha256((secret + ":operator").encode()).hexdigest()
            conn.sendall((signed + " check\n").encode())
            assert conn.recv(32) == b"disabled\n"
    finally:
        helper.terminate()
        helper.wait(timeout=10)


def test_nightly_update_waits_for_jobs_and_skips_after_the_window(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "scripts"))
    import host_helper
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(host_helper, "SCHEDULE", tmp_path / "autoupdate.json")
    monkeypatch.setattr(host_helper, "SCHEDULE_STATUS", tmp_path / "status.json")
    monkeypatch.setattr(host_helper, "STATE", tmp_path)
    (tmp_path / "control").mkdir()
    (tmp_path / "control/operator-disabled").touch()
    assert not host_helper.scheduled_update(False) and not (tmp_path / "status.json").exists()
    (tmp_path / "control/operator-disabled").unlink()
    planned = datetime(2026, 12, 16, 1, 0, tzinfo=timezone.utc)
    clock = [planned + timedelta(minutes=5)]
    monkeypatch.setattr(host_helper, "slots", lambda *_: (clock[0], planned, planned + timedelta(days=1)))
    jobs = [2]
    monkeypatch.setattr(host_helper, "active_work", lambda: jobs[0])
    status = lambda: json.loads((tmp_path / "status.json").read_text())

    assert not host_helper.scheduled_update(False)
    assert status()["state"] == "waiting" and "2" in status()["message"]
    assert not host_helper.scheduled_update(True) and "другую команду" in status()["message"]
    jobs[0] = 0
    assert host_helper.scheduled_update(False) and status()["state"] == "running"
    assert not host_helper.scheduled_update(False)         # one attempt per night

    (tmp_path / "status.json").unlink()
    jobs[0] = 1
    assert not host_helper.scheduled_update(False)
    clock[0] = planned + timedelta(hours=2)
    assert not host_helper.scheduled_update(False) and status()["state"] == "skipped"

    (tmp_path / "autoupdate.json").write_text(json.dumps({"enabled": False, "time": "01:00"}))
    (tmp_path / "status.json").unlink()
    clock[0] = planned
    jobs[0] = 0
    assert not host_helper.scheduled_update(False) and status()["enabled"] is False


def test_active_work_counts_jobs_a_restart_would_interrupt(tmp_path, monkeypatch):
    app = create_app(dict(DATA_DIR=tmp_path / "data", SECRET_KEY=secrets.token_hex(32), TESTING=True,
                          REDACTION_TMP_DIR=str(tmp_path / "volatile")))
    runner = app.test_cli_runner()
    assert runner.invoke(args=["active-work"]).output.strip() == "0"
    with app.app_context():
        from app.db import get_db
        db = get_db()
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("INSERT INTO transcripts(id,owner,filename,status) VALUES ('busy',1,'a.wav','running')")
        db.commit()
    assert runner.invoke(args=["active-work"]).output.strip() == "1"
