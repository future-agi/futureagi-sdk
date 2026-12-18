"""Tests for release signing, CycloneDX SBOM, SLSA v1.0 provenance, CLI archive, and publish.yml wiring."""

from __future__ import annotations

import hashlib
import json
import os
import re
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

RFC4122_UUID5_URN_RE = re.compile(
    r"^urn:uuid:[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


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
        launcher = cli_root / "bin" / "futureagi"
        self.assertTrue(launcher.is_file())
        self.assertTrue(
            os.access(launcher, os.X_OK), "bin/futureagi must be executable"
        )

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
        self.assertIn("futureagi", res_launcher.stdout)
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
        self.assertIn("futureagi", res_mod.stdout)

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
        self.assertIn("futureagi", res_main.stdout)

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
