from typing import TYPE_CHECKING

from fi._lazy import lazy_names

if TYPE_CHECKING:
    from fi.annotations import annotation as annotation
    from fi.annotations import types as types
    from fi.annotations.annotation import Annotation
    from fi.annotations.types import AnnotationLabel, BulkAnnotationResponse
else:
    __getattr__, __dir__ = lazy_names(
        __name__,
        {
            "fi.annotations.annotation": ["Annotation"],
            "fi.annotations.types": ["AnnotationLabel", "BulkAnnotationResponse"],
        },
    )

__all__ = ["Annotation", "AnnotationLabel", "BulkAnnotationResponse"]
