"""Verify README code blocks, links, TOC anchors, licenses, and packaging invariants."""

from __future__ import annotations

import ast
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
ROOT_README = REPO_ROOT / "README.md"
PY_README = REPO_ROOT / "python" / "README.md"
TS_README = REPO_ROOT / "typescript" / "futureagi" / "README.md"
PYPROJECT = REPO_ROOT / "python" / "pyproject.toml"
TS_PACKAGE_JSON = REPO_ROOT / "typescript" / "futureagi" / "package.json"


@pytest.mark.parametrize("path", [ROOT_README, PY_README], ids=["root", "python"])
def test_the_knowledge_base_example_updates_only_a_finished_one(monkeypatch, path):
    """The platform refuses an update while it reads the files of the knowledge base."""
    import fi.kb

    waited, calls = [], []

    class FakeKnowledgeBase:
        def __init__(self, kb_name=None, fi_api_key=None, fi_secret_key=None):
            assert fi_api_key and fi_secret_key
            self.kb = SimpleNamespace(id="kb-1", name="product_docs", files=["a"], status=self.now())

        @staticmethod
        def now():
            return "Completed" if len(waited) >= 3 else "Processing"

        def create_kb(self, name, file_paths):
            calls.append("create")
            return self

        def update_kb(self, kb_name, file_paths):
            assert self.now() == "Completed"
            calls.append("update")
            return self

        def delete_files_from_kb(self, **_):
            calls.append("delete files")

        def delete_kb(self, kb_ids):
            calls.append("delete")

    monkeypatch.setattr(fi.kb, "KnowledgeBase", FakeKnowledgeBase)
    monkeypatch.setattr("time.sleep", waited.append)
    example = next(f for f in _extract_python_fences(path.read_text(encoding="utf-8")) if "create_kb(" in f)

    exec(compile(example, f"{path.name}#knowledge-base", "exec"), {})

    assert calls == ["create", "update", "delete files", "delete"]


def _extract_python_fences(markdown: str) -> list[str]:
    return re.findall(r"```python\r?\n(.*?)\r?\n```", markdown, re.DOTALL)


def _github_anchor(heading: str) -> str:
    # GitHub heading slug algorithm: lowercase, keep word chars/spaces/hyphens, strip emojis/punctuation, spaces -> hyphen
    cleaned = heading.strip().lower()
    cleaned = re.sub(r"[^\w\s-]", "", cleaned, flags=re.UNICODE)
    cleaned = cleaned.replace(" ", "-")
    return cleaned


def test_all_python_fences_in_both_readmes_parse():
    for path in (ROOT_README, PY_README):
        text = path.read_text(encoding="utf-8")
        fences = _extract_python_fences(text)
        assert len(fences) >= 4, f"Expected python code fences in {path}"
        for idx, code in enumerate(fences, start=1):
            try:
                ast.parse(code)
            except SyntaxError as exc:
                raise AssertionError(f"{path.name} python fence #{idx} failed to parse: {exc}\n{code}") from exc


def test_root_and_python_readmes_share_canonical_examples_and_guidance():
    root_text = ROOT_README.read_text(encoding="utf-8").replace("\r\n", "\n")
    py_text = PY_README.read_text(encoding="utf-8").replace("\r\n", "\n")

    root_fences = _extract_python_fences(root_text)
    py_fences = _extract_python_fences(py_text)

    # Dataset, Prompt Workbench, A/B testing, and Sandbox Python examples match verbatim
    for marker in (
        "DatasetConfig(name=\"qa_dataset\"",
        "client.create_label(\"variant-a\")",
        "Prompt.get_template_by_name(\"customer_support\", label=\"variant-a\")",
        "from fi import FutureAGIClient",
    ):
        root_match = [f for f in root_fences if marker in f]
        py_match = [f for f in py_fences if marker in f]
        assert root_match and py_match, f"Missing canonical example containing {marker!r}"
        assert root_match[0] == py_match[0], f"README.md and python/README.md drifted for {marker!r}"

    # Shared requirements line and co-install guidance appear in both
    req_line = "**Requirements:** Python > 3.9 (3.10+ recommended) | Node.js >= 18"
    assert req_line in root_text
    assert req_line in py_text
    assert "pip install --force-reinstall --no-deps futureagi" in root_text
    assert "pip install --force-reinstall --no-deps futureagi" in py_text
    assert "python3 -m venv" in root_text
    assert "python3 -m venv" in py_text


