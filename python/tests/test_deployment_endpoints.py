"""Draft saves and deployment endpoint behavior with offline transports."""

import asyncio
import json
import pickle
import socket

import httpx
import pytest

from fi.gateway import AgentCC, AsyncAgentCC, BadRequestError
from fi.platform import AsyncClient, Client, NotFoundError, RequestOptions
from fi.platform._errors import AuthenticationError, InternalServerError

BASE_URL = "https://deployment.example.invalid"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("FI_EXTRA_HEADERS", raising=False)

    def blocked(*args, **kwargs):
        pytest.fail("Offline tests must not open a socket")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)


INVALID_MODELS = [
    {}, {"model": None}, {"model": ""}, {"model": " \t"}, {"model": 3},
    {"extra_body": {"model": ""}}, {"extra_body": {"model": None}},
    {"extra_body": {"model": " \n"}},
    {"model": "test-model", "extra_body": {"model": ""}},
]
VALID_MODELS = [
    {"model": "test-model"},
    {"extra_body": {"model": "test-model"}},
    {"model": "", "extra_body": {"model": "test-model"}},
    {"model": "other-model", "extra_body": {"model": "test-model"}},
]


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("arguments", INVALID_MODELS)
def test_images_require_model_before_request(arguments, asynchronous):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"created": 1, "data": []})

    async def run_async():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
            async with AsyncAgentCC(api_key="test-key", base_url=BASE_URL, http_client=transport) as client:
                with pytest.raises(ValueError, match="model") as caught:
                    await client.images.generate(prompt="A tree", **arguments)
                return caught.value

    try:
        if asynchronous:
            error = asyncio.run(run_async())
        else:
            with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
                with AgentCC(api_key="test-key", base_url=BASE_URL, http_client=transport) as client:
                    with pytest.raises(ValueError, match="model") as caught:
                        client.images.generate(prompt="A tree", **arguments)
                    error = caught.value
    finally:
        assert calls == []
    # Handlers of the gateway's own answer to such a request catch it as well.
    assert isinstance(error, BadRequestError)
    for copy in (error, pickle.loads(pickle.dumps(error))):
        assert (type(copy), str(copy), copy.status_code, copy.code) == (type(error), str(error), 400, "missing_model")


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("arguments", VALID_MODELS)
def test_images_accept_model_from_argument_or_extra_body(arguments, asynchronous):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"created": 1, "data": []})

    async def run_async():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
            async with AsyncAgentCC(api_key="test-key", base_url=BASE_URL, http_client=transport) as client:
                return await client.images.generate(prompt="A tree", n=2, **arguments)

    if asynchronous:
        result = asyncio.run(run_async())
    else:
        with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
            with AgentCC(api_key="test-key", base_url=BASE_URL, http_client=transport) as client:
                result = client.images.generate(prompt="A tree", n=2, **arguments)
    assert result.data == []
    assert len(calls) == 1
    assert calls[0].method == "POST"
    assert calls[0].url.path == "/v1/images/generations"
    assert json.loads(calls[0].content) == {"prompt": "A tree", "n": 2, "model": "test-model"}


USAGE_CALLS = [
    ("overview", ()), ("time_series", ("traces",)), ("workspace_breakdown", ("traces",)), ("billing_overview", ()),
    ("plans_and_addons", ()), ("pricing_catalog", ()), ("effective_limits", ()), ("budgets", ()), ("invoices", ()),
    ("balance", ()), ("ledger_usage", ()), ("ledger_entries", ()), ("ledger_invoices", ()),
]


def _usage_404(method, args, content, asynchronous):
    def respond(request):
        return httpx.Response(404, content=content, headers={"x-request-id": "r1"})

    settings = dict(api_key="k", secret_key="s", base_url=BASE_URL, max_retries=0)

    async def run_async():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
            async with AsyncClient(http_client=transport, **settings) as client:
                with pytest.raises(NotFoundError) as caught:
                    await getattr(client.usage, method)(*args)
                return caught.value

    if asynchronous:
        return asyncio.run(run_async())
    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        with Client(http_client=transport, **settings) as client:
            with pytest.raises(NotFoundError) as caught:
                getattr(client.usage, method)(*args)
            return caught.value


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("method,args", USAGE_CALLS)
def test_a_404_of_a_usage_method_gives_the_reason_of_the_server(method, args, asynchronous):
    ledger = {"error": {"code": "not_found", "message": "No such billing resource."}}
    for body, reason in [({"status": False, "detail": "No data for this period"}, "No data for this period"),
                         (ledger, "No such billing resource.")]:
        error = _usage_404(method, args, json.dumps(body), asynchronous)
        assert type(error) is NotFoundError
        assert reason in str(error)
        assert (error.status_code, error.body, error.request_id) == (404, body, "r1")


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("method,args", USAGE_CALLS)
def test_a_404_of_a_usage_method_names_a_server_without_it(method, args, asynchronous):
    from fi.platform.resources.usage import UsageEndpointUnavailableError

    pages = ["<!doctype html><title>Not Found</title>", "", "404 page not found", "{}", '{"detail":""}', '{"detail":"Not Found"}',
             '{"status":false,"message":"Not found.","detail":"Not found."}']
    for page in pages:
        error = _usage_404(method, args, page, asynchronous)
        assert isinstance(error, UsageEndpointUnavailableError)
        assert "This deployment does not provide" in str(error)


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("status,error_type", [(404, NotFoundError), (401, AuthenticationError), (500, InternalServerError)])
def test_usage_overview_errors_preserve_compatibility(status, error_type, asynchronous):
    calls = []
    body = {"detail": "Not found.", "code": "test-code", "type": "test-type"}

    def respond(request):
        calls.append(request)
        return httpx.Response(status, json=body, headers={"x-request-id": "test-request"})

    arguments = dict(
        period="month", period_end="2026-01-01",
        extra_query={"custom": "value"}, options=RequestOptions(headers={"X-Test": "value"}),
    )

    async def run_async():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
            async with AsyncClient(api_key="test-key", secret_key="test-secret", base_url=BASE_URL,
                                   http_client=transport, max_retries=0) as client:
                with pytest.raises(error_type) as caught:
                    await client.usage.overview(**arguments)
                return caught.value

    if asynchronous:
        error = asyncio.run(run_async())
    else:
        with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
            with Client(api_key="test-key", secret_key="test-secret", base_url=BASE_URL,
                        http_client=transport, max_retries=0) as client:
                with pytest.raises(error_type) as caught:
                    client.usage.overview(**arguments)
                error = caught.value
    assert len(calls) == 1
    assert calls[0].method == "GET"
    assert calls[0].url.path == "/usage/v2/usage-overview/"
    assert dict(calls[0].url.params) == {
        "period": "month", "period_end": "2026-01-01", "custom": "value",
    }
    assert calls[0].headers["X-Test"] == "value"
    assert error.status_code == status
    assert error.response.status_code == status
    assert error.body == body
    assert error.request_id == "test-request"
    if status == 404:
        assert type(error).__name__ == "UsageOverviewUnavailableError"
        from fi.platform.resources.usage import UsageOverviewUnavailableError

        assert isinstance(error, UsageOverviewUnavailableError)
        assert isinstance(error, NotFoundError)
        assert "this deployment does not provide" in str(error).lower()
        assert "GET /usage/v2/usage-overview/" in str(error)
        assert isinstance(error.__cause__, NotFoundError)
    else:
        assert type(error) is error_type
