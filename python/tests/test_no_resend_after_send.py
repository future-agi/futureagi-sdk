"""A POST or PATCH that may have reached the server is never sent again automatically.

The server finishes (and bills) a request such as an evaluation run even when the client has gone, so re-sending a
non-idempotent request after a read timeout or a reset would run it twice. ``HttpClient.request`` and
``Dataset.request_with_retry`` send a POST or PATCH again only when the failure proves nothing reached any server in
that attempt: a connect timeout, a refused connection or a name that did not resolve, on the first hop (the failed
request ``requests`` attaches as ``.request`` is missing or has the original method and URL), with no response
received. A connect failure on a redirect hop (a 307 to another URL, a 303 that turns the request into a GET, or a
redirect back to the same URL) comes after a server answered, so it is raised at once. Idempotent methods keep
retrying every transport failure.

Most tests use a stub session whose ``request(...).result()`` raises the exceptions ``requests`` raises; the redirect
tests at the end use a real ``FuturesSession`` with a stub adapter mounted for https. Nothing touches the network.
The URLs are https, so the plain-http key guard does not apply and no opt-in is needed.
"""

import socket
import uuid
from unittest.mock import MagicMock

import pytest
import requests
from requests import Response
from requests_futures.sessions import FuturesSession
from urllib3.exceptions import (
    ConnectTimeoutError,
    MaxRetryError,
    NameResolutionError,
    NewConnectionError,
    ProtocolError,
    ReadTimeoutError,
)

from fi.api.auth import _ANSWERED_ATTR, APIKeyAuth
from fi.api.types import HttpMethod, RequestConfig
from fi.datasets.dataset import Dataset
from fi.datasets.types import DatasetConfig
from fi.utils.types import ModelTypes

DATASET_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")
URL = f"https://api.test/model-hub/develops/{DATASET_ID}/add_user_eval/"
REDIRECT_URL = "https://other.test/model-hub/develops/run/"
WRITES = [HttpMethod.POST, HttpMethod.PATCH]


def _client(side_effect):
    client = APIKeyAuth(fi_api_key="k", fi_secret_key="s")
    client._session = MagicMock()
    client._session.request.return_value.result.side_effect = side_effect
    return client


def _config(method, attempts=3, params=None):
    return RequestConfig(
        method=method, url=URL, params=params or {}, json={"run": True}, retry_attempts=attempts, retry_delay=0
    )


def _prepared(method, url, params=None):
    """The ``PreparedRequest`` ``requests`` attaches to a transport error as ``.request``: the hop that failed."""
    return requests.Request(method, url, params=params).prepare()


def _ok():
    response = MagicMock(spec=Response)
    response.status_code = 200
    return response


# The exceptions ``requests`` raises once the request may have gone out (see ``HTTPAdapter.send``).


def read_timeout():
    return requests.exceptions.ReadTimeout(ReadTimeoutError(None, URL, "Read timed out. (read timeout=3)"))


def reset_after_send():
    return requests.exceptions.ConnectionError(
        ProtocolError("Connection aborted.", ConnectionResetError(54, "Connection reset by peer"))
    )


def closed_after_send():
    return requests.exceptions.ConnectionError(
        MaxRetryError(None, URL, ProtocolError("Connection aborted.", ConnectionError("Remote end closed connection")))
    )


def chunked_encoding():
    return requests.exceptions.ChunkedEncodingError(ProtocolError("Connection broken: IncompleteRead(0 bytes read)"))


# The exceptions ``requests`` raises when a connection could not be opened. ``request`` is the hop that failed, as
# ``HTTPAdapter.send`` attaches it; None (the default here) stands for an exception that carries none.


def connect_timeout(request=None, url=URL):
    return requests.exceptions.ConnectTimeout(
        MaxRetryError(None, url, ConnectTimeoutError(None, "Connection timed out")), request=request
    )


def refused(request=None, url=URL):
    return requests.exceptions.ConnectionError(
        MaxRetryError(None, url, NewConnectionError(None, "Failed to establish a new connection: [Errno 61] Connection refused")),
        request=request,
    )


