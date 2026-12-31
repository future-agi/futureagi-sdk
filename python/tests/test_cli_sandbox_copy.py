"""`futureagi-py sandbox cp` with files of any size. The service limits a command to 16 KiB and its output to 1 MB."""

from __future__ import annotations

import base64
import json

import httpx
import pytest
from fi._cli import sandbox as commands
from fi._cli.main import main
from fi.platform import Client
from fi.sandbox import Sandboxes

BIG = bytes(range(256)) * 100


class _Service:
    """Runs no command: an `exec` answers with `output`, cut when `truncated`. The file routes keep and give files."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.commands: list[str] = []
        self.output, self.truncated, self.refusal = "", False, None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        action, _, path = request.url.path.partition("/sandboxes/sb-1/")[2].partition("/")
        if action != "exec" and self.refusal:
            return httpx.Response(400, json={"message": self.refusal})
        if action == "files":
            body = json.loads(request.content)
            self.files[path] = base64.b64decode(body["content"])
            return httpx.Response(200, json={"file": {"path": path}})
        if action == "download":
            return httpx.Response(200, content=self.files[path], headers={"content-type": "text/plain; charset=utf-8"})
        self.commands.append(json.loads(request.content)["command"])
        ended = json.dumps({"exitCode": 0, "truncated": self.truncated})
        events = f"event: stdout\ndata: {json.dumps({'data': self.output})}\n\nevent: exit\ndata: {ended}\n\n"
        return httpx.Response(200, text=events, headers={"content-type": "text/event-stream"})


@pytest.fixture
def service(monkeypatch) -> _Service:
    service = _Service()
    http = httpx.Client(transport=httpx.MockTransport(service))
    client = Client(api_key="k", secret_key="s", base_url="http://127.0.0.1:4100/omega/api", http_client=http)
    monkeypatch.setattr(commands, "_build_api", lambda _: Sandboxes(client))
    return service


@pytest.mark.parametrize("target, stored", [("out/a b.bin", "out/a b.bin"), ("/workspace/x/../big", "big")])
def test_a_large_file_goes_through_the_file_route(service, tmp_path, capsys, target, stored) -> None:
    source = tmp_path / "big"
    source.write_bytes(BIG)
    assert main(["sandbox", "cp", "sb-1", f"local:{source}", target]) == 0
    assert capsys.readouterr().out == f"copied {source} -> sb-1:{target}\n"
    assert (service.files, service.commands) == ({stored: BIG}, [])


def test_a_small_file_goes_through_a_command(service, tmp_path) -> None:
    source = tmp_path / "small"
    source.write_bytes(b"hello")
    assert main(["sandbox", "cp", "sb-1", f"local:{source}", "/tmp/small"]) == 0
    assert service.files == {} and base64.b64encode(b"hello").decode() in service.commands[0]


def test_a_file_larger_than_the_output_of_a_command_is_downloaded(service, tmp_path, capsys) -> None:
    service.output, service.truncated, service.files = "AAEC", True, {"out/big": BIG}
    target = tmp_path / "new" / "big"
    assert main(["sandbox", "cp", "sb-1", "/workspace/out/big", f"local:{target}"]) == 0
    assert target.read_bytes() == BIG
    assert capsys.readouterr().err == ""


def test_a_small_file_comes_from_a_command(service, tmp_path) -> None:
    service.output = base64.b64encode(b"hello").decode()
    assert main(["sandbox", "cp", "sb-1", "/tmp/small", f"local:{tmp_path / 'small'}"]) == 0
    assert (tmp_path / "small").read_bytes() == b"hello"


@pytest.mark.parametrize("path", ["/tmp/big", "../big", "/workspace/../etc/big"])
def test_a_large_file_outside_the_workspace(service, tmp_path, capsys, path) -> None:
    source = tmp_path / "big"
    source.write_bytes(BIG)
    assert main(["sandbox", "cp", "sb-1", f"local:{source}", path]) == 1
    assert "copy it under /workspace" in capsys.readouterr().err
    service.truncated = True
    assert main(["sandbox", "cp", "sb-1", path, f"local:{tmp_path / 'copy'}"]) == 1
    assert "copy it under /workspace" in capsys.readouterr().err
    assert not (tmp_path / "copy").exists()


def test_a_refused_file(service, tmp_path, capsys) -> None:
    service.refusal, service.truncated = "content over the limit", True
    source = tmp_path / "big"
    source.write_bytes(BIG)
    assert main(["sandbox", "cp", "sb-1", f"local:{source}", "big"]) == 1
    assert main(["sandbox", "cp", "sb-1", "big", f"local:{tmp_path / 'copy'}"]) == 1
    assert capsys.readouterr().err.count("content over the limit") == 2
    assert not (tmp_path / "copy").exists()
