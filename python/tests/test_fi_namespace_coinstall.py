"""Regression tests verifying futureagi and agent-learning-kit co-install cleanly under fi/."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile
import venv
import zipfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
PYTHON_ROOT = REPO_ROOT / "python"
SDK_FI_DIR = PYTHON_ROOT / "fi"

ALK_OWNED_FI_TOP_LEVEL = frozenset(
    {
        "_alk_internal",
        "_diagnostics.py",
        "agentcc.py",
        "alk",
        "cli",
        "evals",
        "opt",
        "simulate",
    }
)


def _wheel_fi_members(wheel_path: pathlib.Path) -> set[str]:
    with zipfile.ZipFile(wheel_path) as zf:
        return {
            name
            for name in zf.namelist()
            if name.startswith("fi/") and not name.endswith("/")
        }


def _build_futureagi_wheel(out_dir: pathlib.Path) -> pathlib.Path:
    """Build a futureagi wheel from python/ (real poetry-core if available, else stdlib PEP 427 wheel)."""
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            str(PYTHON_ROOT),
            "-w",
            str(out_dir),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        wheels = list(out_dir.glob("futureagi-*.whl"))
        if len(wheels) == 1:
            return wheels[0]

    # Pure-stdlib PEP 427 fallback matching pyproject.toml packages + excludes.
    whl = out_dir / "futureagi-0.9.1-py3-none-any.whl"
    dist_info = "futureagi-0.9.1.dist-info"
    excluded_prefixes = ("fi/integrations/otel/", "fi/evals/")
    records: list[str] = []
    with zipfile.ZipFile(whl, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(SDK_FI_DIR.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            arc = "fi/" + path.relative_to(SDK_FI_DIR).as_posix()
            if any(arc.startswith(prefix) for prefix in excluded_prefixes):
                continue
            zf.write(path, arc)
            records.append(f"{arc},,")
        zf.writestr(
            f"{dist_info}/METADATA",
            "Metadata-Version: 2.1\nName: futureagi\nVersion: 0.9.1\n",
        )
        zf.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test_fi_namespace_coinstall\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        records.extend([f"{dist_info}/METADATA,,", f"{dist_info}/WHEEL,,", f"{dist_info}/RECORD,,"])
        zf.writestr(f"{dist_info}/RECORD", "\n".join(records) + "\n")
    return whl


def _build_synthetic_alk_wheel(out_dir: pathlib.Path) -> pathlib.Path:
    """Create a PEP 420 wheel mirroring agent-learning-kit's fi/ subpackage layout (no fi/__init__.py)."""
    whl = out_dir / "agent_learning_kit-0.3.8-py3-none-any.whl"
    dist_info = "agent_learning_kit-0.3.8.dist-info"
    files = {
        "fi/_alk_internal/__init__.py": "ALK_MARKER = 'alk-internal-ok'\n",
        "fi/_diagnostics.py": "DIAG_MARKER = 'alk-diag-ok'\n",
        "fi/agentcc.py": "AGENTCC_MARKER = 'alk-agentcc-ok'\n",
        "fi/alk/__init__.py": "ALK_PKG_MARKER = 'alk-pkg-ok'\n",
        "fi/cli/__init__.py": "ALK_CLI_MARKER = 'alk-cli-ok'\n",
        "fi/evals/__init__.py": "ALK_EVALS_MARKER = 'alk-evals-ok'\n",
        "fi/opt/__init__.py": "ALK_OPT_MARKER = 'alk-opt-ok'\n",
        "fi/simulate/__init__.py": "ALK_SIM_MARKER = 'alk-sim-ok'\n",
        f"{dist_info}/METADATA": (
            "Metadata-Version: 2.1\nName: agent-learning-kit\nVersion: 0.3.8\n"
        ),
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: test_fi_namespace_coinstall\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
    }
    records = [f"{name},," for name in sorted(files)]
    records.append(f"{dist_info}/RECORD,,")
    files[f"{dist_info}/RECORD"] = "\n".join(records) + "\n"
    with zipfile.ZipFile(whl, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return whl


def _run(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    assert proc.returncode == 0, (
        f"Command failed ({proc.returncode}): {' '.join(cmd)}\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


def test_futureagi_fi_tree_excludes_alk_owned_subpackages() -> None:
    pyproject = (PYTHON_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"fi/evals"' in pyproject, "pyproject.toml must keep fi/evals excluded from futureagi wheel"
    for alk_name in sorted(ALK_OWNED_FI_TOP_LEVEL):
        assert not (SDK_FI_DIR / alk_name).exists(), (
            f"python/fi/{alk_name} collides with agent-learning-kit package ownership"
        )


def test_futureagi_and_alk_wheels_are_disjoint_and_coinstall_in_both_orders() -> None:
    with tempfile.TemporaryDirectory(prefix="futureagi-coinstall-") as tmp:
        tmp_path = pathlib.Path(tmp)
        sdk_wheel = _build_futureagi_wheel(tmp_path)
        alk_wheel = _build_synthetic_alk_wheel(tmp_path)

        sdk_members = _wheel_fi_members(sdk_wheel)
        alk_members = _wheel_fi_members(alk_wheel)
        assert "fi/__init__.py" in sdk_members
        assert "fi/__init__.py" not in alk_members
        overlap = sorted(sdk_members & alk_members)
        assert overlap == [], f"overlapping fi/ paths between futureagi and agent-learning-kit: {overlap}"

        py_rel = "Scripts/python.exe" if sys.platform == "win32" else "bin/python"

        # Order A: futureagi first, then agent-learning-kit; uninstall agent-learning-kit
        venv_a = tmp_path / "venv_a"
        venv.create(venv_a, with_pip=True)
        py_a = str(venv_a / py_rel)
        _run([py_a, "-m", "pip", "install", "--no-deps", "--no-index", str(sdk_wheel)])
        _run([py_a, "-m", "pip", "install", "--no-deps", "--no-index", str(alk_wheel)])
        _run(
            [
                py_a,
                "-I",
                "-c",
                (
                    "import pathlib, fi, fi.alk, fi.evals, fi.simulate; "
                    "assert pathlib.Path(fi.__file__).name == '__init__.py'; "
                    "assert fi.alk.ALK_PKG_MARKER == 'alk-pkg-ok'; "
                    "assert (pathlib.Path(fi.__file__).parent / 'api').is_dir()"
                ),
            ]
        )
        _run([py_a, "-m", "pip", "uninstall", "-y", "agent-learning-kit"])
        _run(
            [
                py_a,
                "-I",
                "-c",
                (
                    "import pathlib, fi; "
                    "assert pathlib.Path(fi.__file__).is_file(); "
                    "assert (pathlib.Path(fi.__file__).parent / 'api').is_dir()"
                ),
            ]
        )

        # Order B: agent-learning-kit first, then futureagi; uninstall futureagi
        venv_b = tmp_path / "venv_b"
        venv.create(venv_b, with_pip=True)
        py_b = str(venv_b / py_rel)
        _run([py_b, "-m", "pip", "install", "--no-deps", "--no-index", str(alk_wheel)])
        _run([py_b, "-m", "pip", "install", "--no-deps", "--no-index", str(sdk_wheel)])
        _run(
            [
                py_b,
                "-I",
                "-c",
                (
                    "import pathlib, fi, fi.alk, fi.evals; "
                    "assert pathlib.Path(fi.__file__).name == '__init__.py'; "
                    "assert fi.alk.ALK_PKG_MARKER == 'alk-pkg-ok'"
                ),
            ]
        )
        _run([py_b, "-m", "pip", "uninstall", "-y", "futureagi"])
        _run(
            [
                py_b,
                "-I",
                "-c",
                (
                    "import fi, fi.alk, fi.evals, fi.simulate; "
                    "assert getattr(fi, '__file__', None) is None; "
                    "assert fi.alk.ALK_PKG_MARKER == 'alk-pkg-ok'"
                ),
            ]
        )
