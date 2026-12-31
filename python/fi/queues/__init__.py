from typing import TYPE_CHECKING

from fi._lazy import lazy_names

if TYPE_CHECKING:
    from fi.annotations.types import AnnotationLabel
    from fi.queues import client as client
    from fi.queues import types as types
    from fi.queues.client import AnnotationQueue
    from fi.queues.types import (
        QueueDetail,
        QueueItem,
        QueueProgress,
        QueueAnalytics,
        QueueAgreement,
        Score,
        AddItemsResponse,
        ExportToDatasetResponse,
        ImportAnnotationsResponse,
    )
else:
    __getattr__, __dir__ = lazy_names(
        __name__,
        {
            "fi.annotations.types": ["AnnotationLabel"],
            "fi.queues.client": ["AnnotationQueue"],
            "fi.queues.types": [
                "QueueDetail",
                "QueueItem",
                "QueueProgress",
                "QueueAnalytics",
                "QueueAgreement",
                "Score",
                "AddItemsResponse",
                "ExportToDatasetResponse",
                "ImportAnnotationsResponse",
            ],
        },
    )

__all__ = [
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
]
