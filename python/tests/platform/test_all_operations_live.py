"""Every catalog operation, called against a real backend (FI_BASE_URL). No mocks.

The client is strict (`strict_responses=True`), so a response that does not match the
generated models fails the test. A few operations cannot succeed on every install
(a plan-gated feature, a background worker that has not finished, an id that only
exists once traces are indexed); those accept the typed error the backend sends, and
`test_every_operation_was_called` (last in this file) prints what each one returned.
"""

from __future__ import annotations

import asyncio
import decimal
import json
import os
import re
import sys
import time
import unicodedata
import uuid
import warnings
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

import fi.platform as fi
import httpx
import pytest
import yaml
from pydantic import BaseModel

CATALOG = Path(__file__).resolve().parents[3] / "sdkgen" / "catalog" / "operations.yaml"

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the shared helper, under any import mode
from _skills_routes import (  # noqa: E402
    BASE_SKILLS_OPERATION_IDS,
    BASE_SKILLS_OPERATION_PREFIXES,
    CONSUMPTION_SKILLS_OPERATION_IDS,
    CONSUMPTION_SKILLS_OPERATION_PREFIXES,
)

SQL_TOTAL_TIMEOUT = 150.0
SQL_CLEANUP_TIMEOUT = 10.0
TERMINAL_SQL_STATES = {"succeeded", "failed", "cancelled"}

CODE_EVAL = "def evaluate(input, **kwargs):\n    return {'result': True, 'reason': 'ok'}\n"


def _name(prefix: str) -> str:
    return f"sdk-{prefix}-{uuid.uuid4().hex[:8]}"


def allow(fn, *statuses: int):
    """Call fn; return None instead of raising for the listed HTTP statuses."""
    try:
        return fn()
    except fi.APIError as exc:
        if exc.status_code in statuses:
            return None
        raise


# run_debug_failures refuses a run it cannot diagnose with 409 and one of these eligibility codes
# (debug_failures_refusal, product tracer/services/simulation_investigation.py:159-189).
DEBUG_FAILURES_INELIGIBLE = {
    "execution_not_completed",
    "execution_calls_unfinished",
    "investigation_too_few_calls",
    "investigation_nothing_failed",
}


def refused_with(fn, http_status: int, **body) -> fi.APIError:
    """Call fn, which must fail with exactly `http_status` and a JSON body whose listed fields equal `body`.

    Unlike allow(), this proves which view answered: a route the backend lacks gets Django's own
    404 page, never the view's error body."""
    with pytest.raises(fi.APIError) as caught:
        fn()
    error = caught.value
    assert error.status_code == http_status, (error.status_code, error.body)
    assert isinstance(error.body, dict), error.body
    assert {key: error.body.get(key) for key in body} == body, error.body
    return error


def wait_until(predicate, timeout: float = 20.0, every: float = 0.25) -> bool:
    """Poll a backend state change made by a background worker."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(every)
    return True


def eventually(fn, *statuses: int, timeout: float = 20.0):
    """Retry fn while it fails with one of the statuses (backend background work); None if it never succeeds."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return fn()
        except fi.APIError as exc:
            if exc.status_code not in statuses:
                raise
            if time.monotonic() > deadline:
                return None
            time.sleep(0.5)


@pytest.fixture
def dataset(client):
    ds = client.datasets.create(new_dataset_name=_name("ds"))
    columns = client.datasets.columns.add(
        ds.dataset_id, new_columns_data=[{"name": "question", "data_type": "text"}, {"name": "answer", "data_type": "text"}]
    ).data
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", fi.BetaWarning)
        client.datasets.rows.add(
            ds.dataset_id,
            rows=[{"cells": [{"column_name": "question", "value": f"{i}+{i}?"}, {"column_name": "answer", "value": str(2 * i)}]} for i in range(10)],
        )
    yield ds, columns
    allow(lambda: client.datasets.delete(dataset_ids=[ds.dataset_id]), 400, 404)


@pytest.fixture
def prompt(client):
    created = client.prompts.create(name=_name("prompt"), description="sdk test")
    yield created
    allow(lambda: client.prompts.delete(created.id), 400, 404)


@pytest.fixture
def text_label(client):
    label = client.annotations.labels.create(
        name=_name("label"), type="text", settings={"placeholder": "notes", "max_length": 200, "min_length": 0}
    )
    yield label
    allow(lambda: client.annotations.labels.delete(label.id), 400, 404)


@pytest.fixture
def code_template(client):
    return client.evals.templates.create(
        name=_name("tpl").replace("-", "_"), eval_type="code", code_language="python", code=CODE_EVAL, output_type="pass_fail"
    )


@pytest.fixture
def project(client):
    """An observe project with two spans in one session, sent through span ingestion."""
    name = _name("proj")
    now = time.time_ns()
    spans = [
        {
            "project_name": name, "project_type": "observe", "trace_id": uuid.uuid4().hex, "span_id": uuid.uuid4().hex[:16],
            "name": f"chat-{i}", "start_time": now - 2_000_000_000, "end_time": now - 1_000_000_000, "latency": 1000, "status": "OK",
            "attributes": {"gen_ai.span.kind": "LLM", "input.value": "What is 2+2?", "output.value": "4", "session.id": "sdk-session"},
        }
        for i in range(2)
    ]
    # One span per call: the backend creates a new project from parallel threads, so a first
    # batch of several spans can race on the project's unique constraint (backend bug).
    ids = []
    for span in spans:
        ids += client.spans.ingest([span])["ids"]  # hand-written in fi/platform/resources/spans.py
    project_id = client.projects.list(name=name)["projects"][0]["id"]
    return project_id, spans, ids


# --------------------------------------------------------------------------- #


def _poll_sql_result(get_result, job_id, project_id, *, clock=time.monotonic, sleep=time.sleep):
    # The backend allows 90s queued, then 45s from execution start; allow 15s for transport.
    deadline = clock() + SQL_TOTAL_TIMEOUT
    state = "not polled"
    while (remaining := deadline - clock()) > 0:
        page = get_result(job_id, project_id=project_id, offset=0, limit=1,
                          options=fi.RequestOptions(timeout=remaining, max_retries=0))
        assert page.id == job_id and page.project_id == project_id
        state = page.state
        remaining = deadline - clock()
        if remaining <= 0:
            break
        if state in TERMINAL_SQL_STATES:
            return page
        sleep(min(0.5, remaining))
    raise AssertionError(f"SQL job {job_id} did not finish in 150s: {state}")


def _sql_request_options(deadline, *, clock=time.monotonic):
    remaining = deadline - clock()
    if remaining <= 0:
        raise AssertionError("SQL request deadline exceeded")
    return fi.RequestOptions(timeout=remaining, max_retries=0)


async def _poll_sql_result_async(
    client,
    job_id,
    project_id,
    *,
    clock=time.monotonic,
    sleep=asyncio.sleep,
    deadline=None,
):
    deadline = clock() + SQL_TOTAL_TIMEOUT if deadline is None else deadline
    state = "not polled"
    while (remaining := deadline - clock()) > 0:
        page = await client.sql.get_result(
            job_id,
            project_id=project_id,
            offset=0,
            limit=1,
            options=fi.RequestOptions(timeout=remaining, max_retries=0),
        )
        assert page.id == job_id and page.project_id == project_id
        state = page.state
        remaining = deadline - clock()
        if remaining <= 0:
            break
        if state in TERMINAL_SQL_STATES:
            return page
        await sleep(min(0.5, remaining))
    raise AssertionError(f"SQL async job {job_id} did not finish in 150s: {state}")


def _cancel_sql_job_bounded(client, job_id, project_id, *, timeout=SQL_CLEANUP_TIMEOUT,
                            clock=time.monotonic, sleep=time.sleep):
    deadline = clock() + timeout
    state = "unknown"
    while (remaining := deadline - clock()) > 0:
        result = client.sql.cancel(
            job_id,
            project_id=project_id,
            options=fi.RequestOptions(timeout=remaining, max_retries=0),
        )
        state = result.state
        if state in TERMINAL_SQL_STATES:
            return result
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleep(min(0.5, remaining))
    raise AssertionError(f"SQL job {job_id} remained {state} after bounded cleanup")


async def _cancel_sql_job_bounded_async(
    client,
    job_id,
    project_id,
    *,
    timeout=SQL_CLEANUP_TIMEOUT,
    clock=time.monotonic,
    sleep=asyncio.sleep,
):
    deadline = clock() + timeout
    state = "unknown"
    while (remaining := deadline - clock()) > 0:
        result = await client.sql.cancel(
            job_id,
            project_id=project_id,
            options=_sql_request_options(deadline, clock=clock),
        )
        state = result.state
        if state in TERMINAL_SQL_STATES:
            return result
        remaining = deadline - clock()
        if remaining <= 0:
            break
        await sleep(min(0.5, remaining))
    raise AssertionError(f"SQL async job {job_id} remained {state} after bounded cleanup")


def _run_with_cleanup_preserving_primary(work, cleanup):
    """Run cleanup without replacing a failure from the operation under test."""
    primary = cleanup_error = None
    result = None
    try:
        result = work()
    except BaseException as exc:
        primary = exc
    try:
        cleanup()
    except BaseException as exc:
        cleanup_error = exc
    if primary is not None:
        if cleanup_error is not None:
            warnings.warn(
                "SQL cleanup failed after the primary failure "
                f"({type(cleanup_error).__name__})",
                RuntimeWarning,
                stacklevel=2,
            )
        raise primary.with_traceback(primary.__traceback__)
    if cleanup_error is not None:
        raise cleanup_error.with_traceback(cleanup_error.__traceback__)
    return result


async def _async_wait_until(predicate, deadline: float, every: float = 0.25) -> bool:
    """Poll an async backend state change without exceeding the caller's deadline."""
    while (remaining := deadline - time.monotonic()) > 0:
        if await predicate():
            return True
        await asyncio.sleep(min(every, remaining))
    return False


async def _run_async_with_cleanup_preserving_primary(work, cleanup):
    """Run async cleanup without replacing a failure from the operation under test."""
    primary = cleanup_error = None
    result = None
    try:
        result = await work()
    except BaseException as exc:
        primary = exc
    try:
        await cleanup()
    except BaseException as exc:
        cleanup_error = exc
    if primary is not None:
        if cleanup_error is not None:
            warnings.warn(
                "SQL cleanup failed after the primary failure "
                f"({type(cleanup_error).__name__})",
                RuntimeWarning,
                stacklevel=2,
            )
        raise primary.with_traceback(primary.__traceback__)
    if cleanup_error is not None:
        raise cleanup_error.with_traceback(cleanup_error.__traceback__)
    return result


def _sql_collector_url(raw, collector_port):
    """Only the standalone API origin may select a credentialed collector on the same loopback host."""
    __tracebackhide__ = True  # pytest must not display a rejected URL containing userinfo
    try:
        base = urlsplit(raw)
        host = base.hostname or ""
        if host != "localhost":
            address = ip_address(host)  # literal only; never resolve a configured hostname
            if not address.is_loopback or "%" in host:
                raise ValueError
            if address.version == 6:
                host = f"[{host}]"
        # Compare the whole input, not just .hostname: reject userinfo, paths,
        # malformed authorities and characters that URL parsers would discard.
        origin = f"{base.scheme}://{host}" + (f":{base.port}" if base.port is not None else "")
        if base.scheme not in {"http", "https"} or base.port == 0 or raw.lower() not in (origin, origin + "/"):
            raise ValueError
    except ValueError:
        raise ValueError("SQL fixture requires an HTTP(S) loopback API origin") from None
    if not re.fullmatch(r"[1-9][0-9]{0,4}", collector_port) or int(collector_port) > 65535:
        raise ValueError("SQL fixture requires a valid collector port")
    return f"{base.scheme}://{host}:{collector_port}/v1/traces"


