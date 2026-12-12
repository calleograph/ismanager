from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import io
import os
from pathlib import Path
import re
import secrets
from threading import Barrier, Event
import zipfile

import pytest

from app import create_app, redaction, redaction_batch as jobs
from test_platform import first_login, token


@pytest.fixture
def setup(tmp_path):
    persistent, temporary = tmp_path / "data", tmp_path / "ram"
    app = create_app(dict(TESTING=True, SECRET_KEY=secrets.token_hex(32), DATA_DIR=str(persistent),
                          REDACTION_TMP_DIR=str(temporary)))
    owner, _ = first_login(app)
    return app,owner,app.test_client(),temporary


def create(client):
    form = client.get("/redaction/")
    csrf = token(form)
    nonce = re.search(rb'id="redaction-form".*?name="nonce" value="([a-f0-9]+)"',form.data,re.S)[1].decode()
    fields = dict(csrf_token=csrf,nonce=nonce)
    headers = {"Accept": "application/json"}
    ticket = client.post("/redaction/batches",data=fields,headers=headers).json
    assert client.post("/redaction/batches",data=fields,headers=headers).json == ticket
    assert ticket["keepalive"] == ticket["url"] + "/keepalive"
    assert ticket["cancel"] == ticket["url"] + "/delete"
    return ticket["url"],csrf


def upload(client, where, csrf, content, *, key=None, ext="txt"):
    return client.post(where+"/files?ext="+ext, data=content,content_type="application/octet-stream",
                       headers={"X-CSRF-Token":csrf,"X-Upload-Key":key or secrets.token_hex(16)})


def test_idle_worker_uses_only_reads(setup):
    _, _, _, directory = setup
    with closing(jobs.connect_temp(directory)) as db:
        statements = []
        db.set_trace_callback(statements.append)
        assert not jobs.work(db,directory)
        assert statements and all(statement.startswith("SELECT") for statement in statements)


def test_native_batch_form_needs_a_file_and_accepts_the_first_document(setup):
    _, client, _, directory = setup
    csrf = token(client.get("/redaction/"))
    fields = dict(nonce=secrets.token_hex(16), csrf_token=csrf)
    missing = client.post("/redaction/batches", data={**fields, "file": (io.BytesIO(), "")})
    assert missing.status_code == 422
    body = missing.get_data(as_text=True)
    assert redaction.INPUT_HINTS["empty"] in body and 'aria-invalid="true" autofocus' in body
    with closing(jobs.connect_temp(directory)) as db:
        assert db.execute("SELECT count(*) FROM redaction_batches").fetchone()[0] == 0
    response = client.post("/redaction/batches", data={**fields, "file": (io.BytesIO(b"sample"), "sample.txt")})
    assert response.status_code == 303
    batch = response.location
    missing = client.post(batch + "/files", data=fields, content_type="multipart/form-data")
    assert missing.status_code == 422 and jobs.ADD_EMPTY in missing.get_data(as_text=True)
    assert "Всего 1" in client.get(batch).get_data(as_text=True)


@pytest.mark.parametrize(("code", "expected"), [("verification_timeout", "timeout"),
                                                 ("record_size", "large_text"),
                                                 ("verification_failed", "verification")])
def test_batch_explains_failure_without_disclosing_input(code, expected):
    assert jobs.failure(jobs.PrivacyError(code, "sensitive document content")) == expected
    assert "Уберите" not in jobs.ERRORS["verification"]


def test_batch_routes_results_errors_and_one_time_transfer(setup,monkeypatch,caplog):
    app,alice,bob,directory = setup
    where,csrf = create(alice)
    assert bob.get(where).status_code == bob.get(where+"/archive.zip").status_code == 404
    assert upload(bob,where,token(bob.get("/redaction/")),b"other").status_code == 404
    assert upload(alice,where,"bogus",b"denied").status_code == 400
    for body in (b"private original",b"invalid private input",b"another private original"):
        assert upload(alice,where,csrf,body).status_code == 200
    bad = alice.post(where+"/files",json=dict(size=jobs.BATCH_MAX_BYTES+1,ext="docx",name="private-name.docx"),
                     headers={"X-CSRF-Token":csrf,"X-Upload-Key":secrets.token_hex(16)})
    assert bad.json["ordinal"] == 4 and "64" in bad.json["error"]
    assert alice.get(where+"/archive.zip").status_code == 404
    queued = alice.get(where).get_data(as_text=True)
    assert "Завершено 1 из 4 файлов" in queued
    assert 'id="redaction-batch-progress" max="4" value="1"' in queued

    def redact(path,ext,**options):
        assert ext=="txt" and (path.stat().st_mode & 0o777)==0o600
        if path.read_bytes().startswith(b"invalid"):
            raise ValueError("SECRET-TRACE private parser input")
        return "Проверено",{"email":1},["Использован OCR.","Изображения внутри офисного документа опущены.","SECRET-TRACE"]

    monkeypatch.setattr(jobs,"redact_file",redact)
    with closing(jobs.connect_temp(directory)) as db:
        assert all(jobs.work(db,directory) for _ in range(3)) and not jobs.work(db,directory)
    visible = alice.get(where).get_data(as_text=True)
    for word in ("Готово 2","Ошибок 2","Использован OCR","Вложенные изображения Office"):
        assert word in visible
    assert all(word not in visible+caplog.text for word in ("private","SECRET-TRACE"))
    assert alice.head(where+"/files/1/download").status_code == 200
    assert alice.get(where+"/files/1/download").get_data(as_text=True) == "Проверено"
    assert alice.get(where+"/files/1/download").status_code == 404
    assert alice.get(where+"/files/2/download").status_code == bob.get(where+"/files/3/download").status_code == 404
    with zipfile.ZipFile(io.BytesIO(alice.get(where+"/archive.zip").data)) as archive:
        assert archive.namelist() == ["redacted-000003.txt"]
        assert archive.read("redacted-000003.txt").decode() == "Проверено"
    assert alice.get(where+"/archive.zip").status_code == 404
    assert not list((directory / where.rsplit("/",1)[-1]).iterdir())
    assert b"private original" not in (directory/"queue.sqlite3").read_bytes()
    assert "Проверено".encode() not in (directory/"queue.sqlite3").read_bytes()
    for database in (app.config["DATABASE"], app.config["DATABASE"]+"-wal"):
        path = Path(database)
        if path.exists():
            assert b"private original" not in path.read_bytes() and "Проверено".encode() not in path.read_bytes()


