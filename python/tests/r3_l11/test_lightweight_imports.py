"""Guard against eager imports of heavy dependencies on lightweight SDK entrypoints."""

from __future__ import annotations

import dis
import importlib.util
import inspect
import json
import os
import pickle
import subprocess
import sys
from pathlib import Path

import fi
import pytest

PACKAGE = Path(fi.__file__).parent


def _imported_modules(snippet: str) -> set[str]:
    script = (
        f"{snippet}\n"
        "import json, sys\n"
        "print(json.dumps(sorted(sys.modules)))\n"
    )
    # Ignore unrelated third-party pydantic entry-point plugins (e.g. logfire)
    # installed in the host environment so this guards only the SDK import graph.
    env = os.environ.copy()
    env["PYDANTIC_DISABLE_PLUGINS"] = "__all__"
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        check=True,
        env=env,
        text=True,
        timeout=30,
    )
    return set(json.loads(completed.stdout.strip().splitlines()[-1]))


def test_import_fi_stays_lightweight():
    loaded = _imported_modules("import fi")
    forbidden = {
        "pandas",
        "numpy",
        "requests",
        "httpx",
        "fi.annotations",
        "fi.queues",
        "fi.platform",
        "fi.platform.models",
        "fi.platform.resources",
    }
    assert not (loaded & forbidden), f"Unexpected eager imports: {sorted(loaded & forbidden)}"


@pytest.mark.parametrize(
    "imported, reached",
    [
        ("fi", "fi.queues.AnnotationQueue"),
        ("fi", "fi.annotations.types"),
        ("fi", "fi.api.auth"),
        ("fi", "fi.utils._http_guard"),
        ("fi", "fi.utils.constants"),
        ("fi", "fi.utils.errors"),
        ("fi", "fi.utils.executor"),
        ("fi", "fi.utils.logging"),
        ("fi", "fi.utils.routes"),
        ("fi", "fi.utils.types.ModelTypes"),
        ("fi", "fi.utils.utils"),
        ("fi.platform", "fi.platform.resources.datasets.Datasets"),
        ("fi.platform", "fi.platform._client.Client"),
        ("fi.platform", "fi.platform._operations"),
        ("fi.platform", "fi.platform._pagination"),
        ("fi.platform", "fi.platform._transport"),
        ("fi.platform", "fi.platform._wire"),
        ("fi.context", "fi.context.client.ContextClient"),
        ("fi.context", "fi.context.source"),
        ("fi.context", "fi.context._receipt"),
        ("fi.context", "fi.platform.models"),
        ("fi.annotations", "fi.annotations.annotation.Annotation"),
        ("fi.datasets", "fi.datasets.dataset.Dataset"),
        ("fi.kb", "fi.kb.client.KnowledgeBase"),
        ("fi.prompt", "fi.prompt._tracing.PromptTraceContext"),
        ("fi.prompt", "fi.prompt.cache.PromptCache"),
        ("fi.prompt", "fi.prompt.client.Prompt"),
        ("fi.prompt", "fi.prompt.label_management.LabelManagementMixin"),
        ("fi.queues", "fi.queues.client.AnnotationQueue"),
    ],
)
def test_submodules_are_reachable_after_importing_only_the_package(imported, reached):
    _imported_modules(f"import {imported}\n{reached}")


@pytest.mark.parametrize(
    "package, first, second",
    [
        ("fi.annotations", "fi.annotations.Annotation", "fi.queues.AnnotationQueue"),
        ("fi.annotations", "fi.Annotation", "fi.AnnotationQueue"),
        (
            "fi.annotations",
            "from fi.annotations import Annotation",
            "from fi.queues import AnnotationQueue",
        ),
        ("fi.platform.resources", "fi.platform.resources.Evals", "fi.platform.EvalRunResult"),
        (
            "fi.annotations",
            "from fi.annotations import Annotation",
            "from fi.annotations.types import AnnotationLabel",
        ),
        (
            "fi.annotations",
            "from fi.queues import AnnotationLabel",
            "from fi.annotations.types import AnnotationLabel",
        ),
        ("fi.api", "from fi.api import APIKeyAuth", "from fi.api.types import RequestConfig"),
        ("fi.datasets", "from fi.datasets import Dataset", "from fi.datasets.types import Row"),
        ("fi.kb", "from fi.kb import KnowledgeBase", "from fi.kb.types import KnowledgeBaseConfig"),
        ("fi.prompt", "from fi.prompt import Prompt", "from fi.prompt.types import PromptTemplate"),
        (
            "fi.queues",
            "from fi.queues import AnnotationQueue",
            "from fi.queues.types import QueueDetail",
        ),
    ],
)
def test_names_can_be_used_first_from_two_threads(package, first, second):
    # The second thread starts while the first one is about to load the package.
    _imported_modules(
        "import time\n"
        "from concurrent.futures import ThreadPoolExecutor\n"
        "from importlib.machinery import SourceFileLoader\n"
        "import fi\n"
        "started = []\n"
        "def create_module(loader, spec):\n"
        f"    if spec.name == {package!r}:\n"
        f"        started.append(pool.submit(exec, {second!r}, {{'fi': fi}}))\n"
        "        time.sleep(1)\n"
        "SourceFileLoader.create_module = create_module\n"
        "with ThreadPoolExecutor(1) as pool:\n"
        f"    {first}\n"
        "    started[0].result()"
    )


