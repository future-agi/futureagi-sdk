import ast
import dataclasses as _dataclasses  # underscored for the same reason as _time below
import decimal as _decimal
import importlib.util
import logging
import math
import os
import pathlib as _pathlib
import re
import uuid
import json
from datetime import date, datetime, timedelta, timezone
from datetime import time as _time  # "import *" of this module must not replace a caller's time module
from enum import Enum
from functools import lru_cache as _lru_cache
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from fi.utils.errors import DatasetValidationError
from fi.utils.types import ModelTypes


class DataTypeChoices(str, Enum):
    """Valid data types for dataset columns"""

    TEXT = "text"
    BOOLEAN = "boolean"
    INTEGER = "integer"
    FLOAT = "float"
    JSON = "json"
    ARRAY = "array"
    IMAGE = "image"
    IMAGES = "images"
    DATETIME = "datetime"
    AUDIO = "audio"
    DOCUMENT = "document"
    PERSONA = "persona"
    OTHERS = "others"

    @classmethod
    def get_python_type(cls, data_type: "DataTypeChoices") -> type:
        """Get the corresponding Python type for a data type"""
        TYPE_MAPPING = {
            cls.TEXT: str,
            cls.BOOLEAN: bool,
            cls.INTEGER: int,
            cls.FLOAT: float,
            cls.JSON: dict,
            cls.ARRAY: list,
            cls.IMAGE: str,
            cls.AUDIO: str,
            cls.DATETIME: datetime,
        }
        return TYPE_MAPPING.get(data_type, str)


class SourceChoices(str, Enum):
    """Valid source types for dataset columns"""

    EVALUATION = "evaluation"
    EVALUATION_TAGS = "evaluation_tags"
    EVALUATION_REASON = "evaluation_reason"

    RUN_PROMPT = "run_prompt"
    EXPERIMENT = "experiment"
    OPTIMISATION = "optimisation"

    EXPERIMENT_EVALUATION = "experiment_evaluation"
    EXPERIMENT_EVALUATION_TAGS = "experiment_evaluation_tags"

    OPTIMISATION_EVALUATION = "optimisation_evaluation"
    ANNOTATION_LABEL = "annotation_label"
    OPTIMISATION_EVALUATION_TAGS = "optimisation_evaluation_tags"

    EXTRACTED_JSON = "extracted_json"
    CLASSIFICATION = "classification"
    EXTRACTED_ENTITIES = "extracted_entities"
    API_CALL = "api_call"
    PYTHON_CODE = "python_code"
    VECTOR_DB = "vector_db"
    CONDITIONAL = "conditional"
    EVAL_PLAYGROUND = "eval_playground"
    OTHERS = "OTHERS"

    @classmethod
    def get_choices(cls) -> List[tuple[str, str]]:
        """Get list of choices in (value, display_name) format"""
        return [(tag.value, tag.name.replace("_", " ").title()) for tag in cls]


# Validation context of what the server sent. The limits below are for new values only:
# a stored dataset may hold longer ones, or rows that are still being filled.
_FROM_SERVER = {"from_server": True}


def _is_from_server(info: ValidationInfo) -> bool:
    return bool(info.context and info.context.get("from_server"))


class Column(BaseModel):
    """Column information for dataset tables"""

    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    name: str
    data_type: DataTypeChoices
    source: Optional[SourceChoices] = Field(default=SourceChoices.OTHERS)
    source_id: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = Field(default_factory=dict)
    is_frozen: bool = False
    is_visible: bool = True
    eval_tags: List[str] = Field(default_factory=list)
    average_score: Optional[float] = None
    order_index: int = 0

    @field_validator("name")
    def validate_name(cls, v: str, info: ValidationInfo) -> str:
        """Validate column name"""
        if _is_from_server(info):
            return v
        if not v.strip():
            raise ValueError("Column name cannot be empty")
        if len(v) > 255:
            raise ValueError("Column name too long (max 255 characters)")
        return v.strip()

    def to_dict(self) -> Dict[str, Any]:
        """Convert Column instance to a dictionary"""
        return {
            "id": str(self.id),
            "name": self.name,
            "data_type": self.data_type.value,
            "source": self.source.value,
            "source_id": self.source_id,
            "metadata": self.metadata,
        }

    model_config = ConfigDict(frozen=True)