def test_upload_retries_conflicts_and_restored_queue(setup,monkeypatch):
    _, alice, _, directory = setup
    where,csrf = create(alice)
    key = secrets.token_hex(16)
    assert upload(alice,where,csrf,b"one",key=key).json["ordinal"] == 1
    assert upload(alice,where,csrf,b"one",key=key).json["ordinal"] == 1
    assert upload(alice,where,csrf,b"one").json["ordinal"] == 1
    assert upload(alice,where,csrf,b"two",key=key).status_code == 409
    multipart = dict(csrf_token=csrf,nonce=secrets.token_hex(16),file=(io.BytesIO(b"two"),"private surname.txt"))
    assert alice.post(where+"/files",data=multipart).status_code == 303
    monkeypatch.setattr(jobs,"redact_file",lambda p,e,**_: ("результат",{},[]))
    with closing(jobs.connect_temp(directory)) as db:
        source = db.execute("SELECT batch_id,source FROM redaction_batch_files WHERE ordinal=1").fetchone()
        (directory / str(source["batch_id"]) / source["source"]).unlink()
        with db:
            db.execute("UPDATE redaction_batch_files SET state='running',attempts=1 WHERE ordinal=2")
        jobs.recover(db,directory)
        assert [tuple(r) for r in db.execute("SELECT state,error FROM redaction_batch_files ORDER BY ordinal")] == [
            ("failed","missing"),("queued","")]
        assert jobs.work(db,directory)
    assert upload(alice,where,csrf,b"one",key=key).json["ordinal"] == 1
    with closing(jobs.connect_temp(directory)) as db:
        assert jobs.work(db,directory) and not jobs.work(db,directory)
        assert db.execute("SELECT count(*) FROM redaction_batch_files WHERE state='done'").fetchone()[0] == 2
    assert "private surname" not in alice.get(where).get_data(as_text=True)


def test_concurrent_reuploads_claim_once(setup,monkeypatch):
    app,alice,_,directory = setup
    where,csrf = create(alice)
    with alice.session_transaction() as session:
        state = dict(session)
    barrier = Barrier(4)

    def send(_):
        client = app.test_client()
        with client.session_transaction() as target:
            target.update(state)
        barrier.wait(timeout=10)
        return upload(client,where,csrf,b"same document").json["ordinal"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(send,range(4))) == [1]*4
    called=[]
    def redact(path,ext,**_):
        called.append(path)
        return "проверено",{},[]

    monkeypatch.setattr(jobs,"redact_file",redact)
    def worker(_):
        with closing(jobs.connect_temp(directory)) as db:
            barrier.wait(timeout=10)
            return jobs.work(db,directory)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(worker,range(4))).count(True)==1
    assert len(called)==1


def test_pagination_and_upload_limits(setup,monkeypatch):
    _,alice,_,_ = setup
    where,csrf = create(alice)
    monkeypatch.setattr(jobs,"MAX_FILES",45)
    for i in range(45):
        assert upload(alice,where,csrf,f"document {i}".encode()).status_code == 200
    assert upload(alice,where,csrf,b"after").status_code == 413
    page = alice.get(where+"?page=2").get_data(as_text=True)
    assert "№ 45" in page and "<td>№ 1 ·" not in page and "Всего 45" in page


def test_temporary_byte_quota_leaves_only_accepted_source(setup,monkeypatch):
    _,alice,_,directory = setup
    where,csrf = create(alice)
    monkeypatch.setattr(jobs,"MAX_QUEUED_BYTES",6)
    assert upload(alice,where,csrf,b"first").status_code == 200
    assert upload(alice,where,csrf,b"other").status_code == 503
    assert [p.read_bytes() for p in (directory / where.rsplit("/",1)[-1]).iterdir()] == [b"first"]


