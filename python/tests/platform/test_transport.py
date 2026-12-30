"""The hand-written transport, against an in-process httpx MockTransport (no backend)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import subprocess
import sys
import warnings
from pathlib import Path

import fi.platform as fp
import httpx
import pytest
from fi.platform import _transport
from fi.utils.errors import SDKException

BASE = "http://backend.test"


@pytest.mark.parametrize("installed_version", ["1.2.3", None])
def test_transport_with_foreign_fi_package(installed_version):
    code = """
import sys
import types
from importlib.metadata import PackageNotFoundError
from unittest.mock import patch

# Another distribution owns fi/__init__.py and does not define __version__.
fi = types.ModuleType("fi")
fi.__path__ = [sys.argv[1]]
sys.modules["fi"] = fi
assert not hasattr(fi, "__version__")
installed_version = sys.argv[2]
with patch("importlib.metadata.version") as version:
    if installed_version:
        version.return_value = installed_version
    else:
        version.side_effect = PackageNotFoundError("futureagi")
    import fi.platform._transport
    from fi.platform import Client
    with Client(api_key="k", secret_key="s", base_url="http://backend.test") as client:
        config = fi.platform._transport.Config("k", "s", "http://backend.test", 30, 0)
        assert config.headers()["User-Agent"] == "futureagi-python/" + (installed_version or "0.0.0")
    assert version.call_args_list
    assert all(call.args == ("futureagi",) for call in version.call_args_list)
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(Path(__file__).resolve().parents[2] / "fi"), installed_version or ""],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr(_transport.time, "sleep", lambda s: None)


def _client(handler, **kw) -> fp.Client:
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return fp.Client(api_key="k", secret_key="s", base_url=BASE, http_client=http, **kw)


def _dataset_response() -> httpx.Response:
    return httpx.Response(200, json={"status": True, "result": {"message": "ok", "dataset_id": "d1", "dataset_name": "x"}})


def test_write_is_not_retried_on_5xx_but_read_is():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if len([c for c in calls if c == request.method]) == 1:
            return httpx.Response(503, json={"detail": "busy"})
        return _dataset_response() if request.method == "POST" else httpx.Response(200, json={"status": True, "result": {"datasets": [], "total_pages": 1}})

    client = _client(handler, max_retries=2)
    with pytest.raises(fp.InternalServerError):  # a POST may already have been applied
        client.datasets.create(new_dataset_name="x")
    assert calls == ["POST"]
    client.datasets.list().first_page()  # a GET is safe to repeat
    assert calls == ["POST", "GET", "GET"]


def test_429_on_a_write_is_not_retried_but_on_a_read_it_is():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if len([c for c in calls if c == request.method]) == 1:
            return httpx.Response(429, headers={"retry-after": "0"})
        return _dataset_response() if request.method == "POST" else httpx.Response(200, json={"status": True, "result": {"datasets": [], "total_pages": 1}})

    client = _client(handler, max_retries=2)
    with pytest.raises(fp.RateLimitError):
        client.datasets.create(new_dataset_name="x")
    assert calls == ["POST"]
    client.datasets.list().first_page()
    assert calls == ["POST", "GET", "GET"]


_PARTIAL_BATCH_BODY = {
    "status": False,
    "error": "Evaluation rate limit reached",
    "completed_results": [{"eval_id": "eval-0", "value": "Pass"}],
    "failed_index": 1,
}
_BATCH_REQUEST = {"inputs": {"input": ["a", "b"], "output": ["A", "B"]}, "is_async": False}


def test_429_with_completed_batch_items_is_not_resent():
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429, json=_PARTIAL_BATCH_BODY) if len(calls) == 1 else httpx.Response(200, json={"status": True, "result": {}})

    with pytest.raises(fp.RateLimitError) as exc:
        _client(handler, max_retries=2).request("POST", "/sdk/api/v1/new-eval/", body=_BATCH_REQUEST, options=_transport.with_idempotency_key(None, "batch-key"))
    assert len(calls) == 1
    assert exc.value.body == _PARTIAL_BATCH_BODY
    assert exc.value.body["completed_results"][0]["eval_id"] == "eval-0"
    assert exc.value.body["failed_index"] == 1


def test_async_429_with_completed_batch_items_is_not_resent():
    calls: list[int] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429, json=_PARTIAL_BATCH_BODY) if len(calls) == 1 else httpx.Response(200, json={"status": True, "result": {}})

    async def scenario() -> None:
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=http, max_retries=2) as client:
            with pytest.raises(fp.RateLimitError) as exc:
                await client.request("POST", "/sdk/api/v1/new-eval/", body=_BATCH_REQUEST, options=_transport.with_idempotency_key(None, "batch-key"))
        assert exc.value.body == _PARTIAL_BATCH_BODY

    asyncio.run(scenario())
    assert len(calls) == 1


_NO_INDEX_BODIES = [
    {"status": False, "completed_results": [{"eval_id": "eval-0"}]},
    {"status": False, "completed_results": [{"eval_id": "eval-0"}], "failed_index": None},
]


@pytest.mark.parametrize("body", _NO_INDEX_BODIES)
def test_429_with_completed_items_and_no_failed_index_is_not_resent(body):
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429, json=body) if len(calls) == 1 else httpx.Response(200, json={"status": True, "result": {}})

    with pytest.raises(fp.RateLimitError) as exc:
        _client(handler, max_retries=2).request("POST", "/sdk/api/v1/new-eval/", body=_BATCH_REQUEST, options=_transport.with_idempotency_key(None, "batch-key"))
    assert len(calls) == 1
    assert exc.value.body == body