def test_the_prompt_example_shows_the_result_that_compile_gives():
    from fi.prompt import Prompt, PromptTemplate

    for path in (ROOT_README, PY_README):
        (snippet,) = [f for f in _extract_python_fences(path.read_text(encoding="utf-8")) if "print(compiled)" in f]
        (messages,) = [
            ast.literal_eval(node.value)
            for node in ast.parse(snippet).body
            if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "client.template.messages"
        ]
        shown = snippet.split("print(compiled)\n# ")[1].splitlines()[0]
        # With an id the template is used as given, and nothing is fetched.
        template = PromptTemplate(id="00000000-0000-4000-8000-000000000001", name="customer_support", messages=messages)
        client = Prompt(template, fi_api_key="example-key", fi_secret_key="example-secret")
        assert str(client.compile(customer_name="Bob", issue_type="refund")) == shown


def test_root_readme_toc_anchors_exist():
    text = ROOT_README.read_text(encoding="utf-8").replace("\r\n", "\n")
    headings = re.findall(r"^#{1,6}\s+(.+)$", text, re.MULTILINE)
    anchors = {_github_anchor(h) for h in headings}

    toc_match = re.search(r"## 📖 Table of Contents\n(.*?)\n---", text, re.DOTALL)
    assert toc_match, "Table of Contents section missing"
    toc_links = re.findall(r"\[[^\]]+\]\(#([^)]+)\)", toc_match.group(1))
    assert len(toc_links) >= 10
    missing = [slug for slug in toc_links if slug not in anchors]
    assert not missing, f"Dead TOC anchors in README.md: {missing}"


def test_both_readmes_name_simulation_as_a_feature():
    assert "- **🤖 Simulate** — " in ROOT_README.read_text(encoding="utf-8")
    assert "- **🤖 Simulate your AI system** — " in PY_README.read_text(encoding="utf-8")


def test_no_broken_links_secret_echoes_wrong_licenses_or_internal_notes():
    root_text = ROOT_README.read_text(encoding="utf-8")
    py_text = PY_README.read_text(encoding="utf-8")
    ts_text = TS_README.read_text(encoding="utf-8")
    contributing = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    chooser = (REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "config.yml").read_text(encoding="utf-8")

    forbidden = [
        "https://docs.futureagi.com/get-started/quickstart",
        "https://docs.futureagi.com/future-agi/get-started/dataset/adding-dataset/using-sdk",
        "https://docs.futureagi.com/products/prompt/how-to/prompt-workbench-using-sdk",
        "https://github.com/future-agi/futureagi-sdk/discussions",
        "https://discord.gg/UjZ2gRT5p",
        "echo $FI_API_KEY",
        "echo $FI_SECRET_KEY",
        "@futureagi/sdk",
        "LICENSE.md",
        "MIT License",
        "BSD-style",
        "pending the next lane pass",
        "owned outside this lane",
        "cloud-qualified",
        "Python >= 3.6",
        "Node.js >= 14",
        "Node 14+",
    ]
    assert "Preview source build only" not in root_text + py_text
    for name, content in (
        ("README.md", root_text),
        ("python/README.md", py_text),
        ("typescript/futureagi/README.md", ts_text),
        ("CONTRIBUTING.md", contributing),
        (".github/ISSUE_TEMPLATE/config.yml", chooser),
    ):
        for bad in forbidden:
            assert bad not in content, f"Forbidden string {bad!r} still present in {name}"

    for expected_url in (
        "https://docs.futureagi.com/docs/sdk",
        "https://docs.futureagi.com/docs/dataset/guides/create-a-dataset",
        "https://docs.futureagi.com/docs/prompt/reference/sdk-api",
        "[Changelog](https://github.com/future-agi/futureagi-sdk/releases)",
    ):
        assert expected_url in root_text
        assert expected_url in py_text

    assert "https://discord.gg/n2tCUKBkAw" in contributing
    assert "https://discord.gg/n2tCUKBkAw" in chooser


def test_license_and_metadata_across_python_and_typescript_packages():
    root_license = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    root_notice = (REPO_ROOT / "NOTICE").read_text(encoding="utf-8")
    assert "Apache License" in root_license

    for subdir in (REPO_ROOT / "python", REPO_ROOT / "typescript" / "futureagi"):
        assert (subdir / "LICENSE").read_text(encoding="utf-8") == root_license
        assert (subdir / "NOTICE").read_text(encoding="utf-8") == root_notice

    pyproj = PYPROJECT.read_text(encoding="utf-8")
    assert "license = \"Apache-2.0\"" in pyproj
    assert "[tool.poetry.urls]" in pyproj
    assert "Documentation =" in pyproj
    assert 'Changelog = "https://github.com/future-agi/futureagi-sdk/releases"' in pyproj

    pkg = json.loads(TS_PACKAGE_JSON.read_text(encoding="utf-8"))
    assert pkg.get("license") == "Apache-2.0"
    assert "LICENSE" in pkg.get("files", [])
    assert "NOTICE" in pkg.get("files", [])

    # PEP 420 namespace hygiene: fi/__init__.py extends path and does not bundle ALK packages
    fi_init = (REPO_ROOT / "python" / "fi" / "__init__.py").read_text(encoding="utf-8")
    assert "extend_path(__path__, __name__)" in fi_init
    for alk_sub in ("evals", "alk", "opt", "simulate"):
        assert not (REPO_ROOT / "python" / "fi" / alk_sub).exists()


