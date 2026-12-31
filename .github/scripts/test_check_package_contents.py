"""Exercise the release command with archives built independently of the SDK."""
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

SCRIPT = Path(__file__).with_name("check_package_contents.py")
MODULES = ("skills", "context", "telemetry")


class PackageContentsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest = {
            "exports": {
                f"./{name}": {
                    "import": f"./{name}.mjs",
                    "require": f"./{name}.cjs",
                    "types": f"./{name}.d.ts",
                }
                for name in (*MODULES, "experiments", "experiments/reporter")
            },
            "bin": {"futureagi-telemetry": "doctor.js"},
            "peerDependencies": {"@opentelemetry/api": "^1.9.0"},
            "peerDependenciesMeta": {"@opentelemetry/api": {"optional": True}},
        }

    def wheel(self, modules=MODULES, legal=("LICENSE", "NOTICE"), extra=()):
        path = self.root / "sdk.whl"
        with zipfile.ZipFile(path, "w") as archive:
            for module in modules:
                archive.writestr(f"fi/{module}/__init__.py", "")
            archive.writestr("fi/experiments/reporter.py", "")
            for name in legal:
                archive.writestr(f"futureagi-1.0.0.dist-info/licenses/{name}", "")
            for name in extra:
                archive.writestr(name, "")
        return path

    def tarball(self, omit=None, extra=()):
        path = self.root / "sdk.tgz"
        files = {f"{name}.{ext}": b"" for name in (*MODULES, "experiments", "experiments/reporter") for ext in ("mjs", "cjs", "d.ts")}
        files.update({"doctor.js": b"", "package.json": json.dumps(self.manifest).encode(), **{name: b"" for name in extra}})
        with tarfile.open(path, "w:gz") as archive:
            for name, data in files.items():
                if name != omit:
                    member = tarfile.TarInfo(f"package/{name}")
                    member.size = len(data)
                    archive.addfile(member, io.BytesIO(data))
        return path

    def check(self, *args, error=None):
        result = subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True)
        if error is None:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)

    def test_complete_archives(self):
        wheel, tarball = self.wheel(), self.tarball()
        self.check("--wheel", wheel)
        self.check("--npm-tarball", tarball)
        self.check("--wheel", wheel, "--npm-tarball", tarball)

    def test_missing_wheel_package(self):
        self.check("--wheel", self.wheel(("skills", "context")), error="fi/telemetry")

    def test_legal_files_ship_in_dist_info_only(self):
        self.check("--wheel", self.wheel(legal=("LICENSE",)), error="missing NOTICE in dist-info/licenses")
        self.check(
            "--wheel",
            self.wheel(extra=("LICENSE", "NOTICE")),
            error="files outside fi/ and dist-info: LICENSE, NOTICE",
        )

    def test_missing_npm_export(self):
        del self.manifest["exports"]["./telemetry"]
        self.check("--npm-tarball", self.tarball(), error="./telemetry")

    def test_advertised_targets_must_ship(self):
        for name, error in (("telemetry.cjs", "./telemetry require"), ("doctor.js", "futureagi-telemetry")):
            with self.subTest(name=name):
                self.check("--npm-tarball", self.tarball(omit=name), error=error)

    def test_test_files_do_not_ship(self):
        name = "dist/esm/kb/__tests__/kb.test.js"
        self.check("--npm-tarball", self.tarball(extra=(name,)), error=f"1 test files, for example package/{name}")

    def test_peer_must_stay_optional(self):
        self.manifest["peerDependenciesMeta"]["@opentelemetry/api"]["optional"] = False
        self.check("--npm-tarball", self.tarball(), error="@opentelemetry/api must be an optional peer")
