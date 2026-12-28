import json
import sqlite3
import subprocess
import sys
import tarfile
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from scripts import manage


def test_interrupted_release_restores_earlier_checkout(tmp_path, monkeypatch):
    monkeypatch.setattr(manage, "STATE", tmp_path)
    previous = "1" * 40
    pending = tmp_path / "pending.json"
    pending.write_text(json.dumps({"old": previous, "new": "2"*40, "starting": True, "snapshot": "before.tar"}))
    git = Mock(return_value="2"*40)
    start = Mock()
    restore = Mock(return_value=nullcontext({"DATA_VOLUME": "restored"}))
    save = Mock()
    monkeypatch.setattr(manage, "git", git)
    monkeypatch.setattr(manage, "compose", Mock())
    monkeypatch.setattr(manage, "start", start)
    monkeypatch.setattr(manage, "restore_archive", restore)
    monkeypatch.setattr(manage, "save_config", save)
    manage.recover_version()
    git.assert_any_call("switch", "--detach", previous)
    restore.assert_called_once_with(tmp_path / "backups/before.tar")
    save.assert_called_once_with({"DATA_VOLUME": "restored"})
    start.assert_called_once()
    assert not pending.exists()


def test_marker_blocks_writes_during_update(tmp_path, monkeypatch):
    from app import create_app
    import secrets
    app = create_app(dict(DATA_DIR=tmp_path, SECRET_KEY=secrets.token_hex(32), TESTING=True))
    monkeypatch.setenv("CONTROL_DIR", str(tmp_path))
    (tmp_path / "maintenance").touch()
    client = app.test_client()
    assert client.get("/healthz").status_code == 200
    assert client.get("/login").status_code == 503
    assert client.post("/passwords/generate").status_code == 503


def test_backup_stream_is_forwarded(tmp_path):
    from scripts.manage import run
    output = tmp_path / "stream"
    with output.open("wb") as fd:
        run(sys.executable, "-c", "import sys;sys.stdout.buffer.write(b'archive')", stdout=fd)
    assert output.read_bytes() == b"archive"


def test_partial_stop_restarts_services_without_backing_up(monkeypatch):
    start, backup = Mock(), Mock()
    monkeypatch.setattr(manage, "start", start)
    monkeypatch.setattr(manage, "backup", backup)
    monkeypatch.setattr(manage, "compose", Mock(side_effect=OSError("stop failed")))
    with pytest.raises(OSError, match="stop failed"):
        manage.operate("backup")
    backup.assert_not_called()
    start.assert_called_once()


