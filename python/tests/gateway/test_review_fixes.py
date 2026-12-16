"""Regression tests for the bugs found in code review of the vendored agentcc client."""

from __future__ import annotations

import asyncio
import io
import json
import logging
from typing import Any
from unittest.mock import ANY, Mock

import httpx
import pytest
import respx

from fi.gateway import AgentCC, AgentCCError, AsyncAgentCC, Gateway
from fi.gateway._exceptions import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    BadGatewayError,
    NotFoundError,
    RateLimitError,
    ServiceUnavailableError,
)
from fi.gateway._retry_policy import RetryPolicy
from fi.gateway._streaming import AsyncSSEParser, SSEParser
from fi.gateway.callbacks.base import CallbackRequest, CallbackResponse
from fi.gateway.callbacks.json_logger import JSONLoggingCallbackHandler
from fi.gateway.callbacks.logging import LoggingCallback
from fi.gateway.testing.recorder import RequestRecorder
from fi.gateway.types.agentcc_metadata import AgentCCMetadata

BASE = "http://gw.test"
COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 1,
    "model": "gpt-4o-mini",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
}
MSG = [{"role": "user", "content": "hi"}]


def _gw(**kw) -> AgentCC:
    kw.setdefault("max_retries", 0)
    return AgentCC(api_key="sk-agentcc-x", base_url=BASE, **kw)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("FI_GATEWAY_API_KEY", "FI_GATEWAY_URL", "AGENTCC_API_KEY", "AGENTCC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


# --- streaming ---------------------------------------------------------------


def _chunk_bytes(event: dict) -> list[bytes]:
    """One SSE event cut in the middle of its JSON and in the middle of a multibyte character."""
    raw = f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode()
    cut = raw.index("é".encode()) + 1  # inside the two-byte é
    return [raw[:cut], raw[cut:]]


def test_sse_line_split_across_chunks_is_reassembled() -> None:
    event = {"id": "1", "choices": [{"delta": {"content": "café"}}]}
    events = list(SSEParser(iter(_chunk_bytes(event) + [b"data: [DONE]\n\n"])))
    assert [e.data for e in events] == [json.dumps(event, ensure_ascii=False), "[DONE]"]


def test_async_sse_line_split_across_chunks_is_reassembled() -> None:
    event = {"id": "1", "choices": [{"delta": {"content": "café"}}]}

    async def gen():
        for chunk in _chunk_bytes(event) + [b"data: [DONE]\n\n"]:
            yield chunk

    async def run():
        return [e.data async for e in AsyncSSEParser(gen())]

    assert asyncio.run(run()) == [json.dumps(event, ensure_ascii=False), "[DONE]"]


def test_sse_crlf_and_trailing_line_without_newline() -> None:
    events = list(SSEParser(iter([b"data: a\r\n\r\ndata: b"])))
    assert [e.data for e in events] == ["a", "b"]


@respx.mock
def test_stream_cache_hit_on_a_real_streamed_response() -> None:
    respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=COMPLETION, headers={"content-type": "application/json", "x-agentcc-cache": "hit_exact"})
    )
    chunks = list(_gw().chat.completions.create(model="gpt-4o-mini", messages=MSG, stream=True))
    assert len(chunks) == 1 and chunks[0].choices[0].delta.content == "hi"


@respx.mock
def test_stream_error_response_is_closed() -> None:
    respx.post(f"{BASE}/v1/chat/completions").mock(return_value=httpx.Response(429, json={"error": {"message": "slow down"}}))
    with pytest.raises(RateLimitError) as exc:
        _gw().chat.completions.create(model="gpt-4o-mini", messages=MSG, stream=True)
    assert exc.value.response.is_closed


# --- errors ------------------------------------------------------------------


def test_string_error_envelope_still_maps_to_a_typed_error() -> None:
    response = httpx.Response(502, json={"error": "upstream unavailable"}, request=httpx.Request("POST", BASE))
    exc = APIStatusError.from_response(response)
    assert isinstance(exc, BadGatewayError) and "upstream unavailable" in exc.message


# --- callbacks ---------------------------------------------------------------


def test_json_logger_reads_cache_status(caplog: pytest.LogCaptureFixture) -> None:
    handler = JSONLoggingCallbackHandler()
    meta = AgentCCMetadata(request_id="r1", provider="openai", latency_ms=5, cache_status="hit_exact")
    with caplog.at_level(logging.INFO):
        request = CallbackRequest(method="POST", url="/v1/chat/completions", headers={}, body=None)
        handler.on_request_end(request, CallbackResponse(status_code=200, headers={}, agentcc=meta))
    assert any("hit_exact" in r.getMessage() for r in caplog.records)


