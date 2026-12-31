"""Tests for release signing, CycloneDX SBOM, SLSA v1.0 provenance, CLI archive, and publish.yml wiring."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import re
import site
import subprocess
import sys
import tarfile
import tempfile
import unittest
import uuid
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parents[1]
SCRIPT = SCRIPTS_DIR / "release_provenance.py"
PUBLISH_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "publish.yml"
VERIFICATION_DOC = REPO_ROOT / "docs" / "release-verification.md"

RFC4122_UUID5_URN_RE = re.compile(
    r"^urn:uuid:[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
_CLI_RUNTIME_IMPORT_CHECKS = (
    "httpx",
    "requests",
    "pydantic",
    "jsonschema",
    "urllib3",
    "anyio",
    "pandas",
)


def _missing_cli_runtime_deps() -> list[str]:
    return [
        mod
        for mod in _CLI_RUNTIME_IMPORT_CHECKS
        if importlib.util.find_spec(mod) is None
    ]


def _audit_extracted_fi_import_closure(extracted_python: Path) -> list[str]:
    """Walk transitive fi.* imports starting from fi/__init__, fi/_cli, fi/sandbox, and fi/platform."""
    queue: list[Path] = []
    for seed in ("fi/__init__.py", "fi/_cli", "fi/sandbox", "fi/platform"):
        target = extracted_python / seed
        if target.is_file():
            queue.append(target)
        elif target.is_dir():
            queue.extend(sorted(target.rglob("*.py")))

    visited: set[Path] = set()
    missing: set[str] = set()

    def _resolve_fi_module(mod_name: str) -> list[Path]:
        parts = mod_name.split(".")
        if not parts or parts[0] != "fi":
            return []
        for length in range(len(parts), 1, -1):
            candidate = extracted_python.joinpath(*parts[:length])
            py_file = candidate.with_suffix(".py")
            if py_file.is_file():
                found = [py_file]
                for depth in range(2, length):
                    pkg_init = extracted_python.joinpath(*parts[:depth], "__init__.py")
                    if pkg_init.is_file():
                        found.append(pkg_init)
                return found
            if candidate.is_dir() and (candidate / "__init__.py").is_file():
                found = [candidate / "__init__.py"]
                for depth in range(2, length):
                    pkg_init = extracted_python.joinpath(*parts[:depth], "__init__.py")
                    if pkg_init.is_file():
                        found.append(pkg_init)
                return found
        return []

    while queue:
        src = queue.pop(0)
        if src in visited:
            continue
        visited.add(src)
        rel = src.relative_to(extracted_python).with_suffix("")
        tree = ast.parse(src.read_text(encoding="utf-8"), filename=str(src))
        fi_refs: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "fi" or alias.name.startswith("fi."):
                        fi_refs.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    base_parts = list(rel.parts[: -node.level])
                    mod_parts = node.module.split(".") if node.module else []
                    full = ".".join(base_parts + mod_parts)
                    if full == "fi" or full.startswith("fi."):
                        fi_refs.add(full)
                        if not node.module:
                            for alias in node.names:
                                if alias.name != "*":
                                    fi_refs.add(f"{full}.{alias.name}")
                elif node.module and (
                    node.module == "fi" or node.module.startswith("fi.")
                ):
                    fi_refs.add(node.module)
                    if node.module == "fi":
                        for alias in node.names:
                            if alias.name != "*":
                                fi_refs.add(f"fi.{alias.name}")

        for mod_name in sorted(fi_refs):
            if mod_name == "fi":
                continue
            resolved = _resolve_fi_module(mod_name)
            if not resolved:
                # Permit lazy attributes re-exported from fi.__init__ (e.g. `from fi import Client`)
                parts = mod_name.split(".")
                if (
                    len(parts) == 2
                    and (extracted_python / "fi" / "__init__.py").is_file()
                ):
                    init_text = (extracted_python / "fi" / "__init__.py").read_text(
                        encoding="utf-8"
                    )
                    if f'"{parts[1]}"' in init_text:
                        continue
                missing.add(mod_name)
            else:
                for path in resolved:
                    if path not in visited:
                        queue.append(path)

    return sorted(missing)


class ReleaseProvenanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _run(
        self,
        *args: str,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )

    def test_package_generate_and_verify_cli_and_sdk_archives(self) -> None:
        bundle_dir = self.root / "bundle"
        whl = self.root / "futureagi-0.9.0-py3-none-any.whl"
        whl.write_bytes(b"fake-wheel-bytes-v1")
        tgz = self.root / "future-agi-sdk-0.4.0.tgz"
        tgz.write_bytes(b"fake-npm-tarball-bytes-v1")

        pkg = self._run(
            "package-cli",
            "--repo-root",
            str(REPO_ROOT),
            "--out-dir",
            str(bundle_dir),
            "--version",
            "0.9.0",
            "--tag",
            "python-v0.9.0",
            "--commit",
            "a" * 40,
        )
        self.assertEqual(pkg.returncode, 0, pkg.stderr)
        cli_archive = bundle_dir / "futureagi-cli-0.9.0.tar.gz"
        self.assertTrue(cli_archive.is_file())

        gen = self._run(
            "generate",
            "--artifacts",
            str(whl),
            str(tgz),
            str(cli_archive),
            "--out-dir",
            str(bundle_dir),
            "--tag",
            "python-v0.9.0",
            "--version",
            "0.9.0",
            "--package",
            "futureagi",
            "--commit",
            "a" * 40,
            "--allow-ephemeral-key",
        )
        self.assertEqual(gen.returncode, 0, gen.stderr)

        ver = self._run(
            "verify",
            "--artifacts",
            str(whl),
            str(tgz),
            str(cli_archive),
            "--out-dir",
            str(bundle_dir),
        )
        self.assertEqual(ver.returncode, 0, ver.stderr)
        self.assertIn("verified 3 release artifact(s)", ver.stdout)

        meta = json.loads(
            (bundle_dir / "release-metadata.json").read_text(encoding="utf-8")
        )
        self.assertEqual(len(meta["artifacts"]), 3)
        self.assertEqual(meta["verification"]["docs"], "docs/release-verification.md")

        # Validate CycloneDX 1.5 RFC-4122 UUIDv5 serialNumber for every artifact SBOM
        for art_path in (whl, tgz, cli_archive):
            sbom = json.loads(
                (bundle_dir / f"{art_path.name}.sbom.cdx.json").read_text(
                    encoding="utf-8"
                )
            )
            serial = sbom["serialNumber"]
            self.assertRegex(serial, RFC4122_UUID5_URN_RE)
            parsed = uuid.UUID(serial.removeprefix("urn:uuid:"))
            self.assertEqual(parsed.version, 5)
            self.assertEqual(parsed.variant, uuid.RFC_4122)
            digest = hashlib.sha256(art_path.read_bytes()).hexdigest()
            expected = uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"https://futureagi.com/sbom/futureagi/0.9.0/{digest}",
            )
            self.assertEqual(serial, f"urn:uuid:{expected}")

    def test_generate_fails_closed_without_signing_key_or_ephemeral_flag(self) -> None:
        bundle_dir = self.root / "bundle-no-key"
        art = self.root / "futureagi-0.9.0-py3-none-any.whl"
        art.write_bytes(b"wheel-bytes-requiring-key")

        clean_env = {
            k: v for k, v in os.environ.items() if k != "RELEASE_SIGNING_PRIVATE_KEY"
        }
        gen = self._run(
            "generate",
            "--artifacts",
            str(art),
            "--out-dir",
            str(bundle_dir),
            "--tag",
            "python-v0.9.0",
            "--version",
            "0.9.0",
            "--package",
            "futureagi",
            "--commit",
            "c" * 40,
            env=clean_env,
        )
        self.assertNotEqual(gen.returncode, 0)
        self.assertIn("No signing private key configured", gen.stderr)

    def test_cli_archive_extracts_and_runs_help_in_clean_tempdir(self) -> None:
        bundle_dir = self.root / "cli-bundle"
        pkg = self._run(
            "package-cli",
            "--repo-root",
            str(REPO_ROOT),
            "--out-dir",
            str(bundle_dir),
            "--version",
            "0.9.0",
            "--tag",
            "python-v0.9.0",
            "--commit",
            "d" * 40,
        )
        self.assertEqual(pkg.returncode, 0, pkg.stderr)
        cli_archive = bundle_dir / "futureagi-cli-0.9.0.tar.gz"

        extract_dir = self.root / "extracted"
        extract_dir.mkdir()
        with tarfile.open(cli_archive, "r:gz") as tar:
            tar.extractall(extract_dir, filter="data")

        cli_root = extract_dir / "futureagi-cli"
        launcher = cli_root / "bin" / "futureagi-py"
        self.assertEqual(list(launcher.parent.iterdir()), [launcher])
        self.assertTrue(
            os.access(launcher, os.X_OK), "bin/futureagi-py must be executable"
        )
        manifest = json.loads((cli_root / "cli-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["binaries"], ["futureagi-py"])
        self.assertTrue((cli_root / manifest["entrypoint"]).samefile(launcher))

        isolated_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}

        # 1. Executable launcher script with isolated Python (-I)
        res_launcher = subprocess.run(
            [str(launcher), "--help"],
            cwd=extract_dir,
            env=isolated_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_launcher.returncode, 0, res_launcher.stderr)
        self.assertIn("usage: futureagi-py ", res_launcher.stdout)
        self.assertIn("sandbox", res_launcher.stdout)
        self.assertIn("evals", res_launcher.stdout)

        # 2. Subcommand help via launcher
        for subcmd in ("sandbox", "evals"):
            res_sub = subprocess.run(
                [sys.executable, "-I", str(launcher), subcmd, "--help"],
                cwd=extract_dir,
                env=isolated_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_sub.returncode, 0, res_sub.stderr)
            self.assertIn(subcmd, res_sub.stdout)

        # 3. Module invocation via PYTHONPATH
        mod_env = {**isolated_env, "PYTHONPATH": str(cli_root / "python")}
        res_mod = subprocess.run(
            [sys.executable, "-m", "fi._cli", "--help"],
            cwd=extract_dir,
            env=mod_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_mod.returncode, 0, res_mod.stderr)
        self.assertIn("usage: futureagi-py ", res_mod.stdout)

        # 4. Direct main.py execution in isolated mode
        res_main = subprocess.run(
            [
                sys.executable,
                "-I",
                str(cli_root / "python" / "fi" / "_cli" / "main.py"),
                "--help",
            ],
            cwd=extract_dir,
            env=isolated_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_main.returncode, 0, res_main.stderr)
        self.assertIn("usage: futureagi-py ", res_main.stdout)

    def test_cli_archive_bundles_complete_fi_closure_and_runtime_docs(self) -> None:
        bundle_dir_a = self.root / "cli-closure-a"
        bundle_dir_b = self.root / "cli-closure-b"
        for out_dir in (bundle_dir_a, bundle_dir_b):
            pkg = self._run(
                "package-cli",
                "--repo-root",
                str(REPO_ROOT),
                "--out-dir",
                str(out_dir),
                "--version",
                "0.9.0",
                "--tag",
                "python-v0.9.0",
                "--commit",
                "e" * 40,
            )
            self.assertEqual(pkg.returncode, 0, pkg.stderr)

        archive_a = bundle_dir_a / "futureagi-cli-0.9.0.tar.gz"
        archive_b = bundle_dir_b / "futureagi-cli-0.9.0.tar.gz"
        self.assertEqual(
            hashlib.sha256(archive_a.read_bytes()).hexdigest(),
            hashlib.sha256(archive_b.read_bytes()).hexdigest(),
            "CLI archive must be byte-for-byte deterministic",
        )

        with tarfile.open(archive_a, "r:gz") as tar:
            names = tar.getnames()
            self.assertEqual(
                len(names), len(set(names)), "Archive must not contain duplicate paths"
            )
            extract_dir = self.root / "extracted-closure"
            extract_dir.mkdir()
            tar.extractall(extract_dir, filter="data")

        cli_root = extract_dir / "futureagi-cli"
        self.assertTrue(
            (cli_root / "python" / "fi" / "utils" / "__init__.py").is_file()
        )
        self.assertTrue((cli_root / "python" / "fi" / "utils" / "errors.py").is_file())
        self.assertTrue(
            (
                cli_root / "python" / "fi" / "platform" / "_wire_definitions.json"
            ).is_file()
        )

        req_path = cli_root / "requirements.txt"
        readme_path = cli_root / "README.txt"
        manifest_path = cli_root / "cli-manifest.json"
        self.assertTrue(req_path.is_file())
        self.assertTrue(readme_path.is_file())
        self.assertTrue(manifest_path.is_file())

        req_text = req_path.read_text(encoding="utf-8")
        for dep in ("httpx", "requests", "pydantic", "jsonschema", "anyio", "urllib3"):
            self.assertIn(dep, req_text)
        for optional_dep in ("tiktoken", "opentelemetry-api", "deepagents"):
            self.assertNotIn(optional_dep, req_text)

        readme_text = readme_path.read_text(encoding="utf-8")
        doc_text = VERIFICATION_DOC.read_text(encoding="utf-8")
        for text in (readme_text, doc_text):
            for token in (
                "requirements.txt",
                "httpx",
                "requests",
                "pydantic",
                "jsonschema",
                "pip install",
            ):
                self.assertIn(token, text)

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["requirements"], "requirements.txt")
        self.assertEqual(manifest["readme"], "README.txt")
        self.assertTrue(manifest["requires_python"])
        self.assertGreaterEqual(len(manifest["runtime_dependencies"]), 10)

        missing_fi = _audit_extracted_fi_import_closure(cli_root / "python")
        self.assertEqual(
            missing_fi,
            [],
            f"Extracted CLI archive is missing transitive fi.* modules: {missing_fi}",
        )

    def test_cli_archive_clean_extract_has_zero_missing_fi_imports_on_subcommands(
        self,
    ) -> None:
        bundle_dir = self.root / "cli-subcmd-check"
        pkg = self._run(
            "package-cli",
            "--repo-root",
            str(REPO_ROOT),
            "--out-dir",
            str(bundle_dir),
            "--version",
            "0.9.0",
            "--tag",
            "python-v0.9.0",
            "--commit",
            "f" * 40,
        )
        self.assertEqual(pkg.returncode, 0, pkg.stderr)

        extract_dir = self.root / "extracted-subcmd-check"
        extract_dir.mkdir()
        with tarfile.open(bundle_dir / "futureagi-cli-0.9.0.tar.gz", "r:gz") as tar:
            tar.extractall(extract_dir, filter="data")

        cli_root = extract_dir / "futureagi-cli"
        launcher = cli_root / "bin" / "futureagi-py"
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("PYTHONPATH", "FI_API_KEY", "FI_SECRET_KEY", "FI_BASE_URL")
        }
        clean_env["PYTHONPATH"] = str(cli_root / "python")

        for subcmd_args in (
            ["sandbox", "list"],
            ["evals", "run", "--dataset", "ds-1", "--eval", "ev-1"],
        ):
            res = subprocess.run(
                [sys.executable, str(launcher), *subcmd_args],
                cwd=extract_dir,
                env=clean_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotIn("No module named 'fi", res.stderr)
            self.assertNotIn('No module named "fi', res.stderr)

    @unittest.skipIf(
        bool(_missing_cli_runtime_deps()),
        f"CLI third-party runtime dependencies not installed in {sys.executable}: {_missing_cli_runtime_deps()}",
    )
    def test_cli_archive_clean_extract_imports_and_executes_subcommands(self) -> None:
        bundle_dir = self.root / "cli-runtime-bundle"
        pkg = self._run(
            "package-cli",
            "--repo-root",
            str(REPO_ROOT),
            "--out-dir",
            str(bundle_dir),
            "--version",
            "0.9.0",
            "--tag",
            "python-v0.9.0",
            "--commit",
            "1" * 40,
        )
        self.assertEqual(pkg.returncode, 0, pkg.stderr)

        extract_dir = self.root / "extracted-runtime"
        extract_dir.mkdir()
        with tarfile.open(bundle_dir / "futureagi-cli-0.9.0.tar.gz", "r:gz") as tar:
            tar.extractall(extract_dir, filter="data")

        cli_root = extract_dir / "futureagi-cli"
        extracted_python = (cli_root / "python").resolve()
        launcher = (cli_root / "bin" / "futureagi-py").resolve()
        third_party_site_dirs = [
            p
            for p in site.getsitepackages()
            if not Path(p).resolve().is_relative_to(REPO_ROOT.resolve())
        ]

        isolated_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("PYTHONPATH", "FI_API_KEY", "FI_SECRET_KEY", "FI_BASE_URL")
        }
        isolated_env["PYTHONPATH"] = str(extracted_python)

        # 1. Clean-extract import verification with -S (no editable .pth files, ZERO repo path)
        import_probe = (
            "import json, pathlib, sys\n"
            f"ext_py = pathlib.Path({str(extracted_python)!r}).resolve()\n"
            f"repo_root = pathlib.Path({str(REPO_ROOT.resolve())!r}).resolve()\n"
            "sys.path[:] = [p for p in sys.path if p and not pathlib.Path(p).resolve().is_relative_to(repo_root)]\n"
            "sys.path.insert(0, str(ext_py))\n"
            f"for sp in {third_party_site_dirs!r}:\n"
            "    if sp not in sys.path:\n"
            "        sys.path.append(sp)\n"
            "import fi, fi.utils, fi.platform, fi.platform._wire, fi.sandbox, fi._cli.evals, fi._cli.sandbox\n"
            "fi_mods = {k: v for k, v in sys.modules.items() if k == 'fi' or k.startswith('fi.')}\n"
            "assert len(fi_mods) >= 10, f'unexpectedly few fi modules loaded: {sorted(fi_mods)}'\n"
            "for name, mod in sorted(fi_mods.items()):\n"
            "    mod_file = getattr(mod, '__file__', None)\n"
            "    assert mod_file is not None, f'missing __file__ on {name}'\n"
            "    resolved = pathlib.Path(mod_file).resolve()\n"
            "    assert resolved.is_relative_to(ext_py), f'{name} loaded outside archive: {resolved}'\n"
            "    assert not resolved.is_relative_to(repo_root), f'{name} leaked from repo checkout: {resolved}'\n"
            "wire_defs = pathlib.Path(fi.platform._wire.__file__).resolve().parent / '_wire_definitions.json'\n"
            "assert wire_defs.is_file() and isinstance(json.loads(wire_defs.read_text(encoding='utf-8')), dict)\n"
            "print(f'CLEAN_IMPORT_OK:{len(fi_mods)}')\n"
        )
        res_import = subprocess.run(
            [sys.executable, "-S", "-c", import_probe],
            cwd=extract_dir,
            env=isolated_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_import.returncode, 0, res_import.stderr)
        self.assertIn("CLEAN_IMPORT_OK:", res_import.stdout)

        # 2. Real subcommand execution via extracted bin/futureagi-py under -S (ZERO editable repo visibility)
        for subcmd_args, expected_rc, expected_err in (
            (["sandbox", "list"], 1, "FI_API_KEY"),
            (["evals", "run", "--dataset", "ds-1", "--eval", "ev-1"], 1, "FI_API_KEY"),
            (
                [
                    "evals",
                    "run",
                    "--dataset",
                    "ds-1",
                    "--eval",
                    "ev-1",
                    "--config",
                    "not-json",
                ],
                2,
                "invalid --config JSON",
            ),
        ):
            runner_code = (
                "import pathlib, runpy, sys\n"
                f"ext_py = pathlib.Path({str(extracted_python)!r}).resolve()\n"
                f"repo_root = pathlib.Path({str(REPO_ROOT.resolve())!r}).resolve()\n"
                "sys.path[:] = [p for p in sys.path if p and not pathlib.Path(p).resolve().is_relative_to(repo_root)]\n"
                "sys.path.insert(0, str(ext_py))\n"
                f"for sp in {third_party_site_dirs!r}:\n"
                "    if sp not in sys.path:\n"
                "        sys.path.append(sp)\n"
                f"sys.argv = [{str(launcher)!r}, *{subcmd_args!r}]\n"
                f"runpy.run_path({str(launcher)!r}, run_name='__main__')\n"
            )
            res_sub = subprocess.run(
                [sys.executable, "-S", "-c", runner_code],
                cwd=extract_dir,
                env=isolated_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_sub.returncode, expected_rc, res_sub.stderr)
            self.assertIn(expected_err, res_sub.stderr)
            self.assertNotIn("ModuleNotFoundError", res_sub.stderr)
            self.assertNotIn("Traceback", res_sub.stderr)

        # 3. Direct launcher and `python -m fi._cli` invocation with PYTHONPATH=extracted_python
        for cmd in (
            [sys.executable, str(launcher), "sandbox", "list"],
            [
                sys.executable,
                str(launcher),
                "evals",
                "run",
                "--dataset",
                "ds-1",
                "--eval",
                "ev-1",
            ],
            [sys.executable, "-m", "fi._cli", "sandbox", "list"],
            [
                sys.executable,
                "-m",
                "fi._cli",
                "evals",
                "run",
                "--dataset",
                "ds-1",
                "--eval",
                "ev-1",
            ],
        ):
            res_direct = subprocess.run(
                cmd,
                cwd=extract_dir,
                env=isolated_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_direct.returncode, 1, res_direct.stderr)
            self.assertIn("FI_API_KEY", res_direct.stderr)
            self.assertNotIn("ModuleNotFoundError", res_direct.stderr)
            self.assertNotIn("Traceback", res_direct.stderr)

    def test_verify_fails_closed_on_tampered_archive_sbom_provenance_or_signature(
        self,
    ) -> None:
        bundle_dir = self.root / "bundle"
        art = self.root / "futureagi-cli-0.9.0.tar.gz"
        art.write_bytes(b"original-archive-bytes")

        gen = self._run(
            "generate",
            "--artifacts",
            str(art),
            "--out-dir",
            str(bundle_dir),
            "--tag",
            "python-v0.9.0",
            "--version",
            "0.9.0",
            "--package",
            "futureagi",
            "--commit",
            "b" * 40,
            "--allow-ephemeral-key",
        )
        self.assertEqual(gen.returncode, 0, gen.stderr)

        # 1. Tampered archive bytes must fail verification
        art.write_bytes(b"tampered-archive-bytes")
        bad_art = self._run(
            "verify", "--artifacts", str(art), "--out-dir", str(bundle_dir)
        )
        self.assertNotEqual(bad_art.returncode, 0)
        self.assertIn("Digest mismatch", bad_art.stderr)
        art.write_bytes(b"original-archive-bytes")

        # 2. Tampered SBOM must fail verification
        sbom_file = bundle_dir / f"{art.name}.sbom.cdx.json"
        orig_sbom = sbom_file.read_text(encoding="utf-8")
        sbom_file.write_text(orig_sbom.replace("0.9.0", "9.9.9"), encoding="utf-8")
        bad_sbom = self._run(
            "verify", "--artifacts", str(art), "--out-dir", str(bundle_dir)
        )
        self.assertNotEqual(bad_sbom.returncode, 0)
        self.assertIn("SBOM", bad_sbom.stderr)
        sbom_file.write_text(orig_sbom, encoding="utf-8")

        # 3. Non-RFC-4122 serialNumber in SBOM must fail verification even if SHA256SUMS is updated
        sums_file = bundle_dir / "SHA256SUMS.txt"
        orig_sums = sums_file.read_text(encoding="utf-8")
        sbom_obj = json.loads(orig_sbom)
        sbom_obj["serialNumber"] = "urn:uuid:futureagi-not-a-uuid"
        bad_serial_bytes = (
            json.dumps(sbom_obj, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        sbom_file.write_bytes(bad_serial_bytes)
        bad_serial_sha = hashlib.sha256(bad_serial_bytes).hexdigest()
        updated_sums = re.sub(
            rf"^[0-9a-f]{{64}}(\s+{re.escape(sbom_file.name)})$",
            rf"{bad_serial_sha}\1",
            orig_sums,
            flags=re.MULTILINE,
        )
        sums_file.write_text(updated_sums, encoding="utf-8")
        bad_serial = self._run(
            "verify", "--artifacts", str(art), "--out-dir", str(bundle_dir)
        )
        self.assertNotEqual(bad_serial.returncode, 0)
        self.assertIn("serialNumber", bad_serial.stderr)
        sbom_file.write_text(orig_sbom, encoding="utf-8")
        sums_file.write_text(orig_sums, encoding="utf-8")

        # 4. Tampered signature must fail cryptographic verification
        sig_file = bundle_dir / f"{art.name}.sig"
        orig_sig = sig_file.read_text(encoding="utf-8")
        sig_file.write_text("AAAA\n", encoding="utf-8")
        bad_sig = self._run(
            "verify", "--artifacts", str(art), "--out-dir", str(bundle_dir)
        )
        self.assertNotEqual(bad_sig.returncode, 0)
        self.assertIn("signature verification failed", bad_sig.stderr.lower())
        sig_file.write_text(orig_sig, encoding="utf-8")

        # Restored bundle passes again
        ok = self._run("verify", "--artifacts", str(art), "--out-dir", str(bundle_dir))
        self.assertEqual(ok.returncode, 0, ok.stderr)

    def test_publish_workflow_runs_fail_closed_signing_and_publishes_bundle_before_registry_publish(
        self,
    ) -> None:
        text = PUBLISH_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("release_provenance.py package-cli", text)
        self.assertNotIn("--allow-ephemeral-key", text)

        gen_matches = re.findall(r'release_provenance\.py"?\s+generate', text)
        ver_matches = list(re.finditer(r'release_provenance\.py"?\s+verify', text))
        upload_matches = list(
            re.finditer(
                r"uses:\s+actions/upload-artifact@[0-9a-f]{40}\s+#\s*v\S+", text
            )
        )
        release_matches = list(re.finditer(r"gh release upload", text))

        self.assertGreaterEqual(len(gen_matches), 2)
        self.assertGreaterEqual(len(ver_matches), 2)
        self.assertGreaterEqual(len(upload_matches), 2)
        self.assertGreaterEqual(len(release_matches), 2)

        pypi_pos = text.index("gh-action-pypi-publish")
        npm_pos = text.index("npm publish")

        # Python job: verify -> upload-artifact -> gh release upload -> pypi publish
        self.assertLess(ver_matches[0].start(), upload_matches[0].start())
        self.assertLess(upload_matches[0].start(), release_matches[0].start())
        self.assertLess(release_matches[0].start(), pypi_pos)

        # TypeScript job: verify -> upload-artifact -> gh release upload -> npm publish
        self.assertLess(ver_matches[-1].start(), upload_matches[-1].start())
        self.assertLess(upload_matches[-1].start(), release_matches[-1].start())
        self.assertLess(release_matches[-1].start(), npm_pos)


if __name__ == "__main__":
    unittest.main()
