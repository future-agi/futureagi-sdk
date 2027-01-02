"""client.simulation's hand-written wait helpers, against an in-process httpx MockTransport."""

from __future__ import annotations

import asyncio

import fi.platform as fp
import httpx
import pytest
from fi.platform.resources import simulation as sim

BASE = "http://backend.test"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(sim.time, "sleep", lambda s: None)

    async def instant(_):
        return None

    monkeypatch.setattr(sim.asyncio, "sleep", instant)


def _ok(result):
    return httpx.Response(200, json={"status": True, "result": result})


def _scripted(routes):
    """routes: {path: [response, response, ...]}; the last response repeats. Records the paths."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append(path)
        queue = routes[path]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return handler, seen


def _client(handler):
    return fp.Client(api_key="k", secret_key="s", base_url=BASE, http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def _async_client(handler):
    return fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def _job(state, **extra):
    return {"job": {"job_id": "j1"}, "status": {"state": state}, **extra}


JOB = "/simulate/api/harness-jobs/j1/"


def test_wait_for_job_polls_until_a_terminal_state():
    handler, seen = _scripted({JOB: [_ok(_job("running")), _ok(_job("running")), _ok(_job("completed"))]})
    job = _client(handler).simulation.wait_for_job("j1")
    assert job["status"]["state"] == "completed"
    assert seen == [JOB] * 3


def test_wait_for_job_stops_at_an_open_question_but_not_an_answered_one():
    question = {"message_id": "q1", "prompt": "Docker or Python?"}
    asked = _job("running", conversation={"blocking_input": question, "messages": []})
    answered = _job("running", conversation={"blocking_input": question, "messages": [{"reply_to": "q1"}]})
    handler, seen = _scripted({JOB: [_ok(answered), _ok(asked)]})
    job = _client(handler).simulation.wait_for_job("j1")
    assert sim.open_question(job) == question
    assert len(seen) == 2  # the answered-but-unprocessed question did not stop the wait
    assert sim.open_question(answered) is None


def test_wait_for_job_waits_for_a_busy_builder_chat_on_a_finished_build():
    """A message sent to a completed build moves the conversation, not status.state (Jaya, #104)."""
    busy = _job("completed", conversation={"state": "responding", "runtime": {"available": True}, "messages": []})
    queued = _job("completed", conversation={"state": "idle", "runtime": {"available": True}, "messages": [{"role": "user", "state": "queued"}]})
    invoking = _job("completed", conversation={"state": "idle", "active_invocation_id": "inv1", "runtime": {"available": True}})
    idle = _job("completed", conversation={"state": "idle", "runtime": {"available": True}, "messages": [{"role": "user", "state": "delivered"}]})
    handler, seen = _scripted({JOB: [_ok(busy), _ok(queued), _ok(invoking), _ok(idle)]})
    job = _client(handler).simulation.wait_for_job("j1")
    assert job["conversation"]["state"] == "idle" and len(seen) == 4
    # A chat the server cannot run never settles, so it never counts as busy.
    unavailable = _job("completed", conversation={"state": "responding", "runtime": {"available": False}})
    assert not sim.conversation_busy(unavailable) and sim._job_settled(unavailable)
    assert sim.conversation_busy(busy) and not sim._job_settled(busy)


def test_wait_for_job_times_out():
    handler, _ = _scripted({JOB: [_ok(_job("running"))]})
    with pytest.raises(TimeoutError, match="job j1"):
        _client(handler).simulation.wait_for_job("j1", timeout=0.01, poll_interval=0.01)
    with pytest.raises(ValueError):
        _client(handler).simulation.wait_for_job("j1", timeout=0)


class _Clock:
    def __init__(self, monkeypatch):
        self.now = 1000.0
        monkeypatch.setattr(sim.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(sim.time, "sleep", self.advance)

        async def asleep(seconds):
            self.advance(seconds)

        monkeypatch.setattr(sim.asyncio, "sleep", asleep)

    def advance(self, seconds):
        self.now += seconds

    @property
    def elapsed(self):
        return self.now - 1000.0


def _sync_wait(handler, method, *args, **kwargs):
    return getattr(_client(handler).simulation, method)(*args, **kwargs)


def _async_wait(handler, method, *args, **kwargs):
    async def go():
        return await getattr(_async_client(handler).simulation, method)(*args, **kwargs)

    return asyncio.run(go())


both_clients = pytest.mark.parametrize("wait", [_sync_wait, _async_wait], ids=["sync", "async"])


@both_clients
def test_a_poll_interval_longer_than_the_timeout_still_waits_until_the_limit(wait, monkeypatch):
    clock = _Clock(monkeypatch)
    handler, seen = _scripted({JOB: [_ok(_job("running"))]})
    with pytest.raises(TimeoutError, match="job j1 did not finish within 3s"):
        wait(handler, "wait_for_job", "j1", timeout=3, poll_interval=5)
    assert clock.elapsed == 3 and seen == [JOB, JOB]

    clock.now = 1000.0
    handler, _ = _scripted({JOB: [_ok(_job("running")), _ok(_job("completed"))]})
    assert wait(handler, "wait_for_job", "j1", timeout=3, poll_interval=5)["status"]["state"] == "completed"


@both_clients
@pytest.mark.parametrize(
    "method, args", [("wait_for_job", ("j1",)), ("wait_for_run", ("j1",)), ("wait_for_agent_version", ("e1", "v2")), ("wait_for_insights", ("te1",))]
)
def test_a_request_without_an_answer_is_not_retried_after_the_limit(wait, method, args, monkeypatch):
    clock, seen = _Clock(monkeypatch), []

    def stall(request):
        seen.append(request)
        clock.advance(request.extensions["timeout"]["read"])
        raise httpx.ReadTimeout("", request=request)

    with pytest.raises(TimeoutError, match="did not finish within 3s; the server did not answer") as caught:
        wait(stall, method, *args, timeout=3, poll_interval=1)
    assert isinstance(caught.value, fp.APIConnectionError) and isinstance(caught.value.__cause__, fp.APIConnectionError)
    assert len(seen) == 1 and clock.elapsed == 60  # the client's own timeout


@both_clients
def test_a_finished_answer_that_arrives_after_the_limit_is_returned(wait, monkeypatch):
    clock = _Clock(monkeypatch)
    te = "/simulate/test-executions/te1/"

    def slow(request):
        clock.advance(5)
        return httpx.Response(200, json={"status": "completed"}) if request.url.path == te else _ok(_job("completed"))

    assert wait(slow, "wait_for_job", "j1", timeout=3)["status"]["state"] == "completed"
    clock.now = 1000.0
    assert wait(slow, "wait_for_run", "j1", test_execution_id="te1", timeout=3)["execution_status"] == "completed"


@pytest.mark.parametrize("timeout", [httpx.Timeout(30, connect=5), 30, None], ids=["httpx.Timeout", "number", "none"])
def test_a_wait_uses_the_timeout_the_client_was_made_with(timeout):
    sent = []

    def handler(request):
        sent.append(request.extensions["timeout"])
        return _ok(_job("running" if len(sent) == 2 else "completed"))

    async def go():
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        await fp.AsyncClient(api_key="k", secret_key="s", base_url=BASE, timeout=timeout, http_client=http).simulation.wait_for_job("j1", timeout=3)

    client = fp.Client(
        api_key="k", secret_key="s", base_url=BASE, timeout=timeout, http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    client.simulation.jobs.get("j1")
    client.simulation.wait_for_job("j1", timeout=3)
    asyncio.run(go())
    # The limits of a plain call, whose first request is this one, and not the 3 seconds of the wait.
    assert sent[0]["read"] == httpx.Timeout(timeout).read
    assert sent == [sent[0]] * 4


@both_clients
@pytest.mark.parametrize("status, error", [(503, fp.InternalServerError), (429, fp.RateLimitError), (408, fp.APIError)])
def test_an_error_answer_at_the_limit_keeps_its_class_and_details(wait, status, error, monkeypatch):
    clock = _Clock(monkeypatch)
    busy = httpx.Response(status, json={"message": "busy", "code": "queue_full"}, headers={"retry-after": "10", "x-request-id": "r1"})
    handler, seen = _scripted({JOB: [busy]})
    with pytest.raises(TimeoutError, match=f"job j1 did not finish within 3s; the last answer was {status} busy") as caught:
        wait(handler, "wait_for_job", "j1", timeout=3, poll_interval=1)
    assert clock.elapsed == 3 and seen == [JOB, JOB]
    assert isinstance(caught.value, error)
    assert (caught.value.status_code, caught.value.code, caught.value.request_id) == (status, "queue_full", "r1")


@both_clients
@pytest.mark.parametrize("asked, waited", [("45", 45), ("120", 30)])
def test_a_wait_goes_on_when_the_server_asks_for_a_long_pause(wait, asked, waited, monkeypatch):
    clock = _Clock(monkeypatch)
    busy = httpx.Response(429, json={"message": "busy"}, headers={"retry-after": asked})
    handler, seen = _scripted({JOB: [busy, _ok(_job("completed"))]})
    assert wait(handler, "wait_for_job", "j1", timeout=600)["status"]["state"] == "completed"
    assert (clock.elapsed, len(seen)) == (waited, 2)


@both_clients
def test_a_refused_redirect_is_not_retried(wait):
    handler, seen = _scripted({JOB: [httpx.Response(302, headers={"location": "https://elsewhere.test/"})]})
    with pytest.raises(fp.APIConnectionError, match="was not followed"):
        wait(handler, "wait_for_job", "j1")
    assert len(seen) == 1


@both_clients
def test_a_wait_rides_out_as_many_failures_in_a_row_as_the_client_retries(wait):
    busy, running = httpx.Response(503, json={"message": "busy"}), _ok(_job("running"))
    handler, seen = _scripted({JOB: [busy, busy, running, busy, busy, _ok(_job("completed"))]})
    assert wait(handler, "wait_for_job", "j1")["status"]["state"] == "completed" and len(seen) == 6
    handler, seen = _scripted({JOB: [busy]})
    with pytest.raises(fp.InternalServerError, match="busy"):
        wait(handler, "wait_for_job", "j1")
    assert len(seen) == 3
    handler, seen = _scripted({JOB: [httpx.Response(404, json={"detail": "gone"})]})
    with pytest.raises(fp.NotFoundError, match="gone"):
        wait(handler, "wait_for_job", "j1")
    assert len(seen) == 1


@both_clients
def test_wait_for_run_shares_one_limit_between_the_job_and_its_grading(wait, monkeypatch):
    clock = _Clock(monkeypatch)
    te = "/simulate/test-executions/te1/"
    handler, _ = _scripted({JOB: [_ok(_job("running")), _ok(_job("completed"))], te: [httpx.Response(200, json={"status": "evaluating"})]})
    with pytest.raises(TimeoutError, match="test execution te1 did not finish within 10s"):
        wait(handler, "wait_for_run", "j1", test_execution_id="te1", timeout=10, poll_interval=4)
    assert clock.elapsed == 10


def test_wait_for_run_waits_for_grading_after_the_job():
    te = "/simulate/test-executions/te1/"
    handler, seen = _scripted({
        JOB: [_ok(_job("completed"))],
        te: [httpx.Response(200, json={"status": "evaluating"}), httpx.Response(200, json={"status": "completed"})],
    })
    run = _client(handler).simulation.wait_for_run("j1", test_execution_id="te1")
    assert run["job"]["status"]["state"] == "completed" and run["execution_status"] == "completed"
    assert seen == [JOB, te, te]


def test_wait_for_run_waits_for_grading_after_a_failed_or_canceled_job_too():
    """A failed or canceled re-run can still be grading its finished calls (Jaya, #104)."""
    te = "/simulate/test-executions/te1/"
    for state in ("failed", "canceled"):
        handler, seen = _scripted({
            JOB: [_ok(_job(state))],
            te: [httpx.Response(200, json={"status": "evaluating"}), httpx.Response(200, json={"status": "failed"})],
        })
        run = _client(handler).simulation.wait_for_run("j1", test_execution_id="te1")
        assert run["execution_status"] == "failed" and seen == [JOB, te, te]


def test_wait_for_run_reads_the_execution_id_from_the_job_and_stops_on_a_missing_status():
    te = "/simulate/test-executions/te9/"
    handler, seen = _scripted({JOB: [_ok({**_job("completed"), "job": {"job_id": "j1", "test_execution_id": "te9"}})], te: [httpx.Response(200, json={})]})
    run = _client(handler).simulation.wait_for_run("j1")
    assert run["execution_status"] is None and seen == [JOB, te]
    no_execution, seen = _scripted({JOB: [_ok(_job("completed"))]})
    assert _client(no_execution).simulation.wait_for_run("j1")["execution_status"] is None and seen == [JOB]


def _versions(check):
    return _ok({"agent": [{"id": "v1", "status": "active", "preflight_status": "passed"}, {"id": "v2", "status": "draft", "preflight_status": check}], "environment": [], "suite": []})


VERSIONS = "/simulate/api/harness-environments/e1/versions/"


def test_wait_for_agent_version_polls_until_the_check_leaves_pending():
    handler, seen = _scripted({VERSIONS: [_versions("pending"), _versions("failed")]})
    version = _client(handler).simulation.wait_for_agent_version("e1", "v2")
    assert version.id == "v2" and version.preflight_status == "failed"
    assert len(seen) == 2


def test_wait_for_agent_version_fails_when_the_version_disappears():
    handler, _ = _scripted({VERSIONS: [_ok({"agent": [], "environment": [], "suite": []})]})
    with pytest.raises(LookupError, match="v2"):
        _client(handler).simulation.wait_for_agent_version("e1", "v2")


def _strict(handler):
    return fp.Client(api_key="k", secret_key="s", base_url=BASE, strict_responses=True, http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_strict_mode_accepts_the_null_nested_objects_the_helpers_read():
    """report/summary (Insights) and created_by (a version) are allow_null nested serializers the
    contract cannot mark nullable; strict mode must not reject them (Jaya, #104)."""
    path = "/simulate/test-executions/te1/debug-analysis/"
    pending = {"test_execution_id": "te1", "status": "completed", "generation": 1, "job_id": None, "error_message": None, "report": None, "findings": [], "summary": None, "goals": [], "one_offs": [], "eval_disagreements": []}
    handler, _ = _scripted({path: [_ok(pending)]})
    assert _strict(handler).simulation.wait_for_insights("te1").report is None
    version = {"id": "v2", "status": "draft", "is_default": False, "created_at": "2026-11-16T00:00:00Z", "created_by": None, "summary": "x", "preflight_status": "passed"}
    handler, _ = _scripted({VERSIONS: [_ok({"agent": [version], "environment": [], "suite": [], "locked_versions": []})]})
    assert _strict(handler).simulation.wait_for_agent_version("e1", "v2").created_by is None
    # Strict mode still rejects a missing scalar the contract requires.
    handler, _ = _scripted({path: [_ok({**pending, "status": None})]})
    with pytest.raises(fp.ResponseValidationError, match="status"):
        _strict(handler).simulation.executions.insights.get("te1")


def test_wait_for_insights_polls_until_terminal():
    path = "/simulate/test-executions/te1/debug-analysis/"
    base = {"test_execution_id": "te1", "generation": 1, "job_id": None, "error_message": None, "report": None, "findings": [], "summary": None, "goals": [], "one_offs": []}
    handler, seen = _scripted({path: [_ok({**base, "status": "running"}), _ok({**base, "status": "completed"})]})
    analysis = _client(handler).simulation.wait_for_insights("te1")
    assert analysis.status == "completed" and len(seen) == 2


def test_async_helpers_match_the_sync_ones():
    te = "/simulate/test-executions/te1/"
    handler, seen = _scripted({
        JOB: [_ok(_job("running")), _ok(_job("completed"))],
        te: [httpx.Response(200, json={"status": "completed"})],
        VERSIONS: [_versions("pending"), _versions("passed")],
    })

    still_running, _ = _scripted({JOB: [_ok(_job("running"))]})

    async def go():
        client = _async_client(handler)
        run = await client.simulation.wait_for_run("j1", test_execution_id="te1")
        version = await client.simulation.wait_for_agent_version("e1", "v2")
        with pytest.raises(TimeoutError):
            await _async_client(still_running).simulation.wait_for_job("j1", timeout=0.01, poll_interval=0.01)
        return run, version

    run, version = asyncio.run(go())
    assert run["execution_status"] == "completed" and version.preflight_status == "passed"
