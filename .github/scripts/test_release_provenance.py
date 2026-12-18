"""Tests for release signing, CycloneDX SBOM, SLSA v1.0 provenance, and publish.yml wiring."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parents[1]
SCRIPT = SCRIPTS_DIR / "release_provenance.py"
PUBLISH_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "publish.yml"


class ReleaseProvenanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SCRIPT), *args], check=False, capture_output=True, text=True)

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

        meta = json.loads((bundle_dir / "release-metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(len(meta["artifacts"]), 3)
        self.assertEqual(meta["verification"]["docs"], "docs/release-verification.md")

    def test_verify_fails_closed_on_tampered_archive_sbom_provenance_or_signature(self) -> None:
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
        bad_art = self._run("verify", "--artifacts", str(art), "--out-dir", str(bundle_dir))
        self.assertNotEqual(bad_art.returncode, 0)
        self.assertIn("Digest mismatch", bad_art.stderr)
        art.write_bytes(b"original-archive-bytes")

        # 2. Tampered SBOM must fail verification
        sbom_file = bundle_dir / f"{art.name}.sbom.cdx.json"
        orig_sbom = sbom_file.read_text(encoding="utf-8")
        sbom_file.write_text(orig_sbom.replace("0.9.0", "9.9.9"), encoding="utf-8")
        bad_sbom = self._run("verify", "--artifacts", str(art), "--out-dir", str(bundle_dir))
        self.assertNotEqual(bad_sbom.returncode, 0)
        self.assertIn("SBOM", bad_sbom.stderr)
        sbom_file.write_text(orig_sbom, encoding="utf-8")

        # 3. Tampered signature must fail cryptographic verification
        sig_file = bundle_dir / f"{art.name}.sig"
        orig_sig = sig_file.read_text(encoding="utf-8")
        sig_file.write_text("AAAA\n", encoding="utf-8")
        bad_sig = self._run("verify", "--artifacts", str(art), "--out-dir", str(bundle_dir))
        self.assertNotEqual(bad_sig.returncode, 0)
        self.assertIn("signature verification failed", bad_sig.stderr.lower())
        sig_file.write_text(orig_sig, encoding="utf-8")

        # Restored bundle passes again
        ok = self._run("verify", "--artifacts", str(art), "--out-dir", str(bundle_dir))
        self.assertEqual(ok.returncode, 0, ok.stderr)

    def test_publish_workflow_runs_generate_and_verify_before_publish(self) -> None:
        text = PUBLISH_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("release_provenance.py package-cli", text)
        import re
        gen_matches = re.findall(r"release_provenance\.py\"?\s+generate", text)
        ver_matches = list(re.finditer(r"release_provenance\.py\"?\s+verify", text))
        self.assertGreaterEqual(len(gen_matches), 2)
        self.assertGreaterEqual(len(ver_matches), 2)
        self.assertLess(ver_matches[0].start(), text.index("gh-action-pypi-publish"))
        self.assertLess(ver_matches[-1].start(), text.index("npm publish"))


if __name__ == "__main__":
    unittest.main()
