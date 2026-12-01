"""A skill installed by ``python -m fi.skills``, re-verified against disk each time it is used."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Tuple, Union

if TYPE_CHECKING:
    from .installer import OwnedSkill


@dataclass(frozen=True)
class InstalledSkill:
    """Names one installed skill. Holds no identity: that is read from the project on use."""

    project: str
    name: str


def installed(project: Union[str, "os.PathLike[str]"], name: str) -> InstalledSkill:
    """Name the skill ``name`` installed in ``project`` (the directory holding its lock file).

    Pass the result to ``fi.telemetry.declare_skill``. Nothing is read here.
    """
    if not isinstance(name, str) or not isinstance(project, (str, os.PathLike)):
        raise TypeError("installed(project, name) takes a project path and a skill name")
    return InstalledSkill(os.fspath(project), name)


def verify_installed(skill: InstalledSkill) -> Optional[Tuple["OwnedSkill", bool]]:
    """Return the owned skill and whether its files on disk differ from the installed version.

    ``None`` means the project has no ownership receipt or does not own a skill of that name.
    An invalid receipt, or a lock that does not match it, raises ``InstallationError``.
    A file that is missing, changed or not regular, or any file under the skill's directory
    that the receipt does not list, is a difference. The bundle digest is recomputed from
    the bytes on disk, as the installer computes it.
    """
    from fi.context.journal import SafeProject
    from fi.context.lock import InstallationError, manifest_digest, sha256
    from fi.context.materialize import get_profile

    from .installer import _read_ownership

    with SafeProject(Path(skill.project)) as filesystem:
        ownership, _, _ = _read_ownership(filesystem)
        if ownership is None:
            return None
        owned = next((s for s in ownership.skills if s.identity.name == skill.name), None)
        if owned is None:
            return None
        root = get_profile(ownership.profile).skills_directory + "/" + owned.identity.name
        try:
            listed = {root + "/" + f.path for f in owned.files}
            if filesystem.files_under(root) - listed:
                return owned, True
            files: dict[str, bytes] = {}
            for meta in owned.files:
                content = filesystem.read(root + "/" + meta.path)
                if content is None or sha256(content) != meta.sha256:
                    return owned, True
                files[meta.path] = content
        except InstallationError:
            # A symlink, hardlink or special file where an owned file belongs.
            return owned, True
        return owned, manifest_digest(files) != owned.identity.digest
