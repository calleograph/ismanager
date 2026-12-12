"""Bounded HTTP client for administrator-configured language models."""
from contextlib import closing
from dataclasses import dataclass
import http.client
import ipaddress
import json
import re
import socket
import ssl
from threading import Timer
import time
from urllib.parse import urlsplit, urlunsplit


API_TYPES = {
    "openai_compatible": "OpenAI-совместимый",
    "openai": "OpenAI",
    "anthropic": "Anthropic (Claude)",
    "custom": "Свой OpenAI-подобный сервис",
}
DEFAULT_BASE = {"openai": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com/v1"}
DEFAULT_LIMITS = {"protocol": 60000, "summary": 40000, "map": 60000, "diagnostic": 64}
MAX_RESPONSE = 4 * 1024**2
STREAM_END = object()
NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}\Z")
RESERVED_HEADERS = {
    "accept", "accept-encoding", "authorization", "proxy-authorization", "content-type",
    "content-length", "content-encoding", "host", "cookie", "connection", "transfer-encoding",
    "upgrade", "trailer", "expect", "te", "x-api-key", "anthropic-version", "forwarded",
}
ERRORS = {
    "catalog_unavailable": "Провайдер не вернул каталог моделей. Проверьте адрес API или введите идентификатор вручную.",
    "catalog_forbidden": "У ключа нет доступа к списку моделей. Проверьте права или укажите идентификатор вручную.",
    "catalog_empty": "В ответе нет подходящих моделей. Введите идентификатор вручную.",
    "endpoint": "Укажите корректный HTTP(S)-адрес API без логина, пароля и параметров запроса.",
    "http_disabled": "Для адреса HTTP включите разрешение HTTP в настройках подключения.",
    "headers": "Проверьте имена и значения дополнительных заголовков. Служебные заголовки задаёт IS Manager.",
    "not_configured": "Укажите модель и необходимые параметры подключения.",
    "unauthorized": "Провайдер отклонил ключ API.",
    "forbidden": "Провайдер запретил доступ к модели.",
    "not_found": "Модель или адрес API не найдены.",
    "rate_limited": "Провайдер ограничил частоту запросов.",
    "bad_request": "Провайдер отклонил параметры запроса. Проверьте модель и возможности подключения.",
    "redirect": "Провайдер перенаправил запрос. Укажите конечный адрес API.",
    "tls": "Не удалось проверить TLS-сертификат API. Проверьте имя сервера и доверенный удостоверяющий центр.",
    "transport": "Не удалось подключиться к API модели. Проверьте адрес и сетевую доступность.",
    "timeout": "Модель не ответила за отведённое время.",
    "context": "Запрос превышает настроенное окно контекста модели.",
    "invalid_response": "Модель не вернула пригодный ответ. Проверьте адрес API, модель и настройки подключения.",
    "empty": "Модель вернула пустой ответ.",
    "truncated": "Модель исчерпала предел токенов ответа. Увеличьте предел или настройте режим рассуждений.",
    "refusal": "Модель отказалась отвечать на запрос.",
    "filtered": "Ответ остановлен фильтром провайдера.",
    "provider_error": "API модели вернул ошибку.",
    "privacy_check_failed": "Не удалось проверить запрос на секреты. Запрос к модели не отправлен.",
}
HTTP_ERRORS = {400: "bad_request", 401: "unauthorized", 403: "forbidden", 404: "not_found",
               408: "timeout", 413: "context", 422: "bad_request", 429: "rate_limited"}


class LlmError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(ERRORS.get(code, "Провайдер вернул ошибку HTTP."))


@dataclass(frozen=True)
class Completion:
    text: str
    input_tokens: int
    output_tokens: int
    elapsed_ms: int
    finish_reason: str
    max_tokens: int


def completion_object(text):
    """Read a JSON object, including a single Markdown code fence."""
    if not isinstance(text, str) or len(text) > 150_000:
        raise ValueError("Некорректный JSON.")
    text = text.strip()
    if match := re.fullmatch(r"```(?:json)?\s*([\s\S]+?)\s*```", text, re.I):
        text = match[1]
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        raise ValueError("Некорректный JSON.") from None
    if not isinstance(value, dict):
        raise ValueError("Ожидался объект JSON.")
    return value


