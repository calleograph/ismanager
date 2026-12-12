from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
import time

import pytest

from app.llm_client import LlmError, complete, list_models, validate_endpoint, validate_headers


def test_opencode_catalog_path_and_external_client_filter(monkeypatch):
    def exchange(url, headers, body, *_):
        assert url.geturl() == "https://opencode.ai/inference/v1/models"
        assert body is None and headers["Authorization"] == "Bearer fake-key"
        return 200, "application/json", b'{"data":[{"id":"chat-one"},{"id":"demo-free"},{"id":"big-pickle"}]}'
    monkeypatch.setattr("app.llm_client._exchange", exchange)
    assert list_models({"api_type":"openai_compatible", "base_url":"https://opencode.ai/inference/openai/v1",
                        "api_key":"fake-key"}) == ["chat-one"]


@pytest.mark.parametrize("status,body,reason", [
    (403, b"", "catalog_forbidden"),
    (404, b"", "catalog_unavailable"),
    (200, b"not-json", "catalog_unavailable"),
    (200, b'{"data":[{},{"id":" invalid "},{"id":"audio-only","type":"audio"}]}', "catalog_empty"),
])
def test_catalog_error_does_not_disclose_provider_body(monkeypatch, status, body, reason):
    monkeypatch.setattr("app.llm_client._exchange", lambda *_: (status, "application/json", body))
    with pytest.raises(LlmError) as error:
        list_models({"api_type":"openai_compatible", "base_url":"https://example.org/v1"})
    assert error.value.code == reason


SCHEMA = {
    "type": "object",
    "properties": {"status": {"type": "string"}},
    "required": ["status"],
    "additionalProperties": False,
}


@contextmanager
def gateway(*replies):
    requests = []

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, dict(self.headers), body))
            status, content_type, payload = replies[len(requests) - 1]
            if callable(payload):
                payload = payload()
            raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            if status == 307:
                self.send_header("Location", "/should-not-receive-data")
            self.end_headers()
            try:
                self.wfile.write(raw)
            except BrokenPipeError:
                pass

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield {"base_url": f"http://127.0.0.1:{server.server_port}/v1", "model": "fixture-model",
                   "api_key": "fixture-api-key", "allow_http": True}, requests
        finally:
            server.shutdown()
            thread.join()


