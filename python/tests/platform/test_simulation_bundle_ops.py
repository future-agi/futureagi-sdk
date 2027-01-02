"""Generated bundle and secret comparison calls, without a live backend."""

import asyncio
import json

import httpx
import pytest
from fi.platform import APIError, AsyncClient, Client, RateLimitError
from fi.platform._transport import with_idempotency_key
from tests.platform.test_generator import CATALOG, CONTRACT

from sdkgen import generator as generate

BUNDLE = {
    "bundle_artifact_id": "11111111-1111-4111-8111-111111111111",
    "digest": "sha256:" + "a" * 64,
    "source_digest": "sha256:" + "b" * 64,
    "generator_version": "2.0.0",
}
STATUSES = {"NEW_KEY": "new", "SAME_KEY": "unchanged", "CHANGED_KEY": "different"}


def test_bundle_and_compare_catalog_contract():
    ops = {op.id: op for op in generate.load(CONTRACT, CATALOG)}
    upload = ops["simulation.jobs.upload_bundle"]
    file = next(p for p in upload.params if p.name == "file")
    assert file.required and file.location == "body" and file.schema["type"] == "file"
    compare = ops["simulation.environments.secrets.compare"]
    values = next(p for p in compare.params if p.name == "values")
    assert values.required and values.location == "body"
    source = CONTRACT["definitions"]["HarnessSource"]["properties"]
    assert "bundle" in source["kind"]["enum"]
    assert source["bundle_artifact_id"]["format"] == "uuid"


@pytest.mark.parametrize("asynchronous", [False, True])
def test_bundle_and_compare_wire_calls(asynchronous, caplog, capsys):
    seen = []
    # Synthetic values only; do not expose request contents in assertion output.
    values = {name: "synthetic-" + str(i) for i, name in enumerate(STATUSES)}

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/bundles/"):
            assert request.method == "POST"
            assert request.headers["content-type"].startswith("multipart/form-data;")
            assert b'name="file"; filename="authoring.tgz"' in request.content
            assert b"authoring-archive-bytes" in request.content
            return httpx.Response(201, json=BUNDLE)
        assert request.method == "POST"
        assert request.url.path == "/simulate/api/harness-environments/env-1/secrets/compare/"
        if json.loads(request.content) != {"values": values}:
            pytest.fail("Secret comparison request shape mismatch", pytrace=False)
        return httpx.Response(200, json=STATUSES)

    kwargs = dict(api_key="k", secret_key="s", base_url="http://backend.test", strict_responses=True)
    upload = ("authoring.tgz", b"authoring-archive-bytes")
    if asynchronous:
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
                async with AsyncClient(http_client=http, **kwargs) as client:
                    bundle = await client.simulation.jobs.upload_bundle(file=upload)
                    result = await client.simulation.environments.secrets.compare("env-1", values=values)
                    return bundle, result
        bundle, result = asyncio.run(run())
    else:
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            with Client(http_client=http, **kwargs) as client:
                bundle = client.simulation.jobs.upload_bundle(file=upload)
                result = client.simulation.environments.secrets.compare("env-1", values=values)
    assert bundle.bundle_artifact_id == BUNDLE["bundle_artifact_id"]
    assert bundle.digest == BUNDLE["digest"]
    assert bundle.source_digest == BUNDLE["source_digest"]
    assert bundle.generator_version == BUNDLE["generator_version"]
    assert result.model_dump() == STATUSES
    assert len(seen) == 2
    output = capsys.readouterr()
    if any(value in output.out + output.err + caplog.text + repr(result) for value in values.values()):
        pytest.fail("Secret value leaked", pytrace=False)