def unresolved(request=None, url=URL):
    return requests.exceptions.ConnectionError(
        MaxRetryError(None, url, NameResolutionError("api.test", None, socket.gaierror(8, "nodename nor servname provided"))),
        request=request,
    )


MAY_HAVE_BEEN_SENT = [read_timeout, reset_after_send, closed_after_send, chunked_encoding]
NEVER_SENT = [connect_timeout, refused, unresolved]


# ---------------------------------------------------------------------------------------------------------------------
# HttpClient.request
# ---------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
@pytest.mark.parametrize("make", MAY_HAVE_BEEN_SENT, ids=lambda f: f.__name__)
def test_write_that_may_have_been_sent_is_sent_once_and_raised(method, make):
    error = make()
    client = _client(error)

    with pytest.raises(type(error)) as raised:
        client.request(config=_config(method))

    assert raised.value is error
    assert client._session.request.call_count == 1


@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
@pytest.mark.parametrize("make", NEVER_SENT, ids=lambda f: f.__name__)
def test_write_that_never_reached_the_server_is_retried_up_to_retry_attempts(method, make):
    client = _client([make(), make(), make()])

    with pytest.raises(requests.exceptions.ConnectionError):
        client.request(config=_config(method, attempts=3))

    assert client._session.request.call_count == 3


@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
def test_write_is_sent_again_after_a_connect_timeout_and_returns_the_answer(method):
    answer = _ok()
    client = _client([connect_timeout(), answer])

    assert client.request(config=_config(method)) is answer
    assert client._session.request.call_count == 2


@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
def test_write_stops_at_the_first_failure_that_may_have_been_sent(method):
    error = read_timeout()
    client = _client([refused(), error, _ok()])

    with pytest.raises(requests.exceptions.ReadTimeout) as raised:
        client.request(config=_config(method))

    assert raised.value is error
    assert client._session.request.call_count == 2


@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
def test_write_is_not_sent_again_after_an_error_that_is_not_a_connect_failure(method):
    client = _client(RuntimeError("raised by a response hook"))

    with pytest.raises(RuntimeError):
        client.request(config=_config(method))

    assert client._session.request.call_count == 1


@pytest.mark.parametrize("method", [HttpMethod.GET, HttpMethod.PUT, HttpMethod.DELETE], ids=lambda m: m.value)
@pytest.mark.parametrize("make", MAY_HAVE_BEEN_SENT + NEVER_SENT, ids=lambda f: f.__name__)
def test_idempotent_method_is_retried_as_before(method, make):
    client = _client([make(), make(), make()])

    with pytest.raises(requests.exceptions.RequestException):
        client.request(config=_config(method, attempts=3))

    assert client._session.request.call_count == 3


def test_get_after_a_read_timeout_is_retried_and_returns_the_answer():
    answer = _ok()
    client = _client([read_timeout(), answer])

    assert client.request(config=_config(HttpMethod.GET)) is answer
    assert client._session.request.call_count == 2


# A connect failure is only proof that nothing was sent on the first hop. On a redirect hop the first server already
# answered (and may be running the request).


@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
@pytest.mark.parametrize("make", NEVER_SENT, ids=lambda f: f.__name__)
def test_write_whose_307_hop_fails_to_connect_is_sent_once_and_raised(method, make):
    error = make(request=_prepared(method.value, REDIRECT_URL), url=REDIRECT_URL)
    client = _client([error, _ok(), _ok()])

    with pytest.raises(type(error)) as raised:
        client.request(config=_config(method))

    assert raised.value is error
    assert client._session.request.call_count == 1


@pytest.mark.parametrize("target", [REDIRECT_URL, URL], ids=["other-url", "same-url"])
@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
@pytest.mark.parametrize("make", NEVER_SENT, ids=lambda f: f.__name__)
def test_write_whose_303_get_hop_fails_to_connect_is_sent_once_and_raised(method, make, target):
    error = make(request=_prepared("GET", target), url=target)
    client = _client([error, _ok(), _ok()])

    with pytest.raises(type(error)) as raised:
        client.request(config=_config(method))

    assert raised.value is error
    assert client._session.request.call_count == 1


