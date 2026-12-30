from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple, Union

import numpy as np
import pandas as pd
from requests import Response

from fi.api.auth import APIKeyAuth, ResponseHandler
from fi.utils._user_agent import handwritten_user_agent
from fi.api.types import HttpMethod, RequestConfig
from fi.annotations.types import AnnotationLabel, BulkAnnotationResponse, Project
from fi.utils.errors import InvalidAuthError, SDKException
from fi.utils.logging import logger
from fi.utils.routes import Routes


class _AnnotationResponseHandler(ResponseHandler[Dict[str, Any], BulkAnnotationResponse]):
    """Handle responses for annotation related requests."""

    @classmethod
    def _parse_success(cls, response: Response) -> Union[Dict[str, Any], BulkAnnotationResponse]:
        data = response.json()

        # Backend often wraps the payload in {'status': True, 'result': {...}}
        if isinstance(data, dict) and "result" in data and isinstance(data["result"], dict):
            data = data["result"]

        # Attempt to build strongly-typed response; fall back to raw dict on failure
        try:
            return BulkAnnotationResponse(**data)
        except Exception:
            return data

    @classmethod
    def _handle_error(cls, response: Response) -> None:
        if response.status_code in (401, 403):
            raise InvalidAuthError()
        try:
            detail = response.json()
        except Exception:
            response.raise_for_status()
            return
        if isinstance(detail, dict):
            raise SDKException(detail.get("message", response.text))
        response.raise_for_status()


class _AnnotationLabelsResponseHandler(ResponseHandler[List[Dict[str, Any]], List[AnnotationLabel]]):
    """Parses /tracer/get-annotation-labels/ response into list of AnnotationLabel."""

    @classmethod
    def _parse_success(cls, response: Response) -> List[AnnotationLabel]:
        data = response.json()
        if isinstance(data, dict) and 'result' in data:
            data = data['result']
        # Expecting list of labels
        try:
            return [AnnotationLabel(**item) for item in data]  # type: ignore[arg-type]
        except Exception:  # malformed? return raw
            return data  # type: ignore[return-value]

    @classmethod
    def _handle_error(cls, response: Response) -> None:
        if response.status_code in (401, 403):
            raise InvalidAuthError()
        else:
            response.raise_for_status()


class _ProjectsResponseHandler(ResponseHandler[List[Dict[str, Any]], List[Project]]):
    """Parses /tracer/project/list_projects/ response into list of Project."""

    @classmethod
    def _parse_success(cls, response: Response) -> List[Project]:
        data = response.json()
        
        # Handle wrapped response with metadata
        if isinstance(data, dict) and 'result' in data:
            # Response format: {"result": {"table": [...], "metadata": {...}}}
            result_data = data['result']
            if isinstance(result_data, dict) and 'table' in result_data:
                projects_data = result_data['table']
            else:
                projects_data = result_data
        else:
            projects_data = data
        
        try:
            return [Project(**project) for project in projects_data]
        except Exception:
            return projects_data  # type: ignore[return-value]

    @classmethod
    def _handle_error(cls, response: Response) -> None:
        if response.status_code in (401, 403):
            raise InvalidAuthError()
        else:
            response.raise_for_status()


# The type at the end of a column name, and the type of the label it writes to.
_LABEL_TYPES = {
    "text": "text",
    "label": "categorical",
    "score": "numeric",
    "rating": "star",
    "thumbs": "thumbs_up_down",
}

_THUMBS = {
    "up": True, "true": True, "yes": True, "1": True, "1.0": True,
    "down": False, "false": False, "no": False, "0": False, "0.0": False,
}


_COLUMN_FORM = f"Use annotation.<label name>.<type>, where <type> is one of: {', '.join(_LABEL_TYPES)}"


def _is_annotation_column(column: str) -> bool:
    name, _, value_type = str(column)[len("annotation.") :].rpartition(".")
    return bool(name) and value_type in _LABEL_TYPES


def _split_annotation_column(column: str) -> Tuple[str, str]:
    """The label name and the type in ``annotation.<name>.<type>``. The name may contain dots."""
    if not _is_annotation_column(column):
        raise ValueError(f"Unknown annotation column '{column}'. {_COLUMN_FORM}")
    name, _, value_type = str(column)[len("annotation.") :].rpartition(".")
    return name, value_type