@respx.mock
def test_callbacks_receive_a_callback_response(caplog: pytest.LogCaptureFixture, tmp_path) -> None:
    respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=COMPLETION, headers={"x-agentcc-provider": "openai", "x-agentcc-latency-ms": "7"})
    )
    recorder = RequestRecorder(str(tmp_path / "rec.json"))
    with caplog.at_level(logging.INFO):
        _gw(callbacks=[LoggingCallback(), recorder]).chat.completions.create(model="gpt-4o-mini", messages=MSG)
    assert any("status=200" in r.getMessage() and "provider=openai" in r.getMessage() for r in caplog.records)
    assert len(recorder.recordings) == 1


# --- resources going through the base client ---------------------------------


@respx.mock
def test_speech_sends_metadata_as_json() -> None:
    route = respx.post(f"{BASE}/v1/audio/speech").mock(return_value=httpx.Response(200, content=b"ID3"))
    _gw().audio.speech.create(model="tts-1", voice="alloy", input="hi", request_metadata={"tier": "pro"})
    assert json.loads(route.calls.last.request.headers["x-agentcc-metadata"]) == {"tier": "pro"}


@respx.mock
def test_files_create_is_multipart_and_not_resent_after_a_5xx() -> None:
    route = respx.post(f"{BASE}/v1/files").mock(
        side_effect=[
            httpx.Response(503, json={"error": {"message": "busy"}}),
            httpx.Response(200, json={"id": "file-1", "object": "file", "bytes": 3, "created_at": 1, "filename": "a.jsonl", "purpose": "batch"}),
        ]
    )
    with pytest.raises(ServiceUnavailableError):  # the gateway may have stored it before answering
        _gw(max_retries=1).files.create(file=("a.jsonl", io.BytesIO(b"{}\n")), purpose="batch")
    assert route.call_count == 1
    request = route.calls.last.request
    assert request.headers["content-type"].startswith("multipart/form-data")
    assert b'name="purpose"' in request.content and b'filename="a.jsonl"' in request.content


# --- uploads that fail part way ----------------------------------------------

FILE_FIELDS = {"object": "file", "created_at": 1, "filename": "qa.jsonl", "purpose": "batch"}
POLICIES = [None, RetryPolicy(RateLimitErrorRetries=2, BadGatewayRetries=2, ServiceUnavailableRetries=2, TimeoutRetries=2)]


def _file_part(request: httpx.Request) -> bytes:
    """The bytes sent in the multipart part named "file"."""
    boundary = request.headers["content-type"].split("boundary=", 1)[1].encode()
    for part in request.read().split(b"--" + boundary):
        head, _, body = part.partition(b"\r\n\r\n")
        if b'name="file"' in head:
            return body[: -len(b"\r\n")]
    raise AssertionError("the upload has no file part")


class _FileGateway:
    """A file store that, like the gateway, keeps every upload it receives under a new ID. `first`
    is how the first attempt ends: "stored-502" and "stored-timeout" store the file and lose the
    answer, "unstored-503" and "unstored-429" read the upload and refuse it, "unreached" fails to
    connect. Later attempts are stored and answered."""

    def __init__(self, first: str) -> None:
        self.first = first
        self.sent: list[bytes] = []
        self.stored: dict[str, bytes] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(_file_part(request))
        first = self.first if len(self.sent) == 1 else None
        if first == "unreached":
            raise httpx.ConnectError("connection refused", request=request)
        if first in ("unstored-503", "unstored-429"):
            return httpx.Response(int(first[-3:]), json={"error": {"message": "try again"}}, headers={"retry-after": "0"})
        file_id = f"file-{len(self.stored) + 1}"
        self.stored[file_id] = self.sent[-1]
        if first == "stored-502":
            return httpx.Response(502, json={"error": {"message": "upstream reset"}})
        if first == "stored-timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, json={"id": file_id, "bytes": len(self.sent[-1]), **FILE_FIELDS})


class _Pipe:
    """Bytes that can be read once, with no seek and no file descriptor, like a pipe."""

    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self, size: int = -1) -> bytes:
        size = len(self._data) if size is None or size < 0 else size
        chunk, self._data = self._data[:size], self._data[size:]
        return chunk