@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
@pytest.mark.parametrize("make", NEVER_SENT, ids=lambda f: f.__name__)
def test_write_whose_first_hop_fails_to_connect_is_retried(method, make):
    answer = _ok()
    client = _client([make(request=_prepared(method.value, URL)), make(request=_prepared(method.value, URL)), answer])

    assert client.request(config=_config(method)) is answer
    assert client._session.request.call_count == 3


@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
def test_write_whose_first_hop_with_params_fails_to_connect_is_retried(method):
    params = {"page": "1", "q": "a b"}
    answer = _ok()
    client = _client([refused(request=_prepared(method.value, URL, params)), answer])

    assert client.request(config=_config(method, params=params)) is answer
    assert client._session.request.call_count == 2


@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
def test_write_whose_connect_failure_carries_a_response_is_sent_once(method):
    error = refused(request=_prepared(method.value, URL))
    error.response = _ok()
    client = _client([error, _ok()])

    with pytest.raises(requests.exceptions.ConnectionError) as raised:
        client.request(config=_config(method))

    assert raised.value is error
    assert client._session.request.call_count == 1


@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
def test_write_whose_attempt_received_a_response_is_sent_once(method):
    error = refused(request=_prepared(method.value, URL))
    setattr(error, _ANSWERED_ATTR, True)
    client = _client([error, _ok()])

    with pytest.raises(requests.exceptions.ConnectionError) as raised:
        client.request(config=_config(method))

    assert raised.value is error
    assert client._session.request.call_count == 1


@pytest.mark.parametrize("method", [HttpMethod.GET, HttpMethod.PUT, HttpMethod.DELETE], ids=lambda m: m.value)
def test_idempotent_method_whose_redirect_hop_fails_to_connect_is_retried_as_before(method):
    answer = _ok()
    client = _client([refused(request=_prepared(method.value, REDIRECT_URL), url=REDIRECT_URL), answer])

    assert client.request(config=_config(method)) is answer
    assert client._session.request.call_count == 2


# ---------------------------------------------------------------------------------------------------------------------
# Dataset.request_with_retry (an outer loop around HttpClient.request)
# ---------------------------------------------------------------------------------------------------------------------


def _dataset(monkeypatch, outcomes):
    dataset = Dataset(
        dataset_config=DatasetConfig(id=DATASET_ID, name="d", model_type=ModelTypes.GENERATIVE_LLM),
        fi_api_key="k",
        fi_secret_key="s",
        fi_base_url="https://api.test",
    )
    calls = []
    queue = list(outcomes)

    def request(config, response_handler=None):
        calls.append(config.method)
        outcome = queue.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(dataset, "request", request)
    monkeypatch.setattr("fi.datasets.dataset.time.sleep", lambda seconds: None)
    return dataset, calls


@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
@pytest.mark.parametrize("make", MAY_HAVE_BEEN_SENT[:3], ids=lambda f: f.__name__)
def test_dataset_loop_does_not_send_a_write_again_after_it_may_have_been_sent(monkeypatch, method, make):
    error = make()
    dataset, calls = _dataset(monkeypatch, [error, "second", "third"])

    with pytest.raises(type(error)) as raised:
        dataset.request_with_retry(config=_config(method), response_handler=MagicMock())

    assert raised.value is error
    assert calls == [method]


@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
@pytest.mark.parametrize("make", NEVER_SENT, ids=lambda f: f.__name__)
def test_dataset_loop_sends_a_write_again_when_it_never_reached_the_server(monkeypatch, method, make):
    dataset, calls = _dataset(monkeypatch, [make(), "answer"])

    assert dataset.request_with_retry(config=_config(method), response_handler=MagicMock()) == "answer"
    assert calls == [method, method]


def test_dataset_loop_retries_a_get_after_a_read_timeout(monkeypatch):
    dataset, calls = _dataset(monkeypatch, [read_timeout(), read_timeout(), "answer"])

    assert dataset.request_with_retry(config=_config(HttpMethod.GET), response_handler=MagicMock()) == "answer"
    assert calls == [HttpMethod.GET] * 3