def _clean_sql_otlp_receipt(body):
    """The released e2e/lib/otlp.ts accepts an empty body or a receipt with no losses or warnings."""
    def invalid_constant(_):  # Python accepts NaN/Infinity by default; JSON.parse does not.
        raise ValueError

    def unique_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError
        return obj

    try:
        text = body.decode("utf-8")
        # String.trim() treats Unicode separators and BOM as whitespace, not arbitrary controls.
        if all(ch in "\t\n\v\f\r\ufeff" or unicodedata.category(ch).startswith("Z") for ch in text):
            return True
        receipt = json.loads(text, object_pairs_hook=unique_object, parse_int=decimal.Decimal,
                             parse_float=decimal.Decimal, parse_constant=invalid_constant)
    except (ValueError, RecursionError, decimal.InvalidOperation):
        return False

    counts = {"rejectedSpans", "rejected_spans"}
    messages = {"errorMessage", "error_message"}
    if not isinstance(receipt, dict) or receipt.keys() - {"partialSuccess", "partial_success"}:
        return False
    for partial in receipt.values():  # both aliases may be present
        if not isinstance(partial, dict) or partial.keys() - (counts | messages):
            return False
        for key, value in partial.items():
            if key in counts:
                zero = isinstance(value, decimal.Decimal) and value.is_zero()
                if not zero and not (isinstance(value, str) and re.fullmatch(r"0+", value)):
                    return False
            elif value != "":
                return False
    return True


def _seed_sql_spans(url, name):
    """Keep the collector exchange out of subsequent project-discovery tracebacks."""
    __tracebackhide__ = True
    trace_id, session_id = uuid.uuid4().hex, str(uuid.uuid4())
    start = time.time_ns() - 1_000_000_000

    def attr(key, value):
        return {"key": key, "value": {"stringValue": value}}

    spans = [
        {"traceId": trace_id, "spanId": uuid.uuid4().hex[:16], "name": f"sql-{role}", "kind": 1,
         "startTimeUnixNano": str(start), "endTimeUnixNano": str(start + 50_000_000), "status": {"code": 1},
         "attributes": [attr("fi.span.kind", "llm"), attr("session.id", session_id)]}
        for role in ("root", "child")
    ]
    spans[1]["parentSpanId"] = spans[0]["spanId"]
    resource = {"attributes": [attr("project_name", name), attr("project_type", "observe"), attr("service.name", name)]}
    payload = {"resourceSpans": [{"resource": resource, "scopeSpans": [{"scope": {"name": "sdk-e2e"}, "spans": spans}]}]}

    with httpx.Client(trust_env=False, follow_redirects=False, timeout=30) as http:
        headers = {"X-Api-Key": os.environ["FI_API_KEY"], "X-Secret-Key": os.environ["FI_SECRET_KEY"]}
        try:
            reply = http.post(url, json=payload, headers=headers)
        except httpx.RequestError:
            reply = None
        if reply is None:  # Don't chain a transport exception into pytest's report.
            pytest.fail("SQL fixture collector request failed", pytrace=False)
        if not reply.is_success:
            pytest.fail(f"SQL fixture collector returned HTTP {reply.status_code}", pytrace=False)
        if not _clean_sql_otlp_receipt(reply.content):
            pytest.fail("SQL fixture collector returned an invalid or partial OTLP receipt", pytrace=False)
    return spans


def _discover_sql_project(client, name):
    def matching_projects():
        try:
            return [p["id"] for p in client.projects.list(name=name)["projects"] if p["name"] == name]
        except fi.FutureAGIError:
            pass  # The SDK error may include a response body; fail outside its exception handler.
        pytest.fail("SQL fixture project lookup failed", pytrace=False)

    assert wait_until(lambda: len(matching_projects()) == 1, timeout=60), "collector project was not created"
    project_id, = matching_projects()
    return project_id


@pytest.fixture
def sql_project(client):
    """Seed ClickHouse via the released standalone collector, as in OBS-E2E-061."""
    __tracebackhide__ = True  # Keep the span payload out of a discovery failure's locals, too.
    url = _sql_collector_url(os.environ["FI_BASE_URL"], os.environ.get("FI_COLLECTOR_OTLP_HTTP_PORT", "24318"))
    name = f"sdk-sql-{uuid.uuid4().hex}"
    spans = _seed_sql_spans(url, name)
    return _discover_sql_project(client, name), name, spans


def test_sql_job_on_synthetic_spans(client, sql_project):
    """Exercise default reuse omission, multiple result pages, and cancellation cleanup."""
    project_id, project_name, spans = sql_project
    assert client.projects.get(project_id).name == project_name
    assert client.sql.get_catalog(project_id=project_id).max_window_days >= 1
    # The ClickHouse list and the SQL scan must see the fixture after async ingestion.
    assert wait_until(lambda: len(client.spans.list(project_id=project_id).table) == len(spans))
    start = datetime.fromtimestamp(int(spans[0]["startTimeUnixNano"]) / 1e9, tz=timezone.utc) - timedelta(minutes=1)
    job = client.sql.run(
        project_id=project_id,
        sql="SELECT name FROM spans ORDER BY name",
        start=start.isoformat(),
        end=datetime.now(timezone.utc).isoformat(),
    )
    assert job.id and job.project_id == project_id
    final = None

    def read_pages():
        nonlocal final
        first = _poll_sql_result(client.sql.get_result, job.id, project_id)
        assert first.state == "succeeded", first.error
        assert first.result.rows and len(first.result.rows) == 1
        assert first.result.has_more is True
        assert first.result.next_offset is not None
        second = client.sql.get_result(
            job.id, project_id=project_id, offset=first.result.next_offset, limit=1
        )
        assert second.state == "succeeded", second.error
        assert second.result.rows and len(second.result.rows) == 1
        assert second.result.has_more is False
        assert {row[0] for row in first.result.rows + second.result.rows} == {f"sql-{role}" for role in ("root", "child")}

    def cleanup():
        nonlocal final
        # Cancelling an already completed job returns its unchanged terminal snapshot.
        final = _cancel_sql_job_bounded(client, job.id, project_id)
        assert final.id == job.id and final.project_id == project_id
        assert final.state == "succeeded"

    _run_with_cleanup_preserving_primary(read_pages, cleanup)

    # A tiny fixture often completes before the cancellation request reaches the API. Do not
    # call that a cancellation proof; the explicit pending path keeps the gate honest.
    active_job = None
    active_job_id = None
    active_state = None

    def active_work():
        nonlocal active_job, active_job_id, active_state
        active_job = client.sql.run(
            project_id=project_id,
            sql="SELECT name FROM spans ORDER BY name",
            start=start.isoformat(),
            end=datetime.now(timezone.utc).isoformat(),
            reuse=False,
            options=fi.RequestOptions(timeout=SQL_TOTAL_TIMEOUT, max_retries=0),
        )
        active_job_id = active_job.id
        active_state = active_job.state
        assert active_job_id and active_job.project_id == project_id
        if active_state in TERMINAL_SQL_STATES:
            pytest.skip(f"pending active SQL cancellation: fixture job was already {active_state}")
        cancelled = client.sql.cancel(
            active_job_id,
            project_id=project_id,
            options=fi.RequestOptions(timeout=SQL_CLEANUP_TIMEOUT, max_retries=0),
        )
        active_state = cancelled.state
        if active_state != "cancelled":
            pytest.skip(f"pending active SQL cancellation: job reached {active_state} before cancel")
        assert cancelled.id == active_job_id and cancelled.project_id == project_id

    def active_cleanup():
        nonlocal active_state
        if active_state in TERMINAL_SQL_STATES:
            return
        if not active_job_id:
            raise AssertionError("owned active SQL job did not return an id")
        final = _cancel_sql_job_bounded(client, active_job_id, project_id)
        active_state = final.state
        assert active_state in TERMINAL_SQL_STATES

    _run_with_cleanup_preserving_primary(active_work, active_cleanup)


def test_sql_job_async_on_synthetic_spans(sql_project):
    """Exercise the real AsyncClient against the same owned fixture used by the sync path."""
    project_id, _, spans = sql_project

    async def run():
        deadline = time.monotonic() + SQL_TOTAL_TIMEOUT
        async with fi.AsyncClient(
            api_key=os.environ["FI_API_KEY"],
            secret_key=os.environ["FI_SECRET_KEY"],
            base_url=os.environ["FI_BASE_URL"],
            strict_responses=True,
        ) as client:
            job = None
            known_state = None

            async def work():
                nonlocal job, known_state
                async def spans_ready():
                    page = await client.spans.list(
                        project_id=project_id,
                        options=_sql_request_options(deadline),
                    )
                    return len(page.table) == len(spans)

                assert await _async_wait_until(spans_ready, deadline), "async fixture spans were not indexed"
                catalog = await client.sql.get_catalog(
                    project_id=project_id,
                    options=_sql_request_options(deadline),
                )
                assert catalog.max_window_days >= 1
                start = datetime.fromtimestamp(
                    int(spans[0]["startTimeUnixNano"]) / 1e9, tz=timezone.utc
                ) - timedelta(minutes=1)
                job = await client.sql.run(
                    project_id=project_id,
                    sql="SELECT count() AS n FROM spans",
                    start=start.isoformat(),
                    end=datetime.now(timezone.utc).isoformat(),
                    options=_sql_request_options(deadline),
                )
                known_state = job.state
                assert job.id and job.project_id == project_id
                page = await _poll_sql_result_async(
                    client, job.id, project_id, deadline=deadline
                )
                known_state = page.state
                assert page.state == "succeeded", page.error
                assert page.result.rows == [[len(spans)]]

            async def cleanup():
                if job is None:
                    return
                if not job.id:
                    raise AssertionError("owned async SQL job did not return an id")
                final = await _cancel_sql_job_bounded_async(
                    client, job.id, project_id
                )
                assert final.id == job.id and final.project_id == project_id
                if known_state == "succeeded":
                    assert final.state == "succeeded"

            await _run_async_with_cleanup_preserving_primary(work, cleanup)

    asyncio.run(run())


def test_context(client):
    me = client.account.whoami()
    assert me.email
    workspaces = client.workspaces.list()
    assert workspaces.workspaces
    assert client.workspaces.get(workspaces.workspaces[0].id).workspaces


def test_datasets_full_lifecycle(client, dataset, code_template):
    ds, (question, answer) = dataset
    assert client.datasets.columns.add_static(ds.dataset_id, new_column_name="notes", column_type="text")
    assert ds.dataset_id in [d.id for d in client.datasets.list(search_text=ds.dataset_name)]
    table = client.datasets.get(ds.dataset_id)
    assert len(table.table) == 10
    row = table.table[0].row_id

    assert client.datasets.columns.rename(ds.dataset_id, answer.id, new_column_name="expected")
    assert client.datasets.cells.update(ds.dataset_id, row_id=row, column_id=answer.id, new_value="changed")

    client.datasets.evals.add(ds.dataset_id, name="code_check", template_id=code_template.id, config={"mapping": {"input": "question"}}, run=False)
    evals = client.datasets.evals.list(ds.dataset_id, eval_type="user").evals
    assert [e["name"] for e in evals] == ["code_check"]
    assert client.datasets.evals.run(ds.dataset_id, user_eval_ids=[evals[0]["id"]])

    prompt_config = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "{{question}}"}]}
    assert client.datasets.prompts.add(dataset_id=ds.dataset_id, name="answer_llm", config=prompt_config)
    stats = client.datasets.prompts.stats(ds.dataset_id)
    assert [p.name for p in stats.prompts] == ["answer_llm"]
    column = next(c for c in client.datasets.get(ds.dataset_id).column_config if c.name == "answer_llm")
    assert client.datasets.prompts.update(dataset_id=ds.dataset_id, column_id=column.id, name="answer_llm2", config=prompt_config)
    # Queues an LLM call; succeeds whether or not a provider key is configured.
    allow(lambda: client.datasets.prompts.run(run_prompt_ids=[stats.prompts[0].id], selected_all_rows=True), 400)

    assert ds.dataset_id in [d.dataset_id for d in client.datasets.list_names().datasets]
    client.datasets.evals.stats(ds.dataset_id)


def test_datasets_from_file_and_huggingface(client):
    csv = ("qa.csv", b"question,answer\n1+1?,2\n2+2?,4\n")
    started = client.datasets.create_from_file(file=csv, new_dataset_name=_name("csv"), model_type="GenerativeLLM")
    try:
        assert started.dataset_id
        # Rows are loaded by a background worker; the table exists right away.
        assert client.datasets.get(started.dataset_id).column_config is not None
    finally:
        allow(lambda: client.datasets.delete(dataset_ids=[started.dataset_id]), 400, 404)
    # Needs outbound access to huggingface.co; a self-hosted install may not have it.
    hf = allow(lambda: client.datasets.create_from_huggingface(
        name=_name("hf"), huggingface_dataset_name="rajpurkar/squad", huggingface_dataset_split="validation", num_rows=5), 400, 500, 502, 503)
    if hf:
        allow(lambda: client.datasets.delete(dataset_ids=[hf.dataset_id]), 400, 404)


