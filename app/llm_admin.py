"""Administrator views for language model connections and settings."""
import time

from flask import abort, current_app, flash, g, jsonify, redirect, render_template, request, url_for

from . import llm_catalog
from .db import audit, get_db
from .llm_client import LlmError, complete, completion_object, list_models
from .meeting_protocol import REQUEST_LIMITS


TABS = {
    "assignments": "Назначения",
    "connections": "Подключения",
    "generation": "Параметры генерации",
    "stats": "Статистика",
    "diagnostics": "Диагностика",
}
TASKS = {"protocol": "Протокол", "summary": "Резюме", "map": "Карта встречи"}
API_LABELS = {
    "openai_compatible": "OpenAI-совместимый",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "custom": "Другой OpenAI-подобный",
}
REASONING = {
    "off": "Отключать",
    "auto": "Автоматически",
    "model": "Оставить режим модели",
}
FLAGS = (
    "enabled", "stream", "send_temperature", "supports_system", "supports_json",
    "supports_stream", "use_ca", "allow_http",
)
PROFILE_FIELDS = (
    "name", "api_type", "base_url", "model", "api_key", "pinned_provider", "protocol_max_tokens",
    "summary_max_tokens", "map_max_tokens", "context_window", "temperature", "reasoning", "timeout_s",
)
LIMIT_FIELDS = tuple(f"{task}_max_tokens" for task in TASKS)
CHOICES = {"local": "Без отдельного подключения", "same": "Как для протокола", "off": "Отключено"}
PROBE_SCHEMA = {
    "type": "object", "properties": {"status": {"type": "string", "enum": ["ok"]}},
    "required": ["status"], "additionalProperties": False,
}


def register(bp):
    bp.add_url_rule("/llm/", "llm_index", index)
    bp.add_url_rule("/llm/settings", "llm_settings", save_settings, methods=["POST"])
    bp.add_url_rule("/llm/connections/new/", "llm_profile", profile, methods=["GET", "POST"])
    bp.add_url_rule("/llm/connections/<int:profile_id>/", "llm_profile", profile, methods=["GET", "POST"])
    bp.add_url_rule("/llm/connections/<int:profile_id>/delete", "llm_delete", delete, methods=["POST"])
    bp.add_url_rule("/llm/connections/<int:profile_id>/check", "llm_check", check, methods=["POST"])
    bp.add_url_rule("/llm/diagnostics", "llm_diagnose", diagnose, methods=["POST"])


