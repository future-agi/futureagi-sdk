__version__ = "0.8.1"  # x-release-please-version

import importlib

# Allow sibling `fi.*` packages (notably `fi.evals` shipped from the
# ai-evaluation repo) to extend this namespace when both are installed.
from pkgutil import extend_path
from typing import TYPE_CHECKING, Any, List

__path__ = extend_path(__path__, __name__)

if TYPE_CHECKING:
    from fi.annotations import Annotation as Annotation
    from fi.annotations import BulkAnnotationResponse as BulkAnnotationResponse
    from fi.platform import AsyncClient as AsyncClient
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

_LAZY_IMPORTS = {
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
    "AsyncClient": ("fi.platform", "AsyncClient"),
}


def __getattr__(name: str) -> Any:
    # Load optional/heavier top-level exports on first access so importing
    # `fi` or lightweight submodules like `fi.context` stays fast.
    target = _LAZY_IMPORTS.get(name)
    if target is not None:
        module_name, attr_name = target
        value = getattr(importlib.import_module(module_name), attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module 'fi' has no attribute {name!r}")


def __dir__() -> List[str]:
    return sorted(set(globals()) | set(__all__))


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
]