def test_async_429_with_completed_items_and_no_failed_index_is_not_resent():
    calls: list[int] = []
    body = _NO_INDEX_BODIES[0]

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429, json=body) if len(calls) == 1 else httpx.Response(200, json={"status": True, "result": {}})

    async def scenario() -> None:
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=http, max_retries=2) as client:
            with pytest.raises(fp.RateLimitError) as exc:
                await client.request("POST", "/sdk/api/v1/new-eval/", body=_BATCH_REQUEST, options=_transport.with_idempotency_key(None, "batch-key"))
        assert exc.value.body == body

    asyncio.run(scenario())
    assert len(calls) == 1


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"completed_results": [], "failed_index": 0},
        {"completed_results": []},
        {"completed_results": "eval-0", "failed_index": 1},
        {"result": {"completed_results": [{"eval_id": "eval-0"}], "failed_index": 1}},
        [1],
    ],
)
def test_429_without_completed_batch_items_is_still_retried(body):
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429, json=body, headers={"retry-after": "0"}) if len(calls) == 1 else httpx.Response(200, json={"status": True, "result": {"ok": 1}})

    assert _client(handler, max_retries=1).request("POST", "/sdk/api/v1/new-eval/", body=_BATCH_REQUEST, options=_transport.with_idempotency_key(None, "batch-key")) == {"ok": 1}
    assert len(calls) == 2


def test_connection_error_is_not_retried_for_a_write():
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("boom")

    with pytest.raises(fp.APIConnectionError):
        _client(handler, max_retries=2).datasets.create(new_dataset_name="x")
    assert len(calls) == 1


def test_callers_client_is_neither_reconfigured_nor_closed():
    http = httpx.Client(base_url="http://my-service", timeout=5, transport=httpx.MockTransport(lambda r: _dataset_response()))
    with fp.Client(api_key="k", secret_key="s", base_url=BASE, http_client=http) as client:
        client.datasets.create(new_dataset_name="x")
    assert str(http.base_url).rstrip("/") == "http://my-service"
    assert http.timeout.read == 5
    assert not http.is_closed


def test_request_goes_to_the_configured_base_url_with_its_own_timeout():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["timeout"] = request.extensions.get("timeout")
        return _dataset_response()

    _client(handler, timeout=7).datasets.create(new_dataset_name="x")
    assert seen["url"] == f"{BASE}/model-hub/develops/create-empty-dataset/"
    assert seen["timeout"]["read"] == 7


def test_non_json_success_body_is_an_api_error():
    client = _client(lambda r: httpx.Response(200, text="<html>maintenance</html>", headers={"content-type": "text/html"}))
    with pytest.raises(fp.APIError, match="non-JSON"):
        client.datasets.create(new_dataset_name="x")


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_strict_json_reads_nan_and_infinity_as_a_non_json_body(token):
    """`Operation(strict_json=True)` refuses the constants Python's json accepts but JSON
    does not; the default operation still reads them."""
    text = '{"status": true, "result": {"value": ' + token + "}}"
    client = _client(lambda r: httpx.Response(200, text=text, headers={"content-type": "application/json"}))
    strict = dataclasses.replace(_transport.raw_operation("GET", "/x/"), strict_json=True)
    with pytest.raises(fp.APIError, match="non-JSON") as exc:
        client._transport.request(strict)
    assert exc.value.status_code == 200 and exc.value.body == text
    assert _transport.Operation(id="x", method="GET", path="/x/", unwrap=None, pagination=None).strict_json is False
    assert isinstance(client.request("GET", "/x/")["value"], float)  # the default is unchanged


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_strict_json_reads_an_error_body_with_nan_as_text(token):
    """A non-2xx body is decoded with the operation's strict-JSON policy too: the status and
    subclass stay, but no envelope field is taken from it; the default operation still reads it."""
    text = '{"status": false, "code": "synthetic_refusal", "detail": ' + token + "}"
    client = _client(lambda r: httpx.Response(409, text=text, headers={"content-type": "application/json"}))
    strict = dataclasses.replace(_transport.raw_operation("GET", "/x/"), strict_json=True)
    with pytest.raises(fp.ConflictError) as exc:
        client._transport.request(strict)
    assert exc.value.status_code == 409 and exc.value.body == text
    assert (exc.value.type, exc.value.code, exc.value.detail) == (None, None, None)
    with pytest.raises(fp.ConflictError) as loose:
        client.request("GET", "/x/")
    assert loose.value.code == "synthetic_refusal"  # the default is unchanged


def test_redirect_without_a_target_is_an_error_not_an_empty_result():
    client = _client(lambda r: httpx.Response(301))
    with pytest.raises(fp.APIError) as exc:
        client.datasets.list().first_page()
    assert exc.value.status_code == 301


def test_redirect_within_the_origin_is_followed_with_credentials():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(307, headers={"location": "/model-hub/develops/get-datasets/"})
        return httpx.Response(200, json={"status": True, "result": {"datasets": [], "total_pages": 1}})

    _client(handler, workspace_id="w1").datasets.list().first_page()
    assert [str(r.url) for r in seen] == [f"{BASE}/model-hub/develops/get-datasets/?page=0", f"{BASE}/model-hub/develops/get-datasets/"]
    assert seen[1].headers["x-api-key"] == "k" and seen[1].headers["x-workspace-id"] == "w1"


def test_303_is_followed_as_a_get_without_the_body():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        request.read()
        return httpx.Response(303, headers={"location": f"{BASE}/done/"}) if len(seen) == 1 else _dataset_response()

    _client(handler).datasets.create(new_dataset_name="x")
    assert [(r.method, str(r.url)) for r in seen] == [("POST", f"{BASE}/model-hub/develops/create-empty-dataset/"), ("GET", f"{BASE}/done/")]
    assert seen[1].content == b""


def test_redirect_off_the_origin_is_refused_so_the_keys_never_travel():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(302, headers={"location": "https://evil.example/collect"})

    with pytest.raises(fp.APIConnectionError, match="not followed"):
        _client(handler).datasets.list().first_page()
    assert seen == ["backend.test"]


