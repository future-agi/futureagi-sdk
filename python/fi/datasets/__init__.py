from typing import TYPE_CHECKING

from fi._lazy import lazy_names

if TYPE_CHECKING:
    from fi.datasets import dataset as dataset
    from fi.datasets import types as types
    from fi.datasets.dataset import Dataset
    from fi.datasets.types import DatasetConfig, HuggingfaceDatasetConfig
else:
    __getattr__, __dir__ = lazy_names(
        __name__,
        {
            "fi.datasets.dataset": ["Dataset"],
            "fi.datasets.types": ["DatasetConfig", "HuggingfaceDatasetConfig"],
        },
    )

__all__ = ["Dataset", "HuggingfaceDatasetConfig", "DatasetConfig"]
