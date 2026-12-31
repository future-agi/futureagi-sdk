"""Commands in a sandbox: the service answers with server-sent events."""

from __future__ import annotations

import asyncio
import json
import pickle

import httpx
import pytest
from fi import AsyncFutureAGIClient, FutureAGIClient
from fi._cli import sandbox as commands
from fi._cli.main import main
from fi.platform import Client, RequestOptions
from fi.sandbox import CommandFailedError, CommandIncompleteError, Sandboxes, SandboxError

URL = "http://127.0.0.1:4100/omega/api"
KEYS = {"api_key": "synthetic-key", "secret_key": "synthetic-secret"}
TOKEN = {"platform_token": "synthetic-token"}
STARTED = ("started", {"execId": "exec-1", "sandboxId": "sb-1"})
ENDED = {"exitCode": 0, "timedOut": False, "cancelled": False, "truncated": False, "durationMs": 7}


def _event(name: str, data: dict) -> str:
    return f"id: 1\nevent: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _stream(*events) -> httpx.Response:
    text = "".join(event if isinstance(event, str) else _event(*event) for event in events)
    return httpx.Response(200, content=text.encode(), headers={"content-type": "text/event-stream; charset=utf-8"})


class _Service:
    def __init__(self, answer: httpx.Response) -> None:
        self.answer, self.requests = answer, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/exec"):
            return self.answer
        return httpx.Response(200, json={"sandbox": {"id": "sb-1", "state": "active"}})


def _sync(service, credentials, *args, settings={}, **kwargs):
    http = httpx.Client(transport=httpx.MockTransport(service))
    with FutureAGIClient(**credentials, platform_base_url=URL, http_client=http, **settings) as client:
        return client.sandboxes.connect("sb-1").commands.run(*args, **kwargs)


def _async(service, credentials, *args, settings={}, **kwargs):
    async def run():
        http = httpx.AsyncClient(transport=httpx.MockTransport(service))
        async with AsyncFutureAGIClient(**credentials, platform_base_url=URL, http_client=http, **settings) as client:
            return await (await client.sandboxes.connect("sb-1")).commands.run(*args, **kwargs)

    return asyncio.run(run())


RUNNERS = pytest.mark.parametrize("run", [_sync, _async], ids=["sync", "async"])
CREDENTIALS = pytest.mark.parametrize("credentials", [KEYS, TOKEN], ids=["keys", "token"])


@RUNNERS
@CREDENTIALS
def test_the_output_and_the_exit_code_of_a_command(run, credentials) -> None:
    service = _Service(
        _stream(
            STARTED,
            ("stdout", {"data": "a\u2028b\u0085"}),
            ": keep-alive\n\n",
            ("stderr", {"data": "warn\n"}),
            ("stdout", {"data": "\n{}\n\n"}),
            ("later", {"data": "unknown"}),
            ("exit", {**ENDED, "exitCode": 3}),
        )
    )
    result = run(service, credentials, "make", cwd="app", env={"A": "b"}, timeout_seconds=5)
    assert (result.stdout, result.stderr, result.exit_code) == ("a\u2028b\u0085\n{}\n\n", "warn\n", 3)
    assert (result.exec_id, result.duration_ms, result.timed_out, result.error) == ("exec-1", 7, False, None)
    assert result.raw == {**ENDED, "exitCode": 3}
    assert json.loads(service.requests[-1].content) == {
        "command": "make", "cwd": "app", "env": {"A": "b"}, "timeoutSeconds": 5,
    }  # fmt: skip


@RUNNERS
@pytest.mark.parametrize("newline", ["\r\n", "\r"])
def test_other_line_ends_of_an_event_stream(run, newline) -> None:
    answer = _stream((_event("stdout", {"data": "hi"}) + _event("exit", ENDED)).replace("\n", newline))
    result = run(_Service(answer), KEYS, "echo hi")
    assert (result.stdout, result.exit_code) == ("hi", 0)