def _annotation_value(column: str, value: Any) -> Dict[str, Any]:
    """The value of one cell in the field that the server reads for the type of its column."""
    _, value_type = _split_annotation_column(column)
    if value_type == "text":
        return {"value": str(value)}
    if value_type == "label":
        return {"value_str_list": [str(item) for item in value] if isinstance(value, (list, tuple)) else [str(value)]}
    if value_type == "thumbs":
        if isinstance(value, str):
            if value.strip().lower() not in _THUMBS:
                raise ValueError(f"'{column}' takes True, False, 'up', 'down', 'yes', 'no', '1' or '0', not {value!r}")
            return {"value_bool": _THUMBS[value.strip().lower()]}
        return {"value_bool": bool(value)}
    return {"value_float": float(value)}


class Annotation(APIKeyAuth):
    """SDK client for logging human annotations using flat DataFrame format.

    Keyword arguments in ``**kwargs`` go to ``fi.api.auth.HttpClient``; among them is ``allow_insecure_http``.
    ``True`` lets the client send its keys to a plain ``http://`` URL whose host is not loopback (``localhost``,
    ``127.0.0.0/8`` and ``::1`` need no opt-in). ``None`` (the default) turns the opt-in on when
    ``FI_ALLOW_INSECURE_HTTP`` is ``1``; any other argument value (such as ``False``) turns it off. Without the opt-in,
    such a request raises ``ValueError`` with ``.code`` ``"insecure_http_origin"`` before a connection is made. The
    opt-in does not unlock a host written with userinfo, non-ASCII characters, ``%``, a trailing dot, or an IPv4
    address in a short, hex or octal form. A keyed plain ``http://`` request goes through no proxy.
    """

    def __init__(self, fi_api_key: Optional[str] = None, 
                 fi_secret_key: Optional[str] = None, 
                 fi_base_url: Optional[str] = None, **kwargs):
        kwargs.setdefault("user_agent", handwritten_user_agent())
        super().__init__(fi_api_key, fi_secret_key, fi_base_url, **kwargs)

    def log_annotations(
        self,
        dataframe: pd.DataFrame,
        *,
        project_name: Optional[str] = None,
        timeout: Optional[int] = None,
    ) -> BulkAnnotationResponse:
        """Log annotations using flat DataFrame format.
        
        Expected DataFrame columns:
        - context.span_id: Span ID for the annotation
        - annotation.{name}.text: Text annotations
        - annotation.{name}.label: Categorical annotations (a list for several options)
        - annotation.{name}.score: Numeric annotations
        - annotation.{name}.rating: Star ratings (1-5)
        - annotation.{name}.thumbs: Thumbs up/down (True/False)
        - annotation.notes: Optional notes text
        
        Args:
            dataframe: DataFrame with flat annotation format
            project_name: Project name to resolve annotation names within project scope
            timeout: Request timeout
        
        Example:
            df = pd.DataFrame({
                "context.span_id": ["span123"],
                "annotation.quality.text": ["good response"], 
                "annotation.category.label": ["helpful"],
                "annotation.rating.rating": [4],
                "annotation.sentiment.score": [4.5],
                "annotation.helpful.thumbs": [True],
                "annotation.notes": ["Great response!"]
            })
            
            client.log_annotations(df, project_name="My Project")
        """
        if not isinstance(dataframe, pd.DataFrame):
            raise ValueError("Input must be a pandas DataFrame")
        
        # Convert flat DataFrame to nested records format expected by backend
        records = self._convert_dataframe_to_records(dataframe, project_name)
        
        logger.info("Sending %s annotation records via bulk endpoint", len(records))

        config = RequestConfig(
            method=HttpMethod.POST,
            url=f"{self._base_url}/{Routes.bulk_annotation.value}",
            json={"records": records},
            timeout=timeout,
        )

        response = self.request(config, _AnnotationResponseHandler)

        if isinstance(response, BulkAnnotationResponse):
            return response

        try:
            return BulkAnnotationResponse(**response)  # type: ignore[arg-type]
        except Exception as exc:
            raise SDKException("Bulk annotation response could not be parsed") from exc

    def _convert_dataframe_to_records(self, df: pd.DataFrame, project_name: Optional[str] = None) -> List[Dict[str, Any]]:
        """Convert flat DataFrame to nested records format."""
        if "context.span_id" not in df.columns:
            if len(df):
                logger.warning("Nothing is sent: the DataFrame has no 'context.span_id' column with the span of each row.")
            return []
        df = df[df["context.span_id"].notna()]
        columns = [col for col in df.columns if str(col).startswith("annotation.") and col != "annotation.notes"]
        label_notes = [col for col in columns if str(col).endswith(".notes")]
        if label_notes:
            logger.warning("Not sent: %s. Notes go in the column 'annotation.notes'.", ", ".join(map(str, label_notes)))
        columns = [col for col in columns if col not in label_notes]
        # Other columns of the caller, such as annotation.reviewer. A misspelt type with values is refused below.
        unknown = [
            col for col in columns
            if not _is_annotation_column(col) and (str(col).count(".") != 2 or df[col].isna().all())
        ]
        if unknown:
            logger.warning("Not sent: %s. %s", ", ".join(map(str, unknown)), _COLUMN_FORM)
        columns = [col for col in columns if col not in unknown]
        label_ids: Dict[str, Optional[str]] = {}
        records = []

        for _, row in df.iterrows():
            record = {
                "observation_span_id": row["context.span_id"],
                "annotations": [],
                "notes": []
            }
            
            # Process annotation columns
            for col in columns:
                value = row[col]
                if isinstance(value, np.ndarray):  # a list column read from Parquet
                    value = value.tolist()
                if isinstance(value, (list, tuple)) or pd.notna(value):
                    if col not in label_ids:
                        label_ids[col] = self._get_column_label_id(col, project_name)
                    if label_ids[col] is not None:
                        record["annotations"].append(
                            {"annotation_label_id": label_ids[col], **_annotation_value(col, value)}
                        )
            
            # Process notes
            if "annotation.notes" in df.columns:
                notes_value = row["annotation.notes"]
                if pd.notna(notes_value):
                    record["notes"].append({"text": str(notes_value)})
            
            if record["annotations"] or record["notes"]:
                records.append(record)
        
        return records

    def _get_column_label_id(self, column: str, project_name: Optional[str] = None) -> Optional[str]:
        """The id of the project-specific label that an annotation column names. None when the column is not one of a label."""
        name, value_type = _split_annotation_column(column)
        label_id = self._get_label_id_for_name_and_type(name, value_type, project_name)
        if not label_id and "." in name:  # a column of the caller, such as annotation.updated.at.text
            logger.warning("Not sent: %s. There is no label '%s' of this type.", column, name)
            return None
        if not label_id:
            raise ValueError(f"No annotation label found for name '{name}' and type '{value_type}' in project '{project_name}'")
        return label_id

    def _get_project_id(self, project_name: str) -> str:
        """The id of the project with this name, else of the only one that has it in another case or as a part.

        Raises ValueError when there is none, or when several fit equally well.
        """
        found: List[Project] = []
        page_number = 0
        while True:
            # The server returns every project whose name contains project_name, in any case.
            page = self.list_projects(name=project_name, page_number=page_number, page_size=100)
            found += page
            page_number += 1
            if len(page) < 100:
                break
        projects = (
            [project for project in found if project.name == project_name]
            or [project for project in found if project.name.lower() == project_name.lower()]
            or found
        )
        if not projects:
            raise ValueError(f"Project '{project_name}' not found")
        if len(projects) > 1:
            project_list = [f"{p.name} (id: {p.id})" for p in projects]
            raise ValueError(f"Multiple projects found for '{project_name}': {project_list}")
        return projects[0].id

    def _get_label_id_for_name_and_type(self, name: str, column_type: str, project_name: Optional[str] = None) -> Optional[str]:
        """Get label ID for annotation name and column type, optionally filtered by project."""
        # Get project ID if project name provided
        project_id = None
        if project_name:
            project_id = self._get_project_id(project_name)
        
        # Get labels (filtered by project if specified)
        labels = self.get_labels(project_id=project_id)
        
        expected_label_type = _LABEL_TYPES[column_type]

        # Find matching label
        for label in labels:
            if label.name == name and label.type.lower() == expected_label_type:
                return label.id
        
        return None

    def get_labels(
        self,
        *,
        project_id: Optional[str] = None,
        timeout: Optional[int] = None,
    ) -> List[AnnotationLabel]:
        """Fetch annotation labels available to the user."""
        params: Dict[str, Any] = {}
        if project_id:
            params["project_id"] = project_id

        config = RequestConfig(
            method=HttpMethod.GET,
            url=f"{self._base_url}/{Routes.get_annotation_labels.value}",
            params=params,
            timeout=timeout,
        )
        return self.request(config, _AnnotationLabelsResponseHandler)

    def list_projects(
        self,
        *,
        project_type: Optional[str] = None,
        name: Optional[str] = None,
        page_number: int = 0,
        page_size: int = 20,
        timeout: Optional[int] = None,
    ) -> List[Project]:
        """List available projects."""
        params: Dict[str, Any] = {
            "page_number": page_number,
            "page_size": page_size,
        }
        if project_type:
            params["project_type"] = project_type
        if name:
            params["name"] = name

        config = RequestConfig(
            method=HttpMethod.GET,
            url=f"{self._base_url}/{Routes.list_projects.value}",
            params=params,
            timeout=timeout,
        )
        return self.request(config, _ProjectsResponseHandler) 