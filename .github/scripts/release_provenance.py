"""Generate and verify release signatures, CycloneDX SBOMs, SLSA v1.0 provenance, and digests.

Standard-library + OpenSSL CLI so release workflows and clean-install consumers can
generate and verify signing/provenance artifacts without third-party Python packages.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

IN_TOTO_STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
SLSA_PROVENANCE_V1 = "https://slsa.dev/provenance/v1"
_CYCLONEDX_SERIAL_RE = re.compile(
    r"^urn:uuid:[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _run_openssl(args: list[str]) -> None:
    proc = subprocess.run(
        ["openssl", *args], capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"openssl {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}"
        )


def _ensure_signing_keypair(
    out_dir: Path,
    *,
    private_key_path: Path | None,
    allow_ephemeral_key: bool,
) -> tuple[Path, Path, bool]:
    """Return (private_key_path, public_key_path, is_temp_private_key)."""
    pub_path = out_dir / "release-signing-public.pem"
    env_key = os.environ.get("RELEASE_SIGNING_PRIVATE_KEY", "").strip()

    if private_key_path is not None:
        if not private_key_path.is_file():
            raise FileNotFoundError(
                f"Signing private key not found: {private_key_path}"
            )
        _run_openssl(
            ["pkey", "-in", str(private_key_path), "-pubout", "-out", str(pub_path)]
        )
        return private_key_path, pub_path, False

    if env_key:
        tmp = Path(tempfile.mkstemp(prefix="fi-release-key-", suffix=".pem")[1])
        os.chmod(tmp, 0o600)
        tmp.write_text(env_key + "\n", encoding="utf-8")
        _run_openssl(["pkey", "-in", str(tmp), "-pubout", "-out", str(pub_path)])
        return tmp, pub_path, True

    if not allow_ephemeral_key:
        raise RuntimeError(
            "No signing private key configured (pass --signing-key or set RELEASE_SIGNING_PRIVATE_KEY; "
            "--allow-ephemeral-key is reserved for local/test dry runs)."
        )

    tmp = Path(tempfile.mkstemp(prefix="fi-release-ephemeral-", suffix=".pem")[1])
    os.chmod(tmp, 0o600)
    _run_openssl(["genpkey", "-algorithm", "ED25519", "-out", str(tmp)])
    _run_openssl(["pkey", "-in", str(tmp), "-pubout", "-out", str(pub_path)])
    return tmp, pub_path, True


def sign_file(target: Path, private_key: Path, sig_path: Path) -> None:
    with tempfile.NamedTemporaryFile(
        prefix="fi-sig-", suffix=".bin", delete=False
    ) as raw_sig:
        raw_sig_path = Path(raw_sig.name)
    try:
        _run_openssl(
            [
                "pkeyutl",
                "-sign",
                "-inkey",
                str(private_key),
                "-rawin",
                "-in",
                str(target),
                "-out",
                str(raw_sig_path),
            ]
        )
        encoded = base64.b64encode(raw_sig_path.read_bytes()).decode("ascii")
        sig_path.write_text(encoded + "\n", encoding="utf-8")
    finally:
        if raw_sig_path.exists():
            raw_sig_path.unlink()


def verify_file_signature(target: Path, public_key: Path, sig_path: Path) -> None:
    if not sig_path.is_file():
        raise ValueError(f"Missing detached signature: {sig_path}")
    try:
        raw_sig_bytes = base64.b64decode(
            sig_path.read_text(encoding="utf-8").strip(), validate=True
        )
    except (OSError, ValueError, KeyError, RuntimeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Malformed base64 signature in {sig_path}: {exc}") from exc

    with tempfile.NamedTemporaryFile(
        prefix="fi-vsig-", suffix=".bin", delete=False
    ) as raw_sig:
        raw_sig.write(raw_sig_bytes)
        raw_sig_path = Path(raw_sig.name)
    try:
        proc = subprocess.run(
            [
                "openssl",
                "pkeyutl",
                "-verify",
                "-pubin",
                "-inkey",
                str(public_key),
                "-rawin",
                "-in",
                str(target),
                "-sigfile",
                str(raw_sig_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise ValueError(
                f"Detached signature verification failed for {target.name}: "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
    finally:
        if raw_sig_path.exists():
            raw_sig_path.unlink()


def build_cyclonedx_sbom(
    artifact: Path,
    digest: str,
    *,
    package_name: str,
    version: str,
    repository: str,
    commit: str,
    binaries: list[str],
) -> dict[str, Any]:
    timestamp = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    components = [
        {
            "type": "application",
            "name": binary_name,
            "version": version,
            "description": f"CLI executable shipped with {package_name}",
        }
        for binary_name in binaries
    ]
    serial_uuid = uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"https://futureagi.com/sbom/{package_name}/{version}/{digest}",
    )
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{serial_uuid}",
        "version": 1,
        "metadata": {
            "timestamp": timestamp,
            "component": {
                "type": "library",
                "name": package_name,
                "version": version,
                "licenses": [{"license": {"id": "Apache-2.0"}}],
                "hashes": [{"alg": "SHA-256", "content": digest}],
                "externalReferences": [
                    {
                        "type": "vcs",
                        "url": f"https://github.com/{repository}",
                        "comment": f"commit:{commit}",
                    }
                ],
                "properties": [
                    {"name": "futureagi:artifact_filename", "value": artifact.name},
                    {
                        "name": "futureagi:artifact_size_bytes",
                        "value": str(artifact.stat().st_size),
                    },
                ],
            },
        },
        "components": components,
    }


def build_slsa_provenance(
    artifact: Path,
    digest: str,
    *,
    tag: str,
    version: str,
    repository: str,
    commit: str,
    workflow_ref: str,
    invocation_id: str,
) -> dict[str, Any]:
    timestamp = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    return {
        "_type": IN_TOTO_STATEMENT_TYPE,
        "subject": [
            {
                "name": artifact.name,
                "digest": {"sha256": digest},
            }
        ],
        "predicateType": SLSA_PROVENANCE_V1,
        "predicate": {
            "buildDefinition": {
                "buildType": "https://actions.github.io/buildtypes/workflow/v1",
                "externalParameters": {
                    "workflow": {
                        "ref": workflow_ref,
                        "repository": f"https://github.com/{repository}",
                        "path": ".github/workflows/publish.yml",
                    },
                    "inputs": {"tag": tag, "version": version},
                },
                "resolvedDependencies": [
                    {
                        "uri": f"git+https://github.com/{repository}@refs/tags/{tag}",
                        "digest": {"gitCommit": commit},
                    }
                ],
            },
            "runDetails": {
                "builder": {"id": "https://github.com/actions/runner"},
                "metadata": {
                    "invocationId": invocation_id,
                    "startedOn": timestamp,
                    "finishedOn": timestamp,
                },
            },
        },
    }


def _add_tar_bytes(
    tar: tarfile.TarFile, arcname: str, data: bytes, *, mode: int = 0o644
) -> None:
    info = tarfile.TarInfo(arcname)
    info.size = len(data)
    info.mtime = 0
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.mode = mode
    tar.addfile(info, io.BytesIO(data))


def _collect_python_tree(pkg_dir: Path, archive_prefix: str) -> list[tuple[Path, str]]:
    if not pkg_dir.is_dir():
        return []
    entries: list[tuple[Path, str]] = []
    for src in sorted(pkg_dir.rglob("*.py")):
        if "__pycache__" in src.parts:
            continue
        rel = src.relative_to(pkg_dir).as_posix()
        entries.append((src, f"{archive_prefix}/{rel}"))
    return entries


def package_cli_archive(
    *,
    repo_root: Path,
    out_dir: Path,
    version: str,
    tag: str,
    commit: str,
) -> Path:
    """Create a deterministic CLI archive bundling the runnable launcher, fi._cli package, runtime modules, and legal files."""
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_path = out_dir / f"futureagi-cli-{version}.tar.gz"
    python_root = repo_root / "python"
    required_files = [
        python_root / "fi" / "__init__.py",
        python_root / "fi" / "_cli" / "__init__.py",
        python_root / "fi" / "_cli" / "__main__.py",
        python_root / "fi" / "_cli" / "main.py",
        python_root / "fi" / "_cli" / "evals.py",
        python_root / "fi" / "_cli" / "sandbox.py",
    ]
    for req in required_files:
        if not req.is_file():
            raise FileNotFoundError(f"Required CLI source file not found: {req}")

    manifest = {
        "name": "futureagi-cli",
        "version": version,
        "tag": tag,
        "commit": commit,
        "binaries": ["futureagi"],
        "entrypoint": "bin/futureagi",
        "module": "fi._cli",
        "license": "Apache-2.0",
    }
    launcher_script = (
        b"#!/usr/bin/env python3\n"
        b'"""Launcher for the packaged Future AGI CLI archive."""\n'
        b"from __future__ import annotations\n\n"
        b"import pathlib\n"
        b"import sys\n\n"
        b'_PYTHON_DIR = str(pathlib.Path(__file__).resolve().parents[1] / "python")\n'
        b"if _PYTHON_DIR not in sys.path:\n"
        b"    sys.path.insert(0, _PYTHON_DIR)\n\n"
        b"from fi._cli.main import main\n\n"
        b'if __name__ == "__main__":\n'
        b"    raise SystemExit(main())\n"
    )

    cli_files: list[tuple[Path, str]] = [
        (repo_root / "LICENSE", "futureagi-cli/LICENSE"),
        (repo_root / "NOTICE", "futureagi-cli/NOTICE"),
        (python_root / "fi" / "__init__.py", "futureagi-cli/python/fi/__init__.py"),
    ]
    cli_files.extend(
        _collect_python_tree(
            python_root / "fi" / "_cli", "futureagi-cli/python/fi/_cli"
        )
    )
    cli_files.extend(
        _collect_python_tree(
            python_root / "fi" / "sandbox", "futureagi-cli/python/fi/sandbox"
        )
    )
    cli_files.extend(
        _collect_python_tree(
            python_root / "fi" / "platform", "futureagi-cli/python/fi/platform"
        )
    )

    with (
        archive_path.open("wb") as raw_fh,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz_fh,
        tarfile.open(fileobj=gz_fh, mode="w") as tar,
    ):
        manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        _add_tar_bytes(
            tar, "futureagi-cli/cli-manifest.json", manifest_bytes, mode=0o644
        )
        _add_tar_bytes(tar, "futureagi-cli/bin/futureagi", launcher_script, mode=0o755)
        for src, arcname in cli_files:
            if src.is_file():
                _add_tar_bytes(tar, arcname, src.read_bytes(), mode=0o644)
    return archive_path


def generate_bundle(
    *,
    artifacts: list[Path],
    out_dir: Path,
    tag: str,
    version: str,
    package_name: str,
    commit: str,
    repository: str,
    binaries: list[str],
    signing_key: Path | None,
    allow_ephemeral_key: bool,
) -> Path:
    if not artifacts:
        raise ValueError("At least one artifact path is required.")
    for art in artifacts:
        if not art.is_file():
            raise FileNotFoundError(f"Release artifact not found: {art}")

    out_dir.mkdir(parents=True, exist_ok=True)
    priv_key, pub_key, is_temp_priv = _ensure_signing_keypair(
        out_dir,
        private_key_path=signing_key,
        allow_ephemeral_key=allow_ephemeral_key,
    )
    workflow_ref = os.environ.get(
        "GITHUB_WORKFLOW_REF",
        f"{repository}/.github/workflows/publish.yml@refs/heads/main",
    )
    invocation_id = os.environ.get("GITHUB_RUN_ID", f"local-{commit[:12]}")

    checksum_lines: list[str] = []
    artifact_entries: list[dict[str, Any]] = []

    try:
        for art in sorted(artifacts, key=lambda p: p.name):
            digest = sha256_file(art)
            sbom_path = out_dir / f"{art.name}.sbom.cdx.json"
            prov_path = out_dir / f"{art.name}.intoto.jsonl"
            sig_path = out_dir / f"{art.name}.sig"
            prov_sig_path = out_dir / f"{art.name}.intoto.jsonl.sig"

            sbom_obj = build_cyclonedx_sbom(
                art,
                digest,
                package_name=package_name,
                version=version,
                repository=repository,
                commit=commit,
                binaries=binaries,
            )
            sbom_path.write_text(
                json.dumps(sbom_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )

            prov_obj = build_slsa_provenance(
                art,
                digest,
                tag=tag,
                version=version,
                repository=repository,
                commit=commit,
                workflow_ref=workflow_ref,
                invocation_id=invocation_id,
            )
            prov_path.write_text(
                json.dumps(prov_obj, sort_keys=True) + "\n", encoding="utf-8"
            )

            sign_file(art, priv_key, sig_path)
            sign_file(prov_path, priv_key, prov_sig_path)

            checksum_lines.append(f"{digest}  {art.name}")
            checksum_lines.append(f"{sha256_file(sbom_path)}  {sbom_path.name}")
            checksum_lines.append(f"{sha256_file(prov_path)}  {prov_path.name}")
            checksum_lines.append(f"{sha256_file(sig_path)}  {sig_path.name}")
            checksum_lines.append(f"{sha256_file(prov_sig_path)}  {prov_sig_path.name}")

            artifact_entries.append(
                {
                    "filename": art.name,
                    "sha256": digest,
                    "size_bytes": art.stat().st_size,
                    "sbom": sbom_path.name,
                    "provenance": prov_path.name,
                    "signature": sig_path.name,
                    "provenance_signature": prov_sig_path.name,
                }
            )
    finally:
        if is_temp_priv and priv_key.exists():
            priv_key.unlink()

    sums_path = out_dir / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")

    metadata = {
        "schema_version": "1.0",
        "tag": tag,
        "version": version,
        "package": package_name,
        "repository": repository,
        "commit": commit,
        "public_key": pub_key.name,
        "public_key_sha256": sha256_file(pub_key),
        "checksums_file": sums_path.name,
        "artifacts": artifact_entries,
        "verification": {
            "command": (
                "python3 .github/scripts/release_provenance.py verify "
                f"--out-dir <bundle_dir> --public-key <bundle_dir>/{pub_key.name} --artifacts <archive_paths...>"
            ),
            "docs": "docs/release-verification.md",
        },
    }
    meta_path = out_dir / "release-metadata.json"
    meta_path.write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return meta_path


def verify_bundle(
    *, artifacts: list[Path], out_dir: Path, public_key: Path | None
) -> dict[str, Any]:
    meta_path = out_dir / "release-metadata.json"
    sums_path = out_dir / "SHA256SUMS.txt"
    if not meta_path.is_file():
        raise ValueError(f"Missing release metadata file: {meta_path}")
    if not sums_path.is_file():
        raise ValueError(f"Missing checksums manifest: {sums_path}")

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    pub_path = public_key or (
        out_dir / str(meta.get("public_key", "release-signing-public.pem"))
    )
    if not pub_path.is_file():
        raise ValueError(f"Missing public signing key: {pub_path}")

    if (
        meta.get("public_key_sha256")
        and sha256_file(pub_path) != meta["public_key_sha256"]
    ):
        raise ValueError("Public key SHA-256 does not match release-metadata.json")

    sums_map: dict[str, str] = {}
    for raw_line in sums_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise ValueError(f"Malformed SHA256SUMS line: {line}")
        sums_map[parts[1].strip()] = parts[0].strip()

    art_by_name = {art.name: art for art in artifacts}
    meta_entries = meta.get("artifacts") or []
    if not meta_entries:
        raise ValueError("release-metadata.json lists no artifacts")

    verified_count = 0
    for entry in meta_entries:
        fname = str(entry["filename"])
        if fname not in art_by_name:
            raise ValueError(
                f"Shipped artifact missing from verification inputs: {fname}"
            )
        art = art_by_name[fname]
        actual_digest = sha256_file(art)

        if actual_digest != entry["sha256"]:
            raise ValueError(
                f"Digest mismatch for {fname}: expected {entry['sha256']}, got {actual_digest}"
            )
        if sums_map.get(fname) != actual_digest:
            raise ValueError(f"SHA256SUMS mismatch for {fname}")

        sbom_path = out_dir / str(entry["sbom"])
        if not sbom_path.is_file():
            raise ValueError(f"Missing SBOM file for {fname}: {sbom_path}")
        if sums_map.get(sbom_path.name) != sha256_file(sbom_path):
            raise ValueError(f"SHA256SUMS mismatch for SBOM {sbom_path.name}")
        sbom = json.loads(sbom_path.read_text(encoding="utf-8"))
        if sbom.get("bomFormat") != "CycloneDX":
            raise ValueError(
                f"Unexpected SBOM format in {sbom_path.name}: {sbom.get('bomFormat')}"
            )
        serial_number = sbom.get("serialNumber")
        if not isinstance(serial_number, str) or not _CYCLONEDX_SERIAL_RE.match(
            serial_number
        ):
            raise ValueError(
                f"Invalid CycloneDX serialNumber in {sbom_path.name}: {serial_number!r}"
            )
        parsed_serial = uuid.UUID(serial_number.removeprefix("urn:uuid:"))
        if parsed_serial.variant != uuid.RFC_4122:
            raise ValueError(
                f"Non-RFC-4122 CycloneDX serialNumber in {sbom_path.name}: {serial_number!r}"
            )
        sbom_hashes = (sbom.get("metadata") or {}).get("component", {}).get(
            "hashes"
        ) or []
        sbom_sha = next(
            (h.get("content") for h in sbom_hashes if h.get("alg") == "SHA-256"), None
        )
        if sbom_sha != actual_digest:
            raise ValueError(
                f"SBOM digest mismatch for {fname}: expected {actual_digest}, got {sbom_sha}"
            )

        prov_path = out_dir / str(entry["provenance"])
        if not prov_path.is_file():
            raise ValueError(f"Missing provenance file for {fname}: {prov_path}")
        if sums_map.get(prov_path.name) != sha256_file(prov_path):
            raise ValueError(f"SHA256SUMS mismatch for provenance {prov_path.name}")
        prov = json.loads(prov_path.read_text(encoding="utf-8").strip())
        if (
            prov.get("_type") != IN_TOTO_STATEMENT_TYPE
            or prov.get("predicateType") != SLSA_PROVENANCE_V1
        ):
            raise ValueError(f"Invalid provenance statement schema in {prov_path.name}")
        subjects = prov.get("subject") or []
        if not any(
            s.get("name") == fname
            and (s.get("digest") or {}).get("sha256") == actual_digest
            for s in subjects
        ):
            raise ValueError(f"Provenance subject digest mismatch for {fname}")

        sig_path = out_dir / str(entry["signature"])
        prov_sig_path = out_dir / str(entry["provenance_signature"])
        verify_file_signature(art, pub_path, sig_path)
        verify_file_signature(prov_path, pub_path, prov_sig_path)
        verified_count += 1

    if verified_count != len(art_by_name):
        raise ValueError(
            f"Verification input count mismatch: {len(art_by_name)} artifacts provided, {verified_count} attested."
        )
    return {
        "verified": verified_count,
        "tag": meta.get("tag"),
        "version": meta.get("version"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    pkg_p = sub.add_parser("package-cli", help="Build standalone CLI archive")
    pkg_p.add_argument("--repo-root", type=Path, default=Path("."))
    pkg_p.add_argument("--out-dir", type=Path, required=True)
    pkg_p.add_argument("--version", required=True)
    pkg_p.add_argument("--tag", required=True)
    pkg_p.add_argument("--commit", required=True)

    gen_p = sub.add_parser(
        "generate", help="Generate detached signatures, SBOMs, provenance, and metadata"
    )
    gen_p.add_argument("--artifacts", type=Path, nargs="+", required=True)
    gen_p.add_argument("--out-dir", type=Path, required=True)
    gen_p.add_argument("--tag", required=True)
    gen_p.add_argument("--version", required=True)
    gen_p.add_argument("--package", required=True)
    gen_p.add_argument("--commit", required=True)
    gen_p.add_argument(
        "--repository",
        default=os.environ.get("GITHUB_REPOSITORY", "future-agi/futureagi-sdk"),
    )
    gen_p.add_argument(
        "--binaries", nargs="*", default=["futureagi", "futureagi-telemetry"]
    )
    gen_p.add_argument("--signing-key", type=Path, default=None)
    gen_p.add_argument("--allow-ephemeral-key", action="store_true")

    ver_p = sub.add_parser(
        "verify", help="Verify detached signatures, SBOMs, provenance, and checksums"
    )
    ver_p.add_argument("--artifacts", type=Path, nargs="+", required=True)
    ver_p.add_argument("--out-dir", type=Path, required=True)
    ver_p.add_argument("--public-key", type=Path, default=None)

    args = parser.parse_args(argv)
    try:
        if args.command == "package-cli":
            archive = package_cli_archive(
                repo_root=args.repo_root,
                out_dir=args.out_dir,
                version=args.version,
                tag=args.tag,
                commit=args.commit,
            )
            print(f"packaged standalone CLI archive: {archive}")
            return 0
        if args.command == "generate":
            meta = generate_bundle(
                artifacts=args.artifacts,
                out_dir=args.out_dir,
                tag=args.tag,
                version=args.version,
                package_name=args.package,
                commit=args.commit,
                repository=args.repository,
                binaries=list(args.binaries),
                signing_key=args.signing_key,
                allow_ephemeral_key=bool(args.allow_ephemeral_key),
            )
            print(f"generated release provenance bundle: {meta}")
            return 0
        res = verify_bundle(
            artifacts=args.artifacts,
            out_dir=args.out_dir,
            public_key=args.public_key,
        )
        print(
            f"verified {res['verified']} release artifact(s) for {res['tag']} ({res['version']})"
        )
        return 0
    except (OSError, ValueError, KeyError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