def openai_response(text="ready", finish="stop"):
    return {"choices": [{"message": {"content": text}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 17, "completion_tokens": 6}}


def test_compatible_request_applies_settings_and_masks_explicit_secret():
    with gateway((200, "application/json", openai_response('{"status":"ready"}'))) as (profile, requests):
        profile.update(headers={"X-Synthetic-Route": "fixture-value"}, pinned_provider="fixture",
                       protocol_max_tokens=256, context_window=2048, send_temperature=False,
                       supports_system=False, supports_json=True)
        response = complete(profile, "Existing instruction", "Пароль: NeverSendTest237!", schema=SCHEMA)
    path, headers, body = requests[0]
    assert path == "/v1/chat/completions"
    assert headers["Authorization"] == "Bearer fixture-api-key"
    assert headers["X-Synthetic-Route"] == "fixture-value"
    assert body["provider"] == {"only": ["fixture"]}
    assert body["reasoning"] == {"effort": "none"}
    assert body["max_tokens"] == response.max_tokens == 256
    assert body["response_format"]["json_schema"] == {"name": "is_manager", "strict": True, "schema": SCHEMA}
    assert "temperature" not in body
    assert [m["role"] for m in body["messages"]] == ["user"]
    assert "Existing instruction" in body["messages"][0]["content"]
    assert "NeverSendTest237!" not in body["messages"][0]["content"]
    assert response.text == '{"status":"ready"}'
    assert (response.input_tokens, response.output_tokens) == (17, 6)


def test_native_anthropic_structured_stream_reads_text_and_usage_only():
    events = [
        {"type": "message_start", "message": {"content": [], "usage": {"input_tokens": 12, "output_tokens": 0}}},
        {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hidden chain"}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "rea"}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "dy"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
        {"type": "message_stop"},
    ]
    raw = b"".join(b"data: " + json.dumps(event).encode() + b"\r\n\r\n" for event in events)
    with gateway((200, "text/event-stream; charset=utf-8", raw)) as (profile, requests):
        profile.update(api_type="anthropic", supports_json=True, stream=True, supports_stream=True)
        response = complete(profile, "System", "Text", purpose="diagnostic", schema=SCHEMA)
    path, headers, body = requests[0]
    assert path == "/v1/messages" and response.text == "ready"
    assert headers["x-api-key"] == "fixture-api-key" and body["system"] == "System"
    assert "Authorization" not in headers and "stream_options" not in body
    assert body["stream"] is True and body["max_tokens"] == 64
    assert body["output_config"]["format"] == {"type": "json_schema", "schema": SCHEMA}
    assert (response.input_tokens, response.output_tokens, response.finish_reason) == (12, 2, "end_turn")


def test_gateway_retries_only_identified_unsupported_parameters_and_handles_stream():
    payload = b'data: {"choices":[{"delta":{"content":"ready"},"finish_reason":"stop"}]}\n\n'
    payload += b'data: {"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":1}}\n\ndata: [DONE]\n\n'
    with gateway(
        (400, "application/json", {"error": "unsupported stream_options"}),
        (422, "application/json", {"error": "requires max_completion_tokens"}),
        (200, "text/event-stream", payload),
    ) as (profile, requests):
        profile.update(stream=True, supports_stream=True)
        response = complete(profile, "", "Synthetic")
    assert "stream_options" in requests[0][2] and "stream_options" not in requests[1][2]
    assert requests[1][2]["max_tokens"] == requests[2][2]["max_completion_tokens"]
    assert "max_tokens" not in requests[2][2]
    assert response.text == "ready" and response.output_tokens == 1


def test_redirect_is_not_followed_and_provider_errors_never_include_body():
    with gateway((307, "text/plain", b"fixture-provider-bearer-secret")) as (profile, requests):
        with pytest.raises(LlmError) as raised:
            complete(profile, "", "Text")
    assert raised.value.code == "redirect" and "fixture-provider-bearer-secret" not in str(raised.value)
    assert len(requests) == 1
    with gateway((401, "application/json", {"error": "fixture-provider-bearer-secret"})) as (profile, requests):
        with pytest.raises(LlmError) as raised:
            complete(profile, "", "Text")
    assert raised.value.code == "unauthorized" and "fixture-provider-bearer-secret" not in str(raised.value)


def test_timeout_and_truncation_fail_closed():
    def slow():
        time.sleep(0.2)
        return openai_response()

    with gateway((200, "application/json", slow)) as (profile, requests):
        with pytest.raises(LlmError, match="отведённое время"):
            complete(profile, "", "Tea", deadline=time.monotonic() + 0.06)
    with gateway((200, "application/json", openai_response("partial", finish="length"))) as (profile, requests):
        with pytest.raises(LlmError) as raised:
            complete(profile, "", "Tea")
    assert raised.value.code == "truncated"


@pytest.mark.parametrize("headers", [
    {"aUThorization": "fake"}, {"X-Forwarded-For": "127.0.0.1"}, {"X-Test": "row\r\nnext"},
    {"X-duplicate": "first", "x-duplicate": "second"}, {"X-Text": "Ё"},
])
def test_reserved_duplicate_and_invalid_header_bytes_are_rejected(headers):
    with pytest.raises(LlmError, match="дополнительных заголовков"):
        validate_headers(headers)


def test_validate_endpoint_resolves_path_and_requires_explicit_http():
    assert validate_endpoint("", "anthropic") == "https://api.anthropic.com/v1/messages"
    assert validate_endpoint("https://host/v1/chat/completions") == "https://host/v1/chat/completions"
    assert validate_endpoint("http://127.0.0.1:22/api", allow_http=True) == "http://127.0.0.1:22/api/chat/completions"
    for address in ("http://127.0.0.1", "https://user:pass@host", "https://host/?x=1",
                    "https://169.254.169.254", "https://[::ffff:a9fe:a9fe]", "https://host:0"):
        with pytest.raises(LlmError):
            validate_endpoint(address)