def test_eval_templates_and_groups(client, code_template):
    page = client.evals.templates.list(page_size=5, owner_filter="system")
    assert page.items and page.total
    detail = client.evals.templates.get(code_template.id)
    assert detail.id == code_template.id
    assert client.evals.templates.update(code_template.id, description="updated by sdk test").updated
    assert client.evals.templates.get(code_template.id).description == "updated by sdk test"

    groups = client.evals.groups.list()
    assert "data" in groups
    group_id = groups["data"][0]["id"] if groups["data"] else str(uuid.uuid4())
    allow(lambda: client.evals.groups.get(group_id), 400, 404)
    # Runs the template for real; needs a model provider on the backend for most templates.
    allow(lambda: client.evals.test(name=code_template.name, output_type="Pass/Fail", template_id=code_template.id, template_type="Futureagi",
                                    config={"mapping": {"input": "input"}}, mapping={"input": "hello"}), 400)


def test_prompts_lifecycle(client, prompt):
    assert client.prompts.get(prompt.id).name == prompt.name
    assert client.prompts.update(prompt.id, description="updated").description == "updated"
    assert [p.id for p in client.prompts.list(search=prompt.name)] == [prompt.id]
    assert client.prompts.versions.list(prompt.id).to_list()[0]["template_version"] == "v1"
    config = [{"messages": [{"role": "user", "content": [{"type": "text", "text": "Say hi"}]}], "configuration": {"model": "gpt-4o-mini"}}]
    receipt = client.prompts.run(prompt.id, version="v1", is_run="prompt", prompt_config=config)
    assert receipt.template_id == prompt.id
    assert client.prompts.run_status(prompt.id, template_version="v1").status


PROMPT_CONFIG = [{"messages": [{"role": "user", "content": [{"type": "text", "text": "Say hi to {{name}}"}]}],
                  "configuration": {"model": "gpt-4o-mini", "temperature": 0.5, "max_tokens": 64}, "placeholders": []}]


def test_prompt_drafts_commits_and_labels(client):
    """The fi.prompt module's flow: draft -> commit -> label -> fetch by name/label."""
    name = _name("draft")
    template = client.prompts.create_draft(name=name, prompt_config=PROMPT_CONFIG, variable_names={"name": "world"}, placeholders={})
    try:
        assert template.id and template.name == name
        committed = client.prompts.commit(template.id, version_name="v1", message="initial", set_default=True)
        assert "v1" in committed  # the server answers with a message string
        client.prompts.add_draft(template.id, new_prompts=[{"prompt_config": PROMPT_CONFIG, "variable_names": {"name": "world"}, "evaluation_configs": [], "metadata": {}, "placeholders": {}}])
        versions = client.prompts.versions.list(template.id).to_list()
        assert len(versions) >= 2
        v1 = next(v for v in versions if v["template_version"] == "v1")

        by_name = client.prompts.get_by_name(name=name)
        assert by_name["id"] == template.id
        client.prompts.history(template_id=template.id).first_page()

        label_name = _name("lbl")
        label = client.prompts.labels.create(name=label_name, type="custom")
        try:
            assert label.id in [lbl.id for lbl in client.prompts.labels.list()]
            client.prompts.labels.assign(template.id, label.id, version="v1")
            assert client.prompts.labels.for_template(template_id=template.id)
            assert client.prompts.labels.get_template(name=name, label=label_name)["id"] == template.id
            client.prompts.labels.set_default(template_name=name, version="v1")
            client.prompts.labels.remove(label_id=label.id, version_id=v1["id"])
        finally:
            allow(lambda: client.request("DELETE", f"/model-hub/prompt-labels/{label.id}/"), 400, 404)  # not in the catalog

        # Both call an LLM on the backend, which a self-hosted install may have no provider for.
        allow(lambda: client.prompts.generate(statement="Summarise a support ticket in one line."), 400, 402, 500, 503)
        allow(lambda: client.prompts.improve(existing_prompt="Summarise this.", improvement_requirements="Be specific."), 400, 402, 500, 503)
    finally:
        client.prompts.delete(template.id)
    with pytest.raises((fi.NotFoundError, fi.BadRequestError)):
        client.prompts.get(template.id)


def test_observability(client, project, code_template):
    project_id, spans, span_ids = project
    assert client.projects.get(project_id).id == project_id
    # Lists are served from ClickHouse, which fills asynchronously after ingestion.
    traces = client.traces.list(project_id=project_id)
    spans_page = client.spans.list(project_id=project_id)
    sessions = client.sessions.list(project_id=project_id)
    assert traces.metadata is not None and spans_page.metadata is not None and sessions.metadata is not None
    trace_id = str(uuid.UUID(spans[0]["trace_id"]))
    allow(lambda: client.traces.get(trace_id, project_id=project_id), 400, 404)
    allow(lambda: client.spans.get(span_ids[0], project_id=project_id), 400, 404)
    allow(lambda: client.sessions.get(str(uuid.uuid4())), 400, 404)
    assert client.traces.error_analysis(trace_id).analysis_exists is False

    props = client.traces.properties.list(workflow="observability")
    assert props.metrics

    config = client.evals.configs.create(eval_template=code_template.id, project=project_id, name=_name("cfg"), mapping={"input": "input"})
    assert config.id in [c.id for c in client.evals.configs.list()]
    task = client.evals.tasks.create(project=project_id, name=_name("task"), sampling_rate=100, run_type="historical", evals=[config.id], spans_limit=10)
    assert [row.id for row in client.evals.tasks.list(project_id=project_id).table] == [task.id]
    assert client.evals.tasks.get(task.id).project == project_id
    # A background worker moves the task from 'pending' to 'running', and only a running task can
    # be paused; after that its status keeps moving, so the later transitions may be refused.
    paused = eventually(lambda: client.evals.tasks.pause(eval_task_id=task.id), 400)
    assert paused is None or paused.message
    allow(lambda: client.evals.tasks.resume(eval_task_id=task.id), 400)
    allow(lambda: client.evals.tasks.pause(eval_task_id=task.id), 400)  # updates need a paused task
    allow(lambda: client.evals.tasks.update(eval_task_id=task.id, edit_type="fresh_run", name="renamed"), 400)

    assert client.alerts.rules.list().column_config
    client.alerts.logs.list().first_page()
    allow(lambda: client.error_clusters.list(), 402)  # plan-gated
    allow(lambda: client.error_clusters.get(str(uuid.uuid4())), 400, 402, 404)
    # Added in backend v1.58.0 (MCP tools get_error_cluster_overview / list_error_cluster_traces).
    allow(lambda: client.error_clusters.overview(str(uuid.uuid4()), rep_limit=1), 400, 402, 404)
    allow(lambda: client.error_clusters.list_traces(str(uuid.uuid4()), limit=5), 400, 402, 404)


def test_annotation_labels(client, text_label, project):
    assert client.annotations.labels.get(text_label.id).name == text_label.name
    assert text_label.id in [lbl.id for lbl in client.annotations.labels.list(search=text_label.name)]
    # Annotates spans by id; spans are visible to this endpoint once ClickHouse has indexed them.
    _, _, span_ids = project
    records = [{"observation_span_id": span_ids[0], "annotations": [{"annotation_label_id": text_label.id, "value": "fine"}], "notes": [{"text": "sdk"}]}]
    allow(lambda: client.annotations.bulk_create(records=records), 400, 404)


def test_annotation_queue_workflow(client, dataset, text_label):
    ds, _ = dataset
    rows = [r.row_id for r in client.datasets.get(ds.dataset_id).table[:3]]
    me = client.account.whoami()
    queue = client.annotation_queues.create(name=_name("queue"), label_ids=[text_label.id], extra_body={"dataset": ds.dataset_id})
    exported_dataset = None
    try:
        assert client.annotation_queues.update(queue.id, description="updated").description == "updated"
        added = client.annotation_queues.items.add(queue.id, items=[{"source_type": "dataset_row", "source_id": r} for r in rows])
        assert added.added == 3
        assert client.annotation_queues.update_status(queue.id, status="active").status == "active"

        assert [q.id for q in client.annotation_queues.list(search=queue.name)] == [queue.id]
        assert client.annotation_queues.get(queue.id).status == "active"
        items = client.annotation_queues.items.list(queue.id).to_list()
        assert len(items) == 3
        first, second, third = (item.id for item in items)

        allow(lambda: client.annotation_queues.items.assign(queue.id, item_ids=[first, second], user_ids=[me.id]), 400)
        detail = client.annotation_queues.items.annotate_detail(queue.id, first)
        assert detail.item["id"] == first
        assert client.annotation_queues.items.submit(queue.id, first, annotations=[{"label_id": text_label.id, "value": "looks right"}]).submitted == 1
        assert client.annotation_queues.items.list_annotations(queue.id, first)
        assert client.annotation_queues.items.complete(queue.id, first).completed_item_id == first
        client.annotation_queues.items.skip(queue.id, second)
        allow(lambda: client.annotation_queues.items.import_annotations(queue.id, third, annotations=[{"label_id": text_label.id, "value": "imported"}]), 400)
        assert client.annotation_queues.items.remove(queue.id, item_ids=[third]).removed == 1

        progress = client.annotation_queues.progress(queue.id)
        assert progress.total == 2 and progress.completed == 1
        client.annotation_queues.analytics(queue.id)
        client.annotation_queues.agreement(queue.id)
        assert isinstance(client.annotation_queues.export(queue.id), list)
        exported = client.annotation_queues.export_to_dataset(queue.id, dataset_name=_name("export"))
        exported_dataset = exported.dataset_id

        extra = client.annotations.labels.create(name=_name("extra"), type="text", settings={"placeholder": "x", "max_length": 50, "min_length": 0})
        try:
            assert client.annotation_queues.add_label(queue.id, label_id=extra.id).created
            assert client.annotation_queues.remove_label(queue.id, label_id=extra.id).removed
        finally:
            allow(lambda: client.annotations.labels.delete(extra.id), 400, 404)

        # Scores: the unified annotation store behind queues and span annotations.
        score = client.scores.create(source_type="dataset_row", source_id=rows[1], label_id=text_label.id, value="direct")
        assert score.label_id == text_label.id and score.value == "direct"  # any JSON value, a string here
        bulk = client.scores.create_bulk(source_type="dataset_row", source_id=rows[1], scores=[{"label_id": text_label.id, "value": "bulk"}])
        assert bulk.scores and not bulk.errors
        assert len(client.scores.list_for_source(source_type="dataset_row", source_id=rows[1])) >= 1
    finally:
        allow(lambda: client.annotation_queues.delete(queue.id), 400, 404)
        if exported_dataset:
            allow(lambda: client.datasets.delete(dataset_ids=[exported_dataset]), 400, 404)


def test_experiments_and_optimizations(client, dataset, code_template, prompt):
    ds, (question, _) = dataset
    client.prompts.get(prompt.id)  # materializes the v1 draft
    client.prompts.commit(prompt.id, version_name="v1", message="init", set_default=True)
    version = client.prompts.versions.list(prompt.id).to_list()[0]["id"]

    message = client.experiments.create(
        name=_name("exp"), dataset_id=ds.dataset_id, column_id=question.id,
        prompt_config=[{"name": "p1", "prompt_id": prompt.id, "prompt_version": version, "model": "gpt-4o-mini", "messages": [{"role": "user", "content": "{{question}}"}]}],
        user_eval_metrics=[{"template_id": code_template.id, "name": "code_check", "config": {"mapping": {"input": "question"}}}],
    )
    if isinstance(message, dict):
        created_id = message.get("experiment_id") or message.get("id")
        assert created_id, message
    elif isinstance(message, str):
        assert "experiment_id=" in message
        created_id = None
    else:
        created_id = message.experiment_id
        assert created_id, message
    experiments = client.experiments.list(dataset_id=ds.dataset_id).to_list()
    assert len(experiments) == 1
    if created_id is not None:
        assert experiments[0].id == created_id
    assert client.experiments.get(experiments[0].id).dataset_id == ds.dataset_id

    try:
        run = client.optimizations.create(name=_name("opt"), column_id=question.id, optimizer_algorithm="random_search")
    except fi.APIError as exc:
        # A self-hosted server without a license refuses the start and writes no run; reading stays available.
        _assert_license_missing(exc)
        refused_with(lambda: client.optimizations.get(str(uuid.uuid4())), 404, detail="Not found.")
        assert client.optimizations.list(dataset_id=ds.dataset_id).to_list() == []
    else:
        assert client.optimizations.get(run.id).optimiser_name == run.name
        assert run.id in [r["id"] for r in client.optimizations.list()]