@RUNNERS
def test_a_command_that_the_service_stopped(run) -> None:
    ended = {**ENDED, "exitCode": 143, "signal": "SIGTERM", "timedOut": True, "truncated": True}
    result = run(_Service(_stream(STARTED, ("exit", ended))), KEYS, "sleep 60", timeout_seconds=1)
    assert (result.exit_code, result.signal, result.timed_out, result.truncated) == (143, "SIGTERM", True, True)


@RUNNERS
def test_a_command_stopped_by_a_signal_has_no_exit_code(run) -> None:
    ended = {**ENDED, "exitCode": None, "signal": "SIGKILL"}
    result = run(_Service(_stream(STARTED, ("exit", ended))), KEYS, "x")
    assert (result.exit_code, result.signal, result.timed_out, result.error) == (None, "SIGKILL", False, None)


@RUNNERS
def test_a_command_that_never_started_has_no_exit_code(run) -> None:
    ended = {**ENDED, "exitCode": None, "error": "could not start"}
    result = run(_Service(_stream(STARTED, ("exit", ended))), KEYS, "x")
    assert (result.exit_code, result.error) == (None, "could not start")


@RUNNERS
@CREDENTIALS
def test_an_answer_that_ends_before_the_exit_status(run, credentials) -> None:
    cut = _event("exit", ENDED)[:-1]
    with pytest.raises(CommandIncompleteError, match="sandbox sb-1.*may not have run to its end") as caught:
        run(_Service(_stream(STARTED, ("stdout", {"data": "half"}), cut)), credentials, "x")
    assert (caught.value.exec_id, caught.value.stdout, caught.value.stderr) == ("exec-1", "half", "")
    assert pickle.loads(pickle.dumps(caught.value)).stdout == "half"


@RUNNERS
def test_a_service_that_fails_while_the_command_runs(run) -> None:
    answer = _stream(STARTED, ("stdout", {"data": "half"}), ("error", {"message": "lost synthetic-secret"}))
    with pytest.raises(CommandFailedError, match=r"lost \[REDACTED\]") as caught:
        run(_Service(answer), KEYS, "x")
    assert caught.value.stdout == "half"


@RUNNERS
@CREDENTIALS
@pytest.mark.parametrize("answer", [lambda: httpx.Response(200, html="<html>Sign in</html>"), lambda: httpx.Response(204)])
def test_an_answer_of_another_service_is_not_a_success(run, credentials, answer) -> None:
    with pytest.raises(SandboxError, match="Check the base URL"):
        run(_Service(answer()), credentials, "x")


@RUNNERS
@CREDENTIALS
def test_a_json_answer(run, credentials) -> None:
    record = {"stdout": "hi\n", "stderr": "", "exit_code": 2}
    result = run(_Service(httpx.Response(200, json=record)), credentials, "x")
    assert (result.stdout, result.exit_code, result.raw) == ("hi\n", 2, record)
    with pytest.raises(CommandIncompleteError):
        run(_Service(httpx.Response(200, json={"stdout": "hi\n"})), credentials, "x")


@RUNNERS
@CREDENTIALS
@pytest.mark.parametrize(
    "client, call, seconds",
    [
        ({"timeout": 5.0}, {"timeout_seconds": 900}, 930),
        ({"timeout": 5.0}, {"timeout_seconds": 900, "options": RequestOptions(timeout=3)}, 3),
        ({"timeout": 5.0}, {"timeout_seconds": 900, "options": RequestOptions(max_retries=0)}, 930),
        ({"timeout": 5.0}, {}, 5),
        ({"timeout": 2000.0}, {"timeout_seconds": 900}, 2000),
    ],
)
def test_the_request_waits_for_the_time_limit_of_the_command(run, credentials, client, call, seconds) -> None:
    service = _Service(_stream(STARTED, ("exit", ENDED)))
    run(service, credentials, "x", settings=client, **call)
    assert service.requests[-1].extensions["timeout"]["read"] == seconds


def _cli(monkeypatch, answer, *arguments, service=None) -> int:
    http = httpx.Client(transport=httpx.MockTransport(service or _Service(answer)))
    monkeypatch.setattr(commands, "_build_api", lambda _: Sandboxes(Client(**KEYS, base_url=URL, http_client=http)))
    return main(["sandbox", *arguments])


