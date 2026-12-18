# Release Artifact Verification (Signatures, SBOM & Provenance)

Every SDK and CLI release built by `.github/workflows/publish.yml` generates, verifies, and publishes the following supply-chain artifacts before publishing to PyPI or npm:

- **Detached cryptographic signature** (`<artifact>.sig`) and provenance signature (`<artifact>.intoto.jsonl.sig`) signed with Ed25519 via OpenSSL using the configured CI release signing key (`RELEASE_SIGNING_PRIVATE_KEY`; release signing fails closed if the key is absent).
- **SLSA v1.0 in-toto provenance statement** (`<artifact>.intoto.jsonl`) binding the exact artifact SHA-256 digest to the release commit, tag, and GitHub Actions workflow.
- **CycloneDX 1.5 SBOM** (`<artifact>.sbom.cdx.json`) with an RFC-4122 UUIDv5 `serialNumber` (`urn:uuid:...`) tied directly to the exact artifact SHA-256 digest (`metadata.component.hashes`).
- **Digest manifest & release metadata** (`SHA256SUMS.txt` and `release-metadata.json`) recording every shipped artifact's SHA-256, byte size, public key digest, and verification command.

Each publish run uploads the verification bundle both as a GitHub Actions workflow artifact (`release-provenance-<tag>`) and as assets attached to the GitHub Release for `<tag>`.

## Clean-Install Verification Steps

1. Download the release archive(s) and verification bundle from the GitHub Release for the tag (for example `python-v0.9.0` or `typescript-v0.4.0`):

```bash
gh release download python-v0.9.0 \
  --repo future-agi/futureagi-sdk \
  --dir ./release-provenance
```

   Alternatively, download the `release-provenance-<tag>` workflow artifact from the corresponding `Publish` GitHub Actions run alongside the wheel/sdist or npm tarball.

2. Verify checksums, CycloneDX 1.5 SBOM serial number & digest binding, SLSA v1.0 provenance subject digest, and detached Ed25519 signatures against the exact downloaded bytes:

```bash
python3 .github/scripts/release_provenance.py verify \
  --out-dir ./release-provenance \
  --public-key ./release-provenance/release-signing-public.pem \
  --artifacts \
    ./release-provenance/futureagi-0.9.0-py3-none-any.whl \
    ./release-provenance/futureagi-0.9.0.tar.gz \
    ./release-provenance/futureagi-cli-0.9.0.tar.gz
```

3. For standalone OpenSSL signature verification of a single archive:

```bash
(cd ./release-provenance && sha256sum -c SHA256SUMS.txt --ignore-missing)
base64 -d ./release-provenance/futureagi-cli-0.9.0.tar.gz.sig > /tmp/archive.sig.bin
openssl pkeyutl -verify -pubin \
  -inkey ./release-provenance/release-signing-public.pem \
  -rawin \
  -in ./release-provenance/futureagi-cli-0.9.0.tar.gz \
  -sigfile /tmp/archive.sig.bin
```

4. Extract and run the packaged CLI archive after verification:

```bash
tar -xzf ./release-provenance/futureagi-cli-0.9.0.tar.gz -C ./cli-extract
./cli-extract/futureagi-cli/bin/futureagi --help
# Or invoke as a Python module:
PYTHONPATH=./cli-extract/futureagi-cli/python python3 -m fi._cli --help
```

Verification fails closed if any byte of the archive, SBOM, provenance statement, or detached signature has been altered.