def test_agents_and_simulation(client, request):
    agent = client.agents.create(agent_name=_name("agent"), agent_type="text", commit_message="v1", provider="custom", model="gpt-4o-mini")
    agent_id = agent.agent.id
    assert client.agents.get(agent_id).agent_name == agent.agent.agent_name
    assert client.agents.update(agent_id, description="updated").agent.description == "updated"
    assert client.agents.versions.create(agent_id, commit_message="v2").version.version_number == 2
    assert agent_id in [a.id for a in client.agents.list(search=agent.agent.agent_name)]
    versions = client.agents.versions.list(agent_id).to_list()
    assert sorted(v["version_number"] for v in versions) == [1, 2]
    assert client.agents.versions.get(agent_id, versions[0]["id"])["id"] == versions[0]["id"]
    # A version made from settings has no stored agent document.
    allow(lambda: client.agents.versions.get_definition(agent_id, versions[0]["id"]), 404)
    assert client.agents.runs.list(agent_id).results == []
    # The version engine's reads and writes. A settings-made agent has no reading or check, and an
    # unknown upload is refused before any sandbox starts, so the writes end in a typed refusal.
    refused = (400, 403, 404, 409, 422, 501, 503)
    version_id, unknown = versions[0]["id"], str(uuid.uuid4())
    allow(lambda: client.agents.build_preflight(agent_id), *refused)
    allow(lambda: client.agents.versions.values(agent_id, version_id), *refused)
    allow(lambda: client.agents.confirm_found_check(agent_id), *refused)
    allow(lambda: client.agents.versions.retry(agent_id, version_id), *refused)
    allow(lambda: client.agents.versions.set_production(agent_id, unknown), *refused)
    allow(lambda: client.agents.versions.discard(agent_id, unknown), *refused)
    allow(lambda: client.agents.versions.change(unknown, kind="manual", prompt="You are a support agent."), *refused)
    allow(lambda: client.agents.scans.get(unknown), *refused)
    allow(lambda: client.agents.scans.create(kind="archive", archive_artifact_id=unknown), *refused)
    allow(lambda: client.agents.connect(kind="archive", name=_name("connect"), archive_artifact_id=unknown), *refused)
    # Connect lookups and a version's code and compatibility reads. A settings-made agent has no
    # stored code, so the code reads end in a typed refusal; they write nothing.
    for call in (
        lambda: client.agents.connect_availability(),
        lambda: client.agents.find_connected(connector="vapi", assistant_id="sdk-live"),
        lambda: client.agents.versions.compatibility(agent_id, version_id, environment_id=unknown),
        lambda: client.agents.versions.code.tree(agent_id, version_id),
        lambda: client.agents.versions.code.file(agent_id, version_id, path="main.py"),
        lambda: client.agents.versions.code.changes(agent_id, version_id),
        lambda: client.agents.versions.code.compare(agent_id, version_id),
        lambda: client.agents.versions.code.patches(agent_id, version_id, path=["main.py"]),
        # Archiving an unknown agent and reading sources through an unknown connection are
        # refused; listing the workspace's connections only reads.
        lambda: client.agents.archive(unknown),
        lambda: client.integrations.connections.list(platform="github"),
        lambda: client.integrations.connections.repositories.list(unknown),
        lambda: client.integrations.connections.repositories.branches(unknown, unknown),
    ):
        allow(call, *refused)

    ds = client.datasets.create(new_dataset_name=_name("scenario-src"))
    request.addfinalizer(lambda: allow(lambda: client.datasets.delete(dataset_ids=[ds.dataset_id]), 400, 404))
    request.addfinalizer(lambda: allow(lambda: client.request("DELETE", f"/simulate/agent-definitions/{agent_id}/delete/"), 400, 404))
    client.datasets.columns.add(ds.dataset_id, new_columns_data=[{"name": "situation", "data_type": "text"}])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", fi.BetaWarning)
        client.datasets.rows.add(ds.dataset_id, rows=[{"cells": [{"column_name": "situation", "value": f"Refund request #{i}"}]} for i in range(10)])
    client.simulation.scenarios.create(name=_name("scenario"), kind="dataset", dataset_id=ds.dataset_id, agent_definition_id=agent_id, source_type="agent_definition")
    scenarios = client.simulation.scenarios.list(agent_definition_id=agent_id).to_list()
    assert len(scenarios) == 1
    assert client.simulation.scenarios.get(scenarios[0].id).id == scenarios[0].id
    assert client.simulation.scenarios.update(scenarios[0].id, description="updated").scenario.description == "updated"

    test = client.simulation.tests.create(name=_name("simtest"), agent_definition_id=agent_id, scenario_ids=[scenarios[0].id])
    assert client.simulation.tests.get(test.id).name == test.name
    assert test.id in [t.id for t in client.simulation.tests.list(search=test.name)]
    # Runs only once scenario generation (a background job) has finished.
    execution = allow(lambda: client.simulation.tests.run(test.id), 400)
    execution_id = execution.execution_id if execution else str(uuid.uuid4())
    client.simulation.executions.list().first_page()
    # Backend bug: an unknown execution id returns 500 instead of 404.
    allow(lambda: client.simulation.executions.get(execution_id).first_page(), 404, 500)
    allow(lambda: client.simulation.executions.analytics(execution_id), 404, 500)
    executions = client.simulation.tests.list_executions(test.id).to_list()
    assert not execution or execution.execution_id in [e.id for e in executions]
    # Empty lists are refused before anything is created (no judge credits).
    allow(lambda: client.simulation.tests.add_eval_configs(test.id, evaluations_config=[]), 400)
    allow(lambda: client.simulation.executions.list_calls(execution_id).first_page(), 404)
    # Debug failures (MCP get_debug_failures / run_debug_failures). Product 2aa9ca3,
    # simulate/views/debug_analysis.py: a run never analysed reads not_requested. Start answers
    # 202 (pending while its jobs wait for the Error Feed worker, which a standalone stack does not
    # run) only for a finished run with at least 15 connected calls and a failing call; any other
    # run is refused with 409 and one of the eligibility codes in
    # tracer/services/simulation_investigation.py:159-189. An unknown run is a 404 in the product's
    # error envelope {status: false, ...}, where a missing route would get Django's 404 page.
    insights = client.simulation.executions.insights
    if execution:
        state = insights.get(execution_id)
        assert (state.test_execution_id, state.status) == (execution_id, "not_requested")
        try:
            started = insights.start(execution_id)
        except fi.ConflictError as conflict:
            assert conflict.code in DEBUG_FAILURES_INELIGIBLE, conflict.body
            print(f"run_debug_failures refused: {conflict.code}")
        else:
            assert started.status == "pending" and insights.get(execution_id).status == "pending"
            print("run_debug_failures accepted: pending")
    else:
        refused_with(lambda: insights.get(execution_id), 404, status=False)
        refused_with(lambda: insights.start(execution_id), 404, status=False)
    allow(lambda: client.simulation.executions.rerun_calls(execution_id, rerun_type="eval_only", call_execution_ids=[str(uuid.uuid4())]), 400, 404)
    allow(lambda: client.simulation.calls.get(str(uuid.uuid4())), 404)


def test_simulation_personas(client, request):
    """Workspace personas: the whole write path, cleaned up through client.request (the SDK
    deliberately exposes no delete)."""
    name = _name("persona")
    persona = client.simulation.personas.create(name=name, description="A patient caller")
    request.addfinalizer(lambda: allow(lambda: client.request("DELETE", f"/simulate/api/personas/{persona.id}/"), 404))
    assert persona.persona_type == "workspace"
    assert client.simulation.personas.get(persona.id).name == name
    assert client.simulation.personas.update(persona.id, name=name, description="updated").description == "updated"
    copy = client.simulation.personas.duplicate(persona.id, name=f"{name}-copy")
    request.addfinalizer(lambda: allow(lambda: client.request("DELETE", f"/simulate/api/personas/{copy.id}/"), 404))
    assert copy.id != persona.id and copy.description == "updated"
    assert {name, f"{name}-copy"} <= {p["name"] for p in client.simulation.personas.list(search=name)}


