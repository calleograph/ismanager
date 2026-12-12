"""Stored LLM connections, assignments and request metadata."""

import ipaddress
import json
import re
import sqlite3
import ssl
import unicodedata
from urllib.parse import urlsplit

from cryptography.fernet import InvalidToken

from .credentials import credential_cipher
from .llm_client import API_TYPES, DEFAULT_LIMITS, ERRORS, validate_endpoint, validate_headers


TASKS = ("protocol", "summary", "map")
PROFILE_DEFAULTS = {
    "name": "", "api_type": "openai_compatible", "base_url": "", "model": "",
    "enabled": True, "protocol_max_tokens": None, "summary_max_tokens": None,
    "map_max_tokens": None, "context_window": 0, "temperature": 0.0,
    "stream": True, "reasoning": "off", "timeout_s": 180,
    "send_temperature": True, "supports_system": True, "supports_json": True,
    "supports_stream": False, "pinned_provider": "", "use_ca": True, "allow_http": False,
}
DEFAULTS = {
    "protocol": "local", "summary": "local", "map": "same", "fallback": "local",
    "protocol_max_tokens": None, "summary_max_tokens": None, "map_max_tokens": None,
    "mode": "structured", "instruction": "", "ca_pem": "", "job_limit_s": 420,
}
ERROR_LABELS = {
    **ERRORS,
    "format": "API ответил. Контрольный JSON не распознан.",
    "privacy": "Запрос остановлен проверкой конфиденциальности.",
    "settings": "Проверьте настройки подключения.",
    "error": "Запрос к модели не выполнен.",
}

SCHEMA = """
    CREATE TABLE IF NOT EXISTS llm_profiles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        name_key TEXT NOT NULL UNIQUE,
        config TEXT NOT NULL,
        api_key TEXT NOT NULL DEFAULT '',
        headers TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS llm_settings (
        id INTEGER PRIMARY KEY CHECK(id=1),
        config TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS llm_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        profile_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        task TEXT NOT NULL,
        ok INTEGER NOT NULL,
        latency_ms INTEGER NOT NULL,
        input_tokens INTEGER NOT NULL,
        output_tokens INTEGER NOT NULL,
        error TEXT NOT NULL,
        created_at INTEGER NOT NULL DEFAULT (unixepoch())
    );
    CREATE INDEX IF NOT EXISTS llm_events_created ON llm_events(created_at);
    CREATE INDEX IF NOT EXISTS llm_events_profile_task ON llm_events(profile_id,task,id);
"""


class SettingsError(ValueError):
    """An error that can be shown without including submitted credentials."""