@pytest.mark.parametrize("refusals", [0, 1], ids=["", "evaluation-refused-in-the-first-run"])
def test_first_dataset_example_runs_twice_idempotently_against_local_server(monkeypatch, refusals):
    state = {"created": False, "columns": [], "rows": [], "evals": [], "refusals": refusals}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send(self, code: int, payload: dict):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            parsed = urlparse(self.path)
            ds_uuid = "11111111-1111-1111-1111-111111111111"
            if parsed.path.endswith("/get-datasets-names/"):
                qs = parse_qs(parsed.query)
                if state["created"] and qs.get("search_text") == ["qa_dataset"]:
                    self._send(200, {"status": True, "result": {"datasets": [{"datasetId": ds_uuid, "name": "qa_dataset", "modelType": "GenerativeLLM"}]}})
                else:
                    self._send(200, {"status": True, "result": {"datasets": []}})
                return
            if "get-dataset-table" in parsed.path or "get_dataset_table" in parsed.path:
                cols = [
                    {
                        "id": f"22222222-2222-2222-2222-22222222220{i}",
                        "name": c["name"],
                        "dataType": c.get("dataType") or c.get("data_type", "text"),
                        "originType": c.get("originType", "OTHERS"), "isVisible": True,
                    }
                    for i, c in enumerate([*state["columns"], *state["evals"]], start=1)
                ]
                self._send(200, {"status": True, "result": {"columnConfig": cols, "table": [], "totalPages": 1, "currentPage": 1}})
                return
            if parsed.path.endswith("/sdk/api/v1/get-evals/"):
                self._send(200, {"status": True, "result": [{"eval_id": "eval_tpl_1", "name": "is_factually_consistent", "config": {}}]})
                return
            if "/sdk/api/v1/eval/" in parsed.path:
                self._send(200, {"status": True, "result": {"id": "eval_tpl_1", "eval_id": "eval_tpl_1", "name": "is_factually_consistent", "config": {"required_keys": ["input", "output", "context"]}}})
                return
            self._send(404, {"detail": f"unhandled GET {parsed.path}"})

        def do_POST(self):
            ds_uuid = "11111111-1111-1111-1111-111111111111"
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path.endswith("/create-empty-dataset/"):
                if state["created"]:
                    self._send(400, {"detail": "Dataset already exists"})
                    return
                state["created"] = True
                self._send(200, {"status": True, "result": {"datasetId": ds_uuid, "datasetName": body.get("new_dataset_name", "qa_dataset"), "datasetModelType": "GenerativeLLM"}})
                return
            if self.path.endswith("/add_columns/") or self.path.endswith("/add-columns/"):
                state["columns"].extend(body.get("new_columns_data") or body.get("columns") or [])
                self._send(200, {"status": True, "result": {"columns": state["columns"]}})
                return
            if self.path.endswith("/add_rows/") or self.path.endswith("/add-rows/"):
                state["rows"].extend(body.get("rows", []))
                self._send(200, {"status": True, "result": {"rows": state["rows"]}})
                return
            if "add_user_eval" in self.path or "add-evaluation" in self.path or "add_evaluation" in self.path:
                if state["refusals"]:
                    state["refusals"] -= 1
                    self._send(400, {"detail": "This deployment has no such model"})
                    return
                state["evals"].append(body)
                self._send(200, {"status": True, "result": {"id": "ev_1", "status": "queued"}})
                return
            self._send(404, {"detail": f"unhandled POST {self.path}"})

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setenv("FI_API_KEY", "test-key")
        monkeypatch.setenv("FI_SECRET_KEY", "test-secret")
        monkeypatch.setenv("FI_BASE_URL", base_url)

        fences = _extract_python_fences(ROOT_README.read_text(encoding="utf-8"))
        dataset_snippet = next(f for f in fences if "DatasetConfig(name=\"qa_dataset\"" in f)

        # Execute the exact README snippet twice in succession
        if refusals:
            with pytest.raises(Exception, match="no such model"):
                exec(compile(dataset_snippet, "README.md#dataset-run-1", "exec"), {})
        else:
            exec(compile(dataset_snippet, "README.md#dataset-run-1", "exec"), {})
        exec(compile(dataset_snippet, "README.md#dataset-run-2", "exec"), {})

        # Each row and the evaluation are there once.
        assert state["created"] is True
        assert len(state["columns"]) == 3
        assert len(state["rows"]) == 2
        assert [evaluation["name"] for evaluation in state["evals"]] == ["factual_accuracy"]
    finally:
        server.shutdown()
        server.server_close()
