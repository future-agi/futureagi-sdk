"""Check the entry points and legal files in release archives."""
import argparse
import json
import tarfile
import zipfile
from pathlib import Path

MODULES = ("skills", "context", "telemetry")
LEGAL_FILES = ("LICENSE", "NOTICE")


def check_wheel(path):
    with zipfile.ZipFile(path) as wheel:
        files = set(wheel.namelist())
        for module in MODULES:
            name = f"fi/{module}/__init__.py"
            if name not in files:
                raise ValueError(f"{path}: missing {name}")
        if "fi/experiments/reporter.py" not in files:
            raise ValueError(f"{path}: missing fi/experiments/reporter.py")
        for name in LEGAL_FILES:
            if not any(file.endswith(f".dist-info/licenses/{name}") for file in files):
                raise ValueError(f"{path}: missing {name} in dist-info/licenses")
        # Anything else lands directly in the user's site-packages.
        stray = sorted(file for file in files if not file.startswith("fi/") and ".dist-info/" not in file)
        if stray:
            raise ValueError(f"{path}: files outside fi/ and dist-info: {', '.join(stray)}")


def check_tarball(path):
    with tarfile.open(path, "r:gz") as archive:
        files = {member.name for member in archive if member.isfile()}
        with archive.extractfile("package/package.json") as manifest:
            package = json.load(manifest)

    tests = [name for name in files if "/__tests__/" in name]
    if tests:
        raise ValueError(f"{path}: {len(tests)} test files, for example {min(tests)}")

    for module in (*MODULES, "experiments", "experiments/reporter"):
        export = package.get("exports", {}).get(f"./{module}", {})
        for condition in ("import", "require", "types"):
            target = export.get(condition) if isinstance(export, dict) else None
            if not isinstance(target, str) or not target.startswith("./") or "package/" + target[2:] not in files:
                raise ValueError(f"{path}: missing ./{module} {condition} export or packed target")

    binary = package.get("bin", {}).get("futureagi-telemetry")
    if not isinstance(binary, str) or "package/" + binary.removeprefix("./") not in files:
        raise ValueError(f"{path}: missing futureagi-telemetry bin or packed target")

    peer = "@opentelemetry/api"
    if (
        not package.get("peerDependencies", {}).get(peer)
        or package.get("peerDependenciesMeta", {}).get(peer, {}).get("optional") is not True
        or peer in package.get("dependencies", {})
        or peer in package.get("optionalDependencies", {})
    ):
        raise ValueError(f"{path}: {peer} must be an optional peer")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", type=Path)
    parser.add_argument("--npm-tarball", type=Path)
    args = parser.parse_args()
    if not (args.wheel or args.npm_tarball):
        parser.error("provide --wheel and/or --npm-tarball")
    try:
        if args.wheel:
            check_wheel(args.wheel)
        if args.npm_tarball:
            check_tarball(args.npm_tarball)
    except (OSError, ValueError, KeyError, tarfile.TarError, zipfile.BadZipFile) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