def test_a_callers_client_that_follows_redirects_itself_is_still_held_to_the_origin():
    """[P1, review 2] The redirect policy is per request, not per client: an injected
    `httpx.Client(follow_redirects=True)` must not forward the keys to another host either."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.url.host} {request.headers.get('x-api-key')}")
        if request.url.host == "origin.test":
            return httpx.Response(302, headers={"location": "https://other.test/collect"})
        return httpx.Response(200, json={"status": True, "result": {}})

    http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    client = fp.Client(api_key="synthetic-key", secret_key="s", base_url="https://origin.test", http_client=http)
    with pytest.raises(fp.APIConnectionError, match="not followed"):
        client.request("GET", "/probe/")
    assert seen == ["origin.test synthetic-key"]  # other.test never saw a request, let alone the key

    async def handler_async(request: httpx.Request) -> httpx.Response:
        return handler(request)

    async def scenario() -> None:
        seen.clear()
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler_async), follow_redirects=True)
        async with fp.AsyncClient(api_key="synthetic-key", secret_key="s", base_url="https://origin.test", http_client=http) as client:
            with pytest.raises(fp.APIConnectionError, match="not followed"):
                await client.request("POST", "/probe/", body={"x": 1})

    asyncio.run(scenario())
    assert seen == ["origin.test synthetic-key"]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_follow_redirects_false_raises_the_redirect_without_a_second_request(status):
    """`RequestOptions(follow_redirects=False)` turns even a same-origin redirect into an
    APIError carrying the 3xx status; the default still follows it."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        if request.url.path == "/moved/":
            return httpx.Response(200, json={"status": True, "result": {"ok": True}})
        return httpx.Response(status, headers={"location": f"{BASE}/moved/"})

    client = _client(handler)
    no_follow = fp.RequestOptions(follow_redirects=False)
    with pytest.raises(fp.APIError) as exc:
        client.request("POST", "/probe/", body={"x": 1}, options=no_follow)
    assert exc.value.status_code == status
    with pytest.raises(fp.APIError):
        client.request("GET", "/probe/", options=no_follow)
    assert seen == ["POST /probe/", "GET /probe/"]
    assert fp.RequestOptions().follow_redirects is True
    assert client.request("GET", "/probe/") == {"ok": True}  # the default follows
    assert seen[2:] == ["GET /probe/", "GET /moved/"]

    async def handler_async(request: httpx.Request) -> httpx.Response:
        return handler(request)

    async def scenario() -> None:
        seen.clear()
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler_async))
        async with fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=http) as aclient:
            with pytest.raises(fp.APIError) as aexc:
                await aclient.request("PUT", "/probe/", body={"x": 1}, options=no_follow)
            assert aexc.value.status_code == status
            assert await aclient.request("GET", "/probe/") == {"ok": True}

    asyncio.run(scenario())
    assert seen == ["PUT /probe/", "GET /probe/", "GET /moved/"]


def test_before_send_sees_every_attempt_and_can_stop_the_call():
    """`before_send` gets each built request, a retry included, just before it is sent;
    an exception it raises stops the call before that request goes out."""
    sent: list[str] = []
    checked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.method)
        return httpx.Response(503, headers={"retry-after": "0"})

    def before_send(request: httpx.Request) -> None:
        checked.append(request.method)
        if len(checked) == 2:
            raise RuntimeError("stopped")

    op = _transport.raw_operation("GET", "/probe/")
    with pytest.raises(RuntimeError, match="stopped"):
        _client(handler, max_retries=2)._transport.request(op, before_send=before_send)
    assert (checked, sent) == (["GET", "GET"], ["GET"])

    async def handler_async(request: httpx.Request) -> httpx.Response:
        return handler(request)

    async def scenario() -> None:
        sent.clear()
        checked.clear()
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler_async))
        async with fp.AsyncClient(
            api_key="k", secret_key="s", base_url=BASE, http_client=http
        ) as aclient:
            with pytest.raises(RuntimeError, match="stopped"):
                await aclient._transport.request(op, before_send=before_send)

    asyncio.run(scenario())
    assert (checked, sent) == (["GET", "GET"], ["GET"])


def test_redirect_loop_stops_after_five_hops():
    client = _client(lambda r: httpx.Response(302, headers={"location": f"{BASE}/again/"}))
    with pytest.raises(fp.APIConnectionError, match="more than 5 redirects"):
        client.datasets.list().first_page()


def test_explicit_none_is_sent_as_null_and_an_omitted_argument_is_left_out():
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.read())
        return httpx.Response(200, json={"status": True, "result": {"id": "p1"}})

    client = _client(handler)
    client.prompts.update("p1", prompt_folder=None)  # clears the folder: the field goes as null
    assert json.loads(seen[-1]) == {"prompt_folder": None}
    client.prompts.update("p1", name="n")  # prompt_folder not passed: left out
    assert json.loads(seen[-1]) == {"name": "n"}
    client.request("PATCH", "/x/", body={"prompt_folder": None, "skip": fp.NOT_GIVEN}, options=None)  # the escape hatches keep an explicit None too
    assert json.loads(seen[-1]) == {"prompt_folder": None}
    client.prompts.update("p1", name="n", extra_body={"other": None})
    assert json.loads(seen[-1]) == {"name": "n", "other": None}
    assert repr(fp.NOT_GIVEN) == "NOT_GIVEN" and not fp.NOT_GIVEN


def test_query_and_form_fields_drop_none_since_they_cannot_carry_null():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        request.read()
        if request.method == "GET":
            return httpx.Response(200, json={"status": True, "result": {"datasets": [], "total_pages": 1}})
        return httpx.Response(200, json={"status": True, "result": {"dataset_id": "d1", "dataset_name": "x"}})

    client = _client(handler)
    client.datasets.list(search_text=None, page_size=5).first_page()
    assert str(seen[-1].url) == f"{BASE}/model-hub/develops/get-datasets/?page_size=5&page=0"
    client.datasets.create_from_file(file=b"a,b", new_dataset_name="x", model_type="t", source=None)
    assert b'name="source"' not in seen[-1].content and b'name="new_dataset_name"\r\n\r\nx' in seen[-1].content


