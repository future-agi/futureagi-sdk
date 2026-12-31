"""The generated reference's Python examples bind to the real client (python/consumer/docs_examples.py)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest
from fi.platform import Client, ResponseValidationError

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "python" / "consumer"))

import docs_examples  # noqa: E402

REFERENCE = ROOT / "docs" / "sdk-reference"


def test_every_python_example_binds_to_the_real_method_signature() -> None:
    problems = docs_examples.check(REFERENCE)
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize(
    ("page", "operation", "sent"),
    [
        ("datasets", "datasets.cells.update", {"new_value": "Corrected answer"}),
        ("prompts", "prompts.run", {"version": "v1", "is_run": "prompt"}),
        ("prompts", "prompts.get_by_name", {"name": "your-prompt-name"}),
        ("prompts", "prompts.labels.get_template", {"name": "your-prompt-name", "label": "Production"}),
        ("prompts", "prompts.labels.for_template", {"template_name": "your-prompt-name"}),
    ],
)
def test_examples_send_what_the_server_requires(page: str, operation: str, sent: dict[str, str]) -> None:
    section = (REFERENCE / f"{page}.mdx").read_text(encoding="utf-8").split(f"### {operation}\n", 1)[1]
    python, typescript = (section.split(f"```{fence}\n", 1)[1].split("\n```", 1)[0] for fence in ("python Python", "typescript TypeScript"))
    requests: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"status": True, "result": "ok"})

    client = Client(
        api_key="k", secret_key="s", base_url="https://api.example.test", max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(answer))
    )
    try:
        exec(python, {"client": client})
    except ResponseValidationError:
        pass  # only the request matters here
    values = json.loads(requests[0].content) if requests[0].content else dict(requests[0].url.params)
    assert {name: values.get(name) for name in sent} == sent
    for name, value in sent.items():
        assert f'{name}: "{value}"' in typescript


def test_the_checker_catches_a_wrong_keyword_and_a_missing_method(
    tmp_path: Path,
) -> None:
    (tmp_path / "bad.mdx").write_text(
        "<CodeGroup>\n```python Python\nresult = client.datasets.get(dataset_id=1, nope=2)\n```\n</CodeGroup>\n"
        "<CodeGroup>\n```python Python\nresult = client.datasets.frobnicate()\n```\n</CodeGroup>\n"
        "<CodeGroup>\n```python Python\nfrom fi.platform import NoSuchError\n```\n</CodeGroup>\n"
        '<Expandable title="Signature">\n```python Python\nclient.datasets.get(\n    dataset_id: str,\n    *,\n)\n```\n</Expandable>\n'
    )
    problems = docs_examples.check(tmp_path)
    assert any("nope" in p for p in problems)
    assert any("frobnicate" in p for p in problems)
    assert any("import example fails" in p for p in problems)
