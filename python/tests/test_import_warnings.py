"""Regression tests ensuring importing `fi` emits zero warnings (including pydantic shadowing)."""

from __future__ import annotations

import subprocess
import sys
import warnings

from fi.api.types import HttpMethod, RequestConfig


def test_import_fi_emits_no_warnings_in_fresh_interpreter() -> None:
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-c", "import fi; import fi.api.types"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
    assert proc.stdout == ""
    assert proc.stderr == ""


def test_request_config_json_alias_and_field_name_without_warnings() -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        via_alias = RequestConfig(
            method=HttpMethod.POST,
            url="https://example.invalid/items",
            json={"hello": "world"},
        )
        via_field = RequestConfig(
            method=HttpMethod.POST,
            url="https://example.invalid/items",
            json_body={"hello": "world"},
        )
        round_tripped = RequestConfig.model_validate(via_alias.model_dump())
        round_tripped_alias = RequestConfig.model_validate(via_alias.model_dump(by_alias=True))

    assert caught == [], f"unexpected warnings: {[str(w.message) for w in caught]}"
    assert via_alias.json_body == {"hello": "world"}
    assert via_field.json_body == {"hello": "world"}
    assert round_tripped.json_body == {"hello": "world"}
    assert round_tripped_alias.json_body == {"hello": "world"}
