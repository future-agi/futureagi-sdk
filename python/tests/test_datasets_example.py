import importlib.util
import os
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest
from fi.datasets import Dataset
from fi.utils.errors import MissingAuthError

EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "examples" / "datasets.py"


def _load_example_module():
    spec = importlib.util.spec_from_file_location("datasets_example_under_test", EXAMPLE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fake_dataset_init(self, dataset_config=None, **kwargs):
    self.dataset_config = dataset_config


def test_main_returns_nonzero_on_missing_auth():
    mod = _load_example_module()
    with patch.object(mod, "check_environment", side_effect=MissingAuthError(None, None)):
        assert mod.main() == 1


def test_main_returns_nonzero_on_example_failure():
    mod = _load_example_module()
    with ExitStack() as stack:
        stack.enter_context(patch.object(mod, "check_environment", return_value=None))
        stack.enter_context(
            patch.object(mod, "example_1_basic_dataset_lifecycle", side_effect=RuntimeError("boom"))
        )
        assert mod.main() == 1


def test_main_returns_zero_when_all_examples_succeed():
    mod = _load_example_module()
    with ExitStack() as stack:
        for name in (
            "check_environment",
            "example_1_basic_dataset_lifecycle",
            "example_2_create_from_file",
            "example_3_create_from_huggingface",
            "example_4_prompt_columns_and_evaluation",
            "example_5_optimization",
            "example_6_class_methods",
            "example_7_error_handling",
        ):
            stack.enter_context(patch.object(mod, name, return_value=None))
        assert mod.main() == 0


@pytest.mark.parametrize(
    "fn_name",
    [
        "example_1_basic_dataset_lifecycle",
        "example_4_prompt_columns_and_evaluation",
        "example_5_optimization",
    ],
)
def test_instance_examples_propagate_create_errors(fn_name):
    mod = _load_example_module()
    with ExitStack() as stack:
        stack.enter_context(patch.object(Dataset, "__init__", _fake_dataset_init))
        stack.enter_context(patch.object(Dataset, "create", side_effect=RuntimeError("api down")))
        stack.enter_context(pytest.raises(RuntimeError, match="api down"))
        getattr(mod, fn_name)()


def test_example_2_propagates_errors_and_cleans_temp_file(tmp_path, monkeypatch):
    mod = _load_example_module()
    monkeypatch.chdir(tmp_path)
    with ExitStack() as stack:
        stack.enter_context(patch.object(Dataset, "__init__", _fake_dataset_init))
        stack.enter_context(
            patch.object(Dataset, "create", side_effect=RuntimeError("upload failed"))
        )
        stack.enter_context(pytest.raises(RuntimeError, match="upload failed"))
        mod.example_2_create_from_file()
    assert not (tmp_path / "sample_data.csv").exists()


def test_example_3_propagates_errors():
    mod = _load_example_module()
    with ExitStack() as stack:
        stack.enter_context(patch.object(Dataset, "__init__", _fake_dataset_init))
        stack.enter_context(patch.object(Dataset, "create", side_effect=RuntimeError("hf failed")))
        stack.enter_context(pytest.raises(RuntimeError, match="hf failed"))
        mod.example_3_create_from_huggingface()


def test_example_6_propagates_errors():
    mod = _load_example_module()
    with ExitStack() as stack:
        stack.enter_context(
            patch.object(Dataset, "create_dataset", side_effect=RuntimeError("class create failed"))
        )
        stack.enter_context(pytest.raises(RuntimeError, match="class create failed"))
        mod.example_6_class_methods()


def test_example_7_context_manager_propagates_errors():
    mod = _load_example_module()
    with ExitStack() as stack:
        stack.enter_context(patch.object(Dataset, "__init__", _fake_dataset_init))
        stack.enter_context(
            patch.object(
                Dataset, "get_dataset_config", side_effect=mod.DatasetNotFoundError("missing")
            )
        )
        stack.enter_context(
            patch.object(Dataset, "create", side_effect=RuntimeError("ctx create failed"))
        )
        stack.enter_context(pytest.raises(RuntimeError, match="ctx create failed"))
        mod.example_7_error_handling()


def test_script_entrypoint_exits_nonzero_without_auth():
    env = {k: v for k, v in os.environ.items() if k not in {"FI_API_KEY", "FI_SECRET_KEY"}}
    env["PYTHONPATH"] = str(EXAMPLE_PATH.parents[1])
    proc = subprocess.run(
        [sys.executable, str(EXAMPLE_PATH)],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 1