class Cell(BaseModel):
    """Cell information for dataset tables"""

    column_id: uuid.UUID = Field(default_factory=uuid.uuid4)
    row_id: uuid.UUID = Field(default_factory=uuid.uuid4)
    column_name: Optional[str] = None
    value: Optional[Any] = None
    value_infos: Optional[List[Dict[str, Any]]] = Field(default_factory=list)
    metadata: Optional[Dict[str, Any]] = Field(default_factory=dict)
    status: Optional[str] = None
    failure_reason: Optional[str] = None

    @field_validator("value")
    def validate_value(cls, v: Optional[Any], info: ValidationInfo) -> Optional[Any]:
        """Validate cell value"""
        if v is not None and not _is_from_server(info) and len(str(v)) > 65535:
            raise ValueError("Cell value too long (max 65535 characters)")
        return v

    @field_validator("value_infos")
    def validate_value_infos(
        cls, v: Optional[List[Dict[str, Any]]]
    ) -> Optional[List[Dict[str, Any]]]:
        """Validate value_infos structure"""
        if v is None:
            return []
        return v

    def to_dict(self) -> Dict[str, Any]:
        """Convert Cell Instance to dictionary"""
        return {
            "column_id": str(self.column_id),
            "row_id": str(self.row_id),
            "column_name": self.column_name,
            "value": self.value,
            "value_infos": self.value_infos,
            "metadata": self.metadata,
            "status": self.status,
            "failure_reason": self.failure_reason,
        }

    model_config = ConfigDict(frozen=True)


class Row(BaseModel):
    """Row information for dataset tables"""

    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    order: Optional[int] = Field(default=0)
    cells: List[Cell]

    @field_validator("order")
    def validate_order(cls, v: int) -> int:
        """Validate row order"""
        if v < 0:
            raise ValueError("Row order must be non-negative")
        return v

    @field_validator("cells")
    def validate_cells(cls, v: List[Cell], info: ValidationInfo) -> List[Cell]:
        """Validate cells list"""
        if not v and not _is_from_server(info):
            raise ValueError("Row must have at least one cell")
        return v

    def to_dict(self) -> Dict[str, Any]:
        """Convert Row instance to a dictionary"""
        return {
            "id": str(self.id),
            "order": self.order,
            "cells": [cell.to_dict() for cell in self.cells],
        }

    model_config = ConfigDict(frozen=True)


class DatasetConfig(BaseModel):
    """Dataset response model"""

    id: Optional[uuid.UUID] = None
    name: str
    model_type: ModelTypes
    column_order: Optional[List[str]] = Field(default_factory=list)
    column_config: Optional[Dict[str, Any]] = Field(default_factory=dict)

    @field_validator("name")
    def validate_name(cls, v: str) -> str:
        """Validate dataset name"""
        if not v.strip():
            raise ValueError("Dataset name cannot be empty")
        if len(v) > 255:
            raise ValueError("Dataset name too long (max 255 characters)")
        return v.strip()

    @field_validator("column_order")
    def validate_column_order(cls, v: List[str]) -> List[str]:
        """Validate that column_order contains valid UUIDs"""
        try:
            return [str(uuid.UUID(col_id)) for col_id in v]
        except ValueError as e:
            raise ValueError(f"Invalid UUID in column_order: {e}")


class HuggingfaceDatasetConfig(BaseModel):
    """Hugging Face dataset configuration"""

    name: str = Field(..., description="Name of the Hugging Face dataset")
    subset: Optional[str] = "default"
    split: Optional[str] = "train"
    num_rows: Optional[int] = None


def _parse_json_cell(value: Any, *, array_only: bool = False) -> Any:
    """Parse JSON or array cell values without corrupting valid JSON containing apostrophes."""
    if array_only:
        if isinstance(value, list):
            return value
        if not isinstance(value, str):
            return value
        stripped = value.strip()
        if not (stripped.startswith("[") and stripped.endswith("]")):
            return value
    else:
        if isinstance(value, (dict, list)):
            return value
        if not isinstance(value, str):
            return value
        stripped = value.strip()
        if not stripped:
            return value

    try:
        parsed = json.loads(stripped)
        if not array_only or isinstance(parsed, list):
            return parsed
        return value
    except json.JSONDecodeError:
        pass

    try:
        parsed = ast.literal_eval(stripped)
        if array_only:
            if isinstance(parsed, list):
                return parsed
        elif isinstance(parsed, (dict, list)):
            return parsed
    except (ValueError, SyntaxError):
        try:
            parsed = json.loads(stripped.replace("'", '"'))
            if not array_only or isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            pass

    return value


