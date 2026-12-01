"""Generated bundle and secret comparison calls, without a live backend."""

import asyncio
import json

import httpx
import pytest
from fi.platform import AsyncClient, Client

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