def _upload(gateway: _FileGateway, is_async: bool, file: Any, **kw: Any) -> Any:
    """files.create through AgentCC or AsyncAgentCC, answered by `gateway` in the process."""
    if not is_async:
        http = httpx.Client(transport=httpx.MockTransport(gateway))
        return _gw(http_client=http, **kw).files.create(file=("qa.jsonl", file), purpose="batch")

    async def run() -> Any:
        http = httpx.AsyncClient(transport=httpx.MockTransport(gateway))
        client = AsyncAgentCC(api_key="sk-agentcc-x", base_url=BASE, http_client=http, **kw)
        return await client.files.create(file=("qa.jsonl", file), purpose="batch")

    return asyncio.run(run())


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("first, error", [("stored-502", BadGatewayError), ("stored-timeout", APITimeoutError)])
def test_upload_whose_answer_is_lost_creates_one_file(first: str, error: type, policy: Any, is_async: bool) -> None:
    gateway = _FileGateway(first)
    try:
        result = _upload(gateway, is_async, io.BytesIO(b"{}\n"), max_retries=2, retry_policy=policy)
    except error:
        pass
    else:
        assert result.id == "file-1"
    assert list(gateway.stored.values()) == [b"{}\n"]


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("first, error", [("unstored-503", ServiceUnavailableError), ("unstored-429", RateLimitError)])
def test_upload_from_a_stream_that_cannot_rewind_is_not_resent_empty(first: str, error: type, policy: Any, is_async: bool) -> None:
    gateway = _FileGateway(first)
    try:
        result = _upload(gateway, is_async, _Pipe(b"{}\n"), max_retries=2, retry_policy=policy)
    except error:
        assert gateway.stored == {}
    else:
        assert gateway.stored == {result.id: b"{}\n"}
    assert gateway.sent[0] == b"{}\n"


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("first", ["unstored-429", "unreached"])
def test_upload_the_gateway_did_not_act_on_is_resent_with_the_same_bytes(first: str, is_async: bool) -> None:
    gateway = _FileGateway(first)
    result = _upload(gateway, is_async, io.BytesIO(b"{}\n"), max_retries=2)
    assert gateway.sent == [b"{}\n", b"{}\n"]
    assert gateway.stored == {result.id: b"{}\n"}


class _NoSeekable:
    """A file with seek and tell but no seekable(), like SpooledTemporaryFile before Python 3.11."""

    def __init__(self, data: bytes) -> None:
        self._file = io.BytesIO(data)

    def read(self, *args: Any) -> bytes:
        return self._file.read(*args)

    def seek(self, *args: Any) -> int:
        return self._file.seek(*args)

    def tell(self) -> int:
        return self._file.tell()


@pytest.mark.parametrize("is_async", [False, True])
def test_upload_from_a_file_without_seekable_is_resent_with_the_same_bytes(is_async: bool) -> None:
    gateway = _FileGateway("unstored-429")
    result = _upload(gateway, is_async, _NoSeekable(b"{}\n"), max_retries=2)
    assert gateway.sent == [b"{}\n", b"{}\n"]
    assert gateway.stored == {result.id: b"{}\n"}


class _InPlaceSeekOnly(_NoSeekable):
    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence != io.SEEK_SET or offset != self.tell():
            raise io.UnsupportedOperation("only in-place seeks supported")
        return offset


@pytest.mark.parametrize("is_async", [False, True])
def test_upload_rewind_failure_preserves_rate_limit_error(is_async: bool) -> None:
    gateway = _FileGateway("unstored-429")
    callback = Mock(spec=["on_error", "on_retry"])
    with pytest.raises(RateLimitError) as exc:
        _upload(gateway, is_async, _InPlaceSeekOnly(b"{}\n"), max_retries=1, callbacks=[callback])
    assert exc.value.status_code == 429
    callback.on_retry.assert_not_called()
    callback.on_error.assert_called_once_with(ANY, exc.value)
    assert gateway.sent == [b"{}\n"]


class _AudioGateway:
    """Audio endpoints that read the upload and refuse the first one with a 503."""

    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(_file_part(request))
        if len(self.sent) == 1:
            return httpx.Response(503, json={"error": {"message": "try again"}}, headers={"retry-after": "0"})
        return httpx.Response(200, json={"text": "ok"})


