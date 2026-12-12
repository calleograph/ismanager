import sqlite3

import pytest

from app import llm_catalog as catalog
from app import meeting_store
from app.credentials import credential_cipher


SECRET = "llm-catalog-regression-seed-" * 2


@pytest.fixture
def db():
    with sqlite3.connect(":memory:") as conn:
        catalog.init_db(conn)
        yield conn


def connection(db, **fields):
    return catalog.save_profile(db, SECRET, {
        "name": "Рабочий шлюз", "model": "fixture-model", "base_url": "https://api.example.org/v1", **fields,
    })


@pytest.mark.parametrize("base_url,allow_http", [
    ("https://api.example.org/v1/chat/completions", False), ("http://10.2.4.5:8181/v1/chat/completions", True),
])
def test_catalog_migrates_legacy_once_and_consumes_encrypted_copy(base_url, allow_http):
    with sqlite3.connect(":memory:") as conn:
        conn.executescript(meeting_store.SCHEMA)
        encrypted = credential_cipher(SECRET).encrypt(b"fixture-token").decode()
        with conn:
            conn.execute("UPDATE meeting_settings SET map_enabled=1,endpoint=?,model=?,api_key=?",
                         (base_url, "fixture-model", encrypted))
        catalog.init_db(conn)
        assert conn.execute("SELECT map_enabled,endpoint,model,api_key FROM meeting_settings").fetchone() == (1, "", "", "")
        [profile] = catalog.list_profiles(conn)
        assert profile["model"] == "fixture-model" and profile["base_url"] == base_url
        assert profile["allow_http"] is allow_http and profile["api_key_set"]
        assert catalog.resolve(conn, SECRET, "protocol")["api_key"] == "fixture-token"
        assert catalog.resolve(conn, SECRET, "map")["id"] == profile["id"]
        assert catalog.resolve(conn, SECRET, "summary") is None
        catalog.delete_profile(conn, profile["id"])
        catalog.init_db(conn)
        assert catalog.list_profiles(conn) == []


def test_invalid_legacy_http_is_not_activated_and_is_preserved():
    with sqlite3.connect(":memory:") as conn:
        conn.executescript(meeting_store.SCHEMA)
        with conn:
            conn.execute("UPDATE meeting_settings SET map_enabled=1,endpoint='http://outside.example.org',model='legacy'")
        catalog.init_db(conn)
        assert catalog.list_profiles(conn) == [] and catalog.resolve(conn, SECRET, "protocol") is None
        assert conn.execute("SELECT map_enabled,endpoint FROM meeting_settings").fetchone() == (
            1, "http://outside.example.org",
        )


def test_secrets_are_write_only_and_rotated_when_connection_changes(db):
    profile_id = connection(db, api_key="fixture-key", headers={"X-Custom-Key": "fixture-header"})
    catalog.save_settings(db, {"protocol": profile_id, "summary": "same", "map": "same"})
    profile = catalog.get_profile(db, profile_id)
    assert profile["api_key_set"] and profile["header_names"] == ["X-Custom-Key"]
    assert "api_key" not in profile and "headers" not in profile and "fixture-header" not in repr(profile)
    plain = "\n".join(db.iterdump())
    assert "fixture-key" not in plain and "fixture-header" not in plain

    catalog.save_profile(db, SECRET, {"base_url": "https://api.example.org/v1/chat/completions",
                                    "headers": {"X-Custom-Key": ""}}, profile_id)
    resulting = catalog.resolve(db, SECRET, "summary")
    assert resulting["api_key"] == "fixture-key" and resulting["headers"] == {"X-Custom-Key": "fixture-header"}

    catalog.save_profile(db, SECRET, {"base_url": "https://other.example.org",
                                    "headers": {"X-Custom-Key": ""}}, profile_id)
    resulting = catalog.resolve(db, SECRET, "protocol")
    assert not resulting["api_key"] and resulting["headers"] == {}