# The server types a column of 0 and 1 as boolean and sends its cells as they were uploaded.
# Evaluation columns hold Passed and Failed. Any other text is not a boolean: the column stays text.
_BOOLEAN_CELLS = {
    "true": True,
    "1": True,
    "1.0": True,
    "passed": True,
    "false": False,
    "0": False,
    "0.0": False,
    "failed": False,
}

# Column types with no empty-string value: the server sends "" for an unset cell.
_EMPTY_IS_MISSING = frozenset(
    {
        DataTypeChoices.BOOLEAN,
        DataTypeChoices.INTEGER,
        DataTypeChoices.FLOAT,
        DataTypeChoices.DATETIME,
        DataTypeChoices.JSON,
        DataTypeChoices.ARRAY,
    }
)

# Columns with the results of evaluations. Those with their reasons keep the text of a failed one: it says why.
_RESULT_SOURCES = (
    SourceChoices.EVALUATION, SourceChoices.EXPERIMENT_EVALUATION, SourceChoices.OPTIMISATION_EVALUATION
)

_INT64 = range(-(2**63), 2**63)  # pandas reads no larger integer back from a JSON file
_PLAIN_INTEGER = re.compile(r"0|-?[1-9][0-9]{0,19}")  # no plus sign and no zero in front
_CODE = re.compile(r"\+\d+$|[+-]?0\d")  # +1415 and 02134 are codes: a number drops their start
_DATE = re.compile(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|(\d{1,2})[-/](\d{1,2})[-/]\d{4}")
_DATE_WORDS = frozenset({"t", "z", "utc", "gmt", "am", "pm"})


class _NotExact(ValueError):
    """A stored text whose value would change in the type of its column."""


def _is_number(text: str) -> bool:
    """Whether a float has the value of ``text``: ``12.50``, ``+0.05`` and an average with twenty digits.

    A code is text: an integer with a plus sign, or any number with a leading zero. So is a number that loses
    digits before its point, such as an id that went through a float, and ``1e400``, which would be infinite.
    """
    text = text.strip()
    if _CODE.match(text):
        return False
    try:
        number, stored = float(text), _decimal.Decimal(text)
    except (ValueError, _decimal.InvalidOperation):
        return False
    if not math.isfinite(number):
        return stored.is_infinite()
    return abs(stored) < 2**53 or stored in (_decimal.Decimal(repr(number)), _decimal.Decimal(number))


def _exact_integers(values: List[Any]) -> Optional[Tuple[str, List[int]]]:
    """The dtype that pandas has for a column of only integers, and the integers. ``None`` for any other column."""
    texts = [str(value).strip() for value in values]
    if not texts or not all(map(_PLAIN_INTEGER.fullmatch, texts)):
        return None
    numbers = [int(text) for text in texts]
    if min(numbers) in _INT64 and max(numbers) in _INT64:
        return "int64", numbers
    return ("uint64", numbers) if min(numbers) >= 0 and max(numbers) < 2**64 else None


def _exact_float(text: str) -> float:
    if text.lower() == "nan":
        return float("nan")  # a missing number
    number = float(text)
    if not math.isfinite(number) or not _is_number(text):
        raise _NotExact(text)
    return number


_ZONE = re.compile(r":\d{2}.*(?:z|[+-]\d{2}:?\d{2}|utc|gmt)$", re.IGNORECASE)


def _has_several_zones(texts: List[Optional[str]]) -> bool:
    """Whether the dates of a column have different time zones, or only some of them have one."""
    present = [text.strip() for text in texts if text and text.strip()]
    if not any(map(_ZONE.search, present)):
        return False
    return len({_exact_datetime(text).utcoffset() for text in present}) > 1


def _in_utc(texts: List[Optional[str]]) -> List[Any]:
    """The dates of ``texts`` as timestamps in UTC, ``None`` for a missing one."""
    dates = pd.to_datetime([_exact_datetime(text.strip()) if text and text.strip() else pd.NaT for text in texts], utc=True)
    return [None if pd.isna(date) else date for date in dates]


def _released_text(text: Optional[str], data_type: DataTypeChoices) -> Optional[str]:
    """The text that a JSON or array cell has in a DataFrame of version 0.9.0: ``{'a': [1]}``."""
    if text is None or (data_type == DataTypeChoices.ARRAY and not (text.startswith("[") and text.endswith("]"))):
        return text
    try:
        value = json.loads(text.replace("'", '"'))
    except ValueError:
        return text
    return None if value is None else str(value)


def _date_note(name: str, texts: List[Optional[str]]) -> Optional[str]:
    """A sentence about how the dates of a column are read, when they can be read in another way."""
    present = [text.strip() for text in texts if text and text.strip()]
    starts = [match for match in map(_DATE.match, present) if match and match[1]]
    either = next((match for match in starts if int(match[1]) <= 12 and int(match[2]) <= 12 and int(match[1]) != int(match[2])), None)
    if either:
        note = f"Column {name!r}: {either[0]!r} is read with the month first, as {pd.to_datetime(either[0]).date()}"
        first_day = next((match[0] for match in starts if int(match[1]) > 12), None)
        return f"{note}, and {first_day!r} with the day first." if first_day else f"{note}."
    if not _has_several_zones(present):
        return None
    without = next((text for text in present if not _ZONE.search(text)), None)
    if without:
        return f"Column {name!r}: some dates have a time zone and some do not, such as {without!r}, which is read as UTC. All are given in UTC."
    return f"Column {name!r}: the dates have different time zones. All are given in UTC."


@_lru_cache(maxsize=100_000)  # a download asks for each date up to three times
def _exact_datetime(text: str) -> Any:
    if not _DATE.match(text) or re.search(r"\.\d{10}", text):
        raise _NotExact(text)
    if not _DATE_WORDS.issuperset(re.findall(r"[a-z]+", text.lower())):
        raise _NotExact(text)  # the name of a time zone, for example
    return pd.to_datetime(text)


def _exact_json(text: str, *, array_only: bool) -> Any:
    """The object or array in ``text``, unless a number in it is not one for a float or a repeated key loses its value.

    A text that holds neither stays as it is, next to the objects of the other cells.
    """

    def number(token: str) -> float:
        value = float(token)
        if not math.isfinite(value) or not _is_number(token):
            raise _NotExact(token)
        return value

    def integer(token: str) -> int:
        if len(token) > 20 or int(token) not in _INT64:
            raise _NotExact(token)
        return int(token)

    def pairs(items: List[Any]) -> Dict[str, Any]:
        if len(dict(items)) != len(items):
            raise _NotExact(text)
        return dict(items)

    def constant(token: str) -> None:
        raise _NotExact(token)

    try:
        parsed = json.loads(
            text, parse_float=number, parse_int=integer, parse_constant=constant, object_pairs_hook=pairs
        )
    except json.JSONDecodeError:
        parsed = _parse_json_cell(text, array_only=array_only)
        if isinstance(parsed, str):
            return parsed
        try:
            tree = ast.parse(text, mode="eval")
        except (SyntaxError, ValueError):
            # JSON with single quotes: {'a': true}
            return _exact_json(text.replace("'", '"'), array_only=array_only)
        # Python's own notation, as older versions of this SDK stored it: {'a': True}
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, float):
                number(ast.get_source_segment(text, node).replace("_", ""))
        try:
            _exact_json(json.dumps(parsed), array_only=array_only)
        except TypeError:  # a set or bytes, which JSON does not have
            raise _NotExact(text) from None
        return parsed
    return text if array_only and not isinstance(parsed, list) else parsed


