"""Regression tests for OME-1676: PEP 420 sibling namespace co-installation."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PYTHON_ROOT = Path(__file__).resolve().parents[1]


def test_fi_init_extends_namespace_path():
    """futureagi's fi/__init__.py must extend __path__ for sibling PEP 420 packages."""
    init_source = (PYTHON_ROOT / "fi" / "__init__.py").read_text(encoding="utf-8")
    assert "extend_path(__path__, __name__)" in init_source


def test_pyproject_excludes_sibling_packages_and_tree_has_none():
    """futureagi must not ship fi/evals or fi/integrations/otel in source or wheel config."""
    pyproject = (PYTHON_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"fi/evals"' in pyproject
    assert '"fi/integrations/otel"' in pyproject
    assert not (PYTHON_ROOT / "fi" / "evals").exists()
    assert not (PYTHON_ROOT / "fi" / "integrations" / "otel").exists()


def test_shared_utils_errors_exports_eval_compatibility_classes():
    """futureagi's fi.utils.errors must export eval-sibling exception classes."""
    from fi.utils.constants import MAX_RAW_DATA_CHARACTERS
    from fi.utils.errors import (
        EvaluationBadRequestError,
        EvaluationBatchDenied,
        EvaluationRefused,
        RateLimitError,
        TemplateAlreadyExists,
    )

    assert MAX_RAW_DATA_CHARACTERS > 0
    err = EvaluationBatchDenied("denied", 402, "quota", [{"ok": True}], 1)
    assert err.status_code == 402
    assert err.failed_index == 1
    assert err.completed_results == [{"ok": True}]
    assert issubclass(EvaluationBadRequestError, EvaluationRefused)
    assert TemplateAlreadyExists and RateLimitError


def test_futureagi_coexists_with_pure_pep420_sibling_in_both_path_orders(tmp_path: Path):
    """OME-1676: Installing futureagi alongside a pure PEP 420 fi.* package works in any order."""
    sibling = tmp_path / "sibling_site"
    (sibling / "fi" / "evals").mkdir(parents=True)
    (sibling / "fi" / "alk").mkdir(parents=True)
    # Pure PEP 420 namespace: NO fi/__init__.py, NO fi/utils, NO fi/api.
    (sibling / "fi" / "evals" / "__init__.py").write_text("EVALS_MARKER = 'ok'\n", encoding="utf-8")
    (sibling / "fi" / "alk" / "__init__.py").write_text("ALK_MARKER = 'ok'\n", encoding="utf-8")

    script = (
        "from fi import Client, AsyncClient, FleetClient, __version__\n"
        "from fi.datasets import Dataset\n"
        "from fi.prompt import Prompt\n"
        "from fi.evals import EVALS_MARKER\n"
        "from fi.alk import ALK_MARKER\n"
        "assert Client and AsyncClient and FleetClient and __version__\n"
        "assert Dataset and Prompt\n"
        "assert EVALS_MARKER == 'ok' and ALK_MARKER == 'ok'\n"
    )

    for order in ([str(PYTHON_ROOT), str(sibling)], [str(sibling), str(PYTHON_ROOT)]):
        proc = subprocess.run(
            [sys.executable, "-c", script],
            env={"PYTHONPATH": f"{order[0]}:{order[1]}", "PATH": ""},
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Failed for sys.path order {order}: {proc.stderr}"
