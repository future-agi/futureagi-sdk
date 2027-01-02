"""How the batch helpers wait, limit themselves, and stay in the caller's session."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import pickle
import signal
import sys
import threading

import httpx
import pytest

from fi.gateway import AsyncGateway, Gateway, InternalServerError, RetryPolicy, Session, _session
from fi.gateway._batch import (
    abatch_completion,
    abatch_completion_models,
    abatch_completion_models_all,
    batch_completion,
    batch_completion_models,
    batch_completion_models_all,
)
from fi.gateway.callbacks.base import CallbackHandler

MSG = [{"role": "user", "content": "q"}]
WAIT = 5  # seconds; only a helper that waits for the slow request needs them


def _answer(request, status=200):
    body = {
        "id": "c1",
        "object": "chat.completion",
        "created": 1,
        "model": json.loads(request.content)["model"],
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
    }
    return httpx.Response(status, json=body, headers={"x-agentcc-cost": "0.5"})


class _Gateway:
    """Answers at once, except for the word "slow", which waits until `release` is set."""

    def __init__(self):
        self.release = threading.Event()
        self.waited = False
        self.sessions = []

    def __call__(self, request):
        self.sessions.append(request.headers.get("x-agentcc-session-id"))
        if b"slow" in request.content:
            self.waited = self.release.wait(WAIT) is False or self.waited
        return _answer(request, 500 if b"fail" in request.content else 200)


@pytest.fixture
def server():
    server = _Gateway()
    yield server
    server.release.set()


@pytest.fixture
def client(server):
    http_client = httpx.Client(transport=httpx.MockTransport(server))
    return Gateway(api_key="test", base_url="https://gateway.test", http_client=http_client, max_retries=0)


def _prompt(word):
    return [{"role": "user", "content": word}]


def test_the_first_model_to_answer_is_returned_while_another_still_runs(server, client):
    assert batch_completion_models(client, ["slow", "fast"], MSG).model == "fast"
    assert not server.waited


@pytest.mark.parametrize("helper", ["prompts", "models"])
def test_the_first_failure_is_raised_while_another_request_still_runs(server, client, helper):
    with pytest.raises(InternalServerError):
        if helper == "prompts":
            batch_completion(client, "m", [_prompt("slow"), _prompt("fail")])
        else:
            batch_completion_models_all(client, ["slow", "fail"], MSG)
    assert not server.waited


@pytest.mark.parametrize(
    "call",
    [
        lambda client: batch_completion(client, "m", [_prompt("a"), _prompt("b")]),
        lambda client: batch_completion_models(client, ["a"], MSG),
        lambda client: batch_completion_models_all(client, ["a", "b"], MSG),
    ],
)
def test_requests_of_a_helper_belong_to_the_session_of_the_caller(server, client, call):
    with client.session("block") as session:
        answers = call(client)
    count = len(answers) if isinstance(answers, list) else 1
    assert server.sessions == ["block"] * count
    assert (session.request_count, session.total_tokens, session.total_cost) == (count, 3 * count, 0.5 * count)


def test_requests_of_a_helper_see_the_context_variables_of_the_caller(client):
    variable = contextvars.ContextVar("variable", default=None)
    seen = []
    client._pre_call_rules = [lambda model, messages, kwargs: seen.append(variable.get()) or True]
    variable.set("caller")
    batch_completion(client, "m", [MSG, MSG])
    assert seen == ["caller", "caller"]


@pytest.mark.parametrize("limit", [0, -1])
@pytest.mark.parametrize(
    ("helper", "args"),
    [
        (batch_completion, ("m", [MSG])),
        (batch_completion_models, (["m"], MSG)),
        (batch_completion_models_all, (["m"], MSG)),
        (abatch_completion, ("m", [MSG])),
        (abatch_completion_models, (["m"], MSG)),
        (abatch_completion_models_all, (["m"], MSG)),
    ],
)
def test_a_limit_below_one_is_refused(client, helper, args, limit):
    async def scenario():
        await asyncio.wait_for(helper(client, *args, max_concurrency=limit), timeout=5)

    with pytest.raises(ValueError, match="max_concurrency must be 1 or more"):
        if asyncio.iscoroutinefunction(helper):
            asyncio.run(scenario())
        helper(client, *args, max_concurrency=limit)


@pytest.mark.parametrize("limit", [None, 1])
def test_without_a_limit_python_chooses_the_number_of_threads(client, limit):
    assert len(batch_completion(client, "m", [MSG, MSG], max_concurrency=limit)) == 2
    assert batch_completion_models(client, ["m"], MSG, max_concurrency=limit).model == "m"
    assert len(batch_completion_models_all(client, ["m", "n"], MSG, max_concurrency=limit)) == 2


class _Busy:
    """The model "busy" gets 503 whenever it asks; "good" is answered once "busy" has asked."""

    def __init__(self):
        self.asked = threading.Event()
        self.models = []
        self.errors = []
        self.done = threading.Event()

    def __call__(self, request):
        model = json.loads(request.content)["model"]
        self.models.append(model)
        if model == "busy":
            self.asked.set()
            return _answer(request, 503)
        assert self.asked.wait(WAIT)
        return _answer(request)

    def on_error(self, request, error):
        self.errors.append(error)
        self.done.set()


@pytest.fixture
def busy(monkeypatch):
    server = _Busy()

    class Client(httpx.Client):
        def __init__(self, **kwargs):
            super().__init__(**{**kwargs, "mounts": None}, transport=httpx.MockTransport(server))

    monkeypatch.setattr("fi.gateway._base_client.httpx.Client", Client)
    return server


class _OnError(CallbackHandler):
    def __init__(self, server):
        self.on_error = server.on_error


@pytest.mark.parametrize("close", [True, False], ids=["closed", "open"])
def test_a_request_is_not_sent_again_after_the_helper_has_returned(busy, close):
    policy = RetryPolicy(ServiceUnavailableRetries=5)
    client = Gateway(api_key="test", base_url="https://gateway.test", retry_policy=policy, callbacks=[_OnError(busy)])
    client._get_base_client()._calculate_delay = lambda *_: 2 * WAIT
    assert batch_completion_models(client, ["busy", "good"], MSG).model == "good"
    if close:
        client.close()
    assert busy.done.wait(WAIT)
    assert sorted(busy.models) == ["busy", "good"]
    assert [error.status_code for error in busy.errors] == [503]
    assert (client._get_base_client()._client is None) == close
    assert client.chat.completions.create(model="again", messages=MSG).model == "again"  # the client can still be used


@pytest.mark.parametrize("stream", [False, True])
def test_a_request_that_was_not_sent_when_the_helper_returned_is_not_sent(busy, stream):
    returned = threading.Event()

    def late(model, messages, kwargs):
        if model == "late":
            busy.asked.set()
            assert returned.wait(WAIT)
        return True

    client = Gateway(api_key="test", base_url="https://gateway.test", pre_call_rules=[late], callbacks=[_OnError(busy)])
    batch_completion_models(client, ["late", "good"], MSG, stream=stream)
    client.close()
    returned.set()
    assert busy.done.wait(WAIT)
    assert busy.models == ["good"]
    assert "the batch helper that started it has returned" in str(busy.errors[0])
    assert client._get_base_client()._client is None


def test_an_empty_list_is_answered_before_the_limit_is_checked(client):
    assert batch_completion(client, "m", [], max_concurrency=0) == []
    assert batch_completion_models_all(client, [], MSG, max_concurrency=0) == []
    assert asyncio.run(abatch_completion(client, "m", [], max_concurrency=0)) == []


def test_a_model_that_fails_together_with_the_winner_leaves_no_message(caplog):
    class Client:
        """Both answers are ready before the helper looks at them."""

        def __init__(self):
            self.chat = self.completions = self

        async def create(self, model, messages):
            if model == "fail":
                raise RuntimeError("no")
            return model

    async def scenario():
        assert await abatch_completion_models(Client(), ["fail", "good", "fail", "fail"], MSG) == "good"

    with caplog.at_level(logging.ERROR, logger="asyncio"):
        asyncio.run(scenario())
    assert caplog.messages == []


def test_threads_that_make_the_first_requests_share_one_connection_pool(monkeypatch):
    made = []
    barrier = threading.Barrier(8)

    class Client(httpx.Client):
        def __init__(self, **kwargs):
            made.append(self)
            super().__init__(**{**kwargs, "mounts": None}, transport=httpx.MockTransport(_answer))

    monkeypatch.setattr("fi.gateway._base_client.httpx.Client", Client)

    def together(model, messages, kwargs):
        barrier.wait(10)
        return True

    with Gateway(api_key="test", base_url="https://gateway.test", pre_call_rules=[together]) as client:
        batch_completion(client, "m", [MSG] * 8, max_concurrency=8)
    assert [http_client.is_closed for http_client in made] == [True]


def test_a_session_counts_every_request_of_several_threads():
    session = Session()
    pickle.dumps(session)
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [
            threading.Thread(target=lambda: [session.track_request(0.5, 3) for _ in range(5000)]) for _ in range(8)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        sys.setswitchinterval(interval)
    assert (session.request_count, session.total_tokens, session.total_cost) == (40000, 120000, 20000.0)


def _forked(call):
    """The exit code of a child process that makes the call: 0 when it ends, a signal when it hangs."""
    pid = os.fork()
    if pid == 0:
        signal.alarm(WAIT)
        try:
            call()
            os._exit(0)
        finally:
            os._exit(1)
    return os.waitpid(pid, 0)[1]


forks = pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")


@forks
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_child_process_can_count_when_the_fork_came_while_a_thread_counted():
    with _session._counters_lock:
        assert _forked(lambda: Session().track_request(0.5, 3)) == 0
    Session().track_request(0.5, 3)


@forks
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_child_process_can_send_when_the_fork_came_while_a_thread_made_the_pool(monkeypatch):
    parent, making, release = os.getpid(), threading.Event(), threading.Event()

    class Client(httpx.Client):
        def __init__(self, **kwargs):
            if os.getpid() == parent:
                making.set()
                release.wait(WAIT)
            super().__init__(**{**kwargs, "mounts": None}, transport=httpx.MockTransport(_answer))

    monkeypatch.setattr("fi.gateway._base_client.httpx.Client", Client)
    client = Gateway(api_key="test", base_url="https://gateway.test")

    def send():
        client.chat.completions.create(model="m", messages=MSG)

    thread = threading.Thread(target=send)
    thread.start()
    assert making.wait(WAIT)
    code = _forked(send)
    release.set()
    thread.join()
    assert code == 0


def test_async_helpers_stay_in_the_session():
    async def scenario():
        server = _Gateway()

        async def answer(request):
            return server(request)

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
        client = AsyncGateway(api_key="test", base_url="https://gateway.test", http_client=http_client)
        async with client.session("block") as session:
            await abatch_completion(client, "m", [MSG, MSG])
        assert (server.sessions, session.request_count) == (["block", "block"], 2)
        await http_client.aclose()

    asyncio.run(scenario())