def test_unwritable_progress_does_not_block_restart(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(manage, "STATE", tmp_path)
    monkeypatch.setattr(manage, "operation", {"events": []})
    monkeypatch.setattr(manage, "settings", lambda: {"APP_REVISION": "test"})
    monkeypatch.setattr(manage, "revision", lambda: "test")
    compose = Mock()
    monkeypatch.setattr(manage, "compose", compose)
    report = tmp_path / "control/operation.json"
    report.mkdir(parents=True)
    manage.start()
    assert compose.call_args.args[0] == "up"
    assert "Не удалось записать ход операции" in capsys.readouterr().err
    assert list(report.parent.iterdir()) == [report]


@pytest.mark.parametrize("damage", ["crc", "startup", None])
def test_restore_validates_before_downtime_and_reverts_failed_start(tmp_path, monkeypatch, damage):
    monkeypatch.setattr(manage, "STATE", tmp_path)
    monkeypatch.setattr(manage, "ENV", tmp_path / ".env")
    old = {"COMPOSE_PROJECT_NAME": "test", "DATA_VOLUME": "current", "SECRET_KEY": "a" * 64}
    control = tmp_path / "control"
    control.mkdir()
    marker = control / "maintenance"
    stage = tmp_path / "volume"
    stage.mkdir()
    source = tmp_path / "ismanager.sqlite3"
    with sqlite3.connect(source) as db:
        db.executescript("""
            CREATE TABLE users(identity TEXT);
            INSERT INTO users VALUES ('local:admin');
            CREATE TABLE sessions(token TEXT);
            INSERT INTO sessions VALUES ('sample');
        """)

    def write_tar(*args, stdout):
        with tarfile.open(fileobj=stdout, mode="w:gz") as payload:
            payload.add(source, arcname=source.name)
        if damage == "crc":
            stdout.seek(-8, 2)
            with open(stdout.name, "rb") as original:
                original.seek(-8, 2)
                stdout.write(bytes([original.read(1)[0] ^ 1]))

    monkeypatch.setattr(manage, "compose", write_tar)
    monkeypatch.setattr(manage, "git", lambda *_: "test")
    manage.save_config({**old, "SECRET_KEY": "b" * 64})
    archive = manage.backup()
    manage.save_config(old)

    def docker(*args, **kwargs):
        if args[:2] == ("docker", "run"):
            assert not marker.exists() and manage.settings() == old
            subprocess.run([sys.executable, *args[-3:]], cwd=stage, stdin=kwargs["stdin"],
                           capture_output=True, check=True)

    run = Mock(side_effect=docker)
    compose, backup, start = Mock(), Mock(), Mock()
    monkeypatch.setattr(manage, "run", run)
    monkeypatch.setattr(manage, "image", lambda _: "test-web")
    monkeypatch.setattr(manage, "compose", compose)
    monkeypatch.setattr(manage, "backup", backup)
    monkeypatch.setattr(manage, "start", start)
    monkeypatch.setattr(sys, "argv", ["manage", "restore", str(archive)])
    if damage == "crc":
        with pytest.raises(ValueError, match="проверить резервную копию") as error:
            manage.main()
        assert b"CRC check failed" in error.value.__cause__.stderr
        compose.assert_not_called()
        backup.assert_not_called()
        start.assert_not_called()
    elif damage == "startup":
        start.side_effect = [OSError("startup failed"), None]
        with pytest.raises(OSError, match="startup failed"):
            manage.main()
        assert start.call_count == 2
    else:
        manage.main()
        compose.assert_called_once_with("stop")
        backup.assert_called_once()
        start.assert_called_once()
        assert manage.settings()["DATA_VOLUME"].startswith("test_restore_")
        assert manage.settings()["SECRET_KEY"] == "b" * 64
        with sqlite3.connect(stage / source.name) as restored:
            assert restored.execute("SELECT COUNT(*) FROM sessions").fetchone() == (0,)
    assert not marker.exists()
    if damage:
        assert manage.settings() == old
        assert run.call_args.args[:3] == ("docker", "volume", "rm")


def test_rollback_from_http_to_tls_only_release_keeps_running_instance(monkeypatch):
    monkeypatch.setattr(manage, "git", Mock(side_effect=["", "current", "previous", ""]))
    monkeypatch.setattr(manage, "settings", lambda: {"ACCESS_MODE": "http"})
    compose = Mock()
    monkeypatch.setattr(manage, "compose", compose)
    with pytest.raises(ValueError, match="--access https"):
        manage.change_version("v0.1.3", rollback=True)
    compose.assert_not_called()


def test_startup_reports_changed_model_download_progress(monkeypatch, capsys):
    event = Mock()
    event.wait.side_effect = [False, False, False, True]
    readings = [(2, "Старая запись"), (9, "Загружается GigaAM · 16 МиБ"), (12, "Загружается GigaAM · 16 МиБ")]
    monkeypatch.setattr(manage, "compose", Mock(side_effect=[json.dumps(dict(time=t,label=label)) for t,label in readings]))
    manage.report_model_preparation(event, started=5)
    assert capsys.readouterr().out.splitlines() == ["Загружается GigaAM · 16 МиБ"]


def test_failed_staged_build_never_stops_live_release(tmp_path, monkeypatch):
    monkeypatch.setattr(manage, "STATE", tmp_path)
    git = Mock(side_effect=["", "old", "new", "aabbcc", "", ""])
    monkeypatch.setattr(manage, "git", git)
    monkeypatch.setattr(manage, "build", Mock(side_effect=OSError("build unavailable")))
    stop = Mock()
    monkeypatch.setattr(manage, "compose", stop)
    with pytest.raises(ValueError, match="Прежняя версия продолжает работу"):
        manage.change_version("v1.0.0")
    stop.assert_not_called()
    assert not any(call.args[:1] == ("switch",) for call in git.call_args_list)
    assert not (tmp_path / "pending.json").exists() and not (tmp_path / "control/maintenance").exists()


def test_progress_requires_admin_through_maintenance(tmp_path, monkeypatch):
    import secrets
    from app import create_app
    from test_platform import first_login

    app = create_app(dict(DATA_DIR=tmp_path / "data", SECRET_KEY=secrets.token_hex(32), TESTING=True))
    monkeypatch.setenv("CONTROL_DIR", str(tmp_path))
    client, _ = first_login(app)
    (tmp_path / "maintenance").touch()
    (tmp_path / "operation.json").write_text(json.dumps(dict(id="one", state="running", message="Сборка образа", events=[])))
    route = "/admin/maintenance/status"
    assert app.test_client().get(route).location == "/login"
    assert client.get(route).json["report"]["message"] == "Сборка образа"
    response = client.get("/admin/")
    assert response.status_code == 503 and 'http-equiv="refresh"' not in response.get_data(as_text=True)
    assert client.post("/admin/maintenance", data={"operation":"check"}).status_code == 503


def test_build_uses_staged_files_and_target_tags(tmp_path, monkeypatch):
    run = Mock()
    monkeypatch.setattr(manage, "run", run)
    monkeypatch.setattr(manage, "settings", lambda: {"COMPOSE_PROJECT_NAME":"fixture","TORCH_INDEX_URL":"https://example.invalid/torch"})
    monkeypatch.setattr(manage.subprocess, "run", Mock(return_value=Mock(returncode=0)))
    manage.build(tmp_path, "1234")
    assert len(run.call_args_list) == 2
    for call, service, file in zip(run.call_args_list, ["worker","web"], ["Dockerfile.worker","Dockerfile"]):
        assert call.args[-5:] == ("-f", str(tmp_path / file), "-t", "fixture-" + service + ":1234", str(tmp_path))


def test_nightly_update_skips_a_release_that_failed_or_was_rolled_back(tmp_path, monkeypatch):
    monkeypatch.setattr(manage, "STATE", tmp_path)
    monkeypatch.setattr(manage, "ROOT", tmp_path)
    (tmp_path / "VERSION").write_text("1.0.0")
    monkeypatch.setattr(manage, "latest", lambda: "v1.1.0")
    change = Mock(return_value="ok")
    monkeypatch.setattr(manage, "change_version", change)
    assert manage.operate("auto-update") == "ok"
    change.assert_called_once_with("v1.1.0", hold="v1.1.0")
    (tmp_path / "held-release").write_text("v1.1.0")
    assert "пропускает" in manage.operate("auto-update") and change.call_count == 1
    manage.operate("update")
    assert not (tmp_path / "held-release").exists()
    (tmp_path / "previous").write_text("abc")
    manage.operate("rollback")
    assert (tmp_path / "held-release").read_text() == "v1.0.0"
