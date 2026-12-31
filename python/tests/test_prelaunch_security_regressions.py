"""Pre-launch security and reliability regression tests for the Future AGI Python SDK."""

from __future__ import annotations

import math
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from fi._cli.main import main as cli_main
from fi.api.types import ApiKey, ModelProvider
from fi.datasets.dataset import Dataset
from fi.datasets.types import Cell, Column, DataTypeChoices, DatasetConfig, DatasetTable, Row
from fi.gateway._base_client import BaseClient, RetryConfig
from fi.platform._transport import _backoff
from fi.utils import _http_guard
from fi.utils._http_guard import requests_redirect_check


@pytest.mark.parametrize("allow_insecure_http", [None, False, True])
def test_cross_origin_https_redirect_refused_for_keyed_request(allow_insecure_http):
    hook = requests_redirect_check(keyed=True, allow_insecure_http=allow_insecure_http)
    resp = SimpleNamespace(
        is_redirect=True,
        url="https://api.futureagi.com/v1/datasets",
        headers={"location": "https://attacker.example.com/steal"},
        request=SimpleNamespace(headers={"X-Api-Key": "ak_test", "X-Secret-Key": "sk_test"}),
    )
    with pytest.raises(ValueError, match="redirect to https://attacker.example.com was not followed.*across origins"):
        hook(resp)


def test_redirect_is_judged_by_the_url_requests_connects_to(monkeypatch):
    monkeypatch.setattr(_http_guard, "requests_redirect_target", lambda response, strict=True: "https://other.example.com/v2")
    resp = SimpleNamespace(
        is_redirect=True,
        url="https://api.futureagi.com/v1/datasets",
        headers={"location": "/v2"},
        request=SimpleNamespace(headers={"X-Api-Key": "ak_test"}),
    )
    with pytest.raises(ValueError, match="across origins"):
        requests_redirect_check(keyed=True, allow_insecure_http=None)(resp)


def test_same_origin_https_redirect_allowed_for_keyed_request():
    hook = requests_redirect_check(keyed=True, allow_insecure_http=False)
    resp = SimpleNamespace(
        is_redirect=True,
        url="https://api.futureagi.com/v1/datasets",
        headers={"location": "https://api.futureagi.com/v2/datasets"},
        request=SimpleNamespace(headers={"X-Api-Key": "ak_test", "X-Secret-Key": "sk_test"}),
    )
    assert hook(resp) is resp


def test_api_key_repr_hides_provider_secret():
    canary = "sk-provider-super-secret-canary-99999"
    model = ApiKey(provider=ModelProvider.OPENAI, key=canary)
    assert canary not in repr(model)
    assert canary not in str(model)
    assert model.key == canary


def test_retry_after_negative_and_nan_do_not_crash():
    class _Resp:
        def __init__(self, val: str):
            self.headers = {"retry-after": val}

    for bad in ("-5", "nan", "-inf", "inf"):
        delay = _backoff(0, _Resp(bad))
        assert math.isfinite(delay) and delay >= 0

    class _DummyGateway(BaseClient):
        def __init__(self):
            self._retry_config = RetryConfig(respect_retry_after=True, backoff_max=30.0)

    gw = _DummyGateway()
    for bad in ("-10", "nan", "inf"):
        delay = gw._calculate_delay(0, {"Retry-After": bad})
        assert math.isfinite(delay) and delay >= 0


def test_dataset_download_rejects_traversal_name_and_bounds_pagination(tmp_path):
    ds = object.__new__(Dataset)
    ds._base_url = "https://api.futureagi.com"
    ds_uuid = "11111111-1111-4111-8111-111111111111"
    ds.dataset_config = DatasetConfig(id=ds_uuid, name="../../evil", model_type="GenerativeLLM")

    with pytest.raises(Exception, match="Unsafe dataset name .*evil.* Pass file_path"):
        ds._download_dataset(name="../../evil", file_path=None)

    # Test pagination terminates cleanly when total_pages is 0 or missing, and CSV has 1 header
    out_csv = tmp_path / "safe.csv"
    col_uuid = "22222222-2222-4222-8222-222222222222"
    row_uuid = "33333333-3333-4333-8333-333333333333"
    col = Column(id=col_uuid, name="prompt", data_type=DataTypeChoices.TEXT)
    table = DatasetTable(
        id=ds_uuid,
        columns=[col],
        rows=[Row(id=row_uuid, order=0, cells=[Cell(column_id=col_uuid, column_name="prompt", value="hello")])],
        metadata={"total_pages": 0},
    )
    ds.request_with_retry = MagicMock(return_value=table)
    result_path = ds._download_dataset(name="safe", file_path=str(out_csv))
    assert result_path == str(out_csv)
    assert ds.request_with_retry.call_count == 1

    # Appending a second page does not repeat the CSV header
    table.to_csv(str(out_csv))
    lines = out_csv.read_text().strip().splitlines()
    assert lines == ["prompt", "hello", "hello"]


def test_cli_missing_credentials_returns_clean_error(monkeypatch, capsys):
    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)
    code = cli_main(["sandbox", "list"])
    captured = capsys.readouterr()
    assert code == 1
    assert "Error:" in captured.err
    assert "Traceback" not in captured.err
