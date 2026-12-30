"""Arguments, failed copies and incomplete commands of the `futureagi` command line."""

from __future__ import annotations

from typing import Any

import fi
import pytest
from fi._cli import sandbox as sandbox_cmd
from fi._cli.main import main
from fi.sandbox import ExecResult


class _Api:
    def __init__(self, result: ExecResult) -> None:
        self._client = None
        self.result = result
        self.commands: list[str] = []

    def exec(self, sandbox_id: str, command: str, **_: Any) -> ExecResult:
        self.commands.append(command)
        return self.result

    def close(self) -> None:
        pass


@pytest.fixture
def api(monkeypatch) -> _Api:
    fake = _Api(ExecResult(stdout="done"))
    monkeypatch.setattr(sandbox_cmd, "_build_api", lambda _args: fake)
    return fake


@pytest.mark.parametrize(
    "arguments, command",
    [
        (["ls", "my dir"], "ls 'my dir'"),
        (["python3", "-c", "print('a b')"], "python3 -c 'print('\"'\"'a b'\"'\"')'"),
        (["ls -la | wc -l"], "ls -la | wc -l"),
        (["pytest", "-q"], "pytest -q"),
    ],
)
def test_exec_keeps_arguments_whole(api, arguments, command) -> None:
    assert main(["sandbox", "exec", "sb-1", "--", *arguments]) == 0
    assert api.commands == [command]


@pytest.mark.parametrize("arguments", [[], ["--"], ["--", " "]])
def test_exec_needs_a_command(api, arguments, capsys) -> None:
    assert main(["sandbox", "exec", "sb-1", *arguments]) == 1
    assert "command is required" in capsys.readouterr().err
    assert api.commands == []


def test_a_failed_upload_says_so(api, tmp_path, capsys) -> None:
    source = tmp_path / "notes.txt"
    source.write_text("hello")
    api.result = ExecResult(stderr="Permission denied\n", exit_code=13)
    assert main(["sandbox", "cp", "sb-1", f"local:{source}", "/root/notes.txt"]) == 13
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err == "error: could not write /root/notes.txt in sb-1\nPermission denied\n"


def test_an_upload_of_a_missing_file_is_a_plain_error(api, tmp_path, capsys) -> None:
    assert main(["sandbox", "cp", "sb-1", f"local:{tmp_path / 'missing'}", "x"]) == 1
    assert "No such file" in capsys.readouterr().err
    assert api.commands == []


@pytest.mark.parametrize(
    "group, action", [(["sandbox"], "fork"), (["sandbox", "snapshot"], "restore"), (["evals"], "run"), (["experiments"], "gate")]
)
def test_a_group_without_an_action_shows_its_actions(group, action, capsys) -> None:
    assert main(group) == 2
    printed = capsys.readouterr()
    assert printed.out == ""
    assert f"usage: futureagi {' '.join(group)}" in printed.err
    assert action in printed.err


def test_version(capsys) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["--version"])
    assert stopped.value.code == 0
    assert capsys.readouterr().out == f"futureagi {fi.__version__}\n"