def test_simulation_environments_and_jobs(client):
    """The environment-era surface (the CLI's `fi sim`). Building an environment runs a builder
    agent and spends credits, so a fresh stack has none: every per-environment call is made
    against an id that does not exist, which still proves the route, the method, the body and
    the typed error. Builder writes get invalid bodies that the server refuses before creating
    anything."""
    assert isinstance(client.simulation.environments.list().first_page().items, list)
    env, other = str(uuid.uuid4()), str(uuid.uuid4())
    environments = client.simulation.environments
    for call in (
        lambda: environments.get(env),
        lambda: environments.rename(env, name="renamed"),
        lambda: environments.secrets.compare(env, values={}),
        lambda: environments.run_plan(env),
        lambda: environments.run(env, scenario_ids=["1"]),
        lambda: environments.versions.list(env),
        lambda: environments.versions.suite_members(env, other),
        lambda: environments.versions.create_agent(env, prompt="You are a support agent."),
        lambda: environments.versions.retry_agent(env, other),
        lambda: environments.versions.set_default(env, "agent", other, expected_default_id=None),
        lambda: environments.versions.diff(env, "agent", other),
        lambda: environments.drafts.list(env),
        lambda: environments.drafts.save(env, drafts=[{"piece": "suite", "expected_parent_id": None}], idempotency_key="sdk-live"),
        lambda: environments.nudges.list(env),
        lambda: environments.nudges.answer(env, other, answer="no"),
        lambda: environments.nudges.stop(env, other),
        lambda: environments.evaluations.available(env),
        lambda: environments.evaluations.add(env, name="task_completion"),
        lambda: environments.evaluations.update(env, other, model="turing_large"),
        lambda: environments.evaluations.set_tool_call(env, enable_tool_evaluation=True),
        lambda: environments.runs.add_evaluation(env, other, name="task_completion"),
        lambda: environments.runs.regrade(env, other, eval_config_ids=[other]),
    ):
        with pytest.raises(fi.NotFoundError):
            call()

    jobs = client.simulation.jobs
    # Bytes that are not an archive are refused before storage or job creation.
    refused_with(lambda: jobs.upload_bundle(file=("invalid.tgz", b"not-an-archive")),
                 422, error="bundle_archive_invalid")
    for call in (
        lambda: jobs.get(env),
        lambda: jobs.send_message(env, content="Docker", client_request_id="sdk-live"),
        lambda: jobs.adjust(env, instruction="Add a refund scenario."),
        lambda: jobs.extend(env, count=1),
        lambda: jobs.cancel(env),
        lambda: jobs.scenarios.list(env),
    ):
        with pytest.raises(fi.NotFoundError):
            call()
    for call in (
        lambda: jobs.create(agent={}, artifacts={}),  # connector and level are required
        lambda: jobs.preflight(agent={}, artifacts={}),
        lambda: jobs.set_secret_values(environment_id=env, environment_values={}),
        lambda: jobs.scenarios.amend(env, changes=[]),
    ):
        with pytest.raises(fi.BadRequestError):
            call()
    # Actors, scenario checks and lifecycle, readiness and a trial's workers, against ids that do not exist. A backend
    # release without these routes answers 404 too, which still proves the method, path and body the SDK sends.
    refused = (400, 404, 405, 409, 422)
    for call in (
        lambda: environments.actors.list(env),
        lambda: environments.actors.get(env, "caller"),
        lambda: environments.actors.validate(env, op="delete", actor_id="caller"),
        lambda: environments.actors.create(env, actor={"name": "Dispatcher"}, new_id="dispatcher"),
        lambda: environments.actors.update(env, "caller", changes={"goal": "Book a ride"}),
        lambda: environments.actors.delete(env, "caller", expected_revision=1),
        lambda: environments.actors.set_limits(env, limits={"per_scenario": 2}, expected_revision=1),
        lambda: environments.actors.accept_unresolved(env, policy="keep", expected_revision=1),
        lambda: environments.versions.source_changes(env, other),
        lambda: environments.scenarios.validate(env, keys=["refund-flow"]),
        lambda: environments.scenarios.validation_status(env, job_id=other),
        lambda: environments.scenarios.running_validation(env),
        lambda: environments.scenarios.archive(env, "refund-flow", reason="duplicate"),
        lambda: environments.scenarios.restore(env, "refund-flow"),
        lambda: environments.scenarios.records(env, "refund-flow", table="bookings"),
        lambda: environments.scenarios.revisions(env, "refund-flow"),
        lambda: environments.drafts.review(env),
        lambda: environments.drafts.validate(env, expected_revisions={"environment": 0}, expected_review_digest="sdk-live"),
        lambda: environments.readiness.get(env),
        lambda: environments.readiness.get_for_scenarios(env, scenario_ids=["refund-flow"]),
        lambda: environments.readiness.cases(env, bucket="blocked"),
        lambda: environments.readiness.recheck(env),
        lambda: environments.readiness.history(env),
        lambda: client.simulation.calls.workers(other),
        lambda: environments.set_agent_policy(env, policy="pinned", version_id=other),
        lambda: environments.compare_runs(env, runs=f"{other},{env}"),
        lambda: environments.drafts.decide(env, expected_revisions={"suite": 0}, decisions=[{"remaining": True, "decision": "rejected"}]),
        lambda: environments.drafts.discard(env, "suite"),
        lambda: environments.versions.discard_agent(env, other),
        lambda: environments.versions.lock_preview(env),
        lambda: environments.versions.lock(env, environment_version_id=other, suite_version_id=other),
        lambda: environments.versions.unlock(env, locked_version_id=other),
        lambda: environments.scenarios.starting_records(env, "refund-flow"),
        lambda: environments.scenarios.rework_starting_record(env, "refund-flow", path=["customer"], table="customers", key="c-1"),
        lambda: environments.scenario_tags.list(env),
        lambda: environments.scenario_tags.change(env, scenario_keys=["refund-flow"], add=["smoke"]),
        lambda: environments.scenario_tags.set(env, "refund-flow", tags=["smoke"]),
        lambda: environments.design_review.get(env),
        lambda: environments.design_review.edit(env, op="remove", kind="tool", item_id="t-1"),
        lambda: environments.design_review.undo_edit(env, other),
        lambda: environments.design_review.impact(env, kind="tool", item_id="t-1"),
        lambda: environments.design_review.approve(env, revision="0" * 64),
        lambda: environments.design_review.retry_sources(env),
        lambda: environments.design_review.remove_source(env, key="file-1"),
        lambda: environments.design_review.discard(env),
        lambda: environments.scratch_design.get(env),
        lambda: environments.scratch_design.edit(env, op="remove", section="tools", index=0),
        lambda: environments.scratch_design.undo_edit(env, other),
        lambda: environments.scratch_design.impact(env, section="tools", index=0),
        lambda: environments.scratch_design.approve(env, revision="0" * 64),
        lambda: environments.retry_build(env),
        lambda: jobs.scenarios.coverage(env),
        lambda: client.simulation.executions.run_analytics(other),
        lambda: client.simulation.executions.reliability(other),
        lambda: client.simulation.executions.trial_routes(other, scenario_key="refund-flow"),
    ):
        allow(call, *refused)
    allow(lambda: client.simulation.executions.call_traces(other, call_execution_id=env), 404, 503)
    staged = jobs.upload_sources(files=[("agent/main.py", b"print('hi')\n"), ("README.md", b"# agent\n")], paths=["agent/main.py", "README.md"], name=_name("source"))
    assert staged.source_id and staged.file_count == 2  # both repeated form fields arrived
    # Any credential file is accepted under an agent's own name; SIMULATOR_ names stay reserved
    # for platform-managed credentials.
    with pytest.raises(fi.APIError) as refused:
        jobs.upload_secret_file(file=("creds.json", b"{}"), environment_name="SIMULATOR_RESERVED")
    assert refused.value.status_code in (400, 422)


def _assert_license_missing(error: fi.APIError) -> None:
    assert error.status_code == 402, (error.status_code, error.body)
    assert isinstance(error.body, dict), error.body
    assert error.body.get("code") == "LICENSE_MISSING", error.body
    assert error.body.get("type") == "entitlement_error", error.body


def _refused_epoch(fn, http_status: int, **body) -> fi.APIError:
    """Assert the Epoch view's refusal, or 402 LICENSE_MISSING when fix_my_agent is oss_locked on unlicensed OSS."""
    with pytest.raises(fi.APIError) as caught:
        fn()
    error = caught.value
    if error.status_code == 402 and isinstance(error.body, dict) and error.body.get("code") == "LICENSE_MISSING":
        _assert_license_missing(error)
        return error
    assert error.status_code == http_status, (error.status_code, error.body)
    assert isinstance(error.body, dict), error.body
    assert {key: error.body.get(key) for key in body} == body, error.body
    return error


def test_evidence_imports_and_epochs(client):
    """Evidence imports and Epoch (the product's MCP group `epoch`), against the views of product
    2dcb8dc. A fresh standalone stack has no built environment: the product builds one only through a
    builder build, which needs the simulation runner and a sandbox that the stack does not start
    (product e2e/lib/environment-seed.ts seeds one through internal services instead). So it has no
    environment run to launch an Epoch from, and no Epoch or candidate either. Every call names
    ids that do not exist and asserts the refusal body of the view that answers it. (Listing,
    creating, reading and discarding an evidence import, and listing Epochs, succeed on a real
    environment in test_evidence_imports_live below.)

    - evidence imports: HarnessEnvironmentViewSet._not_found, 404 {"detail": "Environment not
      found"} (simulate/views/harness_environment.py:329-333; create 921, list 985, get 1005,
      discard 1022, draft 1048 and add 1084, the last two after require_versioning, which the
      standalone overlay enables with HARNESS_VERSIONING_ENABLED);
    - Epochs and candidates: agent_fix._not_found, 404 {"error": "not_found", "message": "Not
      found"} (simulate/views/agent_fix.py:96-99, HostedHarnessError.as_dict in
      simulate/services/hosted_harness.py:115-121; list 154, launch_options 183, launch 202,
      get 226, retry 239, stop 254, make_default 283, open_pull_request 306, patch 332). These
      views first check the fix_my_agent entitlement (AgentFixRunViewSet.initial, 112-116; a
      denial is a 402 entitlement_error with code LICENSE_MISSING on unlicensed OSS installs
      once fix_my_agent is oss_locked);
    The operations that succeed on seeded state (launch_options, launch, get, stop, retry, the
    candidate's patch and make_default, a coding agent's brief and attempt verdict, and the
    evidence draft and add) are called in test_epochs_live instead, which asserts these same
    refusals in pinned and latest mode, where nothing is seeded.

    Request bodies are valid, so the serializer passes and the view itself refuses."""
    run, candidate = (str(uuid.uuid4()) for _ in range(2))
    epochs = client.simulation.epochs
    _refused_epoch(lambda: epochs.candidates.open_pull_request(run, candidate), 404, error="not_found", message="Not found")
    # Shipping a candidate its checks refused is a person's decision, made in Future AGI: an
    # override_reason sent with an API key is refused before the candidate is looked up
    # (AgentFixRunViewSet._override_reason, simulate/views/agent_fix.py:403-414 at 2aa9ca3).
    for call in (
        lambda: epochs.candidates.make_default(run, candidate, override_reason="sdk live test"),
        lambda: epochs.candidates.open_pull_request(run, candidate, override_reason="sdk live test"),
    ):
        _refused_epoch(call, 403, error="fix_override_needs_person")
    # A coding agent's attempt as its changes (submit_changes, POST coding-agent-attempts/changes/,
    # new in product 9e6e5a02), refusal-only in every mode (epoch-live-coverage.yaml, bucket b).
    # Its multipart sibling submit_attempt (simulate/views/agent_fix.py:282-319, read at product dev
    # 1f6d3c3c with one local commit on top) looks the source run up first and answers an unknown
    # one with _not_found; if submit_changes is gated like its siblings, with the outside attempts
    # off AgentFixRunViewSet.initial (145-153) raises the same 404 not_found before that. One
    # changed text file is sent, so no empty-change check can answer before the lookup.
    _refused_epoch(
        lambda: epochs.submit_attempt(source_run_id=run, summary="sdk live test",
                                      files=[{"path": "agent.py", "content": "PROMPT = 'refund first'\n"}]),
        404, error="not_found", message="Not found")


def test_issue_epochs(client):
    """Run Epoch from an Error Feed issue (product AgentFixIssueJobViewSet, the routes under
    /simulate/api/agent-fix-issues/ that the epoch-group tools get_issue_epoch_plan,
    list_issue_epochs, start_issue_epoch, get_issue_epoch, run_issue_epoch and stop_issue_epoch
    call). A fresh standalone stack has no Error Feed issue: the product groups traces into one
    only in its error analysis worker, which no public call reaches. So the list is the one call
    that succeeds, empty, for an issue ID no project holds (or returns 402 LICENSE_MISSING on
    unlicensed OSS installs once fix_my_agent is oss_locked); every other call names ids that do
    not exist and asserts either 402 LICENSE_MISSING or agent_fix._not_found's 404
    {"error": "not_found", "message": "Not found"} (simulate/views/agent_fix.py)."""
    issue_epochs = client.simulation.issue_epochs
    project, environment, job, case = (str(uuid.uuid4()) for _ in range(4))
    cluster = _name("issue")
    for list_call in (
        lambda: issue_epochs.list(cluster_ids=cluster),
        lambda: issue_epochs.list(cluster_ids=cluster, project_id=project),
    ):
        try:
            assert list_call().results == []
        except fi.PaymentRequiredError as exc:
            _assert_license_missing(exc)
    for call in (
        lambda: issue_epochs.plan(cluster_id=cluster, project_id=project),
        lambda: issue_epochs.start(cluster_id=cluster, project_id=project, environment_id=environment, member_ids=["trace-1"]),
        lambda: issue_epochs.get(job),
        lambda: issue_epochs.run(job, case_ids=[case], surfaces=["prompt"], budget_credits=1),
        lambda: issue_epochs.stop(job),
    ):
        _refused_epoch(call, 404, error="not_found", message="Not found")


def _paired_has_rl_evaluations() -> bool:
    contract_path = os.environ.get("FI_PAIRED_PRODUCT_CONTRACT", "")
    if not contract_path:
        return True
    try:
        paths = json.loads(Path(contract_path).read_text()).get("paths", {})
    except (OSError, json.JSONDecodeError):
        return True
    return "/simulate/api/rl/v1/evaluations/" in paths


def test_rl_v1_operations(client):
    """RL v1 runs and evaluations endpoints.

    Runs return 404 (environment_not_found / run_not_found) on a standalone stack without a
    seeded RL environment. Evaluations require coded 404s by default (including when
    FI_PAIRED_PRODUCT_CONTRACT is unset); an unrouted 404 (code None) is allowed only when
    FI_PAIRED_PRODUCT_CONTRACT explicitly points to a contract that omits
    /simulate/api/rl/v1/evaluations/.
    """
    rl = client.simulation.rl
    run_id, eval_id = str(uuid.uuid4()), str(uuid.uuid4())
    run_policy = {"base_url": "https://trainer.invalid/v1", "api_key": "tok-live-test"}
    eval_policy = {**run_policy, "model": "live-test"}
    # runs are on every backend this suite pairs with: the exact coded 404s
    refused_with(lambda: rl.runs.create(env_name=_name("rl-env"), policy=run_policy, trials=1), 404, error="environment_not_found")
    refused_with(lambda: rl.runs.episodes(run_id), 404, error="run_not_found")
    require_coded = _paired_has_rl_evaluations()
    for call, code in (
        (lambda: rl.evaluations.create(checkpoint_id="ckpt-live", mode="policy_only", policy=eval_policy, env_name=_name("rl-env"), trials=1), "environment_not_found"),
        (lambda: rl.evaluations.get(eval_id), "evaluation_not_found"),
    ):
        if require_coded:
            refused_with(call, 404, error=code)
        else:
            with pytest.raises(fi.NotFoundError) as caught:
                call()
            assert caught.value.code in (None, code), (caught.value.code, caught.value.body)