def _exact_value(value: Any, data_type: DataTypeChoices) -> Any:
    """A stored cell in the type of its column. ``None`` is a missing cell; ``_NotExact`` means that it must stay text."""
    if data_type not in _EMPTY_IS_MISSING or value is None:
        return value
    if data_type in (DataTypeChoices.JSON, DataTypeChoices.ARRAY) and not isinstance(value, str):
        return value
    text = str(value).strip()
    if not text:
        return None
    if data_type == DataTypeChoices.BOOLEAN:
        if text.lower() not in _BOOLEAN_CELLS:
            raise _NotExact(text)
        return _BOOLEAN_CELLS[text.lower()]
    if data_type == DataTypeChoices.INTEGER:
        # The server types text such as 02134 or +1415 as integer and keeps it as it was uploaded.
        if not re.fullmatch(r"-?(?:0|[1-9]\d{0,18})", text) or int(text) not in _INT64:
            raise _NotExact(text)
        return int(text)
    try:
        if data_type == DataTypeChoices.FLOAT:
            return _exact_float(text)
        if data_type == DataTypeChoices.DATETIME:
            return pd.to_datetime(value) if isinstance(value, datetime) else _exact_datetime(text)
    except (ValueError, TypeError) as error:
        raise _NotExact(text) from error
    return _exact_json(text, array_only=data_type == DataTypeChoices.ARRAY)


def _cell_text(value: Any) -> Optional[str]:
    """The text of a stored cell, for a column that stays text."""
    return value if value is None or isinstance(value, str) else str(_serialize_structured_value(value))