def _call(asynchronous, handler, invoke):
    kwargs = dict(api_key="k", secret_key="s", base_url="https://backend.test", strict_responses=True)
    if asynchronous:
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
                async with AsyncClient(http_client=http, **kwargs) as client:
                    return await invoke(client)
        return asyncio.run(run())
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        with Client(http_client=http, **kwargs) as client:
            return invoke(client)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_upload_secret_file(asynchronous):
    response = {
        "environment_name": "SERVICE_CREDENTIALS",
        "secret_ref": {"manager": "platform-vault", "key": "staged-file", "version": "1", "purpose": "target_provider"},
        "size": 16,
    }

    def handler(request):
        assert request.method == "POST"
        assert request.url.path == "/simulate/api/harness-jobs/secret-files/"
        assert request.headers["content-type"].startswith("multipart/form-data;")
        assert b'name="environment_name"\r\n\r\nSERVICE_CREDENTIALS' in request.content
        assert b'name="file"; filename="credential.bin"' in request.content
        assert b"credential-bytes" in request.content
        return httpx.Response(201, json=response)

    result = _call(asynchronous, handler, lambda c: c.simulation.jobs.upload_secret_file(
        file=("credential.bin", b"credential-bytes"), environment_name="SERVICE_CREDENTIALS",
    ))
    assert result.environment_name == response["environment_name"]
    assert result.secret_ref.model_dump() == response["secret_ref"]
    assert result.size == response["size"]


@pytest.mark.parametrize("asynchronous", [False, True])
def test_open_bundle_file_is_replayed_in_full_after_429(asynchronous, tmp_path):
    archive = tmp_path / "authoring.tgz"
    content = b"complete-archive-contents" * 1024
    archive.write_bytes(content)
    attempts = []

    def handler(request):
        assert request.method == "POST"
        assert request.url.path == "/simulate/api/harness-jobs/bundles/"
        assert b'name="file"; filename="authoring.tgz"' in request.content
        assert request.content.count(content) == 1
        attempts.append(request)
        if len(attempts) == 1:
            return httpx.Response(429, json={"detail": "Throttled"}, headers={"Retry-After": "0"})
        return httpx.Response(201, json=BUNDLE)

    with archive.open("rb") as stream:
        result = _call(asynchronous, handler, lambda c: c.simulation.jobs.upload_bundle(file=stream, options=with_idempotency_key(None, "bundle-key")))
    assert len(attempts) == 2
    assert result.bundle_artifact_id == BUNDLE["bundle_artifact_id"]


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("status,code", [(422, "bundle_archive_invalid"), (500, "server_error")])
def test_bundle_errors_are_not_retried(asynchronous, status, code):
    attempts = []

    def handler(request):
        attempts.append(request)
        return httpx.Response(status, json={"error": code, "message": "Upload refused"})

    with pytest.raises(APIError) as raised:
        _call(asynchronous, handler, lambda c: c.simulation.jobs.upload_bundle(file=b"archive"))
    assert raised.value.status_code == status
    assert raised.value.code == code
    assert len(attempts) == 1


@pytest.mark.parametrize("asynchronous", [False, True])
def test_compare_error_does_not_include_candidate_values(asynchronous, caplog, capsys):
    candidate = "synthetic-private-candidate"

    def handler(request):
        assert json.loads(request.content) == {"values": {"TOKEN": candidate}}
        return httpx.Response(400, json={"detail": "Invalid credential names"})

    with pytest.raises(APIError) as raised:
        _call(asynchronous, handler, lambda c: c.simulation.environments.secrets.compare("env-1", values={"TOKEN": candidate}))
    assert raised.value.status_code == 400
    output = capsys.readouterr()
    assert candidate not in str(raised.value) + repr(raised.value) + output.out + output.err + caplog.text


@pytest.mark.parametrize("asynchronous", [False, True])
def test_compare_does_not_retry_after_429(asynchronous):
    attempts = []

    def handler(request):
        assert json.loads(request.content) == {"values": {"TOKEN": "synthetic"}}
        attempts.append(request)
        return httpx.Response(429, json={"detail": "Throttled"}, headers={"Retry-After": "0"})

    with pytest.raises(RateLimitError):
        _call(asynchronous, handler, lambda c: c.simulation.environments.secrets.compare("env-1", values={"TOKEN": "synthetic"}))
    assert len(attempts) == 1