# The product checks the job's callback host against private hosts before it writes a job
# (_validate_known_hosted_egress, simulate/services/harness_provider.py:359-412 and
# _PRIVATE_HOST_PATTERNS, hosted_harness_gateway.py:2093-2097 at product 788e1101). With
# HARNESS_PUBLIC_BASE_URL unset, that host is the request's Host
# (harness_provider.py:1752-1755), so a loopback FI_BASE_URL is refused with 400
# egress_domain_private. A reserved .invalid name stands in for it; nothing resolves it and
# ALLOWED_HOSTS is "*" there. The product's standalone overlay at d9221c4c sets the setting to
# https://platform.e2e.invalid (e2e/stack/docker-compose.standalone-e2e.yml:48), which the job's
# callback base then uses ahead of the request's Host (harness_provider.py:2320-2323 at d9221c4c);
# the header is kept for stacks that leave it unset.
_PRIVATE_HOST = re.compile(r"^(10\.|172\.(1[6-9]|2\d|3[01])\.|192\.168\.|127\.|0\.|169\.254\.|localhost$|.*\.localhost$|host\.docker\.internal$|host\.containers\.internal$)")


def _job_host_headers() -> dict:
    host = urlsplit(os.environ.get("FI_BASE_URL", "")).hostname or ""
    try:
        address = ip_address(host)  # literal only; never resolve a configured hostname
        private = address.is_private or address.is_loopback or address.is_link_local or address.is_unspecified or address.is_reserved
    except ValueError:
        private = False
    return {"Host": "platform.e2e.invalid"} if private or _PRIVATE_HOST.match(host) else {}


def test_evidence_imports_live(client):
    """Evidence imports and the Epoch list succeed on a real environment. An environment is a
    top-level HostedHarnessJob row, which POST harness-jobs writes synchronously before it starts
    the builder workflow (create_hosted_job, simulate/services/hosted_harness.py:261-339 at
    product 788e1101). The standalone stack runs no simulation_runner worker, so the job stays
    queued and nothing is built or billed; the lookups need only the row (organization,
    environment null, not deleted: HarnessEnvironmentViewSet._scoped_jobs,
    simulate/views/harness_environment.py:347-375, and AgentFixRunViewSet.list,
    simulate/views/agent_fix.py:207-238). A transcript import is read and stored synchronously,
    one case per transcript, with no model call (simulate/services/evidence_import.py:184-225)."""
    jobs = client.simulation.jobs
    staged = jobs.upload_sources(files=[("agent/main.py", b"print('hi')\n")], paths=["agent/main.py"], name=_name("evidence-source"))
    job = jobs.create(
        agent={"connector": "auto"},
        artifacts={"level": "metadata-only"},
        source={"kind": "archive", "archive_artifact_id": staged.source_id},
        scenario_count=1,
        options=fi.RequestOptions(idempotency_key=str(uuid.uuid4()), headers=_job_host_headers()),
    )
    env = job["job"]["job_id"]
    assert env and job["status"]["state"] == "queued", job.get("status")
    try:
        imports = client.simulation.environments.evidence_imports
        assert imports.list(env) == []
        transcript = [{"name": "refund", "format": "text", "text": "User: I want a refund.\nAgent: Done."}]
        created = imports.create(env, source_kind="transcript", transcripts=transcript)
        assert (created.environment_id, created.source_kind, created.project_id, created.dataset_id) == (env, "transcript", None, None)
        assert created.drafting is False and created.simulated is False
        [case] = created.cases
        assert (case.source_id, case.status, case.source_available) == ("transcript-1", "pending", True)
        assert case.transcript.status == "present"
        assert [(turn.role, turn.text) for turn in case.transcript.turns] == [("user", "I want a refund."), ("agent", "Done.")]

        fetched = imports.get(env, created.id)
        assert fetched.id == created.id and [c.id for c in fetched.cases] == [case.id]
        assert fetched.cases[0].status == "pending"

        [listed] = imports.list(env)
        assert (listed.id, listed.source_kind, listed.case_count, listed.added_count) == (created.id, "transcript", 1, 0)
        assert listed.status == "waiting" and listed.can_discard is True

        assert imports.discard(env, created.id) is None  # 204
        assert imports.list(env) == []
        refused_with(lambda: imports.get(env, created.id), 404, message="Evidence import not found")

        # A real environment with no Epoch: an empty first page, or 402 LICENSE_MISSING on unlicensed OSS.
        try:
            page = client.simulation.epochs.list(environment_id=env, limit=1).first_page()
        except fi.PaymentRequiredError as exc:
            _assert_license_missing(exc)
        else:
            assert page.items == [] and page.number == 1
            assert (page.raw["count"], page.raw["results"]) == (0, [])
    finally:
        jobs.cancel(env, reason="user_canceled")  # the queued job's gateway workflow; no worker ever picked it up


def _epoch_refusals(client):
    """Pinned and latest mode: nothing is seeded (seeding reads product internals, so it runs
    only against the paired commit), and the operations test_epochs_live makes succeed stay
    refusal-only on unknown ids, with the bodies documented in test_evidence_imports_and_epochs."""
    env, import_id, run, candidate = (str(uuid.uuid4()) for _ in range(4))
    imports = client.simulation.environments.evidence_imports
    expected_drafts = {"environment": {"id": None, "revision": 0}, "suite": {"id": None, "revision": 0}}
    for call in (
        lambda: imports.draft(env, import_id, case_ids=[candidate]),
        lambda: imports.add_cases(env, import_id, case_ids=[candidate], expected_drafts=expected_drafts, idempotency_key=_name("add")),
    ):
        refused_with(call, 404, detail="Environment not found")
    epochs = client.simulation.epochs
    for call in (
        lambda: epochs.launch_options(source_run_id=run),
        lambda: epochs.coding_agent_brief(source_run_id=run),
        lambda: epochs.attempt_verdict(run),
        lambda: epochs.launch(source_run_id=run, target_scenario_keys=["scenario-1"], surfaces=["prompt"], budget_credits=1),
        lambda: epochs.get(run),
        lambda: epochs.stop(run),
        lambda: epochs.retry(run),
        lambda: epochs.candidates.patch(run, candidate),
        lambda: epochs.candidates.make_default(run, candidate),
    ):
        _refused_epoch(call, 404, error="not_found", message="Not found")
    # insights.start is refused or accepted on a real run in test_simulation (no seed needed).


def _epoch_seed(section: str) -> dict:
    """One section of the state e2e.yml seeded through .github/scripts/seed_epochs.py (the product's
    harness_environment_seed.py from the stack's commit); its path is FI_E2E_EPOCH_SEED. A missing
    file or a section that failed to seed fails the test: these operations must succeed live."""
    path = os.environ.get("FI_E2E_EPOCH_SEED")
    if not path or not Path(path).is_file():
        pytest.fail("FI_E2E_EPOCH_SEED names no seed file: run .github/scripts/seed_epochs.py in the app container (e2e.yml)")
    seeded = json.loads(Path(path).read_text())[section]
    assert "error" not in seeded, f"epoch seed {section} failed: {seeded['error']}"
    return seeded


def test_epochs_live(client):
    """Epoch, candidate, evidence and Debug failures operations that succeed on seeded state.

    A standalone stack runs no simulation runner, sandbox, improvement engine or GitHub App, so no
    public call can finish a run, fail an Epoch, add a candidate, end an outside attempt with a
    verdict or finish drafting an evidence case (draft only queues the builder's turn, whose
    sandbox start never returns here). e2e.yml seeds those with the product's own seeder and services (see
    .github/scripts/seed_epochs.py, one environment per section). Each call below then goes
    through the product's real view and asserts its success body. Temporal runs in the app
    container but nothing polls the agent-fix queue, so a launched Epoch stays queued; if the
    workflow cannot even start, the product closes it failed with fix_dispatch_failed (still 201)."""
    if os.environ.get("FI_E2E_PRODUCT_MODE") != "paired" and not os.environ.get("FI_E2E_EPOCH_SEED"):
        _epoch_refusals(client)
        return
    epochs = client.simulation.epochs

    # A finished run with 12 failing cases (AGENT_FIX_MIN_FAILING_CASES) and one passing.
    seed = _epoch_seed("launch")
    try:
        options = epochs.launch_options(source_run_id=seed["sourceRunId"])
    except fi.PaymentRequiredError as exc:
        # Unlicensed OSS installs lock fix_my_agent behind 402 LICENSE_MISSING; verify the
        # refusal contract across every Epoch and evidence-import operation instead.
        _assert_license_missing(exc)
        _epoch_refusals(client)
        return
    assert options.source_run.id == seed["sourceRunId"] and options.environment.id == seed["environmentId"]
    assert options.blocked is None, options.blocked
    # An API key is not shown the held-back third of the failing cases (run_held_back), so the
    # suggestion holds 8 of the 12. Launching on all 12 keeps the Epoch at the
    # AGENT_FIX_MIN_FAILING_CASES floor (a smaller target set would launch a variations Epoch).
    targets = options.suggested.target_scenario_keys
    failing = seed["failingKeys"]
    assert set(targets) < set(failing) and len(targets) == len(failing) - len(failing) // 3, targets
    assert options.suggested.protected_scenario_keys == seed["passingKeys"]
    launched = epochs.launch(source_run_id=seed["sourceRunId"], target_scenario_keys=failing,
                             protected_scenario_keys=options.suggested.protected_scenario_keys,
                             surfaces=["prompt"], budget_credits=100)
    assert (launched.environment_id, launched.source_run_id) == (seed["environmentId"], seed["sourceRunId"])
    assert launched.base_agent_version_id == seed["agentVersionId"]
    assert launched.retried_from_id is None and launched.number == 1
    assert launched.state in ("queued", "failed"), launched.state
    fetched = epochs.get(launched.id)
    assert (fetched.id, fetched.environment_id, fetched.state) == (launched.id, seed["environmentId"], launched.state)
    stopped = epochs.stop(launched.id)
    assert stopped.id == launched.id
    assert stopped.state in (("stopping", "stopped") if launched.state == "queued" else (launched.state,)), stopped.state

    # A failed Epoch on its own environment: retry starts a new one from the same request.
    seed = _epoch_seed("retry")
    retried = epochs.retry(seed["epochId"])
    assert retried.id != seed["epochId"] and retried.retried_from_id == seed["epochId"]
    assert (retried.environment_id, retried.source_run_id) == (seed["environmentId"], seed["sourceRunId"])
    assert retried.state in ("queued", "failed"), retried.state

    # A coding agent's brief on a run with one failing case, and the verdict on its attempt.
    seed = _epoch_seed("outside")
    brief = epochs.coding_agent_brief(source_run_id=seed["sourceRunId"])
    assert brief.source_run.id == seed["sourceRunId"] and brief.environment.id == seed["environmentId"]
    assert brief.blocked is None, brief.blocked
    assert [target.key for target in brief.targets] == seed["failingKeys"]
    assert brief.protected_scenario_keys == seed["passingKeys"]
    assert brief.files == seed["files"]
    assert brief.attempts.used == 1
    verdict = epochs.attempt_verdict(seed["attemptId"])
    assert (verdict.id, verdict.number, verdict.state) == (seed["attemptId"], 1, "no_improvement")
    assert verdict.summary == seed["attemptSummary"] and verdict.counted is True
    assert verdict.patch_available is False

    # An ended Epoch with a winning candidate.
    seed = _epoch_seed("candidate")
    assert epochs.candidates.patch(seed["epochId"], seed["candidateId"]) == seed["patch"]
    # The default moves only after the new pairing validates, which needs a runner: until then
    # the answer is validating (activated only if the pairing were already certified).
    moved = epochs.candidates.make_default(seed["epochId"], seed["candidateId"])
    assert moved.outcome in ("validating", "activated"), moved.outcome

    # An evidence import with one pending and one drafted case. Add first, while nothing drafts,
    # so the add's answer reads only seeded state; then draft the pending case.
    seed = _epoch_seed("evidence")
    imports = client.simulation.environments.evidence_imports
    env, import_id = seed["environmentId"], seed["importId"]
    pending, drafted = seed["pendingCaseId"], seed["draftedCaseId"]
    # No unsaved changes were seen, so the suite is saved with the case unless a Save must be
    # validated first (simulate/services/evidence_import.py add_to_suite, 1052-1060): saved varies.
    no_draft = {"environment": {"id": None, "revision": 0}, "suite": {"id": None, "revision": 0}}
    key = _name("add")
    added = imports.add_cases(env, import_id, case_ids=[drafted], expected_drafts=no_draft, idempotency_key=key)
    assert isinstance(added.saved, bool)
    assert added.evidence_import.id == import_id and added.evidence_import.drafting is False
    cases = {case.id: case for case in added.evidence_import.cases}
    assert (cases[drafted].status, cases[drafted].scenario_key) == ("added", seed["draftedScenarioKey"])
    assert cases[pending].status == "pending"
    # The same key repeats the first answer; with other cases it is refused before any case is
    # read (_earlier_add, evidence_import.py:982-984 and 1106-1127).
    again = imports.add_cases(env, import_id, case_ids=[drafted], expected_drafts=no_draft, idempotency_key=key)
    assert again.saved == added.saved
    refused_with(lambda: imports.add_cases(env, import_id, case_ids=[pending], expected_drafts=no_draft,
                                           idempotency_key=key),
                 409, error="idempotency_key_reused")

    # Draft queues the pending case for the builder and answers the import's review, 202
    # (draft_evidence_cases, simulate/views/harness_environment.py:1708-1726; start_drafting and
    # start_next_batch, simulate/services/evidence_drafts.py:587-799; import_review,
    # simulate/selectors/evidence_review.py:108-204). The case goes to one batch whose drafting
    # job and chat command are written in the request; on this stack the builder sandbox's start
    # never returns, so the batch stays in flight (the product's own draft check on the same
    # stack, e2e/flows/simulate/evidence-import-epoch-api.spec.ts:10-15 and 150-153). The callback
    # URL comes from HARNESS_PUBLIC_BASE_URL, which the product's standalone overlay sets
    # (e2e/stack/docker-compose.standalone-e2e.yml:48 at d9221c4c).
    review = imports.draft(env, import_id, case_ids=[pending])
    assert (review.id, review.source_kind, review.project_id, review.dataset_id) == (import_id, "transcript", None, None)
    assert (review.production, review.simulated, review.drafting, review.epoch) == (True, False, True, None)
    assert (review.goal, review.starting_data, review.suite, review.tags) == ("reproduce", "synthetic", "", [])
    progress = review.progress
    assert (progress.total, progress.pending, progress.queued, progress.drafting, progress.drafted,
            progress.added, progress.blocked, progress.rejected, progress.merged) == (2, 0, 0, 1, 0, 1, 0, 0, 0)
    assert (progress.batch_size, progress.batches_done, progress.batches_total) == (20, 0, 1)
    assert (progress.stopped, progress.stopped_reason, progress.stopped_message) == (False, None, "")
    cases = {case.id: case for case in review.cases}
    assert set(cases) == {pending, drafted}
    # A case nobody said what it shows takes the import's goal: reproduce shows a failure.
    assert (cases[pending].status, cases[pending].shows, cases[pending].reason_code) == ("queued", "failure", "")
    assert (cases[drafted].status, cases[drafted].scenario_name) == ("added", seed["draftedScenarioKey"])
    assert sorted(case.source_id for case in review.cases) == ["transcript-1", "transcript-2"]
    # Only waiting cases can be drafted; the queued one is refused (evidence_drafts.py:618-627).
    refused_with(lambda: imports.draft(env, import_id, case_ids=[pending]), 409, error="evidence_case_not_pending")

    # A finished run with 14 completed and 1 failed voice call (the product's eligible shape).
    seed = _epoch_seed("debug_failures")
    insights = client.simulation.executions.insights
    assert insights.get(seed["testExecutionId"]).status == "not_requested"
    started = insights.start(seed["testExecutionId"])
    assert (started.test_execution_id, started.status) == (seed["testExecutionId"], "pending")
    assert insights.get(seed["testExecutionId"]).status == "pending"


