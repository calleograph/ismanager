"""Folder transcripts: directory groups of a rule, and nothing else, open them to non-administrators."""
import json
import secrets
from types import SimpleNamespace

from app import auth, create_app, directory
from app.db import get_db
from test_platform import first_login, token

GROUP = "CN=Секретари,OU=Groups,DC=example,DC=test"


def test_group_members_read_only_their_folders(tmp_path, monkeypatch):
    app = create_app(dict(TESTING=True, DATA_DIR=tmp_path, SECRET_KEY=secrets.token_hex(32)))
    admin, _ = first_login(app)
    cfg = dict(kind="ad", host="dc.example.test", port=636, protocol="ldaps", ca="", timeout=3,
               bind_dn="CN=svc,DC=example,DC=test", base_dn="DC=example,DC=test", login_attr="",
               name_attr="", domain="EXAMPLE", suffix="example.test", admin_groups=[], user_groups=[])
    person = SimpleNamespace(external_id="reader-id", login="reader", display_name="Анна Петрова", groups=["Секретари", GROUP])
    monkeypatch.setattr(directory, "authenticate", lambda *args: person)
    with app.app_context(), get_db() as db:
        db.execute("INSERT INTO directories(name,config,password,enabled) VALUES(?,?,?,1)",
                   ("Учебный каталог", json.dumps(cfg), auth.protected("example-secret")))
        db.execute("INSERT INTO watch_resources(name,kind) VALUES ('Архив','local')")
        for number, (name, groups) in enumerate((("Открытая", "секретари"), ("Чужая", "Бухгалтерия"), ("Админская", "")), 1):
            db.execute("INSERT INTO watch_rules(name,input_resource,input_folder,viewer_groups) VALUES (?,1,?,?)",
                       (name, name, groups))
            db.execute("""INSERT INTO watch_files(rule_id,name,stamp,state,seen_since,updated,output_name,output_key,timed_text)
                          VALUES (?,?,'s','done',0,0,'o.txt',?,?)""", (number, f"{name}.mp3", str(number), f"Текст {name}"))

    client = app.test_client()
    assert client.get("/transcription/folders/").location.endswith("/login")
    assert client.get("/transcription/folders/1").status_code == 404
    assert "после входа" in client.get("/transcription/").get_data(as_text=True)

    def signin():
        return client.post("/login", data=dict(username="reader", password="synthetic",
                                               csrf_token=token(client.get("/login"))))

    assert signin().location.endswith("/transcription/folders/")
    listing = client.get("/transcription/folders/").get_data(as_text=True)
    assert "Открытая.mp3" in listing and "Чужая" not in listing and "Админская" not in listing
    assert "Текст Открытая" in client.get("/transcription/folders/1").get_data(as_text=True)
    assert client.get("/transcription/folders/1/text").data.decode() == "Текст Открытая"
    for hidden in (2, 3):
        assert client.get(f"/transcription/folders/{hidden}").status_code == 404
        assert client.get(f"/transcription/folders/{hidden}/text").status_code == 404
    assert client.get("/transcription/folders/1/protocol").status_code == 404
    # A reader is not an administrator, and signing in does not move their own materials to the account.
    assert client.get("/admin/").status_code == 403
    assert client.get("/admin/users/").status_code == 403
    assert client.get("/account").status_code == 403
    assert "Анна Петрова" in client.get("/").get_data(as_text=True)
    assert "Админская.mp3" in admin.get("/transcription/folders/").get_data(as_text=True)

    # Taking the group off the rule closes the folder at once, without waiting for the session to end.
    with app.app_context(), get_db() as db:
        db.execute("UPDATE watch_rules SET viewer_groups='' WHERE id=1")
    assert client.get("/transcription/folders/1").status_code == 404
    assert client.post("/logout", data={"csrf_token": token(client.get("/"))}).status_code == 302
    assert signin().status_code == 401