@pytest.mark.parametrize("package", ["annotations", "api", "datasets", "kb", "prompt", "queues"])
def test_a_client_package_loads_its_modules_on_first_use(package):
    # A package that holds its import lock while it loads its modules can block another thread.
    assert _imported_modules(f"import fi.{package}") - _imported_modules("import fi") <= {
        "fi._lazy",
        f"fi.{package}",
    }

    module = importlib.import_module(f"fi.{package}")
    assert {"types", *module.__all__} <= set(dir(module))
    assert not {"TYPE_CHECKING", "lazy_names"} & set(dir(module))
    for name in module.__all__:
        assert getattr(module, name).__name__ == name
    with pytest.raises(AttributeError, match=f"module 'fi.{package}' has no attribute 'missing'"):
        module.missing


def _import_statements(function) -> set[str]:
    return {i.argval for i in dis.get_instructions(function) if i.opname == "IMPORT_NAME"}


def test_compilers_see_every_module_that_loads_on_first_use():
    # Nuitka packs the modules of import statements only, so a module missing here is missing in
    # the compiled program.
    import fi._lazy
    import fi.platform

    packages = [
        ".".join(path.parent.relative_to(PACKAGE.parent).parts)
        for path in PACKAGE.rglob("__init__.py")
        if "lazy_names(" in path.read_text(encoding="utf-8")
    ]
    assert "fi.datasets" in packages
    lazy = [
        inspect.getclosurevars(importlib.import_module(package).__getattr__).nonlocals
        for package in packages
    ]
    assert _import_statements(fi._lazy._imports_for_compilers) == {
        module for names in lazy for part in ("modules", "sources") for module in names[part].values()
    }

    for package in (fi, fi.platform):
        assert _import_statements(package._imports_for_compilers) == {
            importlib.util.resolve_name(module, package.__name__)
            for module, _ in package._LAZY_IMPORTS.values()
        }


def test_star_import_of_utils_brings_its_submodules_and_nothing_else():
    names = "{name for name in dir() if not name.startswith('__')}"
    expected = {"constants", "errors", "executor", "logging", "routes", "types", "utils"}
    _imported_modules(
        "from fi.utils import *\n"
        f"assert {names} == {expected!r}, dir()\n"
        "types.ModelTypes.GENERATIVE_LLM"
    )


def test_submodules_are_listed_by_dir():
    import fi.context
    import fi.platform
    import fi.utils

    assert {"annotations", "api", "queues", "utils"} <= set(dir(fi))
    assert "resources" in dir(fi.platform)
    assert "client" in dir(fi.context)
    assert "types" in dir(fi.utils)


def test_offline_context_cli_and_exporter_avoid_heavy_imports():
    for snippet in (
        "import fi.context.__main__",
        (
            "from fi.context.adapters.codex import split_managed; "
            "from fi.context.campaigns import target_plan; "
            "from fi.context.journal import decode, parse_plan; "
            "from fi.context.lock import CONTEXT_LOCK, canonical_json, parse_lock"
        ),
    ):
        loaded = _imported_modules(snippet)
        forbidden = {
            "pandas",
            "numpy",
            "requests",
            "httpx",
            "fi.platform.models",
            "fi.platform.resources",
            "fi.platform.resources.base",
        }
        assert not (loaded & forbidden), (
            f"Unexpected eager imports for {snippet!r}: {sorted(loaded & forbidden)}"
        )