# Values whose str() is what they mean.
_TEXT_VALUES = (uuid.UUID, _decimal.Decimal, _pathlib.PurePath, pd.Period)


def _object_fields(value: Any) -> Dict[str, Any]:
    """The fields of any object, as ``DataFrame.to_json`` finds them: ``toDict()``, else its public attributes."""
    if callable(getattr(value, "toDict", None)):
        return dict(value.toDict())
    found = {}
    for name in dir(value):
        if not name.startswith("_"):
            try:
                field = getattr(value, name)
            except Exception:  # noqa: BLE001 - a property of the caller's class; to_json skips it too
                continue
            if not callable(field):
                found[name] = field
    return found


def _request_value(value: Any, objects: bool = False, inside: tuple = ()) -> Any:
    """``value`` as JSON holds it, for a cell that is sent to the server.

    numpy and pandas scalars become Python values, dates ISO 8601 text, missing markers and
    numbers that are not finite ``None``, and dataclasses and pydantic models objects with
    their fields. With ``objects`` a value of any other type is sent with its fields too;
    without it such a value is refused, because its ``str()`` may not hold its data.
    """

    def convert(item: Any) -> Any:
        return _request_value(item, objects, inside)

    if isinstance(value, Enum) and (not objects or isinstance(value, (str, int))):
        value = value.value
    if isinstance(value, dict):
        return {convert(str(key)): convert(item) for key, item in value.items()}
    if isinstance(value, np.ndarray) and value.ndim == 0:
        value = value[()]
    if isinstance(value, np.ndarray) and value.dtype.kind in "biu":
        return value.tolist()
    if isinstance(value, np.ndarray) and value.dtype.kind == "f" and value.itemsize <= 8 and np.isfinite(value).all():
        if value.itemsize < 8:
            value = value.astype(str).astype(np.float64)  # as for a single float32 below
        return value.tolist()
    if isinstance(value, (list, tuple, set, frozenset, np.ndarray)):
        return [convert(item) for item in value]
    if not objects and _dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {item.name: convert(getattr(value, item.name)) for item in _dataclasses.fields(value)}
    if isinstance(value, BaseModel):
        return convert(value.model_dump())
    if isinstance(value, (np.float16, np.float32)):
        # The shortest text that gives the same number: 0.1, not 0.10000000149011612.
        value = float(str(value))
    # .item() gives a plain integer for a nanosecond datetime64 or timedelta64.
    if isinstance(value, np.datetime64):
        value = pd.Timestamp(value)
    elif isinstance(value, (np.timedelta64, timedelta)):
        value = pd.Timedelta(value)
    elif isinstance(value, np.generic):
        value = value.item()
    if value is pd.NA or value is pd.NaT or (isinstance(value, float) and not math.isfinite(value)):
        return None
    if isinstance(value, (date, _time, pd.Timedelta)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if isinstance(value, str) and _HALF_CHARACTER.search(value):
        # The server would create the dataset and leave every cell of it empty.
        raise DatasetValidationError(
            "A text holds one half of a character (a lone surrogate), as text that was cut inside an emoji does. "
            "Remove it first, for example with text.encode('utf-8', 'ignore').decode()."
        )
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, _TEXT_VALUES):
        return str(value)
    if objects and id(value) not in inside:
        inside = (*inside, id(value))
        return {name: convert(field) for name, field in _object_fields(value).items()}
    raise TypeError(
        f"A cell cannot hold a value of type {type(value).__name__}. Convert it to text, a number, a dict or a list first."
    )


_HALF_CHARACTER = re.compile("[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]")
# The server ends a JSON Lines row at these characters too, also inside a string. Surrogates are not valid UTF-8.
_NOT_IN_JSON_LINES = re.compile("[\x85\u2028\u2029\ud800-\udfff]")


def _json_line(record: Dict[str, Any]) -> str:
    """``record`` as one line of a JSON Lines file, with a refused value named by its column."""
    cells = {}
    for column, value in record.items():
        try:
            cells[_request_value(str(column))] = _request_value(value, objects=True)
        except (DatasetValidationError, TypeError) as error:
            raise DatasetValidationError(f"Column {column!r}: {error}") from None
        except RecursionError:
            raise DatasetValidationError(f"Column {column!r}: A cell holds a value that contains itself.") from None
    line = json.dumps(cells, ensure_ascii=False)
    return _NOT_IN_JSON_LINES.sub(lambda match: f"\\u{ord(match[0]):04x}", line) + "\n"