def validate_endpoint(base_url, api_type="openai_compatible", *, allow_http=False):
    address = base_url.strip() or DEFAULT_BASE.get(api_type, "")
    try:
        url = urlsplit(address)
        if (api_type not in API_TYPES or len(address) > 1024 or url.scheme not in {"http", "https"}
                or not url.hostname or url.username is not None or url.password is not None
                or url.query or url.fragment or url.port == 0 or "\\" in address
                or any(not 33 <= ord(char) <= 126 for char in address)):
            raise ValueError
        try:
            address_ip = ipaddress.ip_address(url.hostname)
        except ValueError:
            if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", url.hostname):
                raise
        else:
            address_ip = getattr(address_ip, "ipv4_mapped", None) or address_ip
            if address_ip.is_link_local or address_ip.is_multicast or address_ip.is_unspecified:
                raise ValueError
    except ValueError:
        raise LlmError("endpoint") from None
    if url.scheme == "http" and not allow_http:
        raise LlmError("http_disabled")
    suffix = "/messages" if api_type == "anthropic" else "/chat/completions"
    path = url.path.rstrip("/")
    if not path.endswith(suffix):
        path = (path or "/v1") + suffix
    return urlunsplit((url.scheme, url.netloc, path, "", ""))


def validate_headers(headers):
    if not isinstance(headers, dict) or len(headers) > 32:
        raise LlmError("headers")
    clean = {}
    names = set()
    for name, value in headers.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise LlmError("headers")
        normalized = name.lower()
        if (not NAME.fullmatch(name) or normalized in RESERVED_HEADERS or normalized in names
                or normalized.startswith(("x-forwarded-", "proxy-"))
                or len(value) > 4096 or any(not 32 <= ord(char) <= 255 or ord(char) == 127 for char in value)):
            raise LlmError("headers")
        names.add(normalized)
        clean[name] = value
    return clean


def _target(profile):
    kind = profile.get("api_type", "openai_compatible")
    key = profile.get("api_key", "")
    url = urlsplit(validate_endpoint(profile.get("base_url", ""), kind, allow_http=profile.get("allow_http", False)))
    headers = validate_headers(profile.get("headers", {}))
    if kind == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
        if key:
            headers["x-api-key"] = key
    elif key:
        headers["Authorization"] = "Bearer " + key
    return url, headers


def list_models(profile):
    url, headers = _target(profile)
    suffix = "/messages" if profile["api_type"] == "anthropic" else "/chat/completions"
    base = url.path.removesuffix(suffix)
    opencode = url.hostname == "opencode.ai" and base in {
        "/inference/openai/v1", "/inference/anthropic/v1",
        "/inference/go/openai/v1", "/inference/go/anthropic/v1",
    }
    if opencode:
        base = "/inference/go/v1" if base.startswith("/inference/go/") else "/inference/v1"
    headers["Accept"] = "application/json"
    status, _, raw = _exchange(url._replace(path=base + "/models"), headers, None, 8,
                               time.monotonic() + 8, profile.get("ca_pem", ""))
    if not 200 <= status < 300:
        if status in (404, 405):
            raise LlmError("catalog_unavailable")
        if status == 403:
            raise LlmError("catalog_forbidden")
        raise LlmError("redirect" if 300 <= status < 400 else HTTP_ERRORS.get(status, "provider_error"))
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        raise LlmError("catalog_unavailable") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise LlmError("catalog_unavailable")
    ids = set()
    secrets = [value for value in (profile.get("api_key"), *profile.get("headers", {}).values()) if value]
    for model in payload["data"]:
        if not isinstance(model, dict):
            continue
        name = model.get("id")
        if not isinstance(name, str) or not 1 <= len(name) <= 256 or not name.isprintable() or name.strip() != name:
            continue
        if any(name == value or (len(value) >= 8 and value in name) for value in secrets):
            continue
        if model.get("type") in ("embedding", "decision", "image", "audio", "video"):
            continue
        if opencode and (name.endswith("-free") or name == "big-pickle"):
            continue
        ids.add(name)
    if not ids:
        raise LlmError("catalog_empty")
    return sorted(ids, key=str.casefold)