def test_gateway_management(client):
    gateways = client.gateway.list()
    assert gateways and gateways[0].id
    client.gateway.config(gateways[0].id)
    client.gateway.request_logs.list().first_page()
    assert "rules" in client.gateway.guardrail_rules.list()
    sessions = client.gateway.sessions.list().to_list(limit=1)
    session_id = sessions[0].id if sessions else str(uuid.uuid4())
    if sessions:  # sessions exist once traffic with x-agentcc-session-id has gone through the gateway
        assert isinstance(client.gateway.sessions.requests(session_id), list)
    else:
        allow(lambda: client.gateway.sessions.requests(session_id), 400, 404)
    overview = client.gateway.analytics()
    assert "total_requests" in overview


def test_knowledge_bases_lifecycle(client):
    """One store: the id a create returns is the one get, list, update and delete work with."""
    kb = client.knowledge_bases.create(name=_name("kb"), chunk_size=256)
    try:
        assert kb.id and kb.embedding_model and kb.chunk_size == 256
        assert client.knowledge_bases.get(kb.id).name == kb.name
        assert kb.id in [k.id for k in client.knowledge_bases.list(search=kb.name)]
        assert client.knowledge_bases.update(kb.id, name=kb.name + "-u").name == kb.name + "-u"
        assert client.knowledge_bases.get(kb.id).name == kb.name + "-u"
    finally:
        client.knowledge_bases.delete(kb.id)
    with pytest.raises(fi.NotFoundError):
        client.knowledge_bases.get(kb.id)


def test_file_knowledge_bases_and_usage(client):
    """The file store (the app's Knowledge Base page): create with uploads, update, files, delete."""
    created = client.file_knowledge_bases.create(name=_name("kb"), files=[("notes.txt", b"The SDK uploads files as multipart form data.\n")])
    kb_id = created.kb_id
    try:
        assert kb_id and created.file_ids
        assert kb_id in [kb.id for kb in client.file_knowledge_bases.list_names().table_data]
        assert kb_id in [row.id for row in client.file_knowledge_bases.list().table_data]
        # Backend: an update that adds files is refused (400) while an earlier upload is still
        # being processed, and the refused update stores its file anyway. Wait for the worker.
        def processed() -> bool:
            return all(f.status != "Processing" for f in client.file_knowledge_bases.files.list(kb_id=kb_id).table_data)

        assert wait_until(processed)
        updated = client.file_knowledge_bases.update(kb_id=kb_id, name=created.kb_name + "-u", files=[("more.txt", b"A second file.\n")])
        assert updated.name.endswith("-u")
        files = client.file_knowledge_bases.files.list(kb_id=kb_id)
        assert files.total_rows == 2
        assert wait_until(processed)  # a file being processed is not deleted
        assert client.file_knowledge_bases.files.delete(kb_id=kb_id, file_ids=[files.table_data[0].id])
        assert wait_until(lambda: client.file_knowledge_bases.files.list(kb_id=kb_id).total_rows == 1)
    finally:
        client.file_knowledge_bases.delete(kb_ids=[kb_id])
    allow(lambda: client.usage.overview(), 404)  # not served by self-hosted installs


def test_models_and_provider_keys(client):
    models = client.models.list()
    assert models.results is not None
    client.provider_keys.list().first_page()


def test_dashboards_lifecycle(client):
    metric = next(m for m in client.dashboards.metrics.list(workflow="observability").metrics if m.role == "metric")
    query = {"time_range": {"preset": "7D"}, "metrics": [{"name": metric.name, "type": metric.category, "aggregation": "avg"}]}
    assert client.dashboards.query(**query).metrics[0].name == metric.name

    dashboard = client.dashboards.create(name=_name("dash"))
    try:
        assert dashboard.id in [d.id for d in client.dashboards.list()]
        assert client.dashboards.get(dashboard.id).name == dashboard.name
        assert client.dashboards.update(dashboard.id, name=dashboard.name + "-u").name.endswith("-u")
        partial = client.dashboards.update(dashboard.id, description="description only")  # a PATCH is partial
        assert partial.description == "description only" and partial.name == dashboard.name + "-u"
        widget = client.dashboards.widgets.create(dashboard.id, name="w1", query_config=query)
        assert [w.id for w in client.dashboards.widgets.list(dashboard.id)] == [widget.id]
        assert client.dashboards.widgets.get(dashboard.id, widget.id).name == "w1"
        assert client.dashboards.widgets.update(dashboard.id, widget.id, name="w2").name == "w2"
        assert client.dashboards.widgets.query(dashboard.id, widget.id).metrics
        client.dashboards.filter_values(metric_name="model", metric_type="system_metric", source="spans")
    finally:
        client.dashboards.delete(dashboard.id)
    with pytest.raises((fi.NotFoundError, fi.BadRequestError)):  # backend answers 400, not 404
        client.dashboards.get(dashboard.id)


def _publish_context_fixture(client, name, files):
    """Author a real context through HTTP; authoring is not yet catalogued."""
    base = "/model-hub/skills/contexts/"
    options = fi.RequestOptions(headers={"Idempotency-Key": str(uuid.uuid4())})
    created = client.request("POST", base, body={
        "name": name, "description": "SDK live consumption fixture", "tags": [], "files": files,
    }, options=options)
    root = base + created["context_id"] + "/draft/"
    draft = client.request("GET", root)
    review = client.request("POST", root + "head-review/", body={"revision": draft["revision"]})
    acknowledgment = {
        "revision": draft["revision"], "expected_digest": draft["digest"],
        "expected_head_version": review["expected_head_version"],
        "review_fingerprint": review["review_fingerprint"],
    }
    accepted = client.request("POST", root + "acknowledge-head/", body=acknowledgment)
    published = client.request("POST", root + "publish/", body={
        **acknowledgment, "revision": accepted["revision"], "base_version": draft["base_version"],
        "review_fingerprint": accepted["review_fingerprint"],
        "note": "SDK live lifecycle", "acknowledge_warnings": True,
    }, options=fi.RequestOptions(headers={"Idempotency-Key": str(uuid.uuid4())}))
    return created["context_id"], published["version"]


def test_skills_limits(client, requires_skills):
    try:
        limits = client.skills.limits()
    except fi.NotFoundError:
        # Older backends may have Skills but not this read. A declared GET must succeed.
        paths = json.loads(Path(os.environ["FI_PAIRED_PRODUCT_CONTRACT"]).read_text())["paths"]
        assert "get" not in paths.get("/model-hub/skills/limits/", {})
    else:
        assert isinstance(limits.model_dump() if isinstance(limits, BaseModel) else limits, dict)


def test_skills_catalog_lifecycle(client, requires_skills):
    name = _name("skill")
    text = f"---\nname: {name}\ndescription: Use for SDK lifecycle validation.\n---\nRead the approved policy.\n"
    published = client.skills.publish(
        files=[{"path": "SKILL.md", "content": text}], labels=[], tags=["sdk-live"], acknowledge_warnings=True,
    )
    skill_id, version = published.skill.id, published.version
    assert skill_id in [item.id for item in client.skills.list(search=name)]
    assert client.skills.update_tags(skill_id, tags=["sdk-updated"]).tags == ["sdk-updated"]
    label = client.skills.set_label(
        skill_id, "sdk-live", version=version["number"], expected_release_revision=published.release_revision,
    )
    assert label.version_id == version["id"]
    # Replace the version's whole label set in one call: keep sdk-live, add sdk-replaced.
    replaced = client.skills.replace_version_labels(
        skill_id, version["number"], labels=["sdk-live", "sdk-replaced"],
        expected_release_revision=label.release_revision,
    )
    assert sorted(replaced.labels) == ["sdk-live", "sdk-replaced"]
    assert (replaced.added, replaced.unchanged, replaced.removed) == (["sdk-replaced"], ["sdk-live"], [])
    assert replaced.changed is True and replaced.release_revision >= label.release_revision
    # Preview a protected production move to this version: nothing is submitted or moved.
    preview = client.skills.preview_release_request(
        resource_id=skill_id, kind="skill", candidate_version_id=version["id"], label="production",
    )
    assert preview.fingerprint and preview.packet
    # Submitting needs one to twenty eligible reviewers other than the author, and this stack's
    # only user is the caller, so the server refuses the caller as its own reviewer (400). The
    # fingerprint is checked first (409 review_stale), so this 400 also proves the packet round-trips.
    me = client.account.whoami()
    refused_with(lambda: client.skills.submit_release_request(
        packet=preview.packet.model_dump(mode="json", by_alias=True, exclude_unset=True),
        expected_fingerprint=preview.fingerprint, recipient_ids=[me.id],
    ), 400, code="invalid_release_request")
    resolved = client.skills.resolve(name=name, label="sdk-live")
    assert (resolved.skill_id, resolved.version_id, resolved.digest) == (skill_id, version["id"], version["digest"])
    assert client.skills.read_file(skill_id, resolved.version, path="SKILL.md").text == text
    _assert_workspace_reads(client, "skill", skill_id, name, version)