def _json_records(df: pd.DataFrame) -> List[Dict[str, Any]]:
    """The rows of ``df`` for a JSON file: missing cells as ``None``, dates as ISO 8601 text.

    pandas marks missing cells with ``pd.NA`` or ``pd.NaT`` (which ``json`` cannot
    encode) or NaN (which it writes as ``NaN``, not valid JSON).
    """

    def json_value(value: Any) -> Any:
        if (
            value is pd.NA
            or value is pd.NaT
            or (isinstance(value, float) and value != value)
        ):
            return None
        # A pd.Timestamp is a datetime, and a datetime is a date.
        if isinstance(value, date):
            return value.isoformat()
        return value

    return [
        {name: json_value(value) for name, value in record.items()}
        for record in df.to_dict(orient="records")
    ]


def _serialize_structured_value(value: Any) -> Any:
    """Represent structured cells as JSON when writing CSV or Excel.

    ``str(dict)`` and ``repr(list)`` use Python quoting, which produces files
    that are not valid JSON and cannot be consumed consistently by other SDKs.
    Scalar values are left alone so pandas retains its normal formatting.
    """
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return value


def _serialize_structured_columns(df: pd.DataFrame) -> pd.DataFrame:
    """``df`` with the arrays and objects in its cells encoded as JSON text.

    Only object columns can hold them, and they stay object: ``Series.map``
    would infer a dtype and write 42 as 42.0 next to a missing cell.
    """
    return df.assign(
        **{
            name: pd.Series(
                [_serialize_structured_value(value) for value in df[name]],
                index=df.index,
                dtype=object,
            )
            for name in df.columns
            if pd.api.types.is_object_dtype(df[name])
        }
    )


def _strip_excel_timezones(df: pd.DataFrame) -> pd.DataFrame:
    """Drop the time zone of every datetime, because Excel has none.

    With one time zone in a column its cells keep their day and time, with several they are given in UTC.
    """
    updates: Dict[str, Any] = {}
    for name in df.columns:
        series = df[name]
        if isinstance(series.dtype, pd.DatetimeTZDtype):
            updates[name] = series.dt.tz_localize(None)
        elif pd.api.types.is_object_dtype(series):
            offsets = {v.utcoffset() for v in series if isinstance(v, datetime) and not pd.isna(v)}
            if offsets - {None}:
                updates[name] = pd.Series(
                    [
                        (v.astimezone(timezone.utc) if len(offsets) > 1 else v).replace(tzinfo=None)
                        if isinstance(v, datetime) and not pd.isna(v) and v.tzinfo is not None
                        else v
                        for v in series
                    ],
                    index=df.index,
                    dtype=object,
                )
    return df.assign(**updates) if updates else df


# What an Excel cell cannot hold: control characters other than tab, line feed and carriage return.
_EXCEL_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_EXCEL_MAX_CELL_LENGTH = 32767