def test_close_during_worker_discards_input_and_prevents_late_output(setup,monkeypatch):
    _,alice,bob,directory = setup
    where,csrf = create(alice)
    batch = directory / where.rsplit("/",1)[-1]
    assert upload(alice,where,csrf,b"file").status_code == 200
    started,closed = Event(),Event()

    def redact(path,ext,*,check_active,**_):
        started.set()
        assert closed.wait(5)
        check_active()
        pytest.fail("Cancellation should interrupt the worker before any result")

    monkeypatch.setattr(jobs,"redact_file",redact)
    def work():
        with closing(jobs.connect_temp(directory)) as db:
            assert jobs.work(db,directory)

    with ThreadPoolExecutor(max_workers=1) as pool:
        processing = pool.submit(work)
        try:
            assert started.wait(5)
            assert bob.post(where+"/delete",data={"csrf_token":token(bob.get("/redaction/"))}).status_code == 404
            assert alice.post(where+"/delete",data={"csrf_token":csrf}).status_code == 303
            assert not batch.exists()
        finally:
            closed.set()
        processing.result(timeout=5)
    assert alice.get(where).status_code == 404
    with closing(jobs.connect_temp(directory)) as db:
        assert db.execute("SELECT count(*) FROM redaction_batch_files").fetchone()[0] == 0


def test_lease_renewal_and_expiration_cleanup(setup):
    _,alice,_,directory = setup
    where,csrf = create(alice)
    batch = int(where.rsplit("/",1)[-1])
    assert upload(alice,where,csrf,b"private fixture").status_code == 200
    with closing(jobs.connect_temp(directory)) as db:
        with db:
            db.execute("UPDATE redaction_batches SET expires=unixepoch()+10 WHERE id=?", (batch,))
        assert alice.post(where+"/keepalive",data={"csrf_token":csrf}).status_code == 204
        assert db.execute("SELECT expires-unixepoch() FROM redaction_batches WHERE id=?", (batch,)).fetchone()[0] > 60
        with db:
            db.execute("UPDATE redaction_batches SET expires=unixepoch()-1 WHERE id=?", (batch,))
        assert alice.post(where+"/keepalive",data={"csrf_token":csrf}).status_code == 404
        assert alice.get(where).status_code == 404
        jobs.expire(db,directory)
        assert db.execute("SELECT count(*) FROM redaction_batches").fetchone()[0] == 0
    assert not (directory/str(batch)).exists()


def test_cleaner_removes_directory_left_by_interrupted_cancellation(setup):
    _,alice,_,directory = setup
    where,csrf = create(alice)
    batch = int(where.rsplit("/",1)[-1])
    assert upload(alice,where,csrf,b"private fixture").status_code == 200
    with closing(jobs.connect_temp(directory)) as db:
        with db:
            db.execute("DELETE FROM redaction_batches WHERE id=?", (batch,))
        assert (directory/str(batch)).is_dir()
        jobs.expire(db,directory)
    assert not (directory/str(batch)).exists()


def test_cleaner_reaps_abandoned_inline_files_only(setup):
    _, _, _, directory = setup
    with closing(jobs.connect_temp(directory)) as db:
        stale = directory / "ismanager-extract-old_1234"
        stale.mkdir()
        (stale / "page").write_bytes(b"synthetic scan")
        previous_upload = directory / "ismanager-upload-old_4321"
        previous_upload.write_bytes(b"synthetic upload")
        unrelated = directory / "unrelated"
        unrelated.mkdir()
        fresh = directory / "ismanager-extract-new_1234"
        fresh.mkdir()
        for path in (stale, previous_upload, unrelated):
            os.utime(path, (1, 1))
        jobs.expire(db, directory)
        assert not stale.exists() and not previous_upload.exists()
        assert fresh.exists() and unrelated.exists()


def test_isolated_parser_checks_cancellation_and_removes_scratch(tmp_path):
    from app.privacy.files import extract_isolated

    source = tmp_path/"fixture"
    source.write_bytes(b"input")

    def cancel():
        raise jobs.BatchCancelled

    with pytest.raises(jobs.BatchCancelled):
        extract_isolated(source,"txt",check_active=cancel)
    assert list(tmp_path.iterdir()) == [source]


def test_interrupted_transfer_releases_result_without_consuming_it(setup,monkeypatch):
    _,alice,_,directory = setup
    where,csrf = create(alice)
    assert upload(alice,where,csrf,b"file").status_code == 200
    monkeypatch.setattr(jobs,"redact_file",lambda path,ext,**_:("result",{},[]))
    with closing(jobs.connect_temp(directory)) as db:
        assert jobs.work(db,directory)
    download = where+"/files/1/download"
    transfer = alice.get(download,buffered=False)
    try:
        assert transfer.status_code == 200
        assert alice.get(download).status_code == 409
    finally:
        transfer.close()
    assert alice.get(download).get_data(as_text=True) == "result"
    assert alice.get(download).status_code == 404