def _json(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _legacy_endpoint(address):
    """Only take over HTTP endpoints accepted by the old local-gateway setting."""
    endpoint = validate_endpoint(address, "openai_compatible", allow_http=True)
    url = urlsplit(endpoint)
    if url.scheme == "http":
        host = url.hostname
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            local = "." not in host or host.endswith((".localhost", ".local", ".internal"))
        else:
            local = ip.is_loopback or (ip.is_private and not (
                ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved
            ))
        if not local:
            raise SettingsError("Прежний HTTP-адрес не соответствует условиям переноса.")
    return endpoint


def init_db(db):
    """Seed settings and migrate the old API connection once, with its encrypted key."""
    with db:
        db.executescript("BEGIN IMMEDIATE;" + SCHEMA)
        if db.execute("SELECT 1 FROM llm_settings WHERE id=1").fetchone():
            return
        config = DEFAULTS.copy()
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='meeting_settings'").fetchone():
            legacy = db.execute("SELECT endpoint,model,api_key FROM meeting_settings WHERE id=1").fetchone()
            if legacy and legacy[0] and legacy[1]:
                try:
                    endpoint = _legacy_endpoint(legacy[0])
                except ValueError:
                    endpoint = ""
                if endpoint:
                    name = "Прежнее подключение"
                    profile = dict(PROFILE_DEFAULTS, base_url=endpoint, model=legacy[1],
                                   allow_http=urlsplit(endpoint).scheme == "http", supports_json=False,
                                   reasoning="model", stream=False)
                    config["protocol"] = db.execute(
                        "INSERT INTO llm_profiles(name,name_key,config,api_key) VALUES(?,?,?,?)",
                        (name, name.casefold(), _json(profile), legacy[2]),
                    ).lastrowid
                    db.execute("UPDATE meeting_settings SET endpoint='',model='',api_key='' WHERE id=1")
        db.execute("INSERT INTO llm_settings(id,config) VALUES(1,?)", (_json(config),))


def _raw_profile(db, profile_id):
    if not isinstance(profile_id, int) or not 0 < profile_id < 2**63:
        return None
    return db.execute("SELECT id,name,config,api_key,headers FROM llm_profiles WHERE id=?", (profile_id,)).fetchone()


def _read_profile(row):
    profile_id, name, raw, key, _ = row
    return dict(PROFILE_DEFAULTS, **json.loads(raw)) | {
        "id": profile_id, "name": name, "api_key_set": bool(key),
    }


def _public_profile(db, row):
    profile = _read_profile(row)
    checks = diagnostics(db, profile_id=profile["id"], limit=1, task="diagnostic")
    profile.update(header_names=profile.get("header_names", []), last_check=checks[0] if checks else None)
    return profile


def list_profiles(db):
    rows = db.execute("""
        SELECT p.id,p.name,p.config,p.api_key!='',NULL,
               e.id,p.id,p.name,e.task,e.ok,e.latency_ms,e.input_tokens,e.output_tokens,
               e.error,datetime(e.created_at,'unixepoch')
        FROM llm_profiles p LEFT JOIN llm_events e ON e.id=(
            SELECT id FROM llm_events WHERE profile_id=p.id AND task='diagnostic' ORDER BY id DESC LIMIT 1
        ) ORDER BY p.name_key,p.id
    """)
    results = []
    for row in rows:
        profile = _read_profile(row[:5])
        profile.setdefault("header_names", [])
        profile["last_check"] = _diagnostic(row[5:]) if row[5] is not None else None
        results.append(profile)
    return results


def get_profile(db, profile_id):
    row = _raw_profile(db, profile_id)
    return _public_profile(db, row) if row else None


def _integer(value, minimum, maximum, label, *, optional=False):
    if optional and value in (None, ""):
        return None
    try:
        value = int(value)
    except (ValueError, TypeError, OverflowError):
        raise SettingsError(f"{label}. Укажите целое число от {minimum} до {maximum}.") from None
    if not minimum <= value <= maximum:
        raise SettingsError(f"{label}. Укажите целое число от {minimum} до {maximum}.")
    return value


def _flag(value):
    if value is True or value in (1, "1", "true", "on"):
        return True
    if value is False or value in (0, "", "0", "false", None):
        return False
    raise SettingsError("Проверьте переключатели настройки модели.")


def _field(value, label, maximum, *, required=False):
    if not isinstance(value, str):
        raise SettingsError(f"{label}. Укажите значение текстом.")
    value = value.strip()
    if len(value) > maximum or any(ord(char) < 32 or ord(char) == 127 for char in value) or (required and not value):
        raise SettingsError(f"{label}. Укажите значение длиной до {maximum} знаков в одной строке.")
    return value


def _decrypt(cipher, encrypted):
    try:
        return cipher.decrypt(encrypted.encode()).decode() if encrypted else ""
    except (InvalidToken, UnicodeError):
        raise SettingsError("Не удалось открыть секреты подключения. Укажите ключ и заголовки заново.") from None


def _connection(fields):
    values = {key: fields[key] for key in PROFILE_DEFAULTS}
    values["name"] = unicodedata.normalize("NFC", _field(values["name"], "Название", 150, required=True))
    values["base_url"] = _field(values["base_url"], "Адрес API", 512).rstrip("/")
    values["model"] = _field(values["model"], "Идентификатор модели", 256, required=True)
    values["pinned_provider"] = _field(values["pinned_provider"], "Провайдер маршрута", 150)
    if values["api_type"] not in API_TYPES:
        raise SettingsError("Выберите поддерживаемый тип API.")
    if values["reasoning"] not in {"off", "auto", "model"}:
        raise SettingsError("Выберите режим рассуждений.")
    for key, initial in PROFILE_DEFAULTS.items():
        if isinstance(initial, bool):
            values[key] = _flag(values[key])
    try:
        values["temperature"] = float(values["temperature"])
    except (ValueError, TypeError, OverflowError):
        values["temperature"] = -1
    if not 0 <= values["temperature"] <= 2:
        raise SettingsError("Укажите температуру от 0 до 2.")
    values["timeout_s"] = _integer(values["timeout_s"], 5, 1800, "Ожидание ответа")
    values["context_window"] = _integer(values["context_window"], 0, 4_000_000, "Окно контекста")
    for task in TASKS:
        field = f"{task}_max_tokens"
        values[field] = _integer(values[field], 64, 200_000, "Предел ответа", optional=True)
    try:
        endpoint = validate_endpoint(values["base_url"], values["api_type"], allow_http=values["allow_http"])
    except ValueError as exc:
        raise SettingsError(str(exc)) from None
    return values, endpoint


def _connection_secrets(cipher, fields, row, previous, values, endpoint):
    same_connection = False
    if row and values["api_type"] == previous["api_type"]:
        try:
            same_connection = endpoint == validate_endpoint(
                previous["base_url"], previous["api_type"], allow_http=previous["allow_http"],
            )
        except ValueError:
            pass
    key = _field(fields.get("api_key", ""), "Ключ API", 4096)
    if any(not 33 <= ord(char) <= 126 for char in key):
        raise SettingsError("Ключ API должен содержать печатные латинские символы без пробелов.")
    encrypted_key = (
        cipher.encrypt(key.encode()).decode() if key else
        row[3] if same_connection and not _flag(fields.get("clear_key")) else ""
    )
    if "headers" not in fields:
        encrypted_headers = row[4] if same_connection else ""
        header_names = previous.get("header_names", []) if same_connection else []
    else:
        submitted = fields["headers"]
        if not isinstance(submitted, dict) or len(submitted) > 20:
            raise SettingsError("Можно задать до 20 дополнительных заголовков.")
        saved = json.loads(_decrypt(cipher, row[4]) or "{}") if same_connection and row[4] else {}
        folded = {name.casefold(): value for name, value in saved.items()}
        headers = {}
        for name, value in submitted.items():
            if not isinstance(name, str) or len(name) > 100 or not isinstance(value, str):
                raise SettingsError("Проверьте имя и значение дополнительного заголовка.")
            value = value if value.strip() else folded.get(name.casefold(), "")
            if value:
                headers[name] = value
            elif not any(old.casefold() == name.casefold() for old in previous.get("header_names", [])):
                raise SettingsError("Введите значение нового заголовка.")
        try:
            headers = validate_headers(headers)
        except ValueError as exc:
            raise SettingsError(str(exc)) from None
        encrypted_headers = cipher.encrypt(_json(headers).encode()).decode() if headers else ""
        header_names = list(headers)
    return encrypted_key, encrypted_headers, header_names


def discovery_profile(db, secret, fields, profile_id):
    """Reuse stored credentials only for the same validated endpoint as a normal save."""
    row = _raw_profile(db, profile_id) if profile_id is not None else None
    if profile_id is not None and row is None:
        raise SettingsError("Подключение не найдено.")
    previous = _read_profile(row) if row else PROFILE_DEFAULTS
    values = {key: fields[key] for key in ("api_type", "base_url", "allow_http", "use_ca")}
    values["base_url"] = _field(values["base_url"], "Адрес API", 512).rstrip("/")
    endpoint = validate_endpoint(values["base_url"], values["api_type"], allow_http=values["allow_http"])
    cipher = credential_cipher(secret)
    key, headers, _ = _connection_secrets(cipher, fields, row, previous, values, endpoint)
    return values | {
        "api_key": _decrypt(cipher, key), "headers": json.loads(_decrypt(cipher, headers) or "{}"),
        "ca_pem": settings(db)["ca_pem"] if values["use_ca"] else "",
    }


def save_profile(db, secret, fields, profile_id=None):
    cipher = credential_cipher(secret)
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = _raw_profile(db, profile_id) if profile_id is not None else None
        if profile_id is not None and row is None:
            raise SettingsError("Подключение не найдено.")
        previous = _read_profile(row) if row else PROFILE_DEFAULTS
        values, endpoint = _connection(previous | dict(fields))
        encrypted_key, encrypted_headers, header_names = _connection_secrets(
            cipher, fields, row, previous, values, endpoint,
        )
        name = values.pop("name")
        values["header_names"] = header_names
        parameters = (name, name.casefold(), _json(values), encrypted_key, encrypted_headers)
        try:
            if row:
                db.execute("UPDATE llm_profiles SET name=?,name_key=?,config=?,api_key=?,headers=? WHERE id=?",
                           (*parameters, profile_id))
                return profile_id
            return db.execute("INSERT INTO llm_profiles(name,name_key,config,api_key,headers) VALUES(?,?,?,?,?)",
                              parameters).lastrowid
        except sqlite3.IntegrityError:
            raise SettingsError("Подключение с таким названием уже есть.") from None


def settings(db):
    row = db.execute("SELECT config FROM llm_settings WHERE id=1").fetchone()
    return DEFAULTS | json.loads(row[0]) if row else DEFAULTS.copy()


def _ca_pem(value):
    if not isinstance(value, str) or len(value) > 65536 or "\0" in value:
        raise SettingsError("Укажите цепочку сертификатов в формате PEM объёмом до 64 КиБ.")
    value = value.strip()
    if not value:
        return ""
    certificate = r"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----"
    if not re.fullmatch(rf"(?:{certificate}\s*)+", value):
        raise SettingsError("Укажите сертификаты в формате PEM.")
    try:
        ssl.create_default_context(cadata=value)
    except (ValueError, ssl.SSLError):
        raise SettingsError("Не удалось прочитать цепочку сертификатов PEM.") from None
    return value


def save_settings(db, fields):
    with db:
        db.execute("BEGIN IMMEDIATE")
        config = settings(db) | {key: value for key, value in fields.items() if key in DEFAULTS}
        for task in TASKS:
            assignment = config[task]
            modes = ("local",) if task == "protocol" else ("local", "same", "off")
            if assignment not in modes:
                assignment = _integer(assignment, 1, 2**63 - 1, "Выберите подключение")
                if not _raw_profile(db, assignment):
                    raise SettingsError("Выбранное подключение не найдено.")
                config[task] = assignment
            field = f"{task}_max_tokens"
            config[field] = _integer(config[field], 64, 200_000, "Предел ответа", optional=True)
        if config["fallback"] not in ("local", "unavailable"):
            raise SettingsError("Выберите действие при недоступности модели.")
        if config["mode"] not in ("structured", "instruction"):
            raise SettingsError("Выберите режим генерации.")
        instruction = config["instruction"]
        if (not isinstance(instruction, str) or len(instruction) > 10000
                or any(ord(char) < 32 and char not in "\r\n\t" for char in instruction)):
            raise SettingsError("Инструкция должна содержать до 10 000 знаков.")
        config["instruction"] = instruction.strip()
        config["job_limit_s"] = _integer(config["job_limit_s"], 60, 7200, "Время формирования")
        if "ca_pem" in fields:
            config["ca_pem"] = _ca_pem(config["ca_pem"])
        db.execute("UPDATE llm_settings SET config=? WHERE id=1", (_json(config),))
    return config


def delete_profile(db, profile_id):
    if not isinstance(profile_id, int) or not 0 < profile_id < 2**63:
        return False
    with db:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute("DELETE FROM llm_profiles WHERE id=?", (profile_id,)).rowcount
        if changed:
            config = settings(db)
            for task in TASKS:
                if config[task] == profile_id:
                    config[task] = DEFAULTS[task]
            db.execute("UPDATE llm_settings SET config=? WHERE id=1", (_json(config),))
    return bool(changed)


def runtime_profile(db, secret, profile_id, task="protocol"):
    row = _raw_profile(db, profile_id)
    if row is None:
        raise SettingsError("Назначенное подключение не найдено.")
    profile = _read_profile(row)
    cipher = credential_cipher(secret)
    config = settings(db)
    field = f"{task}_max_tokens"
    limits = [value for value in (config.get(field), profile.get(field)) if value is not None]
    return profile | {
        "api_key": _decrypt(cipher, row[3]),
        "headers": json.loads(_decrypt(cipher, row[4]) or "{}"),
        "ca_pem": config["ca_pem"],
        "max_tokens": min(limits) if limits else DEFAULT_LIMITS.get(task, DEFAULT_LIMITS["protocol"]),
        "mode": config["mode"], "instruction": config["instruction"],
    }


def resolve(db, secret, task):
    config = settings(db)
    assignment = config[task]
    if assignment == "same":
        assignment = config["protocol"]
    if not isinstance(assignment, int):
        return None
    profile = runtime_profile(db, secret, assignment, task)
    if not profile["enabled"]:
        raise SettingsError("Назначенное подключение отключено.")
    return profile


def record_event(db, profile_id, task, *, ok, latency_ms, input_tokens=0, output_tokens=0, error=""):
    if task not in (*TASKS, "diagnostic"):
        return
    profile = _raw_profile(db, profile_id)
    if profile is None:
        return
    if not ok and (not isinstance(error, str) or error not in ERROR_LABELS):
        error = error if isinstance(error, str) and re.fullmatch(r"http_[45]\d\d", error) else "error"
    values = [max(0, min(2**31 - 1, int(value))) if isinstance(value, int) else 0
              for value in (latency_ms, input_tokens, output_tokens)]
    with db:
        event = db.execute(
            """INSERT INTO llm_events(profile_id,name,task,ok,latency_ms,input_tokens,output_tokens,error)
               VALUES(?,?,?,?,?,?,?,?)""",
            (profile_id, profile[1], task, int(bool(ok)), *values, "" if ok else error),
        ).lastrowid
        db.execute("DELETE FROM llm_events WHERE id<=?", (event - 10000,))


record = record_event


def stats(db, *, profile_id=None, task=None, days=30):
    days = min(90, max(0, int(days)))
    rows = db.execute("""
        SELECT e.profile_id,coalesce(p.name,max(e.name)),e.task,count(*),sum(e.ok),sum(1-e.ok),
               sum(e.input_tokens),sum(e.output_tokens),cast(round(avg(e.latency_ms)) AS INTEGER)
        FROM llm_events e LEFT JOIN llm_profiles p ON p.id=e.profile_id
        WHERE (?=0 OR e.created_at>=unixepoch()-?*86400) AND (? IS NULL OR e.profile_id=?)
              AND (? IS NULL OR e.task=?)
        GROUP BY e.profile_id,e.task ORDER BY 2,e.task
    """, (days, days, profile_id, profile_id, task, task))
    names = ("profile_id", "name", "task", "requests", "succeeded", "failed", "input_tokens", "output_tokens", "latency_ms")
    return [dict(zip(names, row)) for row in rows]


def diagnostics(db, *, profile_id=None, limit=30, task=None):
    rows = db.execute("""
        SELECT e.id,e.profile_id,coalesce(p.name,e.name),e.task,e.ok,e.latency_ms,e.input_tokens,e.output_tokens,
               e.error,datetime(e.created_at,'unixepoch')
        FROM llm_events e LEFT JOIN llm_profiles p ON p.id=e.profile_id
        WHERE (? IS NULL OR e.profile_id=?) AND (? IS NULL OR e.task=?) ORDER BY e.id DESC LIMIT ?
    """, (profile_id, profile_id, task, task, min(100, max(1, int(limit)))))
    return [_diagnostic(row) for row in rows]


def _diagnostic(row):
    names = ("id", "profile_id", "name", "task", "ok", "latency_ms", "input_tokens", "output_tokens", "error", "created")
    result = dict(zip(names, row))
    error = result["error"]
    result["error_label"] = ERROR_LABELS.get(error, "Ошибка HTTP " + error[5:] if error.startswith("http_") else "")
    return result