@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
@pytest.mark.parametrize("make", NEVER_SENT, ids=lambda f: f.__name__)
def test_dataset_loop_does_not_send_a_write_again_after_a_307_hop_fails_to_connect(monkeypatch, method, make):
    error = make(request=_prepared(method.value, REDIRECT_URL), url=REDIRECT_URL)
    dataset, calls = _dataset(monkeypatch, [error, "second", "third"])

    with pytest.raises(type(error)) as raised:
        dataset.request_with_retry(config=_config(method), response_handler=MagicMock())

    assert raised.value is error
    assert calls == [method]


@pytest.mark.parametrize("target", [REDIRECT_URL, URL], ids=["other-url", "same-url"])
@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
def test_dataset_loop_does_not_send_a_write_again_after_a_303_get_hop_fails_to_connect(monkeypatch, method, target):
    error = refused(request=_prepared("GET", target), url=target)
    dataset, calls = _dataset(monkeypatch, [error, "second", "third"])

    with pytest.raises(requests.exceptions.ConnectionError) as raised:
        dataset.request_with_retry(config=_config(method), response_handler=MagicMock())

    assert raised.value is error
    assert calls == [method]


@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
@pytest.mark.parametrize("make", NEVER_SENT, ids=lambda f: f.__name__)
def test_dataset_loop_sends_a_write_again_when_its_first_hop_fails_to_connect(monkeypatch, method, make):
    params = {"page": "1"}
    dataset, calls = _dataset(monkeypatch, [make(request=_prepared(method.value, URL, params)), "answer"])

    assert dataset.request_with_retry(config=_config(method, params=params), response_handler=MagicMock()) == "answer"
    assert calls == [method, method]


@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
def test_dataset_loop_does_not_send_a_write_again_after_an_attempt_that_received_a_response(monkeypatch, method):
    error = refused(request=_prepared(method.value, URL))
    setattr(error, _ANSWERED_ATTR, True)
    dataset, calls = _dataset(monkeypatch, [error, "second"])

    with pytest.raises(requests.exceptions.ConnectionError) as raised:
        dataset.request_with_retry(config=_config(method), response_handler=MagicMock())

    assert raised.value is error
    assert calls == [method]


# ---------------------------------------------------------------------------------------------------------------------
# Redirects through a real requests session (a stub adapter answers; nothing touches the network)
# ---------------------------------------------------------------------------------------------------------------------


class RedirectThenUnreachable(requests.adapters.HTTPAdapter):
    """Answers the first hop of each attempt with ``status`` and ``Location: location``, and fails to connect on the
    redirect hop, as ``HTTPAdapter.send`` does for a refused connection. Records each send as ``(method, url)``."""

    def __init__(self, status: int, location: str) -> None:
        super().__init__()
        self.status, self.location, self.sent = status, location, []

    def send(self, request, **kwargs):
        self.sent.append((request.method, request.url))
        if len(self.sent) % 2 == 0:
            raise refused(request=request, url=request.url)
        response = requests.Response()
        response.status_code = self.status
        response.headers["Location"] = self.location
        response.url = request.url
        response.request = request
        response._content = b""
        response.raw = None
        return response


def _redirecting_client(adapter):
    session = FuturesSession()
    session.mount("https://", adapter)
    return APIKeyAuth(fi_api_key="k", fi_secret_key="s", fi_base_url="https://api.test", session=session)


@pytest.mark.parametrize(
    "status, location, hop_method",
    [(307, URL, None), (308, URL, None), (307, "https://api.test/model-hub/elsewhere/", None), (303, URL, "GET")],
    ids=["307-same-url", "308-same-url", "307-other-path", "303-same-url"],
)
@pytest.mark.parametrize("method", WRITES, ids=lambda m: m.value)
def test_write_whose_redirect_hop_fails_to_connect_through_a_session_is_sent_once(method, status, location, hop_method):
    adapter = RedirectThenUnreachable(status, location)
    client = _redirecting_client(adapter)

    try:
        with pytest.raises(requests.exceptions.ConnectionError):
            client.request(config=_config(method))
    finally:
        client.close()

    assert adapter.sent == [(method.value, URL), (hop_method or method.value, location)]
