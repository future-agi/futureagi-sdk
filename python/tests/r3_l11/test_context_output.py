"""What the context commands print and how they write a plan file."""
import io
import json
import os
import stat
import sys

import pytest
from fi.context._output import print_json, write_private_json
from fi.context.__main__ import main as context_main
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


def test_a_symbolic_link_is_refused_and_its_target_stays(tmp_path):
    target = tmp_path / "notes.txt"
    target.write_text("keep")
    link = tmp_path / "plan.json"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symbolic link"):
        write_private_json(link, {"plan": 1})
    assert target.read_text() == "keep"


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
