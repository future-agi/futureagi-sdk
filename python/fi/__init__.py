__version__ = "0.10.0"  # x-release-please-version

import importlib

# Allow sibling `fi.*` packages (notably `fi.evals` shipped from the
# agent-learning-kit / ai-evaluation packages) to extend this namespace when both are installed.
from pkgutil import extend_path
from typing import TYPE_CHECKING, Any, List

__path__ = extend_path(__path__, __name__)

if TYPE_CHECKING:
    from fi import annotations as annotations
    from fi import api as api
    from fi import experiments as experiments
    from fi import fleet as fleet
    from fi import platform as platform
    from fi import queues as queues
    from fi import sandbox as sandbox
    from fi import utils as utils
    from fi.annotations import Annotation as Annotation
    from fi.annotations import BulkAnnotationResponse as BulkAnnotationResponse
    from fi.experiments import AsyncExperimentRun as AsyncExperimentRun
    from fi.experiments import ExperimentRun as ExperimentRun
    from fi.fleet import AsyncFleetClient as AsyncFleetClient
    from fi.fleet import FleetClient as FleetClient
    from fi.platform import AsyncClient as AsyncClient
    from fi.futureagi_async_client import AsyncFutureAGIClient as AsyncFutureAGIClient
    from fi.futureagi_client import FutureAGIClient as FutureAGIClient
    from fi.platform import Client as Client
    from fi.queues import AddItemsResponse as AddItemsResponse
    from fi.queues import AnnotationLabel as AnnotationLabel
    from fi.queues import AnnotationQueue as AnnotationQueue
    from fi.queues import ExportToDatasetResponse as ExportToDatasetResponse
    from fi.queues import ImportAnnotationsResponse as ImportAnnotationsResponse
    from fi.queues import QueueAgreement as QueueAgreement
    from fi.queues import QueueAnalytics as QueueAnalytics
    from fi.queues import QueueDetail as QueueDetail
    from fi.queues import QueueItem as QueueItem
    from fi.queues import QueueProgress as QueueProgress
    from fi.queues import Score as Score
    from fi.sandbox import AsyncSandbox as AsyncSandbox
    from fi.sandbox import AsyncSandboxes as AsyncSandboxes
    from fi.sandbox import Sandbox as Sandbox
    from fi.sandbox import Sandboxes as Sandboxes

_LAZY_IMPORTS = {
    "annotations": ("fi.annotations", None),
    "api": ("fi.api", None),
    "platform": ("fi.platform", None),
    "queues": ("fi.queues", None),
    "utils": ("fi.utils", None),
    "Annotation": ("fi.annotations", "Annotation"),
    "BulkAnnotationResponse": ("fi.annotations", "BulkAnnotationResponse"),
    "AnnotationQueue": ("fi.queues", "AnnotationQueue"),
    "AnnotationLabel": ("fi.queues", "AnnotationLabel"),
    "QueueDetail": ("fi.queues", "QueueDetail"),
    "QueueItem": ("fi.queues", "QueueItem"),
    "QueueProgress": ("fi.queues", "QueueProgress"),
    "QueueAnalytics": ("fi.queues", "QueueAnalytics"),
    "QueueAgreement": ("fi.queues", "QueueAgreement"),
    "Score": ("fi.queues", "Score"),
    "AddItemsResponse": ("fi.queues", "AddItemsResponse"),
    "ExportToDatasetResponse": ("fi.queues", "ExportToDatasetResponse"),
    "ImportAnnotationsResponse": ("fi.queues", "ImportAnnotationsResponse"),
    "Client": ("fi.platform", "Client"),
    "FutureAGIClient": ("fi.futureagi_client", "FutureAGIClient"),
    "AsyncFutureAGIClient": ("fi.futureagi_async_client", "AsyncFutureAGIClient"),
    "AsyncClient": ("fi.platform", "AsyncClient"),
    "fleet": ("fi.fleet", None),
    "FleetClient": ("fi.fleet", "FleetClient"),
    "AsyncFleetClient": ("fi.fleet", "AsyncFleetClient"),
    "sandbox": ("fi.sandbox", None),
    "Sandbox": ("fi.sandbox", "Sandbox"),
    "AsyncSandbox": ("fi.sandbox", "AsyncSandbox"),
    "Sandboxes": ("fi.sandbox", "Sandboxes"),
    "AsyncSandboxes": ("fi.sandbox", "AsyncSandboxes"),
    "experiments": ("fi.experiments", None),
    "ExperimentRun": ("fi.experiments", "ExperimentRun"),
    "AsyncExperimentRun": ("fi.experiments", "AsyncExperimentRun"),
}


def __getattr__(name: str) -> Any:
    # Load optional/heavier top-level exports on first access so importing
    # `fi` or lightweight submodules like `fi.context` stays fast.
    target = _LAZY_IMPORTS.get(name)
    if target is not None:
        module_name, attr_name = target
        module = importlib.import_module(module_name)
        value = module if attr_name is None else getattr(module, attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module 'fi' has no attribute {name!r}")


def _imports_for_compilers() -> None:
    """Never called: names the modules of `_LAZY_IMPORTS` for tools like Nuitka, see `fi._lazy`."""
    import fi.annotations
    import fi.api
    import fi.experiments
    import fi.fleet
    import fi.futureagi_async_client
    import fi.futureagi_client
    import fi.platform
    import fi.queues
    import fi.sandbox
    import fi.utils  # noqa: F401


def __dir__() -> List[str]:
    return sorted(set(globals()) | set(_LAZY_IMPORTS) | set(__all__))


__all__ = [
    "__version__",
    "AnnotationQueue",
    "AnnotationLabel",
    "QueueDetail",
    "QueueItem",
    "QueueProgress",
    "QueueAnalytics",
    "QueueAgreement",
    "Score",
    "AddItemsResponse",
    "ExportToDatasetResponse",
    "ImportAnnotationsResponse",
    "Annotation",
    "BulkAnnotationResponse",
    "Client",
    "AsyncClient",
    "FutureAGIClient",
    "AsyncFutureAGIClient",
    "FleetClient",
    "AsyncFleetClient",
    "fleet",
    "sandbox",
    "Sandbox",
    "AsyncSandbox",
    "Sandboxes",
    "AsyncSandboxes",
    "experiments",
    "ExperimentRun",
    "AsyncExperimentRun",
]