@pytest.mark.parametrize(
    "arguments, sent",
    [
        (["--timeout", "5", "sb-1", "--", "ls", "-la"], {"command": "ls -la", "timeoutSeconds": 5}),
        (["sb-1", "--timeout", "5", "--", "ls", "-la"], {"command": "ls -la", "timeoutSeconds": 5}),
        (["sb-1", "--cwd", "app", "ls", "--", "-x"], {"command": "ls -- -x", "cwd": "app"}),
        (["sb-1", "ls", "--timeout", "5"], {"command": "ls --timeout 5"}),
    ],
)
def test_options_of_exec_before_and_after_the_id(monkeypatch, arguments, sent) -> None:
    service = _Service(_stream(STARTED, ("exit", ENDED)))
    assert _cli(monkeypatch, None, "exec", *arguments, service=service) == 0
    assert json.loads(service.requests[-1].content) == sent


@pytest.mark.parametrize("arguments", [["sb-1", "--bogus"], ["sb-1", "--timeout", "1.5", "ls"], ["--timeout", "1.5", "sb-1", "ls"]])
def test_an_option_that_exec_refuses(monkeypatch, capsys, arguments) -> None:
    service = _Service(_stream(STARTED, ("exit", ENDED)))
    with pytest.raises(SystemExit) as caught:
        _cli(monkeypatch, None, "exec", *arguments, service=service)
    assert caught.value.code == 2 and service.requests == []
    assert "SANDBOX_ID" in capsys.readouterr().err


def test_json_output_with_the_option_after_the_id(monkeypatch, capsys) -> None:
    answer = _stream(STARTED, ("stdout", {"data": "hi\n"}), ("exit", ENDED))
    assert _cli(monkeypatch, answer, "exec", "sb-1", "--json", "--", "echo", "hi") == 0
    assert json.loads(capsys.readouterr().out) == {"stdout": "hi\n", "stderr": "", "exit_code": 0}


@pytest.mark.parametrize(
    "ended, code, note",
    [
        (ENDED, 0, ""),
        ({**ENDED, "exitCode": 3}, 3, ""),
        ({**ENDED, "exitCode": None, "signal": "SIGTERM", "timedOut": True}, 124, "error: the command reached its time limit"),
        ({**ENDED, "exitCode": None, "signal": "SIGKILL"}, 1, "error: the command has no exit code: SIGKILL"),
        ({**ENDED, "exitCode": None, "error": "could not start"}, 1, "error: the command has no exit code: could not start"),
        ({**ENDED, "truncated": True}, 0, "warning: the output is cut"),
    ],
)
@pytest.mark.parametrize("arguments", [["exec", "sb-1", "--", "x"], ["ls", "sb-1"], ["cat", "sb-1", "x"]])
def test_the_command_line_ends_as_the_command_does(monkeypatch, capsys, ended, code, note, arguments) -> None:
    answer = _stream(STARTED, ("stdout", {"data": "out\n"}), ("exit", ended))
    assert _cli(monkeypatch, answer, *arguments) == code
    printed = capsys.readouterr()
    assert printed.out == "out\n"
    assert printed.err.startswith(note) and bool(printed.err) == bool(note)


def test_a_cut_download_leaves_no_file(monkeypatch, capsys, tmp_path) -> None:
    answer = _stream(STARTED, ("stdout", {"data": "aGVsbG8="}), ("exit", {**ENDED, "truncated": True}))
    assert _cli(monkeypatch, answer, "cp", "sb-1", "big", f"local:{tmp_path / 'big'}") == 1
    assert "too large" in capsys.readouterr().err
    assert not (tmp_path / "big").exists()


@pytest.mark.parametrize("ended, code", [({**ENDED, "exitCode": None}, 1), (ENDED, 0)])
def test_a_copy_reports_a_command_without_an_exit_code(monkeypatch, tmp_path, ended, code) -> None:
    source = tmp_path / "notes.txt"
    source.write_text("hello")
    assert _cli(monkeypatch, _stream(STARTED, ("exit", ended)), "cp", "sb-1", f"local:{source}", "notes.txt") == code