def _fit_excel_cells(df: pd.DataFrame) -> pd.DataFrame:
    """``df`` with the text that an Excel cell cannot hold shortened, and a warning that names its columns."""

    def fit(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        return _EXCEL_CONTROL_CHARACTERS.sub("", value)[:_EXCEL_MAX_CELL_LENGTH]

    updates: Dict[str, Any] = {}
    for name in df.columns:
        values = [fit(value) for value in df[name]]
        if any(isinstance(old, str) and new != old for new, old in zip(values, df[name])):
            updates[name] = pd.Series(values, index=df.index, dtype=object)
    if not updates:
        return df
    logging.warning(
        "An Excel cell holds at most %d characters and no control characters. Text was shortened in: %s. "
        "Download CSV, JSON or JSONL to keep all of it.",
        _EXCEL_MAX_CELL_LENGTH,
        ", ".join(updates),
    )
    return df.assign(**updates)


_EXCEL_MAX_INTEGER = 10**15  # Excel keeps 15 digits of a number


def _keep_excel_digits(df: pd.DataFrame) -> pd.DataFrame:
    """``df`` with the columns as text that hold an integer with more digits than Excel keeps."""

    def is_too_long(value: Any) -> bool:
        return isinstance(value, (int, np.integer)) and not isinstance(value, bool) and abs(int(value)) >= _EXCEL_MAX_INTEGER

    return df.assign(**{
        name: pd.Series([None if pd.isna(value) else str(value) for value in df[name]], index=df.index, dtype=object)
        for name in df.columns
        if any(map(is_too_long, df[name]))
    })


def _write_excel(df: pd.DataFrame, file_path: str) -> None:
    """Write ``df`` to a workbook, with every text cell stored as text.

    The Excel engines store text that starts with ``=`` as a live formula, and
    openpyxl stores text such as ``#N/A`` as an error value. Text that starts
    with ``+``, ``-`` or ``@`` is already stored as text.
    """
    df = _fit_excel_cells(_strip_excel_timezones(_keep_excel_digits(_serialize_structured_columns(df))))
    texts = [
        *df.columns,
        *(
            value
            for name in df.columns
            if not pd.api.types.is_numeric_dtype(df[name])
            for value in df[name]
        ),
    ]
    if not any(isinstance(text, str) and text.startswith(("=", "#")) for text in texts):
        df.to_excel(file_path, index=False)
        return
    # The engine pandas picks by default: xlsxwriter when installed, else openpyxl.
    if importlib.util.find_spec("xlsxwriter"):
        options = {"options": {"strings_to_formulas": False}}
        with pd.ExcelWriter(file_path, engine="xlsxwriter", engine_kwargs=options) as writer:
            df.to_excel(writer, index=False)
        return
    with pd.ExcelWriter(file_path, engine="openpyxl") as writer:
        df.to_excel(writer, index=False)
        for sheet in writer.sheets.values():
            for row in sheet.iter_rows():
                for cell in row:
                    if cell.data_type in ("f", "e"):
                        cell.data_type = "s"
                        # Excel keeps the cell as text when a user edits it.
                        cell.quotePrefix = True


class DatasetTable(BaseModel):
    """Dataset table response model"""

    id: uuid.UUID
    columns: List[Column]
    rows: List[Row]
    metadata: Optional[Dict[str, Any]] = Field(default_factory=dict)
    dataset_config: Optional[DatasetConfig] = None

    def to_df(self) -> pd.DataFrame:
        """Convert dataset table to pandas DataFrame with proper data types

        Every row gives one value to every column. A row may have no cell for a
        column (one that is still being filled, for example): it reads as missing.

        A column of numbers holds floats: 12.50 is 12.5, and an average with twenty digits
        is the nearest float. With one cell that is a code, such as 02134 or +1415, or that
        a float cannot hold, such as 1e400 or 1234567890123456789.0, the whole column stays text.
        """
        return self._to_typed_df()[0]

    def _to_typed_df(self) -> Tuple[pd.DataFrame, Dict[str, List[Optional[str]]], set]:
        """The DataFrame, the texts of its typed columns, and the names of those that stayed text."""
        try:
            types = {col.name: col.data_type for col in self.columns}
            series: Dict[str, pd.Series] = {}
            texts: Dict[str, List[Optional[str]]] = {}
            as_text = set()
            for name, values in self._stored_cells().items():
                data_type = types[name]
                if data_type in _EMPTY_IS_MISSING:
                    texts[name] = [_cell_text(value) for value in values]
                try:
                    exact = [_exact_value(value, data_type) for value in values]
                except _NotExact:
                    as_text.add(name)
                    exact, types[name] = texts[name], DataTypeChoices.TEXT
                series[name] = self._column_series(exact, types[name])
            return self._set_column_types(pd.DataFrame(series), types), texts, as_text
        except Exception as e:
            raise ValueError(f"Error converting to DataFrame: {str(e)}")

    def _stored_cells(self) -> Dict[str, List[Any]]:
        """The cells of every column as the server has them, ``None`` for a missing one."""
        columns_by_id = {col.id: col for col in self.columns}
        data: Dict[str, List[Any]] = {col.name: [] for col in self.columns}
        if self.rows and len(data) != len(self.columns):
            raise ValueError("Dataset has more than one column with the same name")
        for row in self.rows:
            values: Dict[str, Any] = dict.fromkeys(data)
            for cell in row.cells:
                col = columns_by_id.get(cell.column_id)
                if col is None:
                    raise ValueError(f"Column not found for cell {cell.column_id}")
                value = cell.value
                has_failed = (cell.status or "pass").strip().lower() != "pass"
                if col.source in _RESULT_SOURCES and has_failed:
                    # An evaluation that failed, was stopped or runs has a sentence there, or the result of an earlier run.
                    value = None
                elif col.data_type in _EMPTY_IS_MISSING and isinstance(value, str):
                    text = value.strip()
                    if text == "error":
                        is_missing = has_failed or "evaluation" in (col.source or "")
                    else:  # an evaluation that was skipped has "N/A"
                        is_missing = not text or (text == "N/A" and col.source in _RESULT_SOURCES)
                    if is_missing:
                        value = None
                values[col.name] = value
            for name, value in values.items():
                data[name].append(value)
        return data

    @staticmethod
    def _column_series(values: List[Any], data_type: DataTypeChoices) -> pd.Series:
        """The values of one column, kept as they are where pandas would change them.

        Inferring a dtype turns ``None`` into NaN, and the integers next to it into floats.
        """
        if data_type in (DataTypeChoices.JSON, DataTypeChoices.ARRAY) or any(
            value is None for value in values
        ):
            return pd.Series(values, dtype=object)
        return pd.Series(values)

    def _set_column_types(
        self, df: pd.DataFrame, column_types: Dict[str, DataTypeChoices]
    ) -> pd.DataFrame:
        """Set appropriate pandas dtypes for columns"""
        for col_name, data_type in column_types.items():
            if data_type == DataTypeChoices.FLOAT:
                df[col_name] = pd.to_numeric(df[col_name], errors="coerce")
            elif data_type == DataTypeChoices.BOOLEAN:
                df[col_name] = df[col_name].astype("boolean")
            elif data_type == DataTypeChoices.DATETIME:
                # One time zone stays as it is. pandas has no column for several, so those become UTC.
                offsets = {v.utcoffset() for v in df[col_name] if isinstance(v, datetime) and not pd.isna(v)}
                df[col_name] = pd.to_datetime(
                    df[col_name], errors="coerce", utc=len(offsets) > 1
                )
        return df

    def to_json(self, file_path: str, append: bool = True) -> str:
        """Write the dataset table to a JSON file.

        With ``append=False`` an existing file is replaced.
        """
        records = _json_records(self.to_df())

        if append and os.path.exists(file_path):
            try:
                with open(file_path, 'r') as f:
                    existing_data = json.load(f)
                if not isinstance(existing_data, list):
                    existing_data = [existing_data]
            except json.JSONDecodeError:
                existing_data = []
                
            all_records = existing_data + records
            with open(file_path, 'w') as f:
                json.dump(all_records, f)
        else:
            with open(file_path, 'w') as f:
                json.dump(records, f)
        
        return file_path

    def to_jsonl(self, file_path: str, append: bool = True) -> str:
        """Write one JSON object per row to a JSON Lines file."""
        records = _json_records(self.to_df())
        mode = "a" if append and os.path.exists(file_path) and os.path.getsize(file_path) > 0 else "w"
        with open(file_path, mode) as f:
            for record in records:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        return file_path

    def to_csv(self, file_path: str, append: bool = True) -> str:
        """Write the dataset table to a CSV file.

        Rows appended to a non-empty file are written without a second header
        line. With ``append=False`` an existing file is replaced.
        """
        df = self.to_df()
        if not file_path:
            return file_path
        should_append = (
            append and os.path.exists(file_path) and os.path.getsize(file_path) > 0
        )
        if should_append:
            try:
                columns = pd.read_csv(file_path, nrows=0).columns
            except pd.errors.EmptyDataError:
                should_append = False
            else:
                if set(columns) != set(df.columns):
                    raise ValueError("Cannot append CSV pages with different columns")
                df = df.loc[:, columns]
        df.to_csv(
            file_path,
            mode="a" if should_append else "w",
            header=not should_append,
            index=False,
        )
        return file_path

    def to_excel(self, file_path: str, append: bool = True) -> str:
        """Write the dataset table to an Excel file.

        Appending reads the rows already in the file and writes them back
        followed by this table's rows (``DataFrame.to_excel`` cannot append).
        With ``append=False`` an existing file is replaced.
        """
        df = self.to_df()
        if not file_path:
            return file_path
        if append and os.path.exists(file_path) and os.path.getsize(file_path) > 0:
            df = pd.concat([pd.read_excel(file_path), df], ignore_index=True)
        _write_excel(df, file_path)
        return file_path

    def to_file(self, file_path: str, append: bool = True) -> str:
        """Write the dataset table to a file chosen by its extension.

        With ``append=False`` an existing file is replaced.
        """
        if file_path.endswith(".json"):
            return self.to_json(file_path, append=append)
        elif file_path.endswith(".jsonl"):
            return self.to_jsonl(file_path, append=append)
        elif file_path.endswith(".csv"):
            return self.to_csv(file_path, append=append)
        elif file_path.endswith(".xlsx") or file_path.endswith(".xls"):
            return self.to_excel(file_path, append=append)
        raise ValueError(f"Unsupported file format: {file_path}")