def test_context_client_and_skills_client_avoid_models_and_resources():
    loaded = _imported_modules(
        "from fi.context import ContextClient; "
        "from fi.platform import Client, ContextAuth; "
        "from fi.skills.client import SkillsClient; "
        "c = Client(auth=ContextAuth('tok'), base_url='http://localhost:8100'); "
        "ContextClient(c); SkillsClient(c); "
        "getattr(c, '_missing_private_attr', None); "
        "c.close()"
    )
    forbidden = {
        "pandas",
        "numpy",
        "requests",
        "fi.platform.models",
        "fi.platform.resources",
        "fi.platform.resources.base",
    }
    assert not (loaded & forbidden), f"Unexpected eager imports: {sorted(loaded & forbidden)}"


def test_the_star_import_of_fi_brings_the_released_names_only():
    """A new name here would replace a variable of a program that has the same name."""
    import fi

    names = {"sandbox": "mine", "experiments": "mine", "fleet": "mine", "Sandbox": "mine"}
    exec("from fi import *", names)
    assert {names[name] for name in ("sandbox", "experiments", "fleet", "Sandbox")} == {"mine"}
    assert sorted(set(names) - {"sandbox", "experiments", "fleet", "Sandbox", "__builtins__"}) == [
        "AddItemsResponse", "Annotation", "AnnotationLabel", "AnnotationQueue", "AsyncClient", "BulkAnnotationResponse",
        "Client", "ExportToDatasetResponse", "ImportAnnotationsResponse", "QueueAgreement", "QueueAnalytics", "QueueDetail",
        "QueueItem", "QueueProgress", "Score", "__version__",
    ]
    for name in (
        "FutureAGIClient", "AsyncFutureAGIClient", "FleetClient", "AsyncFleetClient", "fleet", "sandbox", "Sandbox",
        "AsyncSandbox", "Sandboxes", "AsyncSandboxes", "experiments", "ExperimentRun", "AsyncExperimentRun",
    ):
        assert name in dir(fi)
        assert getattr(fi, name) is not None


def test_top_level_and_submodule_exports_resolve_identically():
    import fi
    import fi.context
    import fi.platform
    from fi.utils import _http_guard, errors, types

    for name in fi.__all__:
        assert hasattr(fi, name), f"fi missing {name}"
        assert name in dir(fi)

    for name in fi.platform.__all__:
        assert hasattr(fi.platform, name), f"fi.platform missing {name}"
        assert name in dir(fi.platform)

    for name in fi.context.__all__:
        assert hasattr(fi.context, name), f"fi.context missing {name}"
        assert name in dir(fi.context)

    assert fi.Client is fi.platform.Client
    assert fi.AsyncClient is fi.platform.AsyncClient
    assert issubclass(fi.platform.Client, fi.platform.ResourceSet)
    assert issubclass(fi.platform.AsyncClient, fi.platform.ResourceSet)

    # Enum identity, pickle module path, and Enum/unique re-exports stay intact.
    assert types.Environments is errors.Environments
    assert types.ModelTypes is errors.ModelTypes
    assert types.Environments.__module__ == "fi.utils.types"
    assert types.ModelTypes.__module__ == "fi.utils.types"
    assert pickle.loads(pickle.dumps(types.ModelTypes.GENERATIVE_LLM)) is types.ModelTypes.GENERATIVE_LLM
    assert pickle.loads(pickle.dumps(types.Environments.PRODUCTION)) is types.Environments.PRODUCTION
    assert hasattr(types, "Enum") and hasattr(types, "unique")
    assert errors._INSECURE_HTTP_ORIGIN == _http_guard.ERROR_CODE


def test_client_lazy_resources_and_subclass_override():
    from fi.platform import AsyncClient, Client, ResourceSet

    class CustomResource:
        def __init__(self, transport) -> None:
            self._t = transport

    class CustomClient(Client):
        _resources = {**Client._resources, "custom": CustomResource}

    assert issubclass(CustomClient, ResourceSet)

    base = Client(api_key="a", secret_key="b", base_url="http://localhost:8100")
    try:
        assert "datasets" not in base.__dict__
        datasets = base.datasets
        assert base.__dict__["datasets"] is datasets
        assert "datasets" in dir(base)
    finally:
        base.close()

    custom = CustomClient(api_key="a", secret_key="b", base_url="http://localhost:8100")
    try:
        assert isinstance(custom.custom, CustomResource)
        assert custom.custom._t is custom._transport
        assert hasattr(custom, "datasets")
    finally:
        custom.close()

    async_client = AsyncClient(api_key="a", secret_key="b", base_url="http://localhost:8100")
    assert "datasets" in AsyncClient._resources
    assert "datasets" not in async_client.__dict__
    assert hasattr(async_client, "datasets")
