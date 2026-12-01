"""The legacy ``fi.datasets.Dataset`` client against a real backend (FI_BASE_URL). No mocks.

It adds rows in the server's add-rows contract (cells of ``column_name`` and ``value`` only), and adds an
evaluation in a futureagi-only install (the retired ai-evaluation package is not needed).
"""

from __future__ import annotations

import uuid

from fi.datasets import Dataset, DatasetConfig
from fi.datasets.types import Cell, Column, DataTypeChoices, Row
from fi.utils.types import ModelTypes

# A shipped, model-free code eval (product model_hub/system_evals/function/equals.yaml).
EQUALS = "equals"


def test_legacy_dataset_adds_rows_and_an_evaluation(client):
    dataset = Dataset(
        dataset_config=DatasetConfig(name=f"sdk-legacy-{uuid.uuid4().hex[:8]}", model_type=ModelTypes.GENERATIVE_LLM)
    ).create()
    try:
        dataset.add_columns(
            [Column(name="text", data_type=DataTypeChoices.TEXT), Column(name="expected_text", data_type=DataTypeChoices.TEXT)]
        )
        # add_rows takes either Row objects or dicts in one call; both forms go out in the same contract shape.
        dataset.add_rows([Row(cells=[Cell(column_name="text", value="same"), Cell(column_name="expected_text", value="same")])])
        dataset.add_rows(
            [{"cells": [{"column_name": "text", "value": "left"}, {"column_name": "expected_text", "value": "right"}]}]
        )
        frame = dataset.download(load_to_pandas=True)
        assert sorted(zip(frame["text"], frame["expected_text"])) == [("left", "right"), ("same", "same")]

        dataset.add_evaluation(
            name="equals-check",
            eval_template=EQUALS,
            required_keys_to_column_names={"text": "text", "expected_text": "expected_text"},
            model="turing_flash",
            run=True,
        )
        # The server creates the evaluation's column in the same request when it runs (run=False only stores
        # an inactive configuration, with no column to look up). equals is model-free.
        assert dataset.get_column_id("equals-check")
    finally:
        dataset.delete()
