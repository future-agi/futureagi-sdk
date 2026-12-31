import json
import os
import re
import shutil
from dataclasses import replace as _replace
from typing import Any, Collection, Dict, List, Optional, Tuple, Union
import time
import logging
import uuid
from urllib.parse import parse_qs, urlparse

import pandas as pd
from requests import Response
from requests.exceptions import ConnectionError, RequestException, Timeout
from tqdm import tqdm

from fi.api._server_errors import auth_error, server_reason
from fi.api.auth import APIKeyAuth, ResponseHandler, _may_resend
from fi.utils._user_agent import handwritten_user_agent
from fi.api.types import HttpMethod, RequestConfig
from fi.datasets.types import (
    Cell,
    Column,
    DataTypeChoices,
    DatasetConfig,
    DatasetTable,
    _FROM_SERVER,
    HuggingfaceDatasetConfig,
    Row,
    SourceChoices,
    _EMPTY_IS_MISSING,
    _INT64,
    _date_note,
    _exact_integers,
    _has_several_zones,
    _in_utc,
    _is_number,
    _released_text,
    _json_line,
    _json_records,
    _request_value,
    _serialize_structured_columns,
    _write_excel,
)
from fi.utils.constants import (
    DATASET_TEMP_FILE_PREFIX,
    DATASET_TEMP_FILE_SUFFIX,
    PAGE_SIZE,
)
from fi.utils.errors import (
    ChangedWriteError,
    InvalidAuthError,
    DatasetNotFoundError, 
    DatasetError, 
    DatasetAuthError, 
    DatasetValidationError, 
    RateLimitError, 
    ServerError, 
    ServiceUnavailableError,
    SDKException,
    UnexpectedDataFormatError
)
from fi.utils import _http_guard as _guard
from fi.utils._eval_inputs import (
    NO_INPUTS,
    PROMPT_EVALUATORS,
    EvalInputs,
    code_inputs,
    gets_whole_row,
    quoted,
    running_version,
    version_inputs,
)
from fi.utils._lists import as_list as _as_list
from fi.utils._result_cells import is_result_column
from fi.utils.routes import Routes
from fi.utils.utils import get_tempfile_path, get_keys_from_env, get_base_url_from_env  # noqa: F401 (names importable from this module since 0.8.0)

DEFAULT_API_TIMEOUT = 30  # seconds
IMPORT_TIMEOUT = 120  # seconds to wait for the server to import an uploaded file
IMPORT_POLL_INTERVAL = 1  # seconds

# From 3.1 on, pandas reads every digit of a CSV file by itself, and warns about float_precision and convert_dates.
_PANDAS_3_1 = tuple(int(part) for part in re.findall(r"\d+", pd.__version__)[:2]) >= (3, 1)
_CSV_EXACT: Dict[str, Any] = {} if _PANDAS_3_1 else {"float_precision": "round_trip"}
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_HEX_UUID = re.compile(r"[0-9a-f]{32}", re.IGNORECASE)


def _numbers_as_read_json(cells: pd.Series) -> pd.Series:
    """The dtype ``read_json`` gives a column by default: numbers for text that is a number in every cell, and
    integers for numbers that are all whole."""
    numbers = cells
    if pd.api.types.is_string_dtype(cells.dtype):
        try:
            numbers = cells.astype("float64")
        except (TypeError, ValueError):
            pass
    if len(cells) and numbers.dtype in ("float64", "object"):
        try:
            integers = cells.astype("int64")
            if (integers == numbers).all():
                return integers
        except (TypeError, ValueError, OverflowError):
            pass
    return numbers


def _wrapped_error(message: str, cause: BaseException) -> DatasetError:
    """A ``DatasetError`` for ``message`` raised in place of ``cause``. It keeps the plain http refusal code
    (``insecure_http_origin``) when ``cause`` carries it; raised inside the handler, ``cause`` is its context."""
    error = DatasetError(message)
    if getattr(cause, "code", None) == _guard.ERROR_CODE:
        error.code = _guard.ERROR_CODE
    return error


class LRUCache:
    def __init__(self, capacity: int = 100):
        self.capacity = capacity
        self.cache: Dict[Any, Any] = {}
        self.access_order: List[Any] = []

    def get(self, key: Any) -> Optional[Any]:
        if key in self.cache:
            self.access_order.remove(key)
            self.access_order.append(key)
            return self.cache[key]
        return None
    
    def put(self, key: Any, value: Any) -> None:
        if key in self.cache:
            self.access_order.remove(key)
        elif len(self.cache) >= self.capacity:
            if self.access_order:
                oldest = self.access_order.pop(0)
                if oldest in self.cache:
                    del self.cache[oldest]
            
        self.cache[key] = value
        self.access_order.append(key)


class DatasetResponseHandler(ResponseHandler[DatasetConfig, DatasetTable]):
    """Handles responses for dataset requests"""

    @staticmethod
    def _get(data: Dict[str, Any], *keys: str) -> Any:
        """Get the first matching key from data dict (supports multiple key formats)."""
        for key in keys:
            if key in data:
                return data[key]
        return None

    @staticmethod
    def _known(choices: type, value: Any, other: Any) -> Any:
        """``value``, or ``other`` when a newer server sends a choice this version does not have."""
        if value is None:
            return None
        try:
            return choices(value)
        except ValueError:
            return other

    @classmethod
    def _parse_dataset_creation(cls, data: Dict[str, Any]) -> DatasetConfig:
        """Parses the response from dataset creation endpoints."""
        result = data["result"]
        return DatasetConfig(
            id=cls._get(result, "dataset_id", "datasetId"),
            name=cls._get(result, "dataset_name", "datasetName"),
            model_type=cls._get(result, "dataset_model_type", "datasetModelType"),
        )

    @classmethod
    def _parse_dataset_names(cls, data: Dict[str, Any], response: Response) -> DatasetConfig:
        """Parses the response from the get-datasets-names endpoint.

        The endpoint matches ``search_text`` as a substring, so a name that is a
        prefix of another (``foo`` vs ``foo-bar``) can return several rows. By-name
        lookup is exact by contract, so resolve against the exact requested name
        rather than trusting the server to return a single fuzzy match.
        """
        datasets = data["result"]["datasets"]
        if not datasets:
            raise DatasetNotFoundError("No dataset found matching the criteria.")
        requested_name = parse_qs(urlparse(response.url).query).get("search_text", [None])[0]
        if requested_name is None:
            # Without a name the server lists every dataset, and the only one is not the one that was meant.
            raise DatasetError("The dataset was looked up without a name. Please specify a dataset name.")
        exact = [d for d in datasets if str(cls._get(d, "name")) == requested_name]
        if not exact:
            raise DatasetNotFoundError(f"No dataset named '{requested_name}' found.")
        datasets = exact
        if len(datasets) > 1:
            raise ValueError("Multiple datasets found. Please specify a dataset name.")
        dataset = datasets[0]
        return DatasetConfig(
            id=cls._get(dataset, "dataset_id", "datasetId"),
            name=dataset["name"],
            model_type=cls._get(dataset, "model_type", "modelType"),
        )

    @classmethod
    def _parse_dataset_table(cls, data: Dict[str, Any], response: Response) -> DatasetTable:
        """Parses the response from the get-dataset-table endpoint."""
        try:
            # Extract ID from a URL like: /model-hub/develops/{id}/get-dataset-table/
            path_parts = urlparse(response.url).path.strip('/').split('/')
            id_index = path_parts.index('develops') + 1
            dataset_id = path_parts[id_index]
        except (ValueError, IndexError):
            raise DatasetError(f"Could not parse dataset ID from URL: {response.url}")

        result = data["result"]
        columns = []
        for column in cls._get(result, "column_config", "columnConfig") or []:
            is_frozen = cls._get(column, "is_frozen", "isFrozen")
            columns.append(
                Column.model_validate(
                    dict(
                        id=column["id"],
                        name=column["name"],
                        data_type=cls._known(
                            DataTypeChoices, cls._get(column, "data_type", "dataType"), DataTypeChoices.OTHERS
                        ),
                        source=cls._known(
                            SourceChoices, cls._get(column, "origin_type", "originType"), SourceChoices.OTHERS
                        ),
                        source_id=cls._get(column, "source_id", "sourceId"),
                        is_frozen=(
                            cls._get(is_frozen, "is_frozen", "isFrozen")
                            if isinstance(is_frozen, dict)
                            else bool(is_frozen)
                        ),
                        is_visible=cls._get(column, "is_visible", "isVisible"),
                        eval_tags=cls._get(column, "eval_tag", "evalTag") or [],
                        average_score=cls._get(column, "average_score", "averageScore"),
                        order_index=cls._get(column, "order_index", "orderIndex") or 0,
                    ),
                    context=_FROM_SERVER,
                )
            )
        rows = []
        for row in result["table"]:
            cells = []
            row_id = cls._get(row, "row_id", "rowId")
            order = row.pop("order", 0)
            for column_id, value in row.items():
                if column_id in {"row_id", "rowId", "row_meta", "rowMeta"}:
                    continue
                cells.append(
                    Cell.model_validate(
                        dict(
                            column_id=column_id,
                            row_id=row_id,
                            value=cls._get(value, "cell_value", "cellValue"),
                            value_infos=(
                                [cls._get(value, "value_infos", "valueInfos")]
                                if cls._get(value, "value_infos", "valueInfos")
                                else None
                            ),
                            metadata=value.get("metadata"),
                            status=value.get("status"),
                            failure_reason=cls._get(value, "failure_reason", "failureReason"),
                        ),
                        context=_FROM_SERVER,
                    )
                )
            rows.append(Row.model_validate(dict(id=row_id, order=order, cells=cells), context=_FROM_SERVER))
        metadata = dict(result.get("metadata") or {})
        if cls._get(result, "is_processing_data", "isProcessingData"):
            metadata["is_processing_data"] = True
        return DatasetTable(id=dataset_id, columns=columns, rows=rows, metadata=metadata)

    @classmethod
    def _parse_success(cls, response: Response) -> Union[DatasetConfig, DatasetTable]:
        """Parse successful response into DatasetResponse"""
        data = response.json()
        parsed_path = urlparse(response.url).path

        if parsed_path.endswith(Routes.dataset_names.value):
            return cls._parse_dataset_names(data, response)

        if Routes.dataset_table.value.split("/")[-2] in parsed_path:
            return cls._parse_dataset_table(data, response)

        creation_routes = [
            Routes.dataset_empty.value,
            Routes.dataset_local.value,
            Routes.dataset_huggingface.value,
        ]
        if any(parsed_path.endswith(route) for route in creation_routes):
            return cls._parse_dataset_creation(data)

        return data

    @classmethod
    def _handle_error(cls, response: Response) -> None:
        """Comprehensive error handling based on HTTP status codes."""
        error_map = {
            400: DatasetValidationError,
            401: DatasetAuthError,  # Typically for missing or malformed credentials
            403: InvalidAuthError,  # Typically for valid credentials but insufficient permissions
            404: DatasetNotFoundError,
            429: RateLimitError,
            500: ServerError,
            503: ServiceUnavailableError,
        }

        error_cls = error_map.get(response.status_code, DatasetError)
        
        if 500 < response.status_code < 600 and error_cls == DatasetError:
            error_cls = ServerError

        reason = server_reason(response) or f"HTTP {response.status_code}: the server gave no reason."
        raise error_cls(reason)


