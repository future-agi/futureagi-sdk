"""Contract-derived Skills coverage decisions for the live suites."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

# The catalog uses ``contexts`` for both workspace-authenticated context catalog
# reads and isolated context consumption. Keep those operation IDs separate so a
# base-only stack does not inherit coverage that only the consumption fixture can call.
BASE_SKILLS_OPERATION_PREFIXES = ("skills.",)
BASE_SKILLS_OPERATION_IDS = (
    "contexts.get",
    "contexts.inspect_snapshot",
    "contexts.list",
    "contexts.list_versions",
)
CONSUMPTION_SKILLS_OPERATION_PREFIXES = ("context_credentials.", "skill_consumption.")
CONSUMPTION_SKILLS_OPERATION_IDS = (
    "contexts.check_access",
    "contexts.manifest",
    "contexts.read_file",
    "contexts.resolve",
)
SKILLS_PATH_PREFIX = "/model-hub/skills/"


class SkillsConfigurationError(ValueError):
    """The live suite cannot safely derive Skills coverage from its paired product."""


@dataclass(frozen=True)
class SkillsDecision:
    """Whether the paired product contract and running stack require each Skills slice."""

    configured: bool
    base_required: bool
    consumption_required: bool
    base_reason: str
    consumption_reason: str
    contract_sha256: str = ""

    def summary(self) -> str:
        """One line for the run log: what was decided and from which contract."""
        if not self.configured:
            return f"Skills E2E decision: {self.base_reason}"
        return (
            f"Skills E2E decision: base={'required' if self.base_required else 'not required'} "
            f"({self.base_reason}); consumption={'required' if self.consumption_required else 'not required'} "
            f"({self.consumption_reason}); contract sha256={self.contract_sha256}"
        )


def _configuration_error(message: str) -> SkillsConfigurationError:
    return SkillsConfigurationError(message)


def load_skills_decision() -> SkillsDecision:
    """Read the paired contract and stack flag without probing the running API.

    A developer run with no pairing exports gets an explicit skip decision. Once either
    export is supplied, an incomplete or invalid configuration is an error, including
    outside CI, because silently omitting a paired slice would hide a missing route.
    """
    contract_name = os.environ.get("FI_PAIRED_PRODUCT_CONTRACT", "")
    enabled = os.environ.get("FI_PAIRED_SKILLS_ENABLED")
    ci = bool(os.environ.get("FI_E2E_REQUIRED"))

    if not contract_name and enabled is None:
        if ci:
            raise _configuration_error(
                "FI_E2E_REQUIRED is set but FI_PAIRED_PRODUCT_CONTRACT and "
                "FI_PAIRED_SKILLS_ENABLED are not exported"
            )
        reason = (
            "SKILLS DECISION UNAVAILABLE: developer run has no paired contract exports; "
            "set FI_PAIRED_PRODUCT_CONTRACT and FI_PAIRED_SKILLS_ENABLED to exercise Skills"
        )
        return SkillsDecision(False, False, False, reason, reason)

    if not contract_name or enabled is None:
        raise _configuration_error(
            "Skills pairing requires both FI_PAIRED_PRODUCT_CONTRACT and "
            "FI_PAIRED_SKILLS_ENABLED"
        )
    if enabled not in {"true", "false"}:
        raise _configuration_error(
            "FI_PAIRED_SKILLS_ENABLED must be exactly 'true' or 'false'"
        )

    contract = Path(contract_name)
    try:
        raw = contract.read_bytes()
        document = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise _configuration_error(
            f"cannot read FI_PAIRED_PRODUCT_CONTRACT ({contract}): {exc}"
        ) from exc
    paths = document.get("paths") if isinstance(document, dict) else None
    if not isinstance(paths, dict):
        raise _configuration_error(
            f"FI_PAIRED_PRODUCT_CONTRACT ({contract}) has no valid paths object"
        )

    base_required = any(
        isinstance(path, str) and path.startswith(SKILLS_PATH_PREFIX) for path in paths
    )
    consumption_required = base_required and enabled == "true"
    base_reason = "SKILLS REQUIRED FROM PAIRED CONTRACT" if base_required else "SKILLS NOT IN PAIRED CONTRACT"
    if not base_required:
        consumption_reason = base_reason
    elif consumption_required:
        consumption_reason = "SKILLS CONSUMPTION ENABLED ON THIS STACK"
    else:
        consumption_reason = "SKILLS CONSUMPTION NOT ENABLED ON THIS STACK"
    return SkillsDecision(
        True, base_required, consumption_required, base_reason, consumption_reason,
        hashlib.sha256(raw).hexdigest(),
    )
