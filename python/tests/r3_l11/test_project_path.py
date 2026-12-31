"""Which directories above a project the installer needs to read."""
import os

import pytest
from fi.context.journal import SafeProject
from fi.context.lock import InstallationError
from test_skills_cli import apply, planned, project, skill, verify_skills  # noqa: F401 (project is a fixture)

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")


@pytest.fixture
def shared(tmp_path):
    """A directory whose permissions a test narrows, with a project two levels below it."""
    path = tmp_path / "shared"
    (path / "me" / "project").mkdir(parents=True)
    yield path
    for directory in (path, path / "me" / "project"):
        directory.chmod(0o755)


@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="the system cannot open a directory without reading it")
def test_a_skill_installs_below_a_directory_that_cannot_be_listed(project, shared):  # noqa: F811
    shared.chmod(0o311)
    target = shared / "me" / "project"
    apply(planned(skill(), target))
    assert (target / ".agents/skills/refunds/SKILL.md").is_file()
    assert verify_skills(project=target)["verified"] is True


@pytest.mark.parametrize("closed", ["", "me/project"], ids=["above", "project"])
def test_missing_permission_is_named(shared, closed):
    (shared / closed).chmod(0)
    with pytest.raises(InstallationError, match="No permission to read the project") as caught:
        SafeProject(shared / "me" / "project")
    assert (caught.value.code, caught.value.exit_code) == ("destination_forbidden", 5)


@pytest.mark.parametrize("link", ["above", "project"])
def test_a_symlink_on_the_way_is_still_refused(shared, link):
    if link == "above":
        (shared / "link").symlink_to(shared / "me")
        path = shared / "link" / "project"
    else:
        path = shared / "link"
        path.symlink_to(shared / "me" / "project")
    with pytest.raises(InstallationError, match="or a symlink"):
        SafeProject(path)


def test_a_missing_project_keeps_its_message(shared):
    with pytest.raises(InstallationError, match="missing"):
        SafeProject(shared / "me" / "nothing")
