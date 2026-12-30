"""What the context commands print and how they write a plan file."""
import io
import json
import os
import stat
import subprocess
import sys

import pytest
from fi.context.__main__ import main as context_main
from fi.context._output import print_json, write_private_json
from fi.skills.__main__ import main as skills_main
from test_context_cli import apply, bundle, plan
from test_context_cli import project as context_project  # noqa: F401 (fixture)
from test_skills_cli import apply as apply_skill
from test_skills_cli import planned, skill


@pytest.mark.parametrize(("encoding", "shown"), [("cp1252", r"docs/\u65e5\u672c.md"), ("utf-8", "docs/日本.md")])
def test_a_console_that_cannot_show_a_letter_still_gets_the_answer(monkeypatch, encoding, shown):
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding=encoding))
    print_json({"path": "docs/日本.md"})
    sys.stdout.flush()
    text = raw.getvalue().decode(encoding)
    assert shown in text
    assert json.loads(text) == {"path": "docs/日本.md"}


def test_an_answer_is_no_error_when_standard_output_is_closed(monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    print_json({"path": "docs/日本.md"})


@pytest.mark.skipif(os.name != "posix", reason="closes a file descriptor in the shell")
def test_a_command_with_closed_standard_output_ends_without_an_error(tmp_path):
    code = ("from pathlib import Path; from fi.context._output import print_json, write_private_json; import sys; "
            "assert sys.stdout is None; write_private_json(Path(sys.argv[1]), {'plan': 1}); print_json({'plan': 1})")
    path = tmp_path / "plan.json"
    result = subprocess.run(["/bin/sh", "-c", 'exec "$@" >&-', "sh", sys.executable, "-c", code, str(path)],
                            stderr=subprocess.PIPE, timeout=60)
    assert (result.returncode, result.stderr) == (0, b"")
    assert json.loads(path.read_text()) == {"plan": 1}


@pytest.mark.parametrize("attributes", [{}, {"encoding": None}, {"encoding": "no-such-encoding"}], ids=["none", "None", "unknown"])
def test_a_writer_of_the_program_gets_the_answer(monkeypatch, attributes):
    class Writer:
        def __init__(self):
            self.text = ""
            self.__dict__.update(attributes)

        def write(self, text):
            self.text += text

    monkeypatch.setattr(sys, "stdout", Writer())
    print_json({"path": "docs/日本.md"})
    assert sys.stdout.text == '{"path": "docs/日本.md"}\n'


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX")
@pytest.mark.parametrize("before", [None, "x" * 500], ids=["new", "existing"])
def test_a_plan_is_private_before_it_has_content(tmp_path, monkeypatch, before):
    path = tmp_path / "plan.json"
    if before is not None:
        path.write_text(before)
        path.chmod(0o644)
    modes = []
    dumps = json.dumps

    def seen(value, **options):
        modes.append(stat.S_IMODE(path.stat().st_mode))
        return dumps(value, **options)

    monkeypatch.setattr("fi.context._output.json.dumps", seen)
    write_private_json(path, {"plan": 1})
    assert modes == [0o600]
    assert json.loads(path.read_text()) == {"plan": 1}


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX")
@pytest.mark.parametrize("before", [None, "x" * 500], ids=["dangling", "existing"])
def test_a_symbolic_link_leads_to_the_plan(tmp_path, before):
    target = tmp_path / "plans.json"
    if before is not None:
        target.write_text(before)
        target.chmod(0o644)
    link = tmp_path / "plan.json"
    link.symlink_to(target)
    write_private_json(link, {"plan": 1})
    assert link.is_symlink()
    assert json.loads(target.read_text()) == {"plan": 1}
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are POSIX")
def test_a_pipe_gets_the_plan_and_keeps_its_mode(tmp_path):
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe, 0o644)
    pipe.chmod(0o644)
    reader = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
    try:
        write_private_json(pipe, {"plan": 1})
        assert json.loads(os.read(reader, 4096)) == {"plan": 1}
    finally:
        os.close(reader)
    assert stat.S_IMODE(pipe.stat().st_mode) == 0o644


@pytest.mark.skipif(not os.path.exists("/dev/stdout"), reason="needs /dev/stdout")
def test_the_plan_can_go_to_standard_output():
    code = "from pathlib import Path; from fi.context._output import write_private_json; write_private_json(Path('/dev/stdout'), {'plan': 1})"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, check=True, timeout=60)
    assert json.loads(result.stdout) == {"plan": 1}


@pytest.mark.parametrize("package", ["context", "skills"])
def test_an_existing_plan_file_is_named_as_the_reason(context_project, tmp_path, capsys, package):  # noqa: F811
    existing = tmp_path / "plan.json"
    existing.write_text("keep")
    if package == "context":
        apply(plan(bundle(), context_project))
        status = context_main(["remove", "--project", str(context_project), "--plan", str(existing)])
    else:
        apply_skill(planned(skill(), context_project))
        status = skills_main(["remove", "--project", str(context_project), "--name", "refunds", "--plan", str(existing)])
    error = json.loads(capsys.readouterr().out)["error"]
    assert (status, error["code"]) == (5, "filesystem_error")
    assert error["message"] == "The plan file already exists; name a new one."
    assert existing.read_text() == "keep"
