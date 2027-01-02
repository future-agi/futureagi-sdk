# Release Artifact Verification (Signatures, SBOM & Provenance)

When the release signing key (`RELEASE_SIGNING_PRIVATE_KEY`) is configured, `.github/workflows/publish.yml` generates, verifies, and publishes the following supply-chain artifacts before publishing to PyPI or npm, and any failure in this step stops the release. Without the key, a release has none of them, and the workflow run says so with a warning and in its summary. PyPI and npm publish through trusted publishing in both cases.

- **Detached cryptographic signature** (`<artifact>.sig`) and provenance signature (`<artifact>.intoto.jsonl.sig`) signed with Ed25519 via OpenSSL using the release signing key.
- **SLSA v1.0 in-toto provenance statement** (`<artifact>.intoto.jsonl`) binding the exact artifact SHA-256 digest to the release commit, tag, and GitHub Actions workflow.
- **CycloneDX 1.5 SBOM** (`<artifact>.sbom.cdx.json`) with an RFC-4122 UUIDv5 `serialNumber` (`urn:uuid:...`) tied directly to the exact artifact SHA-256 digest (`metadata.component.hashes`).
- **Digest manifest & release metadata** (`SHA256SUMS.txt` and `release-metadata.json`) recording every shipped artifact's SHA-256, byte size, public key digest, and verification command.

Each signed publish run uploads the verification bundle both as a GitHub Actions workflow artifact (`release-provenance-<tag>`) and as assets attached to the GitHub Release for `<tag>`.

## Clean-Install Verification Steps

These steps apply to releases that have `release-metadata.json` among their files on the GitHub Release page. A release without it has no verification bundle and no `futureagi-cli-<version>.tar.gz`. Check the attestation of its registry instead:

```bash
# Python: the wheel on PyPI
uvx pypi-attestations verify pypi \
  --repository https://github.com/future-agi/futureagi-sdk \
  pypi:futureagi-<version>-py3-none-any.whl

# TypeScript: in a project that has @future-agi/sdk installed
npm audit signatures
```

In all commands, replace `<version>` with the version of the release, such as `1.2.3`.

1. Download the release archive(s) and verification bundle from the GitHub Release for the tag, `python-v<version>` or `typescript-v<version>`. Releases up to 0.10.0 (Python) and 0.5.0 (TypeScript) have no files to download, and 0.10.0 and 0.5.0 are tags that were not published to PyPI or npm:

```bash
gh release download python-v<version> \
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
    ./release-provenance/futureagi-<version>-py3-none-any.whl \
    ./release-provenance/futureagi-<version>.tar.gz \
    ./release-provenance/futureagi-cli-<version>.tar.gz
```

3. For standalone OpenSSL signature verification of a single archive:

```bash
(cd ./release-provenance && sha256sum -c SHA256SUMS.txt --ignore-missing)
base64 -d ./release-provenance/futureagi-cli-<version>.tar.gz.sig > /tmp/archive.sig.bin
openssl pkeyutl -verify -pubin \
  -inkey ./release-provenance/release-signing-public.pem \
  -rawin \
  -in ./release-provenance/futureagi-cli-<version>.tar.gz \
  -sigfile /tmp/archive.sig.bin
```

4. Extract and run the packaged CLI archive after verification:

   `futureagi-cli-<version>.tar.gz` bundles the executable launcher (`bin/futureagi-py`), the full `fi` Python package (`python/fi/`), `README.txt`, `requirements.txt` (derived from `python/pyproject.toml`), `LICENSE`, and `NOTICE`.
   `--help` works with the Python standard library alone; executing live CLI commands (`sandbox`, `evals`, etc.) requires Python `>3.9` and the third-party runtime dependencies declared in `futureagi-cli/requirements.txt` (including `httpx`, `requests`, `pydantic`, `jsonschema`, `anyio`, `urllib3`, `pandas`, `numpy`, `scipy`, and `requests-futures`).

```bash
mkdir -p ./cli-extract
tar -xzf ./release-provenance/futureagi-cli-<version>.tar.gz -C ./cli-extract
python3 -m venv ./cli-venv
./cli-venv/bin/pip install -r ./cli-extract/futureagi-cli/requirements.txt

# Run the packaged launcher with the prepared Python environment:
./cli-venv/bin/python ./cli-extract/futureagi-cli/bin/futureagi-py --help
./cli-venv/bin/python ./cli-extract/futureagi-cli/bin/futureagi-py sandbox --help

# Or activate the virtualenv and invoke directly or as a Python module:
source ./cli-venv/bin/activate
./cli-extract/futureagi-cli/bin/futureagi-py --help
PYTHONPATH=./cli-extract/futureagi-cli/python python3 -m fi._cli --help
```

   Alternatively, install the verified Python wheel (or PyPI package), which installs both the third-party runtime dependencies and the `futureagi-py` command (up to 0.9.0 the wheel installs no command):

```bash
pip install ./release-provenance/futureagi-<version>-py3-none-any.whl
# Or from PyPI:
pip install futureagi==<version>
futureagi-py --help
```

Verification fails closed if any byte of the archive, SBOM, provenance statement, or detached signature has been altered.