@pytest.mark.parametrize("unsafe", [
    {"headers": {"Authorization": "secret"}},
    {"headers": {"X-Fixture": "value\r\nX-Failed: input"}},
    {"headers": {"X-Fixture": "first", "x-fixture": "second"}},
    {"base_url": "https://username:verysecret@api.example.org/v1"},
    {"base_url": "http://10.2.4.5:8181"},
    {"context_window": -1},
    {"temperature": "nan"},
])
def test_catalog_rejects_prohibited_or_invalid_connection_values(db, unsafe):
    with pytest.raises(catalog.SettingsError) as error:
        connection(db, **unsafe)
    assert catalog.list_profiles(db) == []
    assert "verysecret" not in str(error.value) and "X-Failed" not in str(error.value)


def test_assignment_limits_and_deleted_or_disabled_profiles(db):
    first = connection(db, protocol_max_tokens=3500, summary_max_tokens=2000)
    second = connection(db, name="Запасная модель", map_max_tokens=1500)
    catalog.save_settings(db, {"protocol": first, "summary": "same", "map": second, "protocol_max_tokens": 2500,
                               "summary_max_tokens": 4000, "map_max_tokens": 1700, "fallback": "unavailable",
                               "mode": "instruction", "instruction": "  Сделай кратко. ", "job_limit_s": "100"})
    assert catalog.resolve(db, SECRET, "protocol")["max_tokens"] == 2500
    assert catalog.resolve(db, SECRET, "summary")["max_tokens"] == 2000
    assert catalog.resolve(db, SECRET, "map")["max_tokens"] == 1500
    assert catalog.settings(db)["instruction"] == "Сделай кратко."
    assert catalog.settings(db)["job_limit_s"] == 100
    catalog.save_profile(db, SECRET, {"enabled": False}, first)
    with pytest.raises(catalog.SettingsError, match="отключено"):
        catalog.resolve(db, SECRET, "summary")
    assert catalog.delete_profile(db, first)
    assert catalog.settings(db)["protocol"] == "local"
    assert catalog.resolve(db, SECRET, "map")["id"] == second
    assert catalog.resolve(db, SECRET, "summary") is None


def test_statistics_keep_metadata_without_upstream_details_or_secret_values(db):
    profile_id = connection(db)
    catalog.record_event(db, profile_id, "diagnostic", ok=False, latency_ms=8,
                         error="unexpected upstream message containing fictional secret")
    catalog.record_event(db, profile_id, "protocol", ok=False, latency_ms=20, error="unauthorized")
    catalog.record_event(db, profile_id, "protocol", ok=True, latency_ms=40, input_tokens=123, output_tokens=15)
    [row] = catalog.stats(db, profile_id=profile_id, task="protocol")
    assert row == {"profile_id": profile_id, "name": "Рабочий шлюз", "task": "protocol", "requests": 2,
                   "succeeded": 1, "failed": 1, "input_tokens": 123, "output_tokens": 15, "latency_ms": 30}
    assert catalog.get_profile(db, profile_id)["last_check"]["error"] == "error"
    queries = []
    db.set_trace_callback(queries.append)
    [item] = catalog.list_profiles(db)
    db.set_trace_callback(None)
    assert len(queries) == 1
    assert item == catalog.get_profile(db, profile_id)
    assert any(event["error_label"] == "Провайдер отклонил ключ API." for event in catalog.diagnostics(db))
    assert "fictional secret" not in "\n".join(db.iterdump())
    catalog.delete_profile(db, profile_id)
    assert catalog.stats(db, profile_id=profile_id, task="protocol") == [row]


def test_catalog_validates_root_ca_before_saving(db):
    before = catalog.settings(db)
    with pytest.raises(catalog.SettingsError, match="PEM"):
        catalog.save_settings(db, {"ca_pem": "-----BEGIN PRIVATE KEY-----\nQ0E=\n-----END PRIVATE KEY-----"})
    with pytest.raises(catalog.SettingsError, match="PEM"):
        catalog.save_settings(db, {"ca_pem": "-----BEGIN CERTIFICATE-----\nQ0E=\n-----END CERTIFICATE-----"})
    assert catalog.settings(db) == before