def _audio(gateway: _AudioGateway, is_async: bool, endpoint: str, file: Any, **kw: Any) -> Any:
    """audio.<endpoint>.create through AgentCC or AsyncAgentCC, answered by `gateway` in the process."""
    if not is_async:
        http = httpx.Client(transport=httpx.MockTransport(gateway))
        return getattr(_gw(http_client=http, **kw).audio, endpoint).create(file=("qa.wav", file), model="whisper-1")

    async def run() -> Any:
        http = httpx.AsyncClient(transport=httpx.MockTransport(gateway))
        client = AsyncAgentCC(api_key="sk-agentcc-x", base_url=BASE, http_client=http, **kw)
        return await getattr(client.audio, endpoint).create(file=("qa.wav", file), model="whisper-1")

    return asyncio.run(run())


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("endpoint", ["transcriptions", "translations"])
def test_audio_from_a_stream_that_cannot_rewind_is_not_resent_empty(endpoint: str, policy: Any, is_async: bool) -> None:
    gateway = _AudioGateway()
    try:
        _audio(gateway, is_async, endpoint, _Pipe(b"{}\n"), max_retries=2, retry_policy=policy)
    except ServiceUnavailableError:
        assert gateway.sent == [b"{}\n"]
    else:
        assert gateway.sent[0] == b"{}\n" and all(sent == b"{}\n" for sent in gateway.sent)


@pytest.mark.parametrize("is_async", [False, True])
def test_upload_response_hook_connect_error_is_not_retried(is_async: bool) -> None:
    """A caller-supplied httpx client whose response hook raises ConnectError after a
    stored upload must not resend and store the upload twice."""
    gateway = _FileGateway("ok")

    def bad_response_hook(response: httpx.Response) -> None:
        raise httpx.ConnectError("hook failed after response", request=response.request)

    async def async_bad_response_hook(response: httpx.Response) -> None:
        raise httpx.ConnectError("hook failed after response", request=response.request)

    with pytest.raises(APIConnectionError):
        if not is_async:
            http = httpx.Client(
                transport=httpx.MockTransport(gateway),
                event_hooks={"response": [bad_response_hook]},
            )
            _gw(http_client=http, max_retries=2).files.create(file=("qa.jsonl", io.BytesIO(b"{}\n")), purpose="batch")
        else:
            async def _run() -> None:
                http = httpx.AsyncClient(
                    transport=httpx.MockTransport(gateway),
                    event_hooks={"response": [async_bad_response_hook]},
                )
                client = AsyncAgentCC(api_key="sk-agentcc-x", base_url=BASE, http_client=http, max_retries=2)
                await client.files.create(file=("qa.jsonl", io.BytesIO(b"{}\n")), purpose="batch")

            asyncio.run(_run())

    assert list(gateway.stored.values()) == [b"{}\n"]


@pytest.mark.parametrize("is_async", [False, True])
def test_batch_create_pool_timeout_is_retried_pre_dispatch(is_async: bool) -> None:
    """A connection-pool acquisition timeout happens before dispatch, so batch create
    safely retries and succeeds on the second attempt."""
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.PoolTimeout("pool exhausted", request=request)
        return httpx.Response(
            200,
            json={"batch_id": "batch-0123456789ab", "status": "queued", "total": 1, "completed": 0, "failed": 0},
        )

    batch_req = [{"model": "gpt-4o-mini", "messages": MSG}]
    if not is_async:
        http = httpx.Client(transport=httpx.MockTransport(handler))
        result = _gw(http_client=http, max_retries=2).batches.create(batch_req)
    else:
        async def _run() -> Any:
            http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            client = AsyncAgentCC(api_key="sk-agentcc-x", base_url=BASE, http_client=http, max_retries=2)
            return await client.batches.create(batch_req)

        result = asyncio.run(_run())

    assert attempts == 2
    assert result.batch_id == "batch-0123456789ab"


@pytest.mark.parametrize("is_async", [False, True])
def test_batch_create_read_timeout_is_not_retried(is_async: bool) -> None:
    """A read timeout after dispatch must not retry a non-idempotent batch create."""
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout("timed out waiting for response", request=request)

    batch_req = [{"model": "gpt-4o-mini", "messages": MSG}]
    with pytest.raises(APITimeoutError):
        if not is_async:
            http = httpx.Client(transport=httpx.MockTransport(handler))
            _gw(http_client=http, max_retries=2).batches.create(batch_req)
        else:
            async def _run() -> None:
                http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
                client = AsyncAgentCC(api_key="sk-agentcc-x", base_url=BASE, http_client=http, max_retries=2)
                await client.batches.create(batch_req)

            asyncio.run(_run())

    assert attempts == 1


