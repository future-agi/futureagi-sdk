"""Contract-derived decisions for the live Skills suites."""

from __future__ import annotations

import json

import pytest
from _skills_routes import SkillsConfigurationError, load_skills_decision


@pytest.fixture(autouse=True)
def clear_skills_environment(monkeypatch):
    for name in (
        "FI_E2E_REQUIRED",
        "FI_PAIRED_PRODUCT_CONTRACT",
        "FI_PAIRED_SKILLS_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)


def write_contract(tmp_path, paths):
    contract = tmp_path / "swagger.json"
    contract.write_text(json.dumps({"paths": {path: {} for path in paths}}), encoding="utf-8")
    return contract


def configure(monkeypatch, contract, enabled):
    monkeypatch.setenv("FI_PAIRED_PRODUCT_CONTRACT", str(contract))
    monkeypatch.setenv("FI_PAIRED_SKILLS_ENABLED", enabled)


def test_contract_with_skills_paths_and_enabled_requires_both_slices(tmp_path, monkeypatch):
    configure(monkeypatch, write_contract(tmp_path, ["/model-hub/skills/", "/accounts/"]), "true")

    decision = load_skills_decision()

    assert decision.configured
    assert decision.base_required
    assert decision.consumption_required


def test_contract_with_skills_paths_but_disabled_requires_only_base(tmp_path, monkeypatch):
    configure(monkeypatch, write_contract(tmp_path, ["/model-hub/skills/publish/"]), "false")

    decision = load_skills_decision()

    assert decision.base_required
    assert not decision.consumption_required
    assert decision.consumption_reason == "SKILLS CONSUMPTION NOT ENABLED ON THIS STACK"


def test_contract_without_skills_paths_requires_neither_slice(tmp_path, monkeypatch):
    configure(monkeypatch, write_contract(tmp_path, ["/accounts/"]), "true")

    decision = load_skills_decision()

    assert not decision.base_required
    assert not decision.consumption_required
    assert decision.base_reason == "SKILLS NOT IN PAIRED CONTRACT"
    assert decision.consumption_reason == "SKILLS NOT IN PAIRED CONTRACT"


def test_ci_with_missing_contract_fails(monkeypatch):
    monkeypatch.setenv("FI_E2E_REQUIRED", "1")
    monkeypatch.setenv("FI_PAIRED_SKILLS_ENABLED", "true")

    with pytest.raises(SkillsConfigurationError, match="FI_PAIRED_PRODUCT_CONTRACT"):
        load_skills_decision()


def test_ci_with_bad_enabled_value_fails(tmp_path, monkeypatch):
    contract = write_contract(tmp_path, ["/model-hub/skills/"])
    configure(monkeypatch, contract, "yes")
    monkeypatch.setenv("FI_E2E_REQUIRED", "1")

    with pytest.raises(SkillsConfigurationError, match="exactly 'true' or 'false'"):
        load_skills_decision()


def test_no_exports_outside_ci_is_a_loud_developer_skip(monkeypatch):
    decision = load_skills_decision()

    assert not decision.configured
    assert not decision.base_required
    assert not decision.consumption_required
    assert "developer run" in decision.base_reason


def test_ci_with_neither_input_fails(monkeypatch):
    monkeypatch.setenv("FI_E2E_REQUIRED", "1")

    with pytest.raises(SkillsConfigurationError, match="are not exported"):
        load_skills_decision()


def test_decision_records_the_contract_digest(tmp_path, monkeypatch):
    import hashlib

    contract = write_contract(tmp_path, ["/model-hub/skills/"])
    configure(monkeypatch, contract, "false")

    decision = load_skills_decision()

    assert decision.contract_sha256 == hashlib.sha256(contract.read_bytes()).hexdigest()
    assert f"contract sha256={decision.contract_sha256}" in decision.summary()
    assert "consumption=not required" in decision.summary()
