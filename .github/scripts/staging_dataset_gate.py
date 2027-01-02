"""Authenticated staging dataset gate for SDK pre-publish verification.

Executes a full dataset lifecycle round-trip against a live Future AGI
workspace (`FI_BASE_URL`): create dataset -> add columns -> add rows ->
run evaluation & wait -> read per-row results & dataset table -> delete cleanup.

`FI_STAGING_EVAL_TEMPLATE_ID` must name an evaluator that reads "input",
"output" or both.
"""
from __future__ import annotations

import os
import sys
import uuid
import warnings
from collections.abc import Mapping
from typing import Any


def _require_env(env: Mapping[str, str]) -> tuple[str, str, str, str]:
    base_url = env.get("FI_BASE_URL", "").strip()
    api_key = env.get("FI_API_KEY", "").strip()
    secret_key = env.get("FI_SECRET_KEY", "").strip()
    eval_template_id = env.get("FI_STAGING_EVAL_TEMPLATE_ID", "").strip()
    if not (base_url and api_key and secret_key and eval_template_id):
        raise RuntimeError(
            "FI_BASE_URL, FI_API_KEY, FI_SECRET_KEY, and "
            "FI_STAGING_EVAL_TEMPLATE_ID are required."
        )
    return base_url, api_key, secret_key, eval_template_id


def _field(obj: Any, name: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _extract_dataset_id(created: Any) -> str:
    dataset_id = _field(created, "dataset_id") or _field(created, "id")
    if not dataset_id and isinstance(created, Mapping):
        result = created.get("result")
        if isinstance(result, Mapping):
            dataset_id = result.get("dataset_id") or result.get("id")
    if not dataset_id:
        raise RuntimeError(f"Missing dataset_id in create response: {created!r}")
    return str(dataset_id)


def run_staging_dataset_gate(
    client: Any,
    *,
    eval_template_id: str,
    beta_warning: type[Warning] = Warning,
    dataset_name: str | None = None,
    timeout: float = 300.0,
) -> str:
    """Run create, column add, row add, eval run+wait, result read, and delete."""
    resolved_name = dataset_name or f"sdk-staging-gate-{uuid.uuid4().hex[:10]}"
    dataset_id: str | None = None
    gate_error: BaseException | None = None
    try:
        created = client.datasets.create(
            new_dataset_name=resolved_name,
            model_type="GenerativeLLM",
            is_sdk=True,
        )
        dataset_id = _extract_dataset_id(created)

        added_columns = client.datasets.columns.add(
            dataset_id,
            new_columns_data=[
                {"name": "input", "data_type": "text"},
                {"name": "output", "data_type": "text"},
            ],
        )
        # The platform maps evaluator inputs to column IDs, not names.
        column_ids = {
            _field(column, "name"): _field(column, "id")
            for column in _field(added_columns, "data")
        }

        # `datasets.rows.add` emits BetaWarning; catch it locally so `-W error`
        # still rejects unexpected warnings in dependencies or SDK code.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", beta_warning)
            client.datasets.rows.add(
                dataset_id,
                rows=[
                    {
                        "cells": [
                            {"column_name": "input", "value": "ping"},
                            {"column_name": "output", "value": "pong"},
                        ]
                    }
                ],
            )

        run_handle = client.datasets.run_evaluation(
            dataset_id,
            name="staging-gate-eval",
            template_id=eval_template_id,
            config={"mapping": {"input": column_ids["input"], "output": column_ids["output"]}},
            run=True,
            wait=True,
            timeout=timeout,
        )
        if not isinstance(run_handle, Mapping) or not run_handle:
            raise RuntimeError(f"Eval run returned empty result: {run_handle!r}")
        run_status = str(run_handle.get("status") or "").strip().lower()
        if run_status in {"failed", "error", "errored", "cancelled", "canceled", "stopped"}:
            raise RuntimeError(
                f"Eval run finished with failure status {run_status!r}: {run_handle!r}"
            )
        run_rows = run_handle.get("rows")
        if not isinstance(run_rows, list) or not run_rows:
            raise RuntimeError(
                f"Expected per-row results from run_evaluation, got: {run_handle!r}"
            )

        dataset_detail = client.datasets.get(dataset_id)
        table_rows = _field(dataset_detail, "table")
        if not isinstance(table_rows, list) or not table_rows:
            raise RuntimeError(
                f"Expected dataset table rows from datasets.get(), got: {dataset_detail!r}"
            )

        print(
            f"staging-dataset-gate ok: pushed, ran, waited, and fetched "
            f"{len(run_rows)} row result(s) for dataset {dataset_id}"
        )
        return dataset_id
    except BaseException as exc:
        gate_error = exc
        raise
    finally:
        cleanup_error: BaseException | None = None
        if dataset_id:
            try:
                client.datasets.delete(dataset_ids=[dataset_id])
                print(f"staging-dataset-gate cleanup ok: deleted dataset {dataset_id}")
            except BaseException as exc:
                cleanup_error = exc
                print(
                    f"ERROR: failed to clean up dataset {dataset_id}: {exc}",
                    file=sys.stderr,
                )
        try:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                close_fn()
        finally:
            if cleanup_error is not None and gate_error is None:
                raise cleanup_error


def main(env: Mapping[str, str] | None = None) -> int:
    source_env = os.environ if env is None else env
    try:
        base_url, api_key, secret_key, eval_template_id = _require_env(source_env)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    from fi.platform import BetaWarning, Client

    client = Client(api_key=api_key, secret_key=secret_key, base_url=base_url)
    run_staging_dataset_gate(
        client,
        eval_template_id=eval_template_id,
        beta_warning=BetaWarning,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