def _exchange(url, headers, body, timeout, deadline, ca_pem):
    def seconds():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LlmError("timeout")
        return min(timeout, remaining)

    try:
        if url.scheme == "https":
            context = ssl.create_default_context()
            if ca_pem:
                context.load_verify_locations(cadata=ca_pem)
            connection = http.client.HTTPSConnection(url.hostname, url.port, timeout=seconds(), context=context)
        else:
            connection = http.client.HTTPConnection(url.hostname, url.port, timeout=seconds())
        with closing(connection):
            connection.connect()
            connected = connection.sock
            connected.settimeout(seconds())

            def interrupt():
                try:
                    connected.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            timer = Timer(max(0, deadline - time.monotonic()), interrupt)
            timer.daemon = True
            timer.start()
            try:
                if body is None:
                    connection.request("GET", url.path, headers=headers)
                else:
                    data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
                    connection.request("POST", url.path, data, headers)
                with connection.getresponse() as response:
                    mime = response.getheader("Content-Type", "").partition(";")[0].strip().lower()
                    limit = MAX_RESPONSE if 200 <= response.status < 300 else 8192
                    raw = bytearray()
                    streamed = mime == "text/event-stream" and 200 <= response.status < 300
                    while not response.isclosed() and len(raw) <= limit:
                        connected.settimeout(seconds())
                        read = response.readline if streamed else response.read1
                        part = read(min(65536, limit + 1 - len(raw)))
                        if not part:
                            break
                        raw.extend(part)
                        if streamed and part.rstrip(b"\r\n") in {b"data: [DONE]", b"event: message_stop"}:
                            break
                    if len(raw) > limit and 200 <= response.status < 300:
                        raise LlmError("invalid_response")
                    seconds()
                    return response.status, mime, raw
            finally:
                timer.cancel()
    except TimeoutError:
        raise LlmError("timeout") from None
    except ssl.SSLError:
        raise LlmError("tls") from None
    except (OSError, http.client.HTTPException):
        raise LlmError("timeout" if time.monotonic() >= deadline else "transport") from None

def _events(raw):
    parts = []
    for line in raw.splitlines() + [b""]:
        if line.startswith(b"data:"):
            parts.append(line[5:].lstrip(b" "))
        if not line.strip() and parts:
            data = b"\n".join(parts)
            parts.clear()
            if data == b"[DONE]":
                yield STREAM_END
                return
            yield json.loads(data)
        elif line == b"event: message_stop":
            yield STREAM_END
            return


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(block.get("text", "") for block in content
                       if isinstance(block, dict) and block.get("type") in {"text", "output_text"}
                       and isinstance(block.get("text"), str))
    return ""


def _answer(raw, streamed, anthropic):
    content = []
    usage = {}
    finish = ""
    refusal = reasoning = False
    ended = False
    try:
        for data in _events(raw) if streamed else (json.loads(raw),):
            if data is STREAM_END:
                ended = True
                continue
            if data.get("error") or data.get("type") == "error":
                raise LlmError("provider_error")
            usage.update(data.get("usage") or {})
            if anthropic:
                ended |= data.get("type") == "message_stop"
                source = data.get("message", data)
                usage.update(source.get("usage") or {})
                block = data.get("content_block", data.get("delta", {}))
                content.append(_text(source.get("content")) or (
                    _text(block.get("text")) if block.get("type") in {"text", "text_delta"} else ""))
                reasoning |= block.get("type") in {"thinking", "thinking_delta", "redacted_thinking"} or any(
                    block.get("type") in {"thinking", "redacted_thinking"} for block in source.get("content", []))
                finish = source.get("stop_reason") or block.get("stop_reason") or finish
            else:
                choices = data.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                message = choice.get("delta" if streamed else "message") or {}
                content.append(_text(message.get("content")))
                refusal |= bool(message.get("refusal"))
                reasoning |= bool(message.get("reasoning") or message.get("reasoning_content"))
                finish = choice.get("finish_reason") or finish
    except LlmError:
        raise
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise LlmError("invalid_response") from None
    answer = "".join(content)
    reasoning |= "<think>" in answer.lower()
    answer = re.sub(r"<think>.*?(?:</think>|\Z)", "", answer, flags=re.I | re.S).strip()
    known_finish = {"stop", "stop_sequence", "length", "end_turn", "max_tokens", "tool_calls", "tool_use",
                    "content_filter", "refusal", "pause_turn"}
    finish = finish if isinstance(finish, str) and finish in known_finish else ""
    if streamed and not (finish or ended):
        raise LlmError("invalid_response")

    def tokens(key):
        value = usage.get(key)
        return value if type(value) is int and 0 <= value <= 100_000_000 else 0

    return (answer, tokens("input_tokens" if anthropic else "prompt_tokens"),
            tokens("output_tokens" if anthropic else "completion_tokens"), finish, refusal, reasoning)