class EvalInfoResponseHandler(ResponseHandler[dict, None]):
    """The ``result`` of an eval-template lookup (``get-evals``, ``eval/<id>``).

    ``add_evaluation`` used to take this handler from the retired ai-evaluation package, so a
    futureagi-only install could not add an evaluation at all.
    """

    @classmethod
    def _parse_success(cls, response: Response) -> dict:
        data = response.json()
        if isinstance(data, dict) and "result" in data:
            return data["result"]
        raise DatasetError(f"Unexpected evaluation info response: {data}")

    @classmethod
    def _handle_error(cls, response: Response) -> None:
        if response.status_code in (401, 403):
            raise auth_error(response)
        reason = server_reason(response) or "the server gave no reason"
        raise DatasetError(f"Failed to get evaluation info: {response.status_code}: {reason}")


class Dataset(APIKeyAuth):
    # The id of the dataset whose import did not finish while this client waited for it.
    _unfinished_import: Optional[str] = None

    """Manager class for handling datasets

    This client can be used in two ways:
    1. As class methods for simple one-off operations:
        DatasetClient.download_dataset("my_dataset")

    2. As an instance for chained operations:
        client = DatasetClient(dataset_config=config)
        client.create().download("output.csv").delete()
    """

    # Not used any more: a call by name asks the server each time. Kept for code that clears it.
    _dataset_instance_cache = LRUCache(capacity=100)
    __static_attributes__ = ["get_dataset_config"]


    def __init__(
        self,
        dataset_config: Optional[DatasetConfig] = None,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
        **kwargs,
    ):
        kwargs.setdefault("user_agent", handwritten_user_agent())
        super().__init__(
            fi_api_key=fi_api_key,
            fi_secret_key=fi_secret_key,
            fi_base_url=fi_base_url,
            **kwargs,
        )

        self.file_path: Optional[str] = None
        self._set_dataset_config(dataset_config)

    def _set_dataset_config(self, dataset_config: Optional[DatasetConfig]) -> None:
        """Set ``dataset_config``; a config without an id is first looked up by name with this client."""
        if dataset_config and not dataset_config.id:
            try:
                fetched_config = self._fetch_dataset_config(dataset_config.name)
                self.dataset_config = fetched_config
            except DatasetNotFoundError:

                self.dataset_config = dataset_config
            except DatasetError as e:
                raise _wrapped_error(f"Failed to initialize dataset configuration for {dataset_config.name}: {e}", e)
        elif dataset_config and dataset_config.id:
            self.dataset_config = dataset_config
        else:
            self.dataset_config = None 

    # Instance methods for chaining
    def create(
        self, source: Optional[Union[str, os.PathLike, HuggingfaceDatasetConfig, pd.DataFrame]] = None
    ) -> "Dataset":
        """Create a dataset from empty config, local file path, Hugging Face config, or pandas DataFrame."""
        if not self.dataset_config:
            raise DatasetError("dataset_config must be set before creating a dataset.")

        if self.dataset_config.id:
            raise DatasetError(f"Dataset '{self.dataset_config.name}' appears to already exist with ID: {self.dataset_config.id}.")

        response_config = self._create_dataset(self.dataset_config, source)
        self.dataset_config.id = response_config.id
        self.dataset_config.name = response_config.name
        self.dataset_config.model_type = response_config.model_type
        return self

    def download(
        self,
        file_path: Optional[Union[str, os.PathLike]] = None,
        load_to_pandas: bool = False,
        format: Optional[str] = None,
        parse_json: bool = False,
    ) -> Union[str, pd.DataFrame, "Dataset"]:
        """Download the dataset to a file, or with ``load_to_pandas`` into a DataFrame.

        In a DataFrame the cells of JSON and array columns are text, such as ``"{'a': [1]}"``.
        ``parse_json=True`` gives dicts and lists, with ``None`` for a missing cell.
        """
        if file_path is not None:
            file_path = os.fspath(file_path)
        if not self.dataset_config or not self.dataset_config.name:
            raise DatasetError("Dataset name must be configured to download.")
        if not self.dataset_config.id:
            raise DatasetError(f"Dataset '{self.dataset_config.name}' must have an ID to be downloaded. Fetch config first if ID is missing.")

        download_result = self._download_dataset(
            self.dataset_config.name, file_path, load_to_pandas, format=format, parse_json=parse_json
        )
        if load_to_pandas:
            return download_result  
        else:
            self.file_path = download_result
            return self

    def delete(self) -> None:
        """Delete the current dataset"""
        if not self.dataset_config or not self.dataset_config.id:
            raise DatasetError("Dataset ID must be configured to delete.")
        self._delete()
        original_name = self.dataset_config.name # type: ignore
        original_model_type = self.dataset_config.model_type # type: ignore
        self.dataset_config = None

    def get_config(self) -> DatasetConfig:
        """Get the current dataset configuration"""
        if not self.dataset_config:
            raise DatasetError("No dataset configured for this instance.")
        return self.dataset_config

    def add_columns(
        self,
        columns: List[Union[Column, dict]],
    ) -> "Dataset":
        if not self.dataset_config or not self.dataset_config.id:
            raise DatasetError("Dataset must be configured with an ID to add columns.")

        if not columns:
            raise DatasetValidationError("Columns list cannot be empty.")

        processed_columns: List[Column]
        if all(isinstance(column, dict) for column in columns):
            try:
                processed_columns = [
                    Column(name=column["name"], data_type=column["data_type"])
                    for column in columns 
                ]
            except KeyError as e:
                raise DatasetValidationError(f"Invalid column dictionary structure: Missing key {e}")
            except Exception as e:
                raise DatasetValidationError(f"Invalid column data: {e}")
        elif all(isinstance(column, Column) for column in columns):
            processed_columns = columns 
        else:
            raise DatasetValidationError("Columns must be a list of Column objects or a list of dictionaries.")
        
        self._add_columns(columns=processed_columns)
        return self

    def add_rows(
        self,
        rows: List[Union[Row, dict]],
    ) -> "Dataset":
        if not self.dataset_config or not self.dataset_config.id:
            raise DatasetError("Dataset must be configured with an ID to add rows.")

        if not rows:
            raise DatasetValidationError("Rows list cannot be empty.")

        processed_rows: List[Row]
        if all(isinstance(row, dict) for row in rows):
            try:
                processed_rows = [
                    Row(
                        cells=[
                            Cell(column_name=cell["column_name"], value=cell["value"])
                            for cell in row_dict.get("cells", [])
                        ]
                    )
                    for row_dict in rows
                ]
            except KeyError as e:
                raise DatasetValidationError(f"Invalid row dictionary structure: Missing key {e}")
            except Exception as e:
                raise DatasetValidationError(f"Invalid row data: {e}")

        elif all(isinstance(row, Row) for row in rows):
            processed_rows = rows # type: ignore
        else:
            raise DatasetValidationError("Rows must be a list of Row objects or a list of dictionaries.")

        self._add_rows(processed_rows)
        return self

    def get_column_id(self, column_name: str) -> Optional[str]:
        if not self.dataset_config or not self.dataset_config.id:
            raise DatasetError("Dataset must be configured with an ID to get a column ID.")
        if not column_name:
            raise DatasetValidationError("Column name cannot be empty.")

        dataset_table = self._get_imported_page({"page_size": 1, "current_page_index": 0})
        for name in (str, str.strip):
            for column in dataset_table.columns:
                if name(column.name) == column_name:
                    return str(column.id)
        return None

    def _get_page(self, params: Dict[str, Any]) -> DatasetTable:
        url = f"{self._base_url}/{Routes.dataset_table.value.format(dataset_id=str(self.dataset_config.id))}"
        return self.request_with_retry(
            config=RequestConfig(method=HttpMethod.GET, url=url, params=params, timeout=DEFAULT_API_TIMEOUT),
            response_handler=DatasetResponseHandler,
        )

    def _get_imported_page(self, params: Dict[str, Any]) -> DatasetTable:
        """A page of the dataset, once the server has finished importing the file it was created from.

        The server answers ``create`` before it has written the columns and cells of a file. After
        ``IMPORT_TIMEOUT`` seconds the page is returned as it is, with a warning. A later call for
        the same dataset does not wait again: an import that failed may stay unfinished for ever.
        """
        dataset_id = str(self.dataset_config.id)
        started = time.monotonic()
        timeout = 0 if dataset_id == self._unfinished_import else IMPORT_TIMEOUT
        waiting = False
        while True:
            page = self._get_page(params)
            if not (isinstance(page.metadata, dict) and page.metadata.get("is_processing_data")):
                self._unfinished_import = None
                return page
            if not waiting and timeout:
                waiting = True
                logging.info("Waiting for the server to import dataset '%s'.", self.dataset_config.name)
            if time.monotonic() >= started + timeout:
                self._unfinished_import = dataset_id
                logging.warning(
                    "The server is still importing dataset '%s'. Some cells may be missing.",
                    self.dataset_config.name,
                )
                return page
            time.sleep(IMPORT_POLL_INTERVAL)

    def _with_column_ids(self, text: str) -> str:
        """``text`` with the column name in each ``{{name}}`` replaced by the id of the column."""

        def column_reference(match: "re.Match[str]") -> str:
            column_name = match.group(1).strip()
            column_id = self.get_column_id(column_name) if column_name else None
            if not column_id:
                raise DatasetError(
                    f"Referenced column '{{{{{column_name}}}}}' not found in dataset '{self.dataset_config.name}'"
                )
            return f"{{{{{column_id}}}}}"

        return re.sub(r"\{\{(.*?)\}\}", column_reference, text)

    def add_run_prompt(
        self,
        name: str,
        model: str,
        messages: List[Dict[str, str]],
        output_format: str = "string",
        concurrency: int = 5,
        max_tokens: int = 500,
        temperature: float = 0.5,
        presence_penalty: float = 1,
        frequency_penalty: float = 1,
        top_p: float = 1,
        tools: Optional[List[Dict]] = None,
        tool_choice: Optional[Any] = None,
        response_format: Optional[Dict] = None,
    ) -> "Dataset":

        if not self.dataset_config or not self.dataset_config.id:
            raise DatasetError("Dataset must be configured with an ID to add a run prompt column.")
        if not name:
            raise DatasetValidationError("Run prompt column name cannot be empty.")
        if not model:
            raise DatasetValidationError("Model cannot be empty for run prompt.")
        if not messages:
            raise DatasetValidationError("Messages list cannot be empty for run prompt.")
        for msg in messages:
            if not isinstance(msg, dict):
                raise UnexpectedDataFormatError("Each message must be a dictionary.")
            if "role" not in msg or "content" not in msg:
                raise UnexpectedDataFormatError("Each message must have 'role' and 'content' fields.")

        # The caller's messages stay as they are, so the same list can go to several models.
        processed_messages = []
        for msg in messages:
            content = msg["content"]
            if isinstance(content, str):
                content = [{"type": "text", "text": self._with_column_ids(content)}]
            elif isinstance(content, list):
                parts = []
                for part in content:
                    if not isinstance(part, dict):
                        part = {"type": "text", "text": str(part)}
                    elif "text" in part:
                        part = {**part, "text": self._with_column_ids(part["text"])}
                    parts.append(part)
                content = parts
            processed_messages.append({**msg, "content": content})

        config = {
            "dataset_id": str(self.dataset_config.id),
            "name": name,
            "config": {
                "model": model,
                "output_format": output_format,
                "concurrency": concurrency,
                "messages": processed_messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "presence_penalty": presence_penalty,
                "frequency_penalty": frequency_penalty,
                "top_p": top_p,
            },
        }

        if tools:
            config["config"]["tools"] = tools
        if tool_choice is not None:
            config["config"]["tool_choice"] = tool_choice
        if response_format:
            config["config"]["response_format"] = response_format

        url = f"{self._base_url}/{Routes.dataset_add_run_prompt_column.value}"
        self.request_with_retry(
            config=RequestConfig(method=HttpMethod.POST, url=url, json=config, timeout=DEFAULT_API_TIMEOUT),
            response_handler=DatasetResponseHandler,
        )
        

        return self

    def add_evaluation(
        self,
        name: str,
        eval_template: str,
        required_keys_to_column_names: Dict[str, str],
        model: str,
        save_as_template: bool = False,
        run: bool = True,
        reason_column: bool = False,
        config: Optional[Dict[str, Any]] = None,
        error_localizer: bool = False,
        kb_id: Optional[str] = None
        ) -> "Dataset":
        if not self.dataset_config or not self.dataset_config.id:
            raise DatasetError("Dataset must be configured with an ID to add an evaluation.")
        if not name:
            raise DatasetValidationError("Evaluation name cannot be empty.")
        if not eval_template:
            raise DatasetValidationError("Evaluation template name cannot be empty.")
        if not required_keys_to_column_names:
            raise DatasetValidationError("required_keys_to_column_names mapping cannot be empty.")

        if not model:
            raise DatasetValidationError("Model cannot be empty for evaluation.")

        # Query backend for all evals and match by name: the exact one, else the only one without regard to case
        evals_url = f"{self._base_url}/sdk/api/v1/get-evals/"
        all_evals = self.request_with_retry(
            config=RequestConfig(method=HttpMethod.GET, url=evals_url, timeout=DEFAULT_API_TIMEOUT),
            response_handler=EvalInfoResponseHandler,
        )
        listed = all_evals if isinstance(all_evals, list) else []
        usable = [ev for ev in listed if ev.get("eval_id") is not None]
        matches = [ev for ev in usable if ev.get("name") == eval_template]
        if not matches:
            matches = [ev for ev in usable if (ev.get("name") or "").lower() == eval_template.lower()]
            names = sorted({ev["name"] for ev in matches})
            if len(names) > 1:
                raise DatasetValidationError(
                    f"Evaluation template '{eval_template}' fits more than one evaluator: {quoted(names)}. "
                    "Nothing was added. Use the exact name."
                )
        matched_eval = matches[0] if matches else None
        eval_id = matched_eval["eval_id"] if matched_eval else None
        if eval_id is None:
            available = sorted({ev.get("name") or "" for ev in listed})
            raise DatasetValidationError(
                f"Unknown template: '{eval_template}'. Available: {available}"
            )

        # Custom evals have eval_id=0; use the UUID from get-evals directly
        # to avoid hitting /eval/0/ which may not resolve correctly.
        is_custom_eval = eval_id == 0
        if is_custom_eval and matched_eval:
            template_id = matched_eval.get("id", None)
            cfg = matched_eval.get("config") or {}
            required_keys = cfg.get("required_keys") or []
            optional_keys = cfg.get("optional_keys")
            if not template_id:
                raise DatasetValidationError(
                    f"Custom eval '{eval_template}' has no template UUID. Please check the eval configuration."
                )
        else:
            url = f"{self._base_url}/sdk/api/v1/eval/{eval_id}/"
            template_details = self.request_with_retry(
                config=RequestConfig(method=HttpMethod.GET, url=url, timeout=DEFAULT_API_TIMEOUT),
                response_handler=EvalInfoResponseHandler,
            )
            template_id = template_details["id"]
            required_keys = template_details["config"]["required_keys"] or []
            optional_keys = template_details["config"].get("optional_keys")

        for key in required_keys:
            if key not in required_keys_to_column_names:
                raise DatasetValidationError(
                    f"Required key '{key}' not found in required_keys_to_column_names for template '{eval_template}'"
                )

        # A code evaluator does not declare its inputs as required keys, and it scores a row without them
        # instead of failing. Its function says which keys it takes; any other key makes the run fail.
        needed, whole_row, filled = set(required_keys), False, ()
        inputs = EvalInputs(accepted=frozenset(required_keys) | frozenset(optional_keys or ()))
        if not required_keys:
            inputs, whole_row, filled = self._code_evaluator(eval_template, template_id, matched_eval.get("config"), config)
            needed = set() if whole_row else set(inputs.required)
        mapping = {}
        for key, column_name in required_keys_to_column_names.items():
            if not inputs.takes(key, whole_row):
                logging.warning("Evaluation '%s': template '%s' has no input '%s'; it is not sent.", name, eval_template, key)
                continue
            if column_name is None and key not in required_keys:
                continue  # an input that is left out
            if not column_name and key in needed:
                raise DatasetValidationError(f"Column name mapping for key '{key}' cannot be empty.")
            column_id = self.get_column_id(column_name) if column_name else None
            if column_id:
                mapping[key] = column_id
            elif key in needed or (column_name and key in inputs.may_be_none and not whole_row):
                raise DatasetError(f"Column '{column_name}' (mapped from key '{key}') not found in dataset '{self.dataset_config.name}'.")
            else:
                logging.warning(
                    "Evaluation '%s': the dataset has no column '%s' for the input '%s'; it is not sent.", name, column_name, key
                )

        left_out = [key for key in inputs.names if key in needed and key not in mapping]
        if left_out:
            # The server would score each of them as empty.
            raise DatasetValidationError(
                f"Evaluation template '{eval_template}' needs a value for {quoted(left_out)}. "
                "Add it to required_keys_to_column_names."
            )
        # The platform gives Python code None for all that has no value, also where the code has a default.
        read = [key for key, has_default in (inputs.others or {}).items() if not has_default]
        without = inputs.without_value(mapping)
        # A cell is a text, so a column is no way to give a list.
        as_none = [key for key in without if key in inputs.lost_defaults and not isinstance(inputs.with_default[key], str)]
        empty = [key for key in without if key in inputs.unsure or (key in inputs.lost_defaults and key not in as_none)]
        empty += [key for key in read if key not in mapping]
        if empty and not whole_row:
            logging.warning(
                "Evaluation '%s': template '%s' runs without a value for %s. Add it to required_keys_to_column_names if "
                "the score needs it.", name, eval_template, quoted(empty)
            )
        as_none += inputs.settings_without(mapping, filled)
        as_text = inputs.as_text_note(eval_template, mapping)
        if as_text:
            logging.warning("Evaluation '%s': %s Use client.evals.run of fi.platform to give one value for all rows.", name, as_text)
        if as_none:
            logging.warning(
                "Evaluation '%s': the code of template '%s' runs with None for %s, and not with the default in its function. "
                "Write the value into the code if the score needs it.", name, eval_template, quoted(as_none)
            )
        if inputs.reads_row and not whole_row and mapping.keys().isdisjoint(("context", "row_context")):
            logging.warning(
                "Evaluation '%s': the code of template '%s' reads %s, but the template does not ask for the row. It gets only "
                "the keys in required_keys_to_column_names.", name, eval_template, quoted(sorted(inputs.contexts))
            )
        eval_config = {
            "template_id": template_id,
            "run": run,
            "name": name,
            "save_as_template": save_as_template,
            "config": {
                "mapping": mapping,
                "config": config or {},
                "reason_column": reason_column,
            },
        }

        # Add optional fields to the top level payload
        if model:
            eval_config["model"] = model
        if error_localizer:
            eval_config["error_localizer"] = error_localizer
        if kb_id:
            eval_config["kb_id"] = kb_id

        url = f"{self._base_url}/model-hub/develops/{str(self.dataset_config.id)}/add_user_eval/"
        self.request_with_retry(
            config=RequestConfig(method=HttpMethod.POST, url=url, json=eval_config, timeout=DEFAULT_API_TIMEOUT),
            response_handler=DatasetResponseHandler,
        )

        return self

    def _code_evaluator(
        self, eval_template: str, template_id: Any, template_config: Optional[Dict[str, Any]], config: Optional[Dict[str, Any]]
    ) -> Tuple[EvalInputs, bool, Collection[str]]:
        """The inputs of an evaluator that declares none, whether the runner gives it the whole row, and the settings
        whose defaults the platform fills in."""
        template_config = template_config or {}
        if template_config.get("eval_type_id") in PROMPT_EVALUATORS:
            return NO_INPUTS, False, ()
        whole_row = gets_whole_row(template_config, None)
        code = template_config.get("code")
        if not code:
            own_code = (config or {}).get("code")  # custom_code_evaluation takes the code from the call
            return code_inputs(own_code if isinstance(own_code, str) else "", None), whole_row, ()

        # This may be the code of a draft. The version that runs decides.
        url = f"{self._base_url}/model-hub/eval-templates/{template_id}"
        try:
            detail = self._get_eval_info(f"{url}/detail/")
            version = None
            if detail.get("has_unsaved_changes") or (detail.get("version_count") or 0) > 1:
                version = running_version(self._get_eval_info(f"{url}/versions/")["versions"])
            snapshot = (version or {}).get("config_snapshot")
            whole_row = whole_row or gets_whole_row(detail.get("config"), None) or gets_whole_row(snapshot, None)
            inputs = version_inputs(version, detail.get("code") or code, detail.get("code_language"))
            return inputs, whole_row, (detail.get("config") or {}).get("function_params_schema") or ()
        except (SDKException, RequestException, AttributeError, KeyError, TypeError) as error:
            logging.warning("The inputs of evaluation template '%s' could not be checked: %s", eval_template, error)
            return _replace(code_inputs(code, template_config.get("language")), required=frozenset(), settings={}), whole_row, ()

    def _get_eval_info(self, url: str) -> Dict[str, Any]:
        return self.request_with_retry(
            config=RequestConfig(method=HttpMethod.GET, url=url, timeout=DEFAULT_API_TIMEOUT),
            response_handler=EvalInfoResponseHandler,
        )

    def get_eval_stats(self) -> Dict[str, Any]:
        if not self.dataset_config or not self.dataset_config.id:
            raise DatasetError("Dataset must be configured with an ID to get evaluation stats.")
        return self._get_eval_stats()

    def _get_eval_stats(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        url = (
            self._base_url
            + "/"
            + Routes.dataset_eval_stats.value.format(
                dataset_id=str(self.dataset_config.id)
            )
        )
        return self.request_with_retry(
            config=RequestConfig(method=HttpMethod.GET, url=url, params=params or {}, timeout=DEFAULT_API_TIMEOUT),
            response_handler=DatasetResponseHandler,
        )

    def add_optimization(
        self,
        optimization_name: str,
        prompt_column_name: str,
        optimize_type: str = "PROMPT_TEMPLATE",
        model_config: Optional[Dict[str, Any]] = None,
    ) -> "Dataset":

        if not self.dataset_config or not self.dataset_config.id:
            raise DatasetError("Dataset must be configured with an ID to add an optimization.")
        if not optimization_name:
            raise DatasetValidationError("Optimization name cannot be empty.")
        if not prompt_column_name:
            raise DatasetValidationError("Prompt column name for optimization cannot be empty.")

        valid_optimize_types = ["PROMPT_TEMPLATE", "MODEL_PARAMETERS", "HYBRID"]
        if optimize_type not in valid_optimize_types:
            raise DatasetValidationError(
                f"Invalid optimize_type: '{optimize_type}'. Must be one of: {', '.join(valid_optimize_types)}"
            )

        column_id = self.get_column_id(prompt_column_name)
        if not column_id:
            raise DatasetError(
                f"Prompt Column '{prompt_column_name}' not found in dataset '{self.dataset_config.name}'"
            )

        # Try to get metrics that use this column
        metrics_url = f"{self._base_url}/model-hub/metrics/by-column/"
        try:
            metrics_response = self.request_with_retry(
                config=RequestConfig(
                    method=HttpMethod.GET, url=metrics_url, params={"column_id": column_id}, timeout=DEFAULT_API_TIMEOUT
                ),
                response_handler=DatasetResponseHandler,
            )

            # The backend already filters metrics that use the specified column
            # so we can directly extract the IDs
            eval_template_ids = [metric["id"] for metric in metrics_response["result"]]

        except Exception as e:
            print(f"Warning: Could not get metrics by column ({e}). Trying alternative approach...")
            eval_template_ids = []

        # That list leaves out some built-in evaluators. The statistics of the column have all that use it.
        if not eval_template_ids:
            try:
                eval_stats = self._get_eval_stats({"column_ids": column_id})
                templates = eval_stats.get("result") if isinstance(eval_stats, dict) else eval_stats
                # Each entry is an eval template, or None for one without statistics. The evaluations of
                # the dataset are in its "result".
                eval_template_ids = [
                    evaluation["id"]
                    for template in templates or []
                    if isinstance(template, dict)
                    for evaluation in template.get("result") or []
                    if isinstance(evaluation, dict) and evaluation.get("id")
                ]
                print(f"Found {len(eval_template_ids)} evaluations that use column '{prompt_column_name}'")

            except Exception as e:
                if isinstance(e, (ConnectionError, Timeout)):  # no answer does not mean that there are no evaluations
                    raise
                print(f"Warning: Could not get evaluation stats ({e})")

        if not eval_template_ids:
            raise DatasetError(
                f"No finished evaluations found for optimization in dataset '{self.dataset_config.name}'. "
                f"Add an evaluation to the dataset, or wait for it to finish, before setting up optimization. "
                f"The column '{prompt_column_name}' needs to be referenced by at least one evaluation."
            )

        # Create user_eval_template_mapping (mapping eval template IDs to themselves)
        user_eval_template_mapping = {str(eval_id): str(eval_id) for eval_id in eval_template_ids}
        
        payload = {
            "name": optimization_name,
            "column_id": column_id,
            "optimize_type": optimize_type,
            "user_eval_template_ids": eval_template_ids,
            "dataset_id": str(self.dataset_config.id),
            "model_config": model_config or {},
            "messages": [],  # Required field, empty array for now
            "user_eval_template_mapping": user_eval_template_mapping,
        }

        opt_url = f"{self._base_url}/model-hub/optimisation/create/"
        self.request_with_retry(
            config=RequestConfig(method=HttpMethod.POST, url=opt_url, json=payload, timeout=DEFAULT_API_TIMEOUT),
            response_handler=DatasetResponseHandler,
        )

        return self

    # Protected internal methods
    def _fetch_dataset_config(self, dataset_name: str) -> DatasetConfig:
        if not dataset_name:
            raise DatasetValidationError("Dataset name cannot be empty when fetching configuration.")
        url = f"{self._base_url}/{Routes.dataset_names.value}"
        try:
            dataset_config_obj = self.request_with_retry(
                config=RequestConfig(
                    method=HttpMethod.GET,
                    url=url,
                    params={"search_text": dataset_name},
                    timeout=DEFAULT_API_TIMEOUT,
                ),
                response_handler=DatasetResponseHandler,
            )
            if not isinstance(dataset_config_obj, DatasetConfig):
                 raise DatasetError(f"Fetched configuration for '{dataset_name}' is not a valid DatasetConfig object.")
            return dataset_config_obj
        except DatasetNotFoundError as e:
            raise e
        except DatasetError:
            raise
        except Exception as e: # Catch other unexpected errors during the request
            raise _wrapped_error(f"An unexpected error occurred while fetching dataset config for '{dataset_name}': {e}", e)

    def _create_dataset(
        self,
        config: DatasetConfig,
        source: Optional[Union[str, os.PathLike, HuggingfaceDatasetConfig, pd.DataFrame]],
    ) -> DatasetConfig:
        """Internal method for dataset creation logic"""
        if source is None:
            return self._create_empty_dataset(config)
        elif isinstance(source, (str, os.PathLike)):
            source_path = os.fspath(source)
            if not os.path.exists(source_path):
                raise DatasetValidationError(f"File not found at source path: {source_path}")
            return self._create_from_file(config, source_path)
        elif isinstance(source, pd.DataFrame):
            return self._create_from_dataframe(config, source)
        elif isinstance(source, HuggingfaceDatasetConfig):
            return self._create_from_huggingface(config, source)
        else:
            raise DatasetValidationError(
                f"Unsupported source type for dataset creation: {type(source).__name__}. "
                "Supported sources are None, a local file path (str/PathLike), "
                "HuggingfaceDatasetConfig, or pandas.DataFrame."
            )

    def _create_from_dataframe(
        self, config: DatasetConfig, dataframe: pd.DataFrame
    ) -> DatasetConfig:
        """Create a dataset by uploading a pandas DataFrame as UTF-8 JSONL."""
        if not isinstance(dataframe, pd.DataFrame):
            raise DatasetValidationError(
                f"Expected a pandas.DataFrame, got {type(dataframe).__name__}."
            )
        if len(dataframe.columns) == 0:
            raise DatasetValidationError(
                "DataFrame source must contain at least one column."
            )
        if dataframe.empty:
            raise DatasetValidationError(
                "DataFrame source must contain at least one row."
            )

        df = dataframe.copy()
        # Preserve a named index (e.g., row_id / id) if not already present as a column.
        if df.index.name is not None:
            idx_name = str(df.index.name).strip()
            if idx_name and idx_name not in [str(c) for c in df.columns]:
                df = df.reset_index()

        seen_cols: set[str] = set()
        normalized_cols: List[str] = []
        for col in df.columns:
            col_name = str(col).strip()
            if not col_name:
                raise DatasetValidationError(
                    "DataFrame source contains an empty or whitespace-only column name."
                )
            if col_name in seen_cols:
                raise DatasetValidationError(
                    f"DataFrame source contains duplicate column name: {col_name!r}."
                )
            seen_cols.add(col_name)
            normalized_cols.append(col_name)
        df.columns = normalized_cols

        # DataFrame.to_json rounds floats to at most 15 decimals.
        file_bytes = "".join(_json_line(record) for record in df.to_dict(orient="records")).encode("utf-8")
        safe_base = "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "_" for ch in config.name).strip("_") or "dataset"
        files = {"file": (f"{safe_base}.jsonl", file_bytes, "application/x-ndjson")}
        data = {"model_type": config.model_type.value, "new_dataset_name": config.name}
        url = f"{self._base_url}/{Routes.dataset_local.value}"

        return self.request_with_retry(
            config=RequestConfig(
                method=HttpMethod.POST,
                url=url,
                data=data,
                files=files,
                timeout=DEFAULT_API_TIMEOUT,
            ),
            response_handler=DatasetResponseHandler,
        )

    def _create_empty_dataset(self, config: DatasetConfig) -> DatasetConfig:
        """Create an empty dataset"""
        payload = {
            "new_dataset_name": config.name,
            "model_type": config.model_type.value,
        }
        url = f"{self._base_url}/{Routes.dataset_empty.value}"
        return self.request_with_retry(
            config=RequestConfig(method=HttpMethod.POST, url=url, json=payload, timeout=DEFAULT_API_TIMEOUT),
            response_handler=DatasetResponseHandler,
        )

    def _create_from_file(self, config: DatasetConfig, file_path: str) -> DatasetConfig:
        """Create dataset from local file"""
        supported_extensions = [".csv", ".xlsx", ".xls", ".json", ".jsonl"]
        file_ext = os.path.splitext(file_path)[1].lower()
        if file_ext not in supported_extensions:
            raise DatasetValidationError(
                f"Unsupported file format: {file_ext}. Must be one of: {', '.join(supported_extensions)}"
            )

        try:
            # Use context manager to properly close the file
            with open(file_path, "rb") as f:
                file_content = f.read()
            files = {"file": (os.path.basename(file_path), file_content)}
        except IOError as e:
            raise DatasetError(f"Error reading file {file_path}: {e}")
            
        data = {"model_type": config.model_type.value, "new_dataset_name": config.name}
        url = f"{self._base_url}/{Routes.dataset_local.value}"

        return self.request_with_retry(
            config=RequestConfig(
                method=HttpMethod.POST, url=url, data=data, files=files, timeout=DEFAULT_API_TIMEOUT
            ),
            response_handler=DatasetResponseHandler,
        )

    def _create_from_huggingface(
        self, config: DatasetConfig, hf_config: HuggingfaceDatasetConfig
    ) -> DatasetConfig:
        """Create dataset from Hugging Face"""
        data = {
            "name": config.name,
            "huggingface_dataset_name": hf_config.name,
            "model_type": config.model_type.value,
        }
        if hf_config.split:
            data["huggingface_dataset_split"] = hf_config.split
        if hf_config.subset:
            data["huggingface_dataset_config"] = hf_config.subset
        if hf_config.num_rows:
            data["num_rows"] = hf_config.num_rows

        url = f"{self._base_url}/{Routes.dataset_huggingface.value}"
        return self.request_with_retry(
            config=RequestConfig(method=HttpMethod.POST, url=url, data=data, timeout=DEFAULT_API_TIMEOUT),
            response_handler=DatasetResponseHandler,
        )

    def _download_dataset(
        self,
        name: str,
        file_path: Optional[str] = None,
        load_to_pandas: bool = False,
        format: Optional[str] = None,
        parse_json: bool = False,
    ) -> Union[str, pd.DataFrame]:
        """Internal method for dataset download"""
        if not self.dataset_config or not self.dataset_config.id:
            raise DatasetError("Dataset ID must be available in configuration to download.")

        extension = None
        if format is not None:
            normalized_format = str(format).strip().lower().lstrip(".")
            if normalized_format not in {"csv", "json", "jsonl"}:
                raise DatasetValidationError(
                    "Unsupported dataset download format. Must be one of: csv, json, jsonl"
                )
            extension = f".{normalized_format}"

        temp_path = None
        structured_cells: Optional[Dict[str, List[Any]]] = None
        text_cells: Optional[Dict[str, List[Any]]] = {} if load_to_pandas else None
        column_types: Dict[str, DataTypeChoices] = {}
        result_columns: Dict[str, None] = {}
        if parse_json and load_to_pandas:
            structured_cells = {}
        if not file_path and load_to_pandas:
            # A private file for this call only, removed once it has been read.
            temp_path = get_tempfile_path(
                DATASET_TEMP_FILE_PREFIX, DATASET_TEMP_FILE_SUFFIX
            )
            file_path = temp_path
        elif not file_path:
            safe_name = os.path.basename(str(name or "").strip())
            if not safe_name or safe_name in (".", "..") or safe_name != str(name or "").strip():
                raise DatasetError(
                    f"Unsafe dataset name for default output filename: {name!r}. Pass file_path to name the file yourself."
                )
            file_path = f"{safe_name}{extension or '.csv'}"
            logging.info(f"No file path specified. Defaulting to '{file_path}'.")

        try:
            row_count = self._write_dataset_pages(
                file_path,
                format=format,
                structured_cells=structured_cells,
                text_cells=text_cells,
                column_types=column_types,
                result_columns=result_columns,
            )
            if load_to_pandas:
                frame = self._read_downloaded_file(file_path, format=format)
                suffix = extension or os.path.splitext(file_path)[1].lower()
                if suffix == ".xlsx" and len(frame) < row_count:
                    frame = frame.reindex(range(row_count))  # read_excel leaves out empty rows at the end
                labels = frame.columns
                # read_json reads names that are all numbers or all dates as such. Then "1" is not found, "2024-01" stands
                # for each day of the month, and two names can be one, so the cells are put back under the dataset's names.
                renamed = len(labels) == len(column_types) and not all(isinstance(label, str) for label in labels)
                if renamed:
                    frame.columns = list(column_types)
                for column_name, values in (structured_cells or {}).items():
                    frame[column_name] = pd.Series(
                        values, index=frame.index, dtype=object
                    )
                frame = self._restore_text_cells(frame, text_cells or {})
                if suffix != ".csv":
                    frame = self._parse_datetime_cells(frame, column_types)
                frame = self._restore_missing_cells(frame, column_types)
                self._warn_about_missing_results(frame, result_columns)
                if renamed:
                    frame.columns = labels
                return frame
        finally:
            if temp_path and os.path.exists(temp_path):
                os.remove(temp_path)
        return file_path

    def _write_dataset_pages(
        self,
        file_path: str,
        format: Optional[str] = None,
        structured_cells: Optional[Dict[str, List[Any]]] = None,
        text_cells: Optional[Dict[str, List[Any]]] = None,
        column_types: Optional[Dict[str, DataTypeChoices]] = None,
        result_columns: Optional[Dict[str, None]] = None,
    ) -> int:
        """Write every page of the dataset to ``file_path`` and return the number of rows.

        The pages are staged in a private temporary file (mode 0600, removed on
        every path), and ``file_path`` is opened only after the last page has
        arrived and been written there: a download that fails part way, or
        fails to serialise, leaves an existing file exactly as it was. The
        staged bytes are then copied into ``file_path`` in place, so its mode,
        owner, links and symlinks stay as a direct write would leave them. That
        final local copy is not atomic: a crash during it can leave the target
        partly written.

        CSV pages are written in the first page's column order; a page with a
        different set of columns raises ``DatasetError``. JSON and Excel pages
        are collected and written once.

        A ``structured_cells`` dict is filled with the parsed values of every JSON
        and array column, in row order, by column name, a ``text_cells`` dict the same
        way with the values of every text column, and a ``column_types`` dict with the
        type of every column by name. A column that stays text because a cell would lose
        something in its type counts as a text column in all three. Without
        ``structured_cells`` so do the JSON and array columns of a CSV file.
        A ``result_columns`` dict gets the names of the columns with results of evaluations.
        """
        # The same dispatch as DatasetTable.to_file: by the end of the path.
        extension = None
        if format is not None:
            normalized_format = str(format).strip().lower().lstrip(".")
            if normalized_format not in {"csv", "json", "jsonl"}:
                raise DatasetValidationError(
                    "Unsupported dataset download format. Must be one of: csv, json, jsonl"
                )
            extension = f".{normalized_format}"
        if extension is None:
            extension = next(
                (
                    suffix
                    for suffix in (".jsonl", ".json", ".csv", ".xlsx", ".xls")
                    if file_path.lower().endswith(suffix)
                ),
                None,
            )
        if extension is None:
            raise ValueError(f"Unsupported file format: {file_path}")
        if extension == ".xls":
            raise ValueError("Unsupported dataset download format: .xls. Use .xlsx instead.")
        params = {"page_size": PAGE_SIZE, "current_page_index": 0}
        # Only the extension of the caller's path is used, never its directory.
        staged = get_tempfile_path(DATASET_TEMP_FILE_PREFIX, extension)
        columns: Optional[List[str]] = None
        records: List[Dict[str, Any]] = []
        frames: List[pd.DataFrame] = []
        # A column gets its type only when every cell of the dataset keeps its exact value.
        stored_texts: Dict[str, List[Optional[str]]] = {}
        as_text = set()
        typed_pages = set()
        dates = set()
        row_count = 0
        try:
            with tqdm(desc="Downloading dataset") as pbar:
                while True:
                    pbar.set_postfix({"page": params["current_page_index"] + 1})
                    first_page = params["current_page_index"] == 0
                    dataset_table = self._get_imported_page(params) if first_page else self._get_page(params)
                    page, page_texts, page_as_text = dataset_table._to_typed_df()
                    for column_name, values in page_texts.items():
                        # A column that a page does not have is missing in its rows.
                        texts = stored_texts.setdefault(column_name, [])
                        texts.extend([None] * (row_count - len(texts)) + values)
                        if column_name in page_as_text:
                            as_text.add(column_name)
                        elif pd.api.types.is_datetime64_any_dtype(page[column_name]):
                            dates.add(column_name)
                        if column_name in as_text:
                            page[column_name] = pd.Series(values, index=page.index, dtype=object)
                        elif any(values):
                            typed_pages.add(column_name)
                    row_count += len(page)
                    if column_types is not None:
                        column_types.update(
                            (column.name, column.data_type)
                            for column in dataset_table.columns
                        )
                    if result_columns is not None:
                        result_columns.update(
                            (column.name, None) for column in dataset_table.columns if is_result_column(column.source)
                        )
                    if text_cells is not None:
                        for column in dataset_table.columns:
                            # Integers too: the server keeps text such as 007 in an integer column.
                            if column.data_type == DataTypeChoices.INTEGER or column.data_type not in _EMPTY_IS_MISSING:
                                text_cells.setdefault(column.name, []).extend(page[column.name])
                    if structured_cells is not None:
                        for column in dataset_table.columns:
                            if column.data_type in (DataTypeChoices.JSON, DataTypeChoices.ARRAY):
                                cells = page[column.name].astype(object)
                                # pandas may hold a missing cell as NaN.
                                structured_cells.setdefault(column.name, []).extend(cells.where(cells.notna(), None))
                    if extension == ".csv":
                        # CSV rows are matched to the header by position, so
                        # later pages take page 1's column order.
                        if columns is None:
                            columns = list(page.columns)
                        elif set(page.columns) != set(columns):
                            raise DatasetError(
                                f"Page {params['current_page_index'] + 1} of the dataset has "
                                "different columns from page 1; the download was stopped and "
                                f"'{file_path}' was not changed."
                            )
                        else:
                            page = page[columns]
                        # CSV has no native representation for arrays and objects.
                        # Encode those cells as JSON so a round trip never emits
                        # Python's single-quoted repr (for example ``{'x': [1]}``).
                        page = _serialize_structured_columns(page)
                        first = params["current_page_index"] == 0
                        page.to_csv(staged, mode="w" if first else "a", header=first, index=False)
                    elif extension in (".json", ".jsonl"):
                        records.extend(_json_records(page))
                    else:
                        frames.append(page)
                    params["current_page_index"] += 1
                    metadata = dataset_table.metadata if isinstance(dataset_table.metadata, dict) else {}
                    raw_total = metadata.get("total_pages")
                    if raw_total is None:
                        raw_total = metadata.get("totalPages")
                    try:
                        total_pages = int(raw_total) if raw_total is not None else 0
                    except (ValueError, TypeError):
                        total_pages = 0
                    has_more = metadata.get("has_more", metadata.get("hasMore"))
                    if has_more is False or total_pages <= params["current_page_index"] or not dataset_table.rows:
                        pbar.update(1)
                        break
            for note in filter(None, (_date_note(name, stored_texts[name]) for name in sorted(dates - as_text))):
                logging.warning(note)
            # A cell on one page can keep a column as text, or its dates in UTC: the other pages follow.
            late: Dict[str, List[Any]] = {name: stored_texts[name] for name in as_text & typed_pages}
            for column_name in dates - as_text:
                stored_texts[column_name].extend([None] * (row_count - len(stored_texts[column_name])))
                if _has_several_zones(stored_texts[column_name]):
                    write = {".csv": str, ".xlsx": pd.Timestamp}.get(extension, pd.Timestamp.isoformat)
                    late[column_name] = [None if date is None else write(date) for date in _in_utc(stored_texts[column_name])]
            for column_name in as_text:
                stored_texts[column_name].extend([None] * (row_count - len(stored_texts[column_name])))
                if text_cells is not None:
                    text_cells[column_name] = [text if text and text.strip() else None for text in stored_texts[column_name]]
                if structured_cells is not None:
                    structured_cells.pop(column_name, None)
                if column_types is not None:
                    column_types[column_name] = DataTypeChoices.TEXT
            for column_name, values in late.items():
                for record, value in zip(records, values):
                    if column_name in record:
                        record[column_name] = value
            if extension == ".csv" and format is None and text_cells is not None and column_types and structured_cells is None:
                # A DataFrame has the text of the released version. The file itself holds JSON.
                for column_name, data_type in column_types.items():
                    if data_type in (DataTypeChoices.JSON, DataTypeChoices.ARRAY):
                        text_cells[column_name] = [_released_text(text, data_type) for text in stored_texts[column_name]]
                        column_types[column_name] = DataTypeChoices.TEXT
            if extension == ".csv" and late:
                staged_rows = pd.read_csv(
                    staged, dtype=str, keep_default_na=False, header=0, names=columns, skip_blank_lines=False
                )
                staged_rows.assign(**late).to_csv(staged, index=False)
            if extension == ".json":
                with open(staged, "w") as f:
                    json.dump(records, f)
            elif extension == ".jsonl":
                with open(staged, "w") as f:
                    for record in records:
                        f.write(json.dumps(record) + "\n")
            elif extension in (".xlsx", ".xls"):
                rows = pd.concat(frames, ignore_index=True)
                for column_name, values in late.items():
                    rows[column_name] = pd.Series(values, index=rows.index, dtype=object)
                _write_excel(rows, staged)
            with open(staged, "rb") as source, open(file_path, "wb") as target:
                shutil.copyfileobj(source, target)
            return row_count
        finally:
            if os.path.exists(staged):
                os.remove(staged)

    @staticmethod
    def _restore_text_cells(
        frame: pd.DataFrame, text_cells: Dict[str, List[Any]]
    ) -> pd.DataFrame:
        """Put back the text that the pandas readers change.

        ``read_csv`` reads "007" as 7. A column with such a value gets the values of the
        dataset. Every other column stays as pandas read it: numbers in a text column load
        as numbers, and what the reader takes for a missing cell, such as "", "N/A", "NaN"
        or "None" in a CSV file, is missing, as in version 0.9.0.
        A typed column with a value such as "007" is a text column here, as a whole.
        """

        def is_same(read: Any, text: Any) -> bool:
            if isinstance(text, int) and isinstance(read, str):
                return False  # an integer with more digits than Excel keeps is in the file as text
            if isinstance(read, bool):
                return str(read).lower() == str(text).strip().lower()
            if isinstance(read, int):
                return read in _INT64 and (str(read) == str(text).strip() or _is_number(str(text)))
            if isinstance(read, float):
                return _is_number(str(text))
            return str(read) == str(text)

        for column_name, values in text_cells.items():
            if column_name not in frame.columns or len(values) != len(frame):
                continue
            exact = _exact_integers(values) if frame[column_name].dtype.kind in "iuf" else None
            if exact:
                # read_csv has these numbers too. read_json rounds hashes of 64 bits, and long ids with pandas 2.
                if exact != (frame[column_name].dtype, frame[column_name].tolist()):
                    frame[column_name] = pd.Series(exact[1], index=frame.index, dtype=exact[0])
                continue
            missing = frame[column_name].isna() | pd.isna(pd.Series(values, index=frame.index, dtype=object))
            # read_csv has '' for a missing cell below an integer of more than 64 bits.
            if (missing & frame[column_name].notna()).any() or not all(
                gone or is_same(read, text) for read, text, gone in zip(frame[column_name], values, missing)
            ):
                kept = [value for value, gone in zip(values, missing) if not gone]
                if kept and all(isinstance(value, int) for value in kept):
                    # As floats next to missing cells, or in Excel, large integers lose digits.
                    frame[column_name] = pd.Series(
                        [None if gone else value for value, gone in zip(values, missing)],
                        index=frame.index,
                        dtype="Int64" if missing.any() else "int64",
                    )
                    continue
                frame[column_name] = pd.Series(
                    [float("nan") if gone else value for value, gone in zip(values, missing)],
                    index=frame.index,
                )
        return frame

    @staticmethod
    def _parse_datetime_cells(
        frame: pd.DataFrame, column_types: Dict[str, DataTypeChoices]
    ) -> pd.DataFrame:
        """Read the ISO 8601 text of the datetime columns of a JSON file as datetimes.

        ``read_json`` does so only for columns with a name such as ``created_at``.
        """
        for column_name, data_type in column_types.items():
            if data_type == DataTypeChoices.DATETIME and column_name in frame.columns:
                try:
                    frame[column_name] = pd.to_datetime(frame[column_name], format="ISO8601")
                except (ValueError, TypeError):
                    # For example, some cells have a time zone and some do not.
                    continue
        return frame

    @staticmethod
    def _restore_missing_cells(
        frame: pd.DataFrame, column_types: Dict[str, DataTypeChoices]
    ) -> pd.DataFrame:
        """Undo what reading a file back does to the missing cells of a column.

        The pandas readers have no dtype for a boolean column with a missing cell:
        CSV gives objects with NaN (which is truthy), JSON gives 1.0, 0.0 and NaN.
        Such a column becomes the nullable ``boolean`` dtype, with ``pd.NA`` for
        the missing cells. In JSON and array columns a missing cell is ``None``.
        """
        for column_name, data_type in column_types.items():
            if column_name not in frame.columns:
                continue
            cells = frame[column_name]
            if not cells.isna().any():
                continue
            if data_type == DataTypeChoices.BOOLEAN:
                frame[column_name] = cells.astype("boolean")
            elif data_type in (DataTypeChoices.JSON, DataTypeChoices.ARRAY):
                cells = cells.astype(object)
                frame[column_name] = cells.where(cells.notna(), None)
        return frame

    def _warn_about_missing_results(self, frame: pd.DataFrame, result_columns: Collection[str]) -> None:
        """One warning for a DataFrame with evaluations that have no result in some rows."""
        missing = {name: int(frame[name].isna().sum()) for name in result_columns if name in frame.columns}
        found = [f"{name!r} in {count}" for name, count in missing.items() if count]
        if found:
            logging.warning(
                "Dataset '%s': evaluations without a result, of %d rows: %s. These cells are empty (NaN or <NA>), and NaN "
                "counts as true in an 'if'. Check .isna() before you use the values.",
                self.dataset_config.name if self.dataset_config else "", len(frame), ", ".join(found),
            )

    @staticmethod
    def _read_json(file_path: str, *, lines: bool) -> pd.DataFrame:
        """Read a file of rows with every digit of its numbers."""
        try:
            # Dates are read by column type: read_json itself goes by names such as "timestamp".
            if not _PANDAS_3_1:
                return pd.read_json(file_path, lines=lines, convert_dates=False, precise_float=True)
            frame = pd.read_json(file_path, lines=lines, dtype=False, precise_float=True)
        except ValueError as error:
            if "Range error" not in str(error):
                raise
            # pandas has no precise reading of a number below 2.2e-308. Python's own reader has.
            with open(file_path, encoding="utf-8") as file:
                frame = pd.DataFrame([json.loads(line) for line in file] if lines else json.load(file))
        # By position: read_json reads names such as "1" and "1.0" as one number, which gives two columns of one name.
        for position in range(frame.shape[1]):
            cells = frame.iloc[:, position]
            if cells.dtype == object:
                cells = cells.where(cells.notna(), None)  # dtype=False gives NaN for a missing cell next to objects
            frame.isetitem(position, _numbers_as_read_json(cells))
        return frame

    def _read_downloaded_file(self, file_path: str, format: Optional[str] = None) -> pd.DataFrame:
        """Load a downloaded dataset file into a DataFrame."""
        if not os.path.exists(file_path) or os.path.getsize(file_path) == 0:
            return pd.DataFrame()

        extension = (
            f".{str(format).strip().lower().lstrip('.')}"
            if format
            else os.path.splitext(file_path)[1].lower()
        )
        if extension == ".csv":
            try:
                return pd.read_csv(file_path, **_CSV_EXACT)
            except pd.errors.EmptyDataError:
                return pd.DataFrame()
            except Exception as e:
                raise DatasetError(
                    f"Error reading CSV file '{file_path}' with pandas: {e}"
                )
        elif extension == ".json":
            try:
                # The file holds one JSON array of row objects, not JSON Lines.
                return self._read_json(file_path, lines=False)
            except pd.errors.EmptyDataError:
                return pd.DataFrame()
            except Exception as e:
                raise DatasetError(
                    f"Error reading JSON file '{file_path}' with pandas: {e}"
                )
        elif extension == ".jsonl":
            try:
                return self._read_json(file_path, lines=True)
            except pd.errors.EmptyDataError:
                return pd.DataFrame()
            except Exception as e:
                raise DatasetError(
                    f"Error reading JSONL file '{file_path}' with pandas: {e}"
                )
        elif extension == ".xlsx":
            return pd.read_excel(file_path)
        raise DatasetValidationError(
            f"Unsupported file format for pandas loading: {file_path}"
        )

    def _delete(self) -> None:
        """Internal method to delete dataset"""
        if not self.dataset_config or not self.dataset_config.id:
            raise DatasetError("Dataset ID must be configured for deletion internal call.")

        url = f"{self._base_url}/{Routes.dataset_delete.value}"
        payload = {"dataset_ids": [str(self.dataset_config.id)]}

        self.request_with_retry(
            config=RequestConfig(method=HttpMethod.DELETE, url=url, json=payload, timeout=DEFAULT_API_TIMEOUT),
            response_handler=DatasetResponseHandler,
        )

    def _add_columns(self, columns: List[Column]) -> None:
        """Add columns to the dataset"""

        if not self.dataset_config or not getattr(self.dataset_config, "id", None):
            raise DatasetError("No dataset configured with an ID for column addition.")

        if not isinstance(columns, list):
            raise DatasetValidationError("Columns must be a list.")

        if not all(isinstance(column, Column) for column in columns):
            raise DatasetValidationError("Each item in columns list must be a Column object for _add_columns.")

        serialized_columns = [column.to_dict() for column in columns]
        url = f"{self._base_url}/{Routes.dataset_add_columns.value.format(dataset_id=str(self.dataset_config.id))}"
        payload = {
            "new_columns_data": serialized_columns,
        }

        self.request_with_retry(
            config=RequestConfig(method=HttpMethod.POST, url=url, json=payload, timeout=DEFAULT_API_TIMEOUT),
            response_handler=DatasetResponseHandler,
        )

    @staticmethod
    def _row_for_request(row: Row) -> Dict[str, Any]:
        """A row as the add-rows contract takes it: an id and cells of ``column_name`` and ``value`` only.

        The server refuses any other field (``Row.to_dict`` also carries a cell's ``column_id``,
        ``row_id``, ``value_infos``, ``metadata``, ``status`` and ``failure_reason``, which describe a
        stored cell, not a new one).
        """
        cells = []
        for cell in row.cells:
            if not cell.column_name:
                raise DatasetValidationError("Each cell needs a column_name to be added to a dataset.")
            try:
                value = _request_value(cell.value)
            except (DatasetValidationError, TypeError) as error:
                raise type(error)(f"Column {cell.column_name!r}: {error}") from None
            cells.append({"column_name": cell.column_name, "value": value})
        return {"id": str(row.id), "cells": cells}

    def _add_rows(self, rows: List[Row], **kwargs) -> None:
        """Add rows to the dataset"""
        if not self.dataset_config or not self.dataset_config.id:
            raise DatasetError("No dataset configured with an ID for row addition")
        
        if not isinstance(rows, list):
            raise DatasetValidationError("Rows must be a list.")
        if not all(isinstance(row, Row) for row in rows):
            raise DatasetValidationError("Each item in rows list must be a Row object for _add_rows.")

        serialized_rows = [self._row_for_request(row) for row in rows]

        url = f"{self._base_url}/{Routes.dataset_add_rows.value.format(dataset_id=str(self.dataset_config.id))}"
        payload = {"rows": serialized_rows}

        self.request_with_retry(
            config=RequestConfig(method=HttpMethod.POST, url=url, json=payload, timeout=DEFAULT_API_TIMEOUT),
            response_handler=DatasetResponseHandler,
        )

    def request_with_retry(
        self, 
        config: RequestConfig, 
        response_handler: type[ResponseHandler], 
        max_retries: int = 3
    ) -> Any:
        retries = 0
        last_exception: Optional[Exception] = None

        while retries < max_retries:
            try:
                return self.request(config=config, response_handler=response_handler)
            except ChangedWriteError as e:
                raise _wrapped_error(str(e), e)
            except (ConnectionError, Timeout) as e:
                # Transport-level only. 5xx/parse errors must not re-send a
                # non-idempotent POST (would duplicate server-side writes).
                # A POST or PATCH is sent again only when the failure proves it
                # reached no server (see fi.api.auth._may_resend): a connect
                # failure on the first hop, before any response. After a read
                # timeout, a reset, or a connect failure on a redirect hop, a
                # server may already be running it.
                if not _may_resend(config.method.value, e, config.url, config.params or {}):
                    raise
                last_exception = e
                retries += 1
                if retries >= max_retries:
                    break
                wait_time = 2 ** retries
                logging.warning(f"Request failed with {type(e).__name__}. Retrying request to {config.url} after {wait_time}s (attempt {retries}/{max_retries}). Error: {e}")
                time.sleep(wait_time)
   
        if last_exception is not None:
            raise last_exception # type: ignore
        else:
            raise DatasetError(f"Request failed after {max_retries} retries, but no specific exception was captured.")

    # Class methods for simple operations
    @classmethod
    def _get_instance(
        cls, dataset_config: Optional[DatasetConfig] = None, **kwargs
    ) -> "Dataset":
        """Create a new Dataset instance"""
        return (
            cls(dataset_config=dataset_config, **kwargs)
            if isinstance(cls, type)
            else cls
        )

    @classmethod
    def create_dataset(
        cls,
        dataset_config: DatasetConfig,
        source: Optional[Union[str, os.PathLike, HuggingfaceDatasetConfig, pd.DataFrame]] = None,
        **kwargs,
    ) -> "Dataset":
        """Class method for simple dataset creation"""
        if not isinstance(dataset_config, DatasetConfig):
            raise DatasetValidationError("dataset_config must be a DatasetConfig object.")

        instance = cls._get_instance(dataset_config=dataset_config, **kwargs)
        return instance.create(source)

    @classmethod
    def download_dataset(
        cls,
        dataset_name: str,
        file_path: Optional[str] = None,
        load_to_pandas: bool = False,
        format: Optional[str] = None,
        **kwargs,
    ) -> Union[str, pd.DataFrame]:
        """Class method for simple dataset download"""
        if not dataset_name:
            raise DatasetValidationError("Dataset name must be provided for download.")
        instance = cls.get_dataset_config(dataset_name, **kwargs)
        return instance.download(file_path, load_to_pandas, format=format)

    @classmethod
    def delete_dataset(cls, dataset_name: str, **kwargs) -> None:
        """Class method for simple dataset deletion"""
        if not dataset_name:
            raise DatasetValidationError("Dataset name must be provided for deletion.")
        instance = cls.get_dataset_config(dataset_name, **kwargs)
        instance.delete()

    @classmethod
    def get_dataset_config(
        cls,
        dataset_name: str,
        excluded_datasets: Optional[List[str]] = None,
        **kwargs,
    ) -> "Dataset":
        """The dataset that has this name now, as a ``Dataset`` with the settings of this call.

        Every call asks the server: a dataset can be renamed at any time, and another one can get its name.
        An empty name is refused. ``excluded_datasets`` are the IDs or names of datasets that are never returned."""
        if not isinstance(dataset_name, str) and hasattr(dataset_name, "__iter__"):
            raise DatasetValidationError(f"Give one dataset name as text, not a {type(dataset_name).__name__}.")
        if dataset_name is None or not str(dataset_name).strip():
            raise DatasetValidationError("Dataset name must be provided.")
        request_instance = cls._get_instance(**kwargs)

        params = {"search_text": dataset_name}
        given = _as_list(() if excluded_datasets is None else excluded_datasets)
        for value in given:
            if not isinstance(value, (str, uuid.UUID)):
                raise DatasetValidationError(
                    f"excluded_datasets takes IDs or names, not a {type(value).__name__}. The ID of a dataset is in its "
                    "dataset_config.id."
                )
        excluded = {(value if isinstance(value, str) else str(value)).strip() for value in given}
        # The server takes only IDs. A dataset that it leaves out is no second one with the same name.
        excluded_ids = sorted({str(uuid.UUID(value)) for value in excluded if _UUID.fullmatch(value) or _HEX_UUID.fullmatch(value)})
        if excluded_ids:
            params["excluded_dataset"] = excluded_ids

        url = f"{request_instance._base_url}/{Routes.dataset_names.value}"
        
        try:
            fetched_dataset_config = request_instance.request_with_retry(
                config=RequestConfig(
                    method=HttpMethod.GET, 
                    url=url, 
                    params=params, 
                    timeout=DEFAULT_API_TIMEOUT
                ),
                response_handler=DatasetResponseHandler,
            )
            if isinstance(fetched_dataset_config, DatasetConfig) and (
                str(fetched_dataset_config.id) in excluded_ids or fetched_dataset_config.name in excluded
            ):
                raise DatasetNotFoundError("The dataset with this name is excluded.")
        except DatasetNotFoundError:
            raise DatasetNotFoundError(f"Dataset named '{dataset_name}' not found (excluded: {excluded_datasets}).")
        except Exception as e:
            raise _wrapped_error(f"Error fetching configuration for dataset '{dataset_name}': {e}", e)

        if not isinstance(fetched_dataset_config, DatasetConfig):
            raise DatasetError(f"API did not return a valid DatasetConfig for '{dataset_name}'. Got: {type(fetched_dataset_config)}")

        # The client whose keys, base URL and opt-in sent the lookup holds the result;
        # building a second client would read the environment again.
        request_instance._set_dataset_config(fetched_dataset_config)
        return request_instance

    @classmethod
    def add_dataset_columns(
        cls, dataset_name: str, columns: List[Union[Column, dict]], **kwargs
    ):
        if not dataset_name:
            raise DatasetValidationError("Dataset name must be provided to add columns.")
        if not columns:
            raise DatasetValidationError("Columns list cannot be empty.")
        
        instance = cls.get_dataset_config(dataset_name, **kwargs)
        return instance.add_columns(columns=columns)

    @classmethod
    def add_dataset_rows(
        cls,
        dataset_name: str,
        rows: List[Union[Row, dict]],
        **kwargs,
    ):
        if not dataset_name:
            raise DatasetValidationError("Dataset name must be provided to add rows.")
        if not rows:
            raise DatasetValidationError("Rows list cannot be empty.")

        instance = cls.get_dataset_config(dataset_name, **kwargs)
        return instance.add_rows(rows=rows)