def _assert_workspace_reads(client, kind, resource_id, name, version):
    """Read the known fixture with ordinary platform auth, before issuing a lease."""
    if kind == "skill":
        assert version["id"] in [row["id"] for row in client.skills.list_versions(resource_id, page_size=1)]
        end = datetime.now(timezone.utc) - timedelta(seconds=1)
        start = (end - timedelta(minutes=10)).isoformat()
        usage = client.skills.usage(from_=start, to=end.isoformat(), resource_id=resource_id, group_by="skill")
        assert any(row["skill_id"] == resource_id for row in usage.rows)
        latest = client.skills.latest_load(resource_id=resource_id, kind="skill", since=start)
        assert latest.load is None  # Fresh fixture: a workspace read is not a runtime load.
    else:
        assert resource_id in [row.id for row in client.contexts.list(search=name, page_size=1)]
        assert client.contexts.get(resource_id).context.id == resource_id
        assert version["id"] in [row["id"] for row in client.contexts.list_versions(resource_id, page_size=1)]
        snapshot = client.contexts.inspect_snapshot(resource_id, version["number"], file_limit=1)
        assert (snapshot.manifest.version_id, snapshot.manifest.digest) == (version["id"], version["digest"])
        assert snapshot.descriptor.name == name and len(snapshot.manifest.files) == 1


def test_context_catalog_lifecycle(client, requires_skills):
    """Exercise workspace-authenticated context catalog reads without a lease."""
    name = _name("context")
    files = [{"path": "AGENTS.md", "content": "Follow the approved policy.\n"}]
    resource_id, version = _publish_context_fixture(client, name, files)
    _assert_workspace_reads(client, "agent_context", resource_id, name, version)


@pytest.mark.parametrize("kind", ["skill", "agent_context"])
def test_scoped_consumption_lifecycle(client, kind, requires_skills_consumption):
    """Real issuance, paged immutable reads, label movement, and revocation.

    No mocked transport or blanket error allowance: a missing facade fails this
    suite, rather than letting the completeness check report false coverage.
    """
    import asyncio
    import hashlib
    import os

    from fi.context import AsyncContextClient, ContextClient
    from fi.skills import AsyncSkillsClient, SkillsClient

    name = _name("consume")
    entrypoint = "SKILL.md" if kind == "skill" else "AGENTS.md"
    text = "Read the approved café policy before responding.\n"
    if kind == "skill":
        text = f"---\nname: {name}\ndescription: Use for SDK consumption validation.\n---\n" + text
    files = [
        {"path": entrypoint, "content": text},
        {"path": "references/policy.md", "content": "Approved policy.\n"},
        # Exceed both default page and chunk sizes: the public snapshot clients
        # must continue the original lease, not merely read the resolve page.
        *[{"path": f"references/part-{i:02d}.md", "content": f"Policy part {i}.\n"} for i in range(26)],
        {"path": "references/unicode.md", "content": "雪𠜎 café\n" * 6000},
    ]
    if kind == "skill":
        published = client.skills.publish(files=files, labels=["sdk-live"], acknowledge_warnings=True)
        resource_id, version = published.skill.id, published.version
    else:
        resource_id, version = _publish_context_fixture(client, name, files)
    _assert_workspace_reads(client, kind, resource_id, name, version)
    issue_args = {
        "purpose": "consume",
        "grants": [{"kind": kind, "resource_id": resource_id,
                    "labels": ["sdk-live"] if kind == "skill" else [], "version_ids": [version["id"]]}],
        "binding_ids": [],
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "idempotency_key": str(uuid.uuid4()),
    }
    issued = client.context_credentials.issue(**issue_args)
    revoked = False
    try:
        assert issued.secret_available and issued.secret
        replay = client.context_credentials.issue(**issue_args)
        assert replay.id == issued.id and replay.secret is None and not replay.secret_available
        metadata = next(item for item in client.context_credentials.list(page_size=1) if item.id == issued.id)
        assert metadata.purpose == "consume" and metadata.grants[0].resource_id == resource_id
        assert "secret" not in metadata.model_dump()
        with fi.Client(base_url=os.environ["FI_BASE_URL"], auth=fi.ContextAuth(issued.secret),
                       strict_responses=True, max_retries=0) as scoped:
            resource = scoped.skill_consumption if kind == "skill" else scoped.contexts
            resolved = resource.resolve(name=name, **({"label": "sdk-live"} if kind == "skill" else {"version": version["number"]}))
            assert (resolved.resource_id, resolved.version_id, resolved.digest) == (resource_id, version["id"], version["digest"])
            assert resolved.resolution_id and resolved.resolution_expires_at
            snapshots = SkillsClient(scoped) if kind == "skill" else ContextClient(scoped)
            snapshot = snapshots.resolve(name, version=version["number"])
            assert snapshot.identity.version_id == resolved.version_id
            if kind == "skill":
                newer = client.skills.publish(
                    files=[{**files[0], "content": text + "New policy revision.\n"}, files[1]],
                    labels=[], acknowledge_warnings=True,
                )
                client.skills.set_label(resource_id, "sdk-live", version=newer.version["number"],
                                        expected_release_revision=newer.release_revision)
                assert resource.resolve(name=name, label="sdk-live").version_id == newer.version["id"]
            # Continuation uses the original lease and version, never re-resolves a label.
            seen = []
            offset = 0
            while True:
                page = resource.manifest(resource_id, resolved.version, resolution_id=resolved.resolution_id,
                                         file_offset=offset, file_limit=1)
                assert (page.version_id, page.digest, page.resolution_id) == (resolved.version_id, resolved.digest, resolved.resolution_id)
                seen.extend(page.files)
                if page.next_file_offset is None:
                    break
                assert offset < page.next_file_offset < page.file_count
                offset = page.next_file_offset
            assert len(seen) == resolved.file_count
            assert len({file.path for file in seen}) == len(seen)
            chunks, offset = [], 0
            while True:
                chunk = resource.read_file(resource_id, resolved.version, path=entrypoint,
                                           resolution_id=resolved.resolution_id, offset=offset, max_bytes=16)
                assert (chunk.version_id, chunk.digest) == (resolved.version_id, resolved.digest)
                chunks.append(chunk.text)
                if chunk.eof:
                    break
                assert offset < chunk.next_offset <= len(text)
                offset = chunk.next_offset
            assert "".join(chunks) == text
            entry = next(file for file in seen if file.path == entrypoint)
            assert entry.sha256 == hashlib.sha256(text.encode()).hexdigest()
            assert entry.size_bytes == len(text.encode())
            access = resource.check_access(resource_id, resolved.version, resolution_id=resolved.resolution_id)
            assert access.allowed and access.version_id == resolved.version_id and access.digest == resolved.digest
            verified = snapshot.read_all()
            expected_files = {item["path"]: item["content"] for item in files}
            assert {path: verified.files[path] for path in expected_files} == expected_files
            assert len(verified.files) == resolved.file_count
            snapshots.check_access(snapshot.identity, snapshot.manifest.lease)

            async def verify_async_snapshot():
                async with fi.AsyncClient(base_url=os.environ["FI_BASE_URL"], auth=fi.ContextAuth(issued.secret),
                                          strict_responses=True, max_retries=0) as async_scoped:
                    async_snapshots = AsyncSkillsClient(async_scoped) if kind == "skill" else AsyncContextClient(async_scoped)
                    async_snapshot = await async_snapshots.resolve(name, version=version["number"])
                    async_verified = await async_snapshot.read_all()
                    assert async_snapshot.identity == snapshot.identity
                    assert dict(async_verified.files) == dict(verified.files)
                    await async_snapshots.check_access(async_snapshot.identity, async_snapshot.manifest.lease)

            asyncio.run(verify_async_snapshot())
            # Consumption credentials cannot enumerate the broader library.
            with pytest.raises(fi.APIError) as denied:
                scoped.skills.list().first_page()
            assert denied.value.status_code in (401, 403)
            client.context_credentials.revoke(issued.id)
            revoked = True
            for continuation in (
                lambda: resource.resolve(name=name, version=resolved.version),
                lambda: resource.manifest(resource_id, resolved.version, resolution_id=resolved.resolution_id),
                lambda: resource.read_file(resource_id, resolved.version, path=entrypoint, resolution_id=resolved.resolution_id),
                lambda: resource.check_access(resource_id, resolved.version, resolution_id=resolved.resolution_id),
                lambda: snapshot.read_file(entrypoint),
                lambda: snapshots.check_access(snapshot.identity, snapshot.manifest.lease),
            ):
                with pytest.raises(fi.APIError) as revoked_error:
                    continuation()
                assert revoked_error.value.status_code in (401, 403)
    finally:
        if not revoked:
            client.context_credentials.revoke(issued.id)


def _operation_in_group(operation_id, prefixes, ids):
    return operation_id.startswith(prefixes) or operation_id in ids


# Operations whose one live call is a documented refusal, with the status it must have answered:
# a release request needs another eligible reviewer, which this single-user stack does not have
# (test_skills_catalog_lifecycle).
REFUSAL_PROVEN_OPERATIONS = {"skills.submit_release_request": "400"}


def test_context_catalog_operations_succeeded(client, record_calls, skills_config):
    """The required lifecycle slices need success, not just recorded HTTP errors."""
    groups = []
    if skills_config.base_required:
        groups.append((BASE_SKILLS_OPERATION_PREFIXES, BASE_SKILLS_OPERATION_IDS))
    if skills_config.consumption_required:
        groups.append((CONSUMPTION_SKILLS_OPERATION_PREFIXES, CONSUMPTION_SKILLS_OPERATION_IDS))
    if not groups:
        pytest.skip(skills_config.base_reason)
    operations = [entry["id"] for entry in yaml.safe_load(CATALOG.read_text())["operations"]
                  if any(_operation_in_group(entry["id"], prefixes, ids) for prefixes, ids in groups)
                  and entry["surfaces"].get("sdk") is not False]
    # test_skills_limits checks the paired contract before accepting a missing route.
    missing = [
        operation
        for operation in operations
        if "ok" not in record_calls.get(operation, [])
        and REFUSAL_PROVEN_OPERATIONS.get(operation) not in record_calls.get(operation, [])
        and not (operation == "skills.limits" and record_calls.get(operation) == ["404"])
    ]
    assert not missing, f"context/skill operations without a successful real-backend call: {missing}"


# --------------------------------------------------------------------------- #


def test_every_operation_was_called(client, record_calls, skills_config):
    """Runs last: every required SDK operation in the catalog was exercised by a test above."""
    if not record_calls:
        pytest.skip("run the whole module to check coverage")
    ops = [e["id"] for e in yaml.safe_load(CATALOG.read_text())["operations"] if e["surfaces"].get("sdk") is not False]
    for prefixes, ids, required, reason in (
        (BASE_SKILLS_OPERATION_PREFIXES, BASE_SKILLS_OPERATION_IDS, skills_config.base_required, skills_config.base_reason),
        (CONSUMPTION_SKILLS_OPERATION_PREFIXES, CONSUMPTION_SKILLS_OPERATION_IDS,
         skills_config.consumption_required, skills_config.consumption_reason),
    ):
        if not required:
            skipped = [op for op in ops if _operation_in_group(op, prefixes, ids)]
            print(f"{reason}: dropped {len(skipped)} Skills operations from coverage")
            ops = [op for op in ops if op not in skipped]
    for op_id in ops:
        outcomes = record_calls.get(op_id, [])
        print(f"{op_id:44} {'ok' if 'ok' in outcomes else ','.join(sorted(set(outcomes))) or 'NOT CALLED'}")
    missing = [op for op in ops if op not in record_calls]
    assert not missing, f"operations no test called: {missing}"