def _correct_request(body, error, anthropic):
    if not anthropic and "max_tokens" in body and "max_completion_tokens" in error:
        body["max_completion_tokens"] = body.pop("max_tokens")
    elif "stream_options" in body and "stream_options" in error:
        body.pop("stream_options")
    elif body.get("stream") and "stream" in error:
        body.pop("stream", None)
        body.pop("stream_options", None)
    elif "temperature" in body and "temperature" in error:
        body.pop("temperature")
    elif "reasoning" in body and "reasoning" in error:
        body.pop("reasoning")
    else:
        return False
    return True


def complete(profile, system, user, *, purpose="protocol", max_tokens=None, schema=None, ca_pem="", deadline=None):
    """Submit already anonymized input. Provider errors never disclose payloads or credentials."""
    from .privacy.guard import mask_secrets

    started = time.monotonic()
    kind = profile.get("api_type", "openai_compatible")
    anthropic = kind == "anthropic"
    key, model = profile.get("api_key", ""), profile.get("model", "")
    if (not model or len(model) > 256 or any(ord(char) < 32 for char in model)
            or len(key) > 4096 or any(not 33 <= ord(char) <= 126 for char in key)):
        raise LlmError("not_configured")
    url, headers = _target(profile)
    headers.update({"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    try:
        system, _ = mask_secrets(system)
        user, _ = mask_secrets(user)
    except Exception:
        raise LlmError("privacy_check_failed") from None
    limit = profile.get("max_tokens") or profile.get(f"{purpose}_max_tokens") or DEFAULT_LIMITS.get(purpose, 4000)
    if max_tokens:
        limit = min(limit, max_tokens)
    if window := profile.get("context_window", 0):
        room = window - (len(system) + len(user) + 1) // 2 - 256
        if room < 64:
            raise LlmError("context")
        limit = min(limit, room)
    else:
        room = 16000
    separate = profile.get("supports_system", True)
    body = {"model": model, "max_tokens": limit,
            "messages": [{"role": "user", "content": user if separate else f"{system}\n\n{user}"}]}
    if separate:
        if anthropic:
            body["system"] = system
        else:
            body["messages"].insert(0, {"role": "system", "content": system})
    if profile.get("send_temperature", True):
        body["temperature"] = profile.get("temperature", 0.0)
    if schema is not None and profile.get("supports_json", False):
        if anthropic:
            body["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
        else:
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": "is_manager", "strict": True, "schema": schema}}
    if kind == "openai_compatible" and (provider := profile.get("pinned_provider")):
        body["provider"] = {"only": [provider]}
    reasoning_mode = profile.get("reasoning", "off")
    is_compatible = kind in {"openai_compatible", "custom"}
    if is_compatible and reasoning_mode == "off":
        body["reasoning"] = {"effort": "none"}
    if profile.get("stream", False) and profile.get("supports_stream", False):
        body["stream"] = True
        if not anthropic:
            body["stream_options"] = {"include_usage": True}
    timeout = profile.get("timeout_s", 180)
    request_limit = started + timeout
    deadline = deadline if body.get("stream") and deadline is not None else min(deadline or request_limit, request_limit)
    ca_pem = (ca_pem or profile.get("ca_pem", "")) if profile.get("use_ca", False) else ""
    retried_length = False
    for _ in range(7):
        status, mime, raw = _exchange(url, headers, body, timeout, deadline, ca_pem)
        if not 200 <= status < 300:
            if status in {400, 422} and _correct_request(body, raw.decode("utf-8", errors="replace").lower(), anthropic):
                continue
            raise LlmError("redirect" if 300 <= status < 400 else HTTP_ERRORS.get(status, f"http_{status}"))
        answer, input_tokens, output_tokens, finish, refused, reasoning = _answer(raw, mime == "text/event-stream", anthropic)
        if refused or finish == "refusal":
            raise LlmError("refusal")
        if finish == "content_filter":
            raise LlmError("filtered")
        if finish in {"max_tokens", "length"}:
            if not answer and reasoning and not retried_length:
                retried_length = True
                if is_compatible and reasoning_mode == "auto":
                    body["reasoning"] = {"effort": "none"}
                elif room > limit and max_tokens is None:
                    limit = min(room, 200000, limit * 2)
                    body["max_completion_tokens" if "max_completion_tokens" in body else "max_tokens"] = limit
                else:
                    raise LlmError("truncated")
                continue
            raise LlmError("truncated")
        if not answer:
            raise LlmError("empty")
        return Completion(answer, input_tokens, output_tokens, round((time.monotonic() - started) * 1000),
                          finish, limit)
    raise LlmError("bad_request")