def render(tab, template="admin/llm_index.html", **context):
    db = get_db()
    settings = llm_catalog.settings(db)
    profiles = llm_catalog.list_profiles(db)
    by_id = {item["id"]: item for item in profiles}
    effective = {}
    for task in TASKS:
        choice = settings[task]
        item = by_id.get(settings["protocol"] if choice == "same" else choice)
        if item and not item["enabled"]:
            item = None
        if item:
            key = f"{task}_max_tokens"
            limits = [REQUEST_LIMITS[task], *(value for value in (settings[key], item[key]) if value is not None)]
            if item["context_window"]:
                limits.append(max(64, item["context_window"] // 3))
            effective[task] = {"name": item["name"], "limit": min(limits)}
    return render_template(template, tab=tab, tabs=TABS, tasks=TASKS, types=API_LABELS,
                           reasoning=REASONING, choices=CHOICES, settings=settings,
                           profiles=profiles, effective_limits=effective, **context)


def index():
    tab = request.args.get("tab", "assignments")
    if tab not in TABS:
        abort(404)
    if tab == "stats":
        db = get_db()
        raw_profile = request.args.get("profile", "")
        task = request.args.get("task", "")
        days = request.args.get("days", 30, type=int)
        if days not in (0, 7, 30, 90) or task not in {"", *TASKS, "diagnostic"}:
            abort(400)
        profile_id = positive_id(raw_profile) if raw_profile else None
        return render(tab, stats=llm_catalog.stats(db, profile_id=profile_id, task=task or None, days=days),
                      selected_profile=profile_id, selected_task=task, days=days)
    if tab == "diagnostics":
        return render(tab, events=llm_catalog.diagnostics(get_db()))
    return render(tab)


def positive_id(value):
    if not value.isascii() or not value.isdigit() or len(value) > 19 or not 0 < int(value) < 2**63:
        abort(404)
    return int(value)


def registered_profile(db, profile_id):
    item = llm_catalog.get_profile(db, profile_id) if 0 < profile_id < 2**63 else None
    if item is None:
        abort(404)
    return item


def save_settings():
    db = get_db()
    tab = request.form.get("tab")
    if tab == "assignments":
        values = {field: request.form.get(field, "") for field in TASKS}
        for task in TASKS:
            value = values[task]
            if value.isascii() and value.isdigit():
                values[task] = positive_id(value)
    elif tab == "generation":
        values = {field: request.form.get(field, "") for field in (*LIMIT_FIELDS, "mode", "instruction", "job_limit_s")}
        ca = request.form.get("ca_pem", "").strip()
        if ca:
            values["ca_pem"] = ca
        elif "clear_ca" in request.form:
            values["ca_pem"] = ""
    else:
        abort(400)
    try:
        with db:
            llm_catalog.save_settings(db, values)
            audit("llm.settings", g.user["id"])
    except llm_catalog.SettingsError as exc:
        return render(tab, error=str(exc)), 422
    flash("Настройки языковой модели сохранены.")
    return redirect(url_for("admin.llm_index", tab=tab), code=303)


def profile(profile_id=None):
    db = get_db()
    saved = registered_profile(db, profile_id) if profile_id is not None else {}
    if request.method == "GET":
        return render("connections", "admin/llm_edit.html", item={**llm_catalog.PROFILE_DEFAULTS, **saved},
                      profile_id=profile_id)

    discovery = request.form.get("action") == "models"
    values = {field: request.form.get(field, "") for field in PROFILE_FIELDS}
    values.update((field, field in request.form) for field in FLAGS)
    values["clear_key"] = "clear_key" in request.form
    names = request.form.getlist("header_name")
    header_values = request.form.getlist("header_value")
    deleted = set(request.form.getlist("header_delete"))
    if len(names) != len(header_values) or len(names) > 25:
        abort(400, description="Проверьте список дополнительных заголовков.")
    headers = {}
    for name, value in zip(names, header_values):
        name = name.strip()
        if not name and not value:
            continue
        if name in deleted:
            continue
        if name.lower() in (key.lower() for key in headers):
            if discovery:
                return jsonify(error="Используйте разные названия дополнительных заголовков."), 422
            return render("connections", "admin/llm_edit.html", item=safe_form(saved, values), profile_id=profile_id,
                          error="Используйте разные названия дополнительных заголовков."), 422
        headers[name] = value
    values["headers"] = headers
    if discovery:
        with db:
            audit("llm.models_listed", g.user["id"])   # the server contacts an address the administrator typed
        try:
            connection = llm_catalog.discovery_profile(db, current_app.secret_key, values, profile_id)
            return jsonify(models=list_models(connection))
        except (llm_catalog.SettingsError, LlmError) as exc:
            return jsonify(error=str(exc)), 422
    try:
        with db:
            llm_catalog.save_profile(db, current_app.secret_key, values, profile_id)
            audit("llm.connection_saved", g.user["id"])
    except llm_catalog.SettingsError as exc:
        return render("connections", "admin/llm_edit.html", item=safe_form(saved, values), profile_id=profile_id,
                      error=str(exc)), 422
    flash("Подключение сохранено.")
    return redirect(url_for("admin.llm_index", tab="connections"), code=303)


def safe_form(saved, values):
    return {**llm_catalog.PROFILE_DEFAULTS, **saved, **{key: value for key, value in values.items()
            if key in (*FLAGS, *PROFILE_FIELDS) and key != "api_key"}}


def delete(profile_id):
    db = get_db()
    registered_profile(db, profile_id)
    if request.form.get("confirm") != "yes":
        abort(400, description="Подтвердите удаление подключения.")
    with db:
        if not llm_catalog.delete_profile(db, profile_id):
            abort(404)
        audit("llm.connection_deleted", g.user["id"])
    flash("Подключение удалено. Назначения обновлены.")
    return redirect(url_for("admin.llm_index", tab="connections"), code=303)


def run_probe(db, item, purpose):
    started = time.monotonic()
    schema = PROBE_SCHEMA if item.get("supports_json") else None
    prompt = ('Верни объект {"status":"ok"} по заданной схеме.' if schema
              else 'Ответь только объектом JSON {"status":"ok"}.')
    measured = None
    try:
        measured = complete(item, "Это тестовое сообщение IS Manager.", prompt, purpose=purpose, max_tokens=64,
                            schema=schema, deadline=started + 8)
        ok = completion_object(measured.text) == {"status": "ok"}
    except LlmError as exc:
        ok, message, error = False, str(exc), exc.code
    except ValueError:
        ok = False
    if measured is not None:
        message = "Модель вернула контрольный ответ." if ok else llm_catalog.ERROR_LABELS["format"]
        error = "" if ok else "format"
    elapsed = int((time.monotonic() - started) * 1000)
    with db:
        llm_catalog.record_event(db, item["id"], "diagnostic", ok=ok, latency_ms=elapsed, error=error,
                                 input_tokens=measured.input_tokens if measured else 0,
                                 output_tokens=measured.output_tokens if measured else 0)
        audit("llm.connection_checked", g.user["id"])
    return dict(ok=ok, connected=measured is not None, message=message, elapsed_ms=elapsed,
                max_tokens=measured.max_tokens if measured else None)


def probe_profile(db, profile_id):
    item = llm_catalog.runtime_profile(db, current_app.secret_key, profile_id)
    if not item["enabled"]:
        raise llm_catalog.SettingsError("Подключение отключено.")
    return item


def check(profile_id):
    db = get_db()
    registered_profile(db, profile_id)
    try:
        item = probe_profile(db, profile_id)
    except llm_catalog.SettingsError as exc:
        if request.accept_mimetypes.best == "application/json":
            return jsonify(ok=False, message=str(exc), elapsed_ms=0), 422
        return render("connections", error=str(exc)), 422
    result = run_probe(db, item, "diagnostic")
    if request.accept_mimetypes.best == "application/json":
        return jsonify(result)
    flash(result["message"], "info" if result["ok"] else "error")
    return redirect(url_for("admin.llm_index", tab="connections"), code=303)


def diagnose():
    db = get_db()
    target = request.form.get("target", "")
    kind, _, value = target.partition(":")
    if kind == "profile":
        profile_id = positive_id(value)
        registered_profile(db, profile_id)
    elif kind != "task" or value not in TASKS:
        abort(400)
    try:
        item = (probe_profile(db, profile_id) if kind == "profile"
                else llm_catalog.resolve(db, current_app.secret_key, value))
    except llm_catalog.SettingsError as exc:
        return render("diagnostics", events=llm_catalog.diagnostics(db), selected=target, error=str(exc)), 422
    if item:
        result = run_probe(db, item, "diagnostic" if kind == "profile" else value)
        config = {field: item.get(field) for field in (
            "name", "model", "api_type", "base_url", "temperature", "context_window", "timeout_s",
            "supports_json", "supports_system", "supports_stream", "send_temperature", "stream",
        )}
    else:
        message = "Резюме отключено." if llm_catalog.settings(db)[value] == "off" else "Выбрана локальная обработка."
        result, config = {"ok": True, "message": message, "elapsed_ms": 0}, None
    return render("diagnostics", events=llm_catalog.diagnostics(db), result=result, effective=config, selected=target)
