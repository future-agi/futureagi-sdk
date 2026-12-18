# Release Artifact Verification (Signatures, SBOM & Provenance)

Every SDK and standalone CLI release built by `.github/workflows/publish.yml` generates and verifies the following supply-chain artifacts before publishing to PyPI or npm:

- **Detached cryptographic signature** (`<artifact>.sig`) and provenance signature (`<artifact>.intoto.jsonl.sig`) signed with Ed25519 via OpenSSL (`RELEASE_SIGNING_PRIVATE_KEY` in CI).
- **SLSA v1.0 in-toto provenance statement** (`<artifact>.intoto.jsonl`) binding the exact artifact SHA-256 digest to the release commit, tag, and GitHub Actions workflow.
- **CycloneDX 1.5 SBOM** (`<artifact>.sbom.cdx.json`) tied directly to the exact artifact SHA-256 digest (`metadata.component.hashes`).
- **Digest manifest & release metadata** (`SHA256SUMS.txt` and `release-metadata.json`) recording every shipped artifact's SHA-256, byte size, public key digest, and verification command.

## Clean-Install Verification Steps

1. Download the release archive(s) (wheel, sdist, npm tarball, or `futureagi-cli-<version>.tar.gz`) along with the provenance bundle directory (`SHA256SUMS.txt`, `release-metadata.json`, `release-signing-public.pem`, `*.sig`, `*.sbom.cdx.json`, and `*.intoto.jsonl`).
2. Verify checksums, SBOM digest binding, SLSA v1.0 provenance subject digest, and detached Ed25519 signatures against the exact downloaded bytes:

```bash
python3 .github/scripts/release_provenance.py verify   --out-dir ./release-provenance   --public-key ./release-provenance/release-signing-public.pem   --artifacts ./futureagi-0.9.0-py3-none-any.whl ./futureagi-cli-0.9.0.tar.gz
```

3. For standalone OpenSSL signature verification of a single archive:

```bash
sha256sum -c ./release-provenance/SHA256SUMS.txt --ignore-missing
base64 -d ./release-provenance/futureagi-cli-0.9.0.tar.gz.sig > /tmp/archive.sig.bin
openssl pkeyutl -verify -pubin   -inkey ./release-provenance/release-signing-public.pem   -rawin   -in ./futureagi-cli-0.9.0.tar.gz   -sigfile /tmp/archive.sig.bin
```

Verification fails closed if any byte of the archive, SBOM, provenance statement, or detached signature has been altered.