def test_a_repeated_key_query_filter_takes_one_value_or_a_list():
    """agents.list's filters are query arrays sent as repeated keys (collectionFormat multi): a list
    goes as one key per item and one value as one key, never as `key[]` or a comma-joined value."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": True, "result": {"results": [], "next": None}})

    client = _client(handler)
    client.agents.list(agent_type=["voice", "text"], source="github").first_page()
    params = seen[0].url.params
    assert params.get_list("agent_type") == ["voice", "text"]
    assert params.get_list("source") == ["github"]
    url = str(seen[0].url)
    assert not any(part in url for part in ("agent_type[", "agent_type%5B", ",", "%2C"))


def test_text_and_auto_decoding_return_the_body_as_text():
    csv = _client(lambda r: httpx.Response(200, text="id,score\n1,0.5\n", headers={"content-type": "text/csv"}))
    assert csv.annotation_queues.export("q1", export_format="csv") == "id,score\n1,0.5\n"
    as_json = _client(lambda r: httpx.Response(200, json={"status": True, "result": {"rows": []}}))
    assert as_json.annotation_queues.export("q1") == {"rows": []}  # auto: JSON when the response is JSON
    text = _client(lambda r: httpx.Response(200, text="plain", headers={"content-type": "application/json"}))
    assert text.request("GET", "/x/", decode="text") == "plain"  # text: never parsed
    with pytest.raises(ValueError, match="decode"):
        text.request("GET", "/x/", decode="xml")


def test_per_call_header_override_replaces_the_clients_header_whatever_the_case():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": True, "result": {"table": []}})

    client = _client(handler, workspace_id="a", default_headers={"x-api-key": "from-defaults"})
    client.datasets.get("d1", options=fp.RequestOptions(headers={"x-workspace-id": "b"}))
    assert seen[0].headers.get_list("x-workspace-id") == ["b"]
    assert seen[0].headers.get_list("x-api-key") == ["from-defaults"]


def test_field_errors_appear_in_the_message():
    client = _client(lambda r: httpx.Response(400, json={"status": False, "detail": {"new_dataset_name": ["This field may not be blank."]}}))
    with pytest.raises(fp.BadRequestError) as exc:
        client.datasets.create(new_dataset_name="")
    assert "new_dataset_name" in str(exc.value) and "may not be blank" in str(exc.value)
    assert exc.value.detail == {"new_dataset_name": ["This field may not be blank."]}


def test_errors_share_the_packages_base_exception():
    assert issubclass(fp.FutureAGIError, SDKException)
    client = _client(lambda r: httpx.Response(404, json={"detail": "nope"}))
    with pytest.raises(SDKException):
        client.datasets.get("missing")


def test_multipart_operation_sends_form_fields_and_files(tmp_path):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["content_type"] = request.headers["content-type"]
        seen["body"] = request.read()
        return httpx.Response(200, json={"status": True, "result": {"detail": "ok", "kb_id": "kb1", "kb_name": "x", "file_ids": ["f1", "f2"]}})

    path = tmp_path / "notes.txt"
    path.write_bytes(b"from a path")
    client = _client(handler)
    result = client.file_knowledge_bases.create(name="x", files=[path, ("inline.txt", b"from bytes")])
    assert result.kb_id == "kb1"
    assert seen["content_type"].startswith("multipart/form-data")
    body = seen["body"]
    assert b'name="name"\r\n\r\nx' in body
    assert b'name="file"; filename="notes.txt"' in body and b"from a path" in body
    assert b'name="file"; filename="inline.txt"' in body and b"from bytes" in body


@pytest.mark.parametrize("operation", ["create", "update"])
def test_file_knowledge_base_metadata_only_uses_json(operation):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["content_type"] = request.headers["content-type"]
        seen["body"] = request.read()
        return httpx.Response(200, json={"status": True, "result": {"kb_id": "kb1", "kb_name": "x", "file_ids": []}})

    client = _client(handler)
    if operation == "create":
        client.file_knowledge_bases.create(name="x")
        expected = {"name": "x"}
    else:
        client.file_knowledge_bases.update(kb_id="kb1", name="renamed")
        expected = {"kb_id": "kb1", "name": "renamed"}
    assert seen["content_type"] == "application/json"
    assert json.loads(seen["body"]) == expected


def test_file_knowledge_bases_list_paginates_all_pages_sync_and_async():
    all_kbs = [
        {
            "id": f"kb-{i}",
            "name": f"KB {i}",
            "files_uploaded": 1,
            "status": "Completed",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        for i in range(25)
    ]
    seen_queries: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen_queries.append(params)
        page_number = int(params.get("page_number", 0))
        # Simulate a server capping or returning 10 items per page.
        page_size = min(int(params.get("page_size", 10)), 10)
        start = page_number * page_size
        return httpx.Response(
            200,
            json={
                "status": True,
                "result": {
                    "table_data": all_kbs[start : start + page_size],
                    "total_rows": len(all_kbs),
                },
            },
        )

    client = _client(handler)
    res = client.file_knowledge_bases.list()
    assert len(res.table_data or []) == 25
    assert [row.id for row in (res.table_data or [])] == [f"kb-{i}" for i in range(25)]
    assert res.total_rows == 25
    assert [int(q["page_number"]) for q in seen_queries] == [0, 1, 2]

    # Explicit page_number stays single-page.
    seen_queries.clear()
    single = client.file_knowledge_bases.list(extra_query={"page_number": 1, "page_size": 10})
    assert len(single.table_data or []) == 10
    assert [row.id for row in (single.table_data or [])] == [f"kb-{i}" for i in range(10, 20)]
    assert len(seen_queries) == 1

    async def _run_async() -> None:
        async_seen: list[dict[str, str]] = []

        def async_handler(request: httpx.Request) -> httpx.Response:
            params = dict(request.url.params)
            async_seen.append(params)
            page_number = int(params.get("page_number", 0))
            start = page_number * 10
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "result": {
                        "table_data": all_kbs[start : start + 10],
                        "total_rows": len(all_kbs),
                    },
                },
            )

        http = httpx.AsyncClient(transport=httpx.MockTransport(async_handler))
        async with fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=http) as aclient:
            ares = await aclient.file_knowledge_bases.list()
            assert len(ares.table_data or []) == 25
            assert [row.id for row in (ares.table_data or [])] == [f"kb-{i}" for i in range(25)]
            assert ares.total_rows == 25
            assert [int(q["page_number"]) for q in async_seen] == [0, 1, 2]

    asyncio.run(_run_async())


def test_file_knowledge_bases_list_handles_empty_org_in_one_call():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"status": True, "result": {}})

    client = _client(handler)
    res = client.file_knowledge_bases.list()
    assert res.table_data is None
    assert calls == 1


def test_a_list_of_plain_values_is_a_repeated_form_field():
    """DRF reads repeated form fields with getlist (harness-jobs/sources/ reads `paths` so);
    the TypeScript transport sends the same shape."""
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.read()
        return httpx.Response(200, json={"status": True, "result": {"kb_id": "kb1", "kb_name": "x", "file_ids": []}})

    client = _client(handler)
    client.file_knowledge_bases.create(name="x", files=[("a.txt", b"a")], extra_body={"paths": ["a/b.py", "c.txt"]})
    body = seen["body"]
    assert body.count(b'name="paths"') == 2
    assert b'name="paths"\r\n\r\na/b.py' in body and b'name="paths"\r\n\r\nc.txt' in body


def test_files_on_a_json_operation_are_rejected():
    client = _client(lambda r: _dataset_response())
    with pytest.raises(TypeError, match="multipart"):
        client._transport.request(fp._operations.OP_DATASETS_CREATE, body={"new_dataset_name": "x"}, files={"file": b"x"})


def test_import_fi_does_not_load_the_platform_client():
    code = "import fi, sys; print(json.dumps(['fi.platform' in sys.modules, fi.Client.__name__, 'fi.platform' in sys.modules]))"
    out = subprocess.run([sys.executable, "-c", "import json; " + code], capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [False, "Client", True]


def test_per_call_options_override_headers_timeout_and_retries():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"headers": dict(request.headers), "timeout": request.extensions.get("timeout")})
        if len(seen) == 1:
            return httpx.Response(503)
        if request.method == "GET":
            return httpx.Response(200, json={"status": True, "result": {"datasets": [], "total_pages": 1}})
        return _dataset_response()

    client = _client(handler, timeout=30, max_retries=0, default_headers={"X-Team": "sdk", "User-Agent": "mine"})
    options = fp.RequestOptions(headers={"X-Trace": "t1", "X-Team": "override"}, timeout=3, max_retries=1)
    page = client.datasets.list(options=options).first_page()  # the first 503 is retried
    assert page.number == 0 and len(seen) == 2  # the per-call max_retries allowed one retry of the GET
    headers = seen[-1]["headers"]
    assert headers["x-api-key"] == "k" and headers["x-trace"] == "t1" and headers["x-team"] == "override" and headers["user-agent"] == "mine"
    assert seen[-1]["timeout"]["read"] == 3
    client.datasets.create(new_dataset_name="x")  # without options: client defaults
    assert seen[-1]["timeout"]["read"] == 30 and seen[-1]["headers"]["x-team"] == "sdk" and "x-trace" not in seen[-1]["headers"]


def test_client_request_reaches_any_endpoint_with_the_same_plumbing():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"], seen["body"], seen["auth"] = str(request.url), request.read(), request.headers.get("x-api-key")
        if request.method == "DELETE":
            return httpx.Response(404, json={"status": False, "detail": "gone"})
        return httpx.Response(200, json={"status": True, "result": {"ids": ["s1"]}, "message": "created"})

    client = _client(handler)
    assert client.request("POST", "/tracer/observation-span/create_otel_span/", body=[{"name": "s"}], query={"v": 1}) == {"ids": ["s1"]}
    assert seen["url"] == f"{BASE}/tracer/observation-span/create_otel_span/?v=1" and seen["body"] == b'[{"name":"s"}]' and seen["auth"] == "k"
    assert client.request("POST", "/x/", unwrap=None) == {"status": True, "result": {"ids": ["s1"]}, "message": "created"}
    with pytest.raises(fp.NotFoundError):
        client.request("DELETE", "/x/")
    with pytest.raises(ValueError, match="start with"):
        client.request("GET", "relative/")
    assert client.spans.ingest([{"name": "s"}]) == {"ids": ["s1"]}  # the hand-written resource method uses the same path


def test_unwrap_none_returns_the_whole_body_even_when_it_is_an_envelope():
    """[review 2] `unwrap=None` is an explicit choice, not the absence of a key: the automatic
    {status, result} removal does not apply to it."""
    client = _client(lambda r: httpx.Response(200, json={"status": True, "result": {"value": 1}}))
    assert client.request("GET", "/x/") == {"value": 1}  # default: the envelope is removed
    assert client.request("GET", "/x/", unwrap=None) == {"status": True, "result": {"value": 1}}
    assert client.request("GET", "/x/", unwrap="status") is True


def test_to_list_with_a_zero_limit_fetches_nothing():
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={"status": True, "result": {"datasets": [{"name": "a"}], "total_pages": 1}})

    client = _client(handler)
    assert client.datasets.list().to_list(limit=0) == []
    assert calls == []
    assert len(client.datasets.list().to_list(limit=1)) == 1 and len(calls) == 1

    async def scenario() -> None:
        http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: handler(r)))
        async with fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=http) as aclient:
            assert await aclient.datasets.list().to_list(limit=0) == []

    asyncio.run(scenario())
    assert len(calls) == 1


def test_strict_mode_rejects_a_response_missing_the_contracts_required_fields():
    """[P2, review 2] Every model field is optional for tolerance, but strict mode holds a
    response to the contract: an empty dataset-create result is an error, not dataset_id=None."""
    from fi.platform import models

    assert models.DatasetCreateStartedResult.__required__ == frozenset({"dataset_id", "dataset_name", "message"})
    empty = lambda r: httpx.Response(200, json={"status": True, "result": {}})  # noqa: E731
    with pytest.raises(fp.ResponseValidationError, match="missing required field"):
        _client(empty, strict_responses=True).datasets.create(new_dataset_name="x")
    assert _client(empty).datasets.create(new_dataset_name="x").dataset_id is None  # tolerant: every field optional, no error
    # A nullable required field may be null; an additive unknown field is always fine.
    ok = lambda r: httpx.Response(200, json={"status": True, "result": {"message": "ok", "dataset_id": "d1", "dataset_name": "x", "dataset_model_type": None, "new_field": 1}})  # noqa: E731
    assert _client(ok, strict_responses=True).datasets.create(new_dataset_name="x").dataset_id == "d1"


_DATASET_ROW_0_9_0 = {
    "id": "1", "name": "d", "number_of_datapoints": 1, "number_of_experiments": 0, "number_of_optimisations": 0,
    "derived_datasets": 0, "created_at": "2026-01-01", "dataset_type": "t",
}


def test_strict_mode_warns_about_a_field_that_servers_of_0_9_0_do_not_send():
    answer = lambda row: lambda r: httpx.Response(200, json={"status": True, "result": {"datasets": [row], "total_pages": 1}})  # noqa: E731
    with pytest.warns(fp.ResponseShapeWarning, match="^DatasetListItem: the server did not send source, updated_at$"):
        [row] = _client(answer(_DATASET_ROW_0_9_0), strict_responses=True).datasets.list().to_list()
    assert (row.name, row.source) == ("d", None)
    current = {**_DATASET_ROW_0_9_0, "source": "build", "updated_at": "2026-01-01"}
    with warnings.catch_warnings():
        warnings.simplefilter("error", fp.ResponseShapeWarning)
        assert _client(answer(current), strict_responses=True).datasets.list().to_list()[0].source == "build"
    unnamed = {name: value for name, value in _DATASET_ROW_0_9_0.items() if name != "name"}
    with pytest.raises(fp.ResponseValidationError, match=r"missing required field\(s\): name\b"):
        _client(answer(unnamed), strict_responses=True).datasets.list().to_list()


@pytest.mark.parametrize("strict", [True, False])
def test_a_write_that_an_older_server_answers_with_a_text_is_read_as_0_9_0_read_it(strict):
    client = lambda result: _client(lambda r: httpx.Response(200, json={"status": True, "result": result}), strict_responses=strict)  # noqa: E731
    created = "Experiment created successfully. experiment_id=e-1"
    with pytest.warns(fp.ResponseShapeWarning, match="^experiments.create: the server did not send an object"):
        assert client(created).experiments.create(name="n", dataset_id="d", prompt_config=[], user_eval_metrics=[]) == created
    items = [{"source_type": "trace", "source_id": "abc"}]
    older = {"added": 1, "duplicates": 0, "errors": ["Not found: trace=abc"], "queue_status": "active"}
    with pytest.warns(fp.ResponseShapeWarning, match="^annotation_queues.items.add: the server did not send an object"):
        result = client(older).annotation_queues.items.add("q", items=items)
    assert (result.added, result.errors) == (1, ["Not found: trace=abc"])
    current = {**older, "errors": [{"error": "Not found", "source_id": "abc"}]}
    with warnings.catch_warnings():
        warnings.simplefilter("error", fp.ResponseShapeWarning)
        assert client(current).annotation_queues.items.add("q", items=items).errors[0].source_id == "abc"


def test_strict_mode_still_refuses_an_older_answer_without_its_required_fields():
    unread = {"added": 1, "errors": ["Not found: trace=abc"], "queue_status": "active"}
    with pytest.raises(fp.ResponseValidationError, match=r"missing required field\(s\): duplicates\b"):
        _client(lambda r: httpx.Response(200, json={"status": True, "result": unread}), strict_responses=True).annotation_queues.items.add("q", items=[])


def test_strict_mode_warns_about_an_actor_write_of_a_server_without_the_role_note():
    written = {
        "actions": [], "actors": [], "channel_options": [], "channels": {}, "has_caller": True, "id_hint": "h", "limit_fields": [],
        "record_max_chars": 1, "record_schemas": {}, "reserved_ids": [], "revision": 2, "source": "draft", "trigger_fields": [],
    }
    client = _client(lambda r: httpx.Response(200, json={"status": True, "result": written}), strict_responses=True)
    with pytest.warns(fp.ResponseShapeWarning, match="^HarnessActorWritten: the server did not send role_note$"):
        assert client.simulation.environments.actors.create("e", actor={"id": "a"}).revision == 2


_EVAL_GROUP_DETAIL = {
    "status": True,
    "result": {
        "eval_group": {"id": "g1", "name": "qa-review", "is_sample": False},
        "members": [
            {
                "eval_template_id": "t1",
                "name": "toxicity",
                "description": None,
                "added_on": "2026-12-02T00:00:00Z",
                "added_by": "Default Future Agi",
                "tags": ["safety"],
                "required_keys": ["output"],
                "optional_keys": [],
                "models": ["turing_large"],
            }
        ],
        "required_keys": ["output"],
        "models": [],
        "function_params_requirements": {},
    },
}


def test_eval_group_detail_exposes_the_nested_group_and_members_in_both_modes():
    from fi.platform import models

    handler = lambda r: httpx.Response(200, json=_EVAL_GROUP_DETAIL)  # noqa: E731
    for kw in ({}, {"strict_responses": True}):
        with warnings.catch_warnings():
            warnings.simplefilter("error", fp.ResponseShapeWarning)  # no raw-JSON fallback
            detail = _client(handler, **kw).evals.groups.get("g1")
        assert isinstance(detail, models.EvalsGroupsGetResult)
        assert isinstance(detail.eval_group, models.EvalGroup)
        assert detail.eval_group.name == "qa-review" and detail.eval_group.id == "g1"
        member = detail.members[0]
        assert isinstance(member, models.EvalGroupMember)
        assert member.name == "toxicity" and member.eval_template_id == "t1" and member.tags == ["safety"]
        assert detail.required_keys == ["output"]


def test_async_eval_group_detail_exposes_the_nested_group_and_members():
    from fi.platform import models

    async def scenario() -> None:
        http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=_EVAL_GROUP_DETAIL)))
        async with fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=http, strict_responses=True) as aclient:
            detail = await aclient.evals.groups.get("g1")
            assert isinstance(detail, models.EvalsGroupsGetResult)
            assert detail.eval_group.name == "qa-review" and detail.eval_group.id == "g1"
            assert isinstance(detail.members[0], models.EvalGroupMember)
            assert detail.members[0].name == "toxicity"

    asyncio.run(scenario())


def test_async_client_request_and_options():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": True, "result": {"ids": [request.headers["x-trace"]]}})

    async def scenario() -> None:
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=http) as client:
            assert await client.spans.ingest([{}], options=fp.RequestOptions(headers={"X-Trace": "a"})) == {"ids": ["a"]}
            assert await client.request("GET", "/x/", options=fp.RequestOptions(headers={"X-Trace": "b"})) == {"ids": ["b"]}

    asyncio.run(scenario())  # plain pytest, no asyncio plugin needed


def _redirect_once(seen: list, status: int):
    # Answers the first request with a same-origin redirect, and every later one with 200.
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        request.read()
        if len(seen) == 1:
            return httpx.Response(status, headers={"location": "/redirected/"})
        return httpx.Response(200, json={"status": True, "result": {"ok": True}})

    return handler


async def _request_async(handler, method: str, options: fp.RequestOptions) -> object:
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = fp.AsyncClient(
            api_key="k",
            secret_key="s",
            base_url="http://backend.test",
            http_client=http,
            allow_insecure_http=True,
        )
        return await client.request(method, "/x/", body={"a": 1}, options=options)


@pytest.mark.parametrize("method,status", [
    ("POST", 307), ("POST", 308),
    ("PATCH", 301), ("PATCH", 302), ("PATCH", 307), ("PATCH", 308),
])
@pytest.mark.parametrize("options", [
    fp.RequestOptions(max_retries=0),
    fp.RequestOptions(idempotency_key="caller-key"),
    _transport.with_idempotency_key(fp.RequestOptions(), "generated-key"),
])
def test_a_write_follows_a_redirect_on_the_same_server_with_its_body(method, status, options):
    seen: list[httpx.Request] = []
    assert _client(_redirect_once(seen, status)).request(method, "/x/", body={"a": 1}, options=options) == {"ok": True}
    assert [(r.method, r.url.path, r.content) for r in seen] == [
        (method, "/x/", b'{"a":1}'),
        (method, "/redirected/", b'{"a":1}'),
    ]
    assert seen[0].headers.get("idempotency-key") == seen[1].headers.get("idempotency-key")


@pytest.mark.parametrize("method,status", [
    ("POST", 307), ("POST", 308),
    ("PATCH", 301), ("PATCH", 302), ("PATCH", 307), ("PATCH", 308),
])
@pytest.mark.parametrize("options", [
    fp.RequestOptions(max_retries=0),
    fp.RequestOptions(idempotency_key="caller-key"),
    _transport.with_idempotency_key(fp.RequestOptions(), "generated-key"),
])
def test_a_write_follows_a_redirect_on_the_same_server_with_its_body_async(method, status, options):
    seen: list[httpx.Request] = []
    assert asyncio.run(_request_async(_redirect_once(seen, status), method, options)) == {"ok": True}
    assert [(r.method, r.url.path, r.content) for r in seen] == [
        (method, "/x/", b'{"a":1}'),
        (method, "/redirected/", b'{"a":1}'),
    ]


def test_an_upload_follows_a_redirect_with_its_file():
    seen: list[httpx.Request] = []
    client = _client(_redirect_once(seen, 308))
    client.datasets.create_from_file(file=("a.csv", b"q\n1\n"), new_dataset_name="x", model_type="t")
    assert len(seen) == 2
    assert all(b"q\n1\n" in r.content for r in seen)


@pytest.mark.parametrize("location", ["https://backend.test/x/", "http://backend.test:81/x/", "http://other.test/x/"])
def test_a_write_never_follows_a_redirect_to_another_scheme_port_or_host(location):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(307, headers={"location": location})

    with pytest.raises(fp.APIConnectionError, match="was not followed: it leaves"):
        _client(handler).request("POST", "/x/", body={"a": 1})
    assert len(seen) == 1


def test_redirected_writes_are_logged_once_for_each_client(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/new"):
            return httpx.Response(200, json={"status": True, "result": {"ok": True}})
        return httpx.Response(307, headers={"location": f"/new{request.url.path}?token=t"})

    client = _client(handler)
    client.request("GET", "/x/")
    assert caplog.messages == []
    client.request("POST", "/x/", body={"a": 1})
    client.request("PATCH", "/y/", body={"a": 1})
    assert caplog.messages == [
        f"307 redirect: POST was sent again to {BASE}/new/x/. Check that FI_BASE_URL is the final address of your server."
    ]


@pytest.mark.parametrize("status", [301, 302, 303])
def test_post_redirect_that_becomes_a_get_is_still_followed(status):
    seen: list[httpx.Request] = []
    assert _client(_redirect_once(seen, status)).request("POST", "/x/", body={"a": 1}) == {"ok": True}
    assert [(r.method, r.url.path, r.content) for r in seen] == [
        ("POST", "/x/", b'{"a":1}'),
        ("GET", "/redirected/", b""),
    ]


def test_patch_answered_303_is_followed_as_a_get_without_the_body():
    seen: list[httpx.Request] = []
    assert _client(_redirect_once(seen, 303)).request("PATCH", "/x/", body={"a": 1}) == {"ok": True}
    assert [(r.method, r.url.path, r.content) for r in seen] == [
        ("PATCH", "/x/", b'{"a":1}'),
        ("GET", "/redirected/", b""),
    ]


# A caller's own key does not make a 429 safe to retry: most endpoints ignore Idempotency-Key.
CALLER_KEYED_OPTIONS = {
    "no options": None,
    "Idempotency-Key header": fp.RequestOptions(headers={"Idempotency-Key": "caller-chosen-key"}),
    "idempotency_key option": fp.RequestOptions(idempotency_key="caller-chosen-key"),
}
ENV = "11111111-1111-4111-8111-11111111111a"


def _rate_limited_once(seen: list, retry_after: str = "0"):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        request.read()
        if len(seen) == 1:
            return httpx.Response(429, headers={"retry-after": retry_after}, json={"detail": "slow down"})
        return httpx.Response(200, json={"status": True, "result": {"ok": True}})

    return handler


@pytest.fixture(params=["sync", "async"])
def send_with_body(request):
    def send(handler, method, options):
        if request.param == "async":
            return asyncio.run(_request_async(handler, method, options))
        return _client(handler).request(method, "/x/", body={"a": 1}, options=options)

    return send


@pytest.mark.parametrize("options", list(CALLER_KEYED_OPTIONS))
@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_a_write_answered_429_is_sent_once_and_raises(method, options):
    seen: list[httpx.Request] = []
    with pytest.raises(fp.RateLimitError) as exc:
        _client(_rate_limited_once(seen, "7"), max_retries=2).request(method, "/x/", body={"a": 1}, options=CALLER_KEYED_OPTIONS[options])
    assert [(r.method, str(r.url)) for r in seen] == [(method, f"{BASE}/x/")]
    assert exc.value.status_code == 429 and exc.value.response.headers["retry-after"] == "7"


@pytest.mark.parametrize("options", list(CALLER_KEYED_OPTIONS))
@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_a_write_answered_429_is_sent_once_and_raises_async(method, options):
    seen: list[httpx.Request] = []
    with pytest.raises(fp.RateLimitError):
        asyncio.run(_request_async(_rate_limited_once(seen, "7"), method, CALLER_KEYED_OPTIONS[options]))
    assert [r.method for r in seen] == [method]


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
def test_429_is_still_retried_for_methods_safe_to_repeat(method):
    seen: list[httpx.Request] = []
    assert _client(_rate_limited_once(seen), max_retries=2).request(method, "/x/") == {"ok": True}
    assert [r.method for r in seen] == [method, method]

    seen.clear()
    assert asyncio.run(_request_async(_rate_limited_once(seen), method, None)) == {"ok": True}
    assert [r.method for r in seen] == [method, method]


@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_options_from_the_generated_key_helper_retry_a_429_with_the_same_key(monkeypatch, method):
    waits: list[float] = []
    monkeypatch.setattr(_transport.time, "sleep", waits.append)
    seen: list[httpx.Request] = []
    options = _transport.with_idempotency_key(None, "generated-key")
    assert _client(_rate_limited_once(seen, "2"), max_retries=2).request(method, "/x/", body={"a": 1}, options=options) == {"ok": True}
    assert [r.method for r in seen] == [method, method]
    assert [r.headers["idempotency-key"] for r in seen] == ["generated-key", "generated-key"]
    assert seen[0].content == seen[1].content
    assert waits == [2.0]

    seen.clear()
    assert asyncio.run(_request_async(_rate_limited_once(seen), method, _transport.with_idempotency_key(None, "generated-key"))) == {"ok": True}
    assert [r.headers["idempotency-key"] for r in seen] == ["generated-key", "generated-key"]


def test_marked_post_with_a_different_sent_key_does_not_retry_429(send_with_body):
    seen: list[httpx.Request] = []
    options = _transport.with_idempotency_key(fp.RequestOptions(max_retries=1), "generated-key")
    assert isinstance(options.headers, dict)
    options.headers["Idempotency-Key"] = "caller-key"
    with pytest.raises(fp.RateLimitError):
        send_with_body(_rate_limited_once(seen), "POST", options)
    assert [(r.method, r.headers["Idempotency-Key"]) for r in seen] == [("POST", "caller-key")]


@pytest.mark.parametrize("failure,error", [("503", fp.InternalServerError), ("timeout", fp.APIConnectionError)])
def test_marked_post_is_not_retried_on_server_error_or_timeout(send_with_body, failure, error):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(503, json={"detail": "busy"}, headers={"retry-after": "0"})

    options = _transport.with_idempotency_key(fp.RequestOptions(max_retries=1), "generated-key")
    with pytest.raises(error):
        send_with_body(handler, "POST", options)
    assert [(r.method, r.headers["Idempotency-Key"]) for r in seen] == [("POST", "generated-key")]


def test_a_keyed_generated_operation_retries_a_429_with_the_same_key():
    seen: list[httpx.Request] = []
    client = _client(_rate_limited_once(seen), max_retries=2)
    client.simulation.environments.run(ENV, scenario_ids=["refund-flow"], idempotency_key="run-1")
    assert [r.headers["idempotency-key"] for r in seen] == ["run-1", "run-1"] and seen[0].content == seen[1].content

    seen.clear()
    client.simulation.environments.run(ENV, scenario_ids=["refund-flow"])
    assert len(seen) == 2 and seen[0].headers["idempotency-key"] == seen[1].headers["idempotency-key"]

    async def scenario() -> None:
        answer = _rate_limited_once(seen)

        async def handler(request: httpx.Request) -> httpx.Response:
            return answer(request)

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=http, max_retries=2) as aclient:
            await aclient.simulation.jobs.create(agent={"kind": "existing"}, artifacts={"level": "standard"}, idempotency_key="job-1")

    seen.clear()
    asyncio.run(scenario())
    assert [r.headers["idempotency-key"] for r in seen] == ["job-1", "job-1"]


def test_a_post_re_issued_as_a_get_after_a_303_retries_that_get_on_429():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        request.read()
        if len(seen) == 1:
            return httpx.Response(303, headers={"location": "/done/"})
        if len(seen) == 2:
            return httpx.Response(429, headers={"retry-after": "0"})
        return httpx.Response(200, json={"status": True, "result": {"ok": True}})

    assert _client(handler, max_retries=2).request("POST", "/x/", body={"a": 1}) == {"ok": True}
    assert [(r.method, r.url.path) for r in seen] == [("POST", "/x/"), ("GET", "/done/"), ("GET", "/done/")]

    seen.clear()

    async def handler_async(request: httpx.Request) -> httpx.Response:
        return handler(request)

    async def scenario() -> object:
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler_async))
        async with fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=http, max_retries=2) as client:
            return await client.request("POST", "/x/", body={"a": 1})

    assert asyncio.run(scenario()) == {"ok": True}
    assert [(r.method, r.url.path) for r in seen] == [("POST", "/x/"), ("GET", "/done/"), ("GET", "/done/")]


def test_a_caller_cannot_make_its_own_options_replay_safe():
    with pytest.raises(TypeError):
        fp.RequestOptions(_replay_key="forged")
    marked = _transport.with_idempotency_key(None, "generated-key")
    assert marked == fp.RequestOptions(headers={"Idempotency-Key": "generated-key"}) and "_replay_key" not in repr(marked)
    for copy in (dataclasses.replace(marked, timeout=5), dataclasses.replace(marked, headers={"Idempotency-Key": "other"})):
        seen: list[httpx.Request] = []
        with pytest.raises(fp.RateLimitError):
            _client(_rate_limited_once(seen), max_retries=2).request("POST", "/x/", body={"a": 1}, options=copy)
        assert len(seen) == 1
    assert _transport._replay_safe(marked, {"Idempotency-Key": "generated-key"})
    assert not _transport._replay_safe(marked, {"Idempotency-Key": "other"}) and not _transport._replay_safe(marked, {})
    caller = fp.RequestOptions(headers={"Idempotency-Key": "caller-chosen-key"})
    assert not _transport._replay_safe(_transport.operation_options(caller, {"X-Context-Resolution": "lease"}), {"Idempotency-Key": "caller-chosen-key"})
    assert _transport._replay_safe(_transport.operation_options(None, {"Idempotency-Key": "generated-key"}), {"Idempotency-Key": "generated-key"})