@pytest.mark.parametrize("is_async", [False, True])
def test_connect_error_after_send_request_trace_is_not_retried(is_async: bool) -> None:
    """If httpcore trace already recorded request dispatch, ConnectError must not retry."""
    gateway = _FileGateway("ok")

    def dispatched_connect_error(request: httpx.Request) -> httpx.Response:
        trace = request.extensions.get("trace")
        if trace is not None:
            trace("http11.send_request_headers.started", {})
        gateway.sent.append(_file_part(request))
        raise httpx.ConnectError("reset after dispatch", request=request)

    async def async_dispatched_connect_error(request: httpx.Request) -> httpx.Response:
        trace = request.extensions.get("trace")
        if trace is not None:
            await trace("http11.send_request_headers.started", {})
        gateway.sent.append(_file_part(request))
        raise httpx.ConnectError("reset after dispatch", request=request)

    with pytest.raises(APIConnectionError):
        if not is_async:
            http = httpx.Client(transport=httpx.MockTransport(dispatched_connect_error))
            _gw(http_client=http, max_retries=2).files.create(file=("qa.jsonl", io.BytesIO(b"{}\n")), purpose="batch")
        else:
            async def _run() -> None:
                http = httpx.AsyncClient(transport=httpx.MockTransport(async_dispatched_connect_error))
                client = AsyncAgentCC(api_key="sk-agentcc-x", base_url=BASE, http_client=http, max_retries=2)
                await client.files.create(file=("qa.jsonl", io.BytesIO(b"{}\n")), purpose="batch")

            asyncio.run(_run())

    assert gateway.sent == [b"{}\n"]


def test_async_client_completes_request_through_real_httpcore_async_pool() -> None:
    """Real loopback socket test exercising httpcore.AsyncConnectionPool's awaitable trace hook."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    payload = json.dumps(
        {"batch_id": "batch-0123456789ab", "status": "queued", "total": 1, "completed": 0, "failed": 0}
    ).encode()

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        async def _run() -> Any:
            async with AsyncAgentCC(
                api_key="sk-agentcc-x",
                base_url=f"http://127.0.0.1:{port}",
                allow_insecure_http=True,
                max_retries=1,
            ) as client:
                return await client.batches.create([{"model": "gpt-4o-mini", "messages": MSG}])

        result = asyncio.run(_run())
        assert result.batch_id == "batch-0123456789ab"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@respx.mock
def test_responses_delete_raises_typed_errors() -> None:
    respx.delete(f"{BASE}/v1/responses/resp-1").mock(return_value=httpx.Response(404, json={"error": {"message": "no such response"}}))
    with pytest.raises(NotFoundError):
        _gw().responses.delete("resp-1")


# --- with_options ------------------------------------------------------------


@respx.mock
def test_with_options_overrides_apply_after_the_parent_has_made_a_request() -> None:
    route = respx.post(f"{BASE}/v1/chat/completions").mock(return_value=httpx.Response(200, json=COMPLETION))
    parent = _gw(session_id="s-parent")
    parent.chat.completions.create(model="gpt-4o-mini", messages=MSG)
    child = parent.with_options(session_id="s-child", trace_id="t-1", timeout=5)
    child.chat.completions.create(model="gpt-4o-mini", messages=MSG)
    sent = route.calls.last.request.headers
    assert sent["x-agentcc-session-id"] == "s-child"
    assert sent["x-agentcc-trace-id"] == "t-1"
    assert child._get_base_client()._timeout.read == 5
    # Closing the child must not close the pool it shares with the parent.
    child.close()
    parent.chat.completions.create(model="gpt-4o-mini", messages=MSG)


# --- environment -------------------------------------------------------------


def test_fi_gateway_env_vars_work_for_every_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FI_GATEWAY_API_KEY", "sk-agentcc-env")
    monkeypatch.setenv("FI_GATEWAY_URL", "http://gw.env/v1")
    for cls in (AgentCC, AsyncAgentCC, Gateway):
        client = cls()
        assert client._api_key == "sk-agentcc-env"
        assert client._base_url == "http://gw.env"  # the OpenAI-style /v1 is dropped once, not sent twice


def test_missing_key_message_names_the_fi_variable() -> None:
    with pytest.raises(AgentCCError, match="FI_GATEWAY_API_KEY"):
        AgentCC(base_url=BASE)
