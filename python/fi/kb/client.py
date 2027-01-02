import json
import logging
import os
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

import requests

from fi.api._server_errors import auth_error, without_keys
from fi.api.auth import APIKeyAuth, ResponseHandler
from fi.utils._user_agent import handwritten_user_agent, merge_headers
from fi.api.types import HttpMethod, RequestConfig
from fi.kb.types import KnowledgeBaseConfig, StatusType
from fi.utils.errors import ChangedWriteError, FileNotFoundException, InvalidAuthError, SDKException, UnsupportedFileType
from fi.utils.routes import Routes


# A file, a directory, or several files.
FilePaths = Union[str, "os.PathLike[str]", Sequence[Union[str, "os.PathLike[str]"]]]


def _refused(error: BaseException) -> bool:
    """Whether ``error`` is the refusal of a keyed plain-http request, which is raised as it is."""
    return getattr(error, "code", None) == "insecure_http_origin"


def _lookup_error(kb_name: str, error: Exception) -> Exception:
    """The error to raise when looking up ``kb_name`` failed with ``error``. Only the server's answer says that a
    Knowledge Base does not exist, so an error of the connection is raised as it is."""
    if isinstance(error, SDKException) or _refused(error):
        return error
    if isinstance(error, requests.RequestException) and not isinstance(error, requests.exceptions.InvalidJSONError):
        return error
    return SDKException(f"Could not look up the Knowledge Base '{kb_name}': {error}", cause=error)


def _error_message(value, fallback: str = "") -> str:
    """Turn backend error payloads (including DRF field-error dicts) into text."""
    if isinstance(value, str):
        return value
    if value is None:
        return fallback
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(value)


class _NotGiven:
    """The default of an argument for which None is a value of its own."""

    def __repr__(self) -> str:
        return "<not given>"


_NOT_GIVEN: Any = _NotGiven()

_NO_DELETE_TARGET = (
    "No Knowledge Base was given to delete: kb_ids or kb_names is None or empty, or has an empty entry. Nothing was "
    "deleted. Give an ID or a name, or call delete_kb() without arguments to delete the open Knowledge Base. "
    "Leave an argument out instead of passing None."
)


def _text(value: Any) -> str:
    """``value`` as plain text. A member of a ``(str, Enum)`` class is its value, not the name of the member."""
    return str.__str__(value) if isinstance(value, str) else str(value)


def _is_blank(entry: Any) -> bool:
    """Whether an entry of a list names nothing: None, a blank text or a missing value of numpy or pandas."""
    missing = entry is None or (isinstance(entry, float) and entry != entry)
    return missing or type(entry).__name__ in ("NAType", "NaTType") or not _text(entry).strip()


def _delete_targets(values: Optional[Union[str, Sequence[str]]]) -> List[str]:
    """The IDs or names given to a delete. An empty entry of a list names nothing, so it is an error."""
    if values is _NOT_GIVEN or values is None or (isinstance(values, str) and _text(values) == ""):
        return []
    # A Series or an array of names is no text, and its == gives no single bool.
    entries = [values] if isinstance(values, str) else list(values)
    if any(_is_blank(entry) for entry in entries):
        raise SDKException(_NO_DELETE_TARGET)
    return [_text(entry) for entry in entries]


class _KnowledgeBaseNotFound(SDKException):
    """The server has no Knowledge Base with exactly this name."""


class KBResponseHandler(ResponseHandler[Dict, KnowledgeBaseConfig]):

    @classmethod
    def _parse_success(cls, response) -> Dict:
        """Handles responses for prompt requests"""
        data = response.json()

        if data is not None and data.get("status") is False:
            err_msg = _error_message(data.get("result") or data.get("detail"), "Knowledge Base operation failed.")
            raise SDKException(err_msg)
        
        if response.request.method == HttpMethod.POST.value and response.url.endswith(
            Routes.knowledge_base.value
        ):
            return data["result"]
        
        if response.request.method == HttpMethod.PATCH.value and response.url.endswith(
            Routes.knowledge_base.value
        ):
            return data["result"]
        
        if response.request.method == HttpMethod.DELETE.value:
            return data
        
        return data
    
    @classmethod
    def _handle_error(cls, response) -> None:
        if response.status_code in (401, 403):
            raise auth_error(response)
        if response.status_code < 400:
            return
        if response.status_code == 429:
            fallback = "Rate limit exceeded. Please try again later."
        elif response.status_code < 500:
            fallback = f"Client error {response.status_code}."
        else:
            fallback = "Server encountered an error. Please try again later."
        try:
            data = response.json()
            reason = data.get("result") or data.get("detail") or data.get("message")
        except (ValueError, AttributeError):
            reason = None
        raise SDKException(without_keys(_error_message(reason, fallback), response))


class KnowledgeBase(APIKeyAuth):

    # The create_kb, or the call for another Knowledge Base than the open one, that has not succeeded, for delete_kb().
    _unfinished: Optional[str] = None

    def __init__(
        self,
        kb_name: Optional[str] = None,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
        **kwargs,
    ):
        """Create a KnowledgeBase client.

        Args:
            kb_name (Optional[str]): Name of an existing Knowledge Base you want this client to work with.
                If provided, the SDK will look it up server-side and cache its id for subsequent calls.
        """

        kwargs.setdefault("user_agent", handwritten_user_agent())
        super().__init__(
            fi_api_key=fi_api_key,
            fi_secret_key=fi_secret_key,
            fi_base_url=fi_base_url,
            **kwargs,
        )

        # Internal cache of the current KB (instance of KnowledgeBaseConfig)
        self.kb: Optional[KnowledgeBaseConfig] = None

        if kb_name:
            try:
                self.kb = self._get_kb_from_name(kb_name)
            except Exception as e:
                raise _lookup_error(kb_name, e)

    def update_kb(
        self,
        kb_name: str,
        new_name: Optional[str] = None,
        file_paths: Optional[FilePaths] = None,
    ):
        """
        Update name of Knowledge Base and/or add files to it.
        
        Args:
            name Optional[str]: Name of the Knowledge Base
            file_paths Optional[FilePaths]: A file path, a directory path (its files, without
                hidden ones such as .DS_Store) or a list or tuple of file paths. A path is
                text or a path object such as pathlib.Path
        
        Returns:
            self for chaining
        """
        files = []
        valid_file_paths = []
        # Resolve the explicit name again; a cached name may now target another KB.
        try:
            kb = self._open_named("update_kb", kb_name, self._find_kb)
        except Exception as e:
            raise _lookup_error(kb_name, e)

        try:
            self._valid_file_paths = []
            if file_paths:
                try:
                    valid_file_paths = self._check_file_paths(file_paths)
                except (FileNotFoundException, UnsupportedFileType) as e:
                    raise SDKException(f"Knowledge Base update failed due to a file processing issue: {e}", cause=e)
                except SDKException as e:
                    raise SDKException(f"Knowledge Base update failed due to invalid file path arguments: {e}", cause=e)
                except Exception as e:
                    raise SDKException(f"An unexpected error occurred during file path validation for update: {e}", cause=e)
            
            url = self._base_url + "/" + Routes.knowledge_base.value
            
            data = {
                "kb_id": str(kb.id),
                "name": kb.name if new_name is None else new_name,
            }
            
            try:
                for file_path in valid_file_paths:
                    file_name = os.path.basename(file_path)
                    file_ext = file_path.split('.')[-1].lower()

                    if file_ext not in ['pdf', 'docx', 'txt', 'rtf', 'md']:
                        raise UnsupportedFileType(file_ext=file_ext, file_name=file_name)
                    file_handle = None
                    try:
                        file_handle = open(file_path, 'rb')
                        content_type = self._get_content_type(file_ext)
                        files.append(('file', (file_name, file_handle, content_type)))
                    except Exception as e:
                        if file_handle:
                            file_handle.close()
                        raise SDKException(f"Error preparing file '{file_name}' for upload.", cause=e)
                
                headers = {
                    'Accept': 'application/json',
                    'X-Api-Key': self._fi_api_key,
                    'X-Secret-Key': self._fi_secret_key,
                }
                
                response = self._upload("PATCH", url, headers, data, files)
                
                KBResponseHandler._handle_error(response)
                parsed_result_data = KBResponseHandler._parse_success(response)

                if 'not_uploaded' in parsed_result_data and parsed_result_data['not_uploaded']:
                    raise SDKException("Server reported that some files were not uploaded successfully.")
                
                if parsed_result_data:
                    # Server may return updated info – refresh local cache
                    kb.id = parsed_result_data.get("id", kb.id)
                    kb.name = parsed_result_data.get("name", kb.name)
                    if "files" in parsed_result_data:
                        kb.files = parsed_result_data["files"]
                    kb.status = parsed_result_data.get("status") or kb.status
                if files:
                    # The server processes the new files after it has replied.
                    kb.status = StatusType.PROCESSING.value

                self.kb, self._unfinished = kb, None
                return self
            
            finally:
                for file_tuple in files:
                    if hasattr(file_tuple[1][1], 'close') and not file_tuple[1][1].closed:
                        file_tuple[1][1].close()
            
        except SDKException:
            raise
        except Exception as e:
            for _, (_name, fh, _type) in files:
                if hasattr(fh, 'close') and not fh.closed:
                    fh.close()
            if _refused(e):
                raise
            raise SDKException("Failed to update the Knowledge Base due to an unexpected error.", cause=e)

    def delete_files_from_kb(
        self,
        file_names: List[str],
        kb_name: Optional[str] = None,
    ):
        """
        Delete files from the Knowledge Base.
        
        Args:
            file_names List[str]: List of file names to be deleted
            kb_name Optional[str]: Exact name of the Knowledge Base. Left out or None, the files are deleted
                from the open one.

        Returns:
            self for chaining
        """
        try:
            # If kb_name provided, resolve it; otherwise fallback to cached self.kb
            kb = self.kb
            if kb_name is not None:
                kb = self._open_named("delete_files_from_kb", kb_name, self._get_kb_from_name)

            if not kb or not kb.id:
                raise SDKException(
                    "No Knowledge Base targeted. Provide kb_name or have a current Knowledge Base configured."
                )
                
            if not file_names:
                raise SDKException("Files to be deleted not found or list is empty. Please provide correct File Names.")
                
            method = HttpMethod.DELETE
            url = self._base_url + "/" + Routes.knowledge_base_files.value
            
            data = {
                "file_names": file_names,
                "kb_id": str(kb.id)
            }

            response = self.request(
                config=RequestConfig(
                    method=method,
                    url=url,
                    json=data,
                    headers={'Content-Type': 'application/json'}
                ),
                response_handler=KBResponseHandler,
            )

            if kb_name is not None:
                self.kb, self._unfinished = kb, None
            return self
        
        except SDKException:
            raise
        except Exception as e:
            if _refused(e):
                raise
            raise SDKException("Failed to delete files from the Knowledge Base due to an unexpected error.", cause=e)

    def delete_kb(
        self,
        kb_ids: Optional[Union[str, List[str]]] = _NOT_GIVEN,
        kb_names: Optional[Union[str, List[str]]] = _NOT_GIVEN,
    ):
        """
        Delete Knowledge Bases by ID or exact name, or the open one, and return the Knowledge Base client.

        Args:
            kb_ids Union[str, List[str]]: ID or IDs of the Knowledge Bases to delete
            kb_names Union[str, List[str]]: Exact name or names of the Knowledge Bases to delete.
                Of several names, one that does not exist is left out with a warning. Nothing is deleted when
                none of them exists, or when a name cannot be looked up or belongs to more than one Knowledge Base.

        Only delete_kb(), without any argument, deletes the open Knowledge Base. When what is given names none
        (None, an empty text or an empty list), or a list has an empty entry, it is an error and nothing is deleted.

        update_kb and delete_files_from_kb open the Knowledge Base that they name, and create_kb opens the new one.
        After a create_kb that failed, also one with the name of the open Knowledge Base, or after one of the other
        two failed for another Knowledge Base than the open one, delete_kb() without arguments is an error until such
        a call succeeds. Calls without a name go on with the open one. For a clean-up, give the ID.
        """
        try:
            has_argument = kb_ids is not _NOT_GIVEN or kb_names is not _NOT_GIVEN
            if kb_ids is not _NOT_GIVEN and kb_ids is not None and not isinstance(kb_ids, (str, list)):
                raise SDKException("kb_ids must be a string or a list of strings.")
            ids_list, names_list = _delete_targets(kb_ids), _delete_targets(kb_names)
            if has_argument and not ids_list and not names_list:
                raise SDKException(_NO_DELETE_TARGET)

            # Resolve provided kb_names into ids (if any)
            resolved_ids: list[str] = []

            if names_list:
                missing: List[SDKException] = []
                for name in names_list:
                    try:
                        resolved_ids.append(str(self._find_kb(name).id))
                    except _KnowledgeBaseNotFound as error:
                        missing.append(error)

                if not resolved_ids:
                    if len(missing) == 1:
                        raise missing[0]
                    raise SDKException(
                        "None of the provided Knowledge Base names could be resolved to existing IDs."
                    )
                for error in missing:
                    logging.warning("%s It is left out of this delete.", error)

            # Handle legacy kb_ids arg
            resolved_ids.extend(ids_list)

            # The open Knowledge Base, only for a call without any argument
            kb = self.kb
            if not has_argument and kb and kb.id:
                if self._unfinished:
                    raise SDKException(
                        f"Nothing was deleted: {self._unfinished} has not succeeded, so it is not clear which Knowledge "
                        f"Base to delete. '{kb.name}' is open. Give the ID or the exact name (kb_ids or kb_names), or "
                        "open or create the right one first."
                    )
                resolved_ids.append(str(kb.id))

            if not resolved_ids:
                raise SDKException(
                    "No Knowledge Base specified for deletion (provide kb_names, kb_ids, or have a current KB cached)."
                )
            
            method = HttpMethod.DELETE
            url = self._base_url + "/" + Routes.knowledge_base.value       
            json_payload = {"kb_ids": resolved_ids}
            
            response = self.request(
                config=RequestConfig(
                    method=method,
                    url=url,
                    json=json_payload,
                    headers={'Content-Type': 'application/json'}
                ),
                response_handler=KBResponseHandler,
            )

            if self.kb and self.kb.id and str(self.kb.id) in resolved_ids:
                self.kb, self._unfinished = None, None
            
            return self
        
        except SDKException:
            raise
        except Exception as e:
            if _refused(e):
                raise
            raise SDKException("Failed to delete Knowledge Base(s) due to an unexpected error.", cause=e)

    def create_kb(self, name: Optional[str] = None, file_paths: Optional[FilePaths] = None):
        """
        Create a Knowledge Base and return the Knowledge Base client.
        
        Args:
            name Optional[str]: Name of the Knowledge Base
            file_paths Optional[FilePaths]: A file path, a directory path (its files, without
                hidden ones such as .DS_Store) or a list or tuple of file paths. A path is
                text or a path object such as pathlib.Path
        
        Returns:
            self for chaining
        """
        final_kb_name = name or "Unnamed KB"
        if self.kb:
            self._unfinished = f"create_kb for '{final_kb_name}'"

        try:
            data = {"name": final_kb_name}
                
            url = self._base_url + "/" + Routes.knowledge_base.value
            
            files = []
            
            self._valid_file_paths = []
            try:
                if file_paths:
                    for file_path in self._check_file_paths(file_paths):
                        file_name = os.path.basename(file_path)
                        file_ext = file_path.split('.')[-1].lower()
                        
                        if file_ext not in ['pdf', 'docx', 'txt', 'rtf', 'md']:
                            raise UnsupportedFileType(file_ext=file_ext, file_name=file_name)
                        file_handle = None
                        try:
                            file_handle = open(file_path, 'rb')
                            content_type = self._get_content_type(file_ext)
                            files.append(('file', (file_name, file_handle, content_type)))
                        except Exception as e:
                            if file_handle:
                                file_handle.close()
                            raise SDKException(f"Error preparing file '{os.path.basename(file_path)}' for Knowledge Base creation.", cause=e)
                
                headers = {
                    'Accept': 'application/json',
                    'X-Api-Key': self._fi_api_key,
                    'X-Secret-Key': self._fi_secret_key,
                }
                
                response = self._upload("POST", url, headers, data, files)
                KBResponseHandler._handle_error(response)
                parsed_result_data = KBResponseHandler._parse_success(response)

                if 'not_uploaded' in parsed_result_data and parsed_result_data['not_uploaded']:
                    raise SDKException("Server reported that some files were not uploaded during Knowledge Base creation.")
                
                self.kb = KnowledgeBaseConfig(
                    id=parsed_result_data.get("kb_id"),
                    name=parsed_result_data.get("kb_name"),
                    files=parsed_result_data.get("file_ids", []),
                )
                self._unfinished = None
                return self
                
            finally:
                for file_tuple in files:
                    if hasattr(file_tuple[1][1], 'close') and not file_tuple[1][1].closed:
                        file_tuple[1][1].close()
        
        except SDKException:
            raise
        except Exception as e:
            for _, (_name, fh, _type) in files:
                if hasattr(fh, 'close') and not fh.closed:
                    fh.close()
            if _refused(e):
                raise
            raise SDKException("Failed to create the Knowledge Base due to an unexpected error.", cause=e)

    def _upload(self, method: str, url: str, headers: Dict[str, str], data: Optional[Dict], files: List, json: Optional[Dict] = None) -> requests.Response:
        """Send multipart when attaching files, otherwise JSON, through a fresh guarded session."""
        from fi.api.auth import _prepare, _send_prepared

        build_headers = getattr(self, "_request_headers", None)
        merged_headers = (
            build_headers(headers)
            if callable(build_headers)
            else merge_headers(self._default_headers, headers)
        )
        if files:
            request = requests.Request(method, url, headers=merged_headers, data=data, files=files)
        else:
            request = requests.Request(
                method,
                url,
                headers=merged_headers,
                json=data if json is None else json,
            )
        with requests.Session() as session:
            prepared = _prepare(session, request, self._allow_insecure_http)
            return _send_prepared(session, prepared, 300, self._allow_insecure_http, url=url)

    def _check_file_paths(self, file_paths: FilePaths) -> List[str]:
        """Resolve the files for this upload from a file path, a directory or a list of file paths."""

        if isinstance(file_paths, os.PathLike):
            file_paths = os.fspath(file_paths)
        elif isinstance(file_paths, (list, tuple)):
            file_paths = [os.fspath(path) if isinstance(path, os.PathLike) else path for path in file_paths]

        if isinstance(file_paths, str):
            if os.path.isfile(file_paths):
                return [file_paths]
            if os.path.isdir(file_paths):
                all_files = [
                    os.path.join(file_paths, f)
                    for f in os.listdir(file_paths)
                    if not f.startswith(".") and os.path.isfile(os.path.join(file_paths, f))
                ]
                if not all_files:
                    raise FileNotFoundException(file_path=file_paths, message=f"The directory '{file_paths}' is empty or contains no files.")
                return all_files
            else:
                raise FileNotFoundException(file_path=file_paths, message=f"The provided path '{file_paths}' is not a valid file or directory.")
        
        elif isinstance(file_paths, list):
            if not file_paths:
                 raise FileNotFoundException(file_path=file_paths, message="The provided list of file paths is empty.")

            valid_paths = []
            missing_files = []
            for path in file_paths:
                if isinstance(path, str) and os.path.isfile(path):
                    valid_paths.append(path)
                else:
                    missing_files.append(str(path))

            if missing_files:
                raise FileNotFoundException(
                    file_path=missing_files,
                    message=f"Some file paths are invalid, not files, or do not exist: {', '.join(missing_files)}"
                )
            
            if not valid_paths:
                raise FileNotFoundException(file_path=file_paths, message="No valid files found in the provided list.")

            return valid_paths
        
        raise SDKException(f"Unsupported type for file_paths: {type(file_paths)}. Expected str or list.")

    def _get_content_type(self, file_ext):
        """
        Get the correct content type for a file extension
        
        Args:
            file_ext (str): File extension
        Returns:
            str: Content type
        """
        content_types = {
            "pdf": "application/pdf",
            "rtf": "application/rtf",
            "txt": "text/plain",
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            ,"md": "text/markdown"
        }
        return content_types.get(file_ext, "application/octet-stream")

    def _open_named(self, call: str, kb_name: str, find: Callable[[str], KnowledgeBaseConfig]) -> KnowledgeBaseConfig:
        """Open the Knowledge Base that ``call`` names. When another one was open, delete_kb() without arguments
        stops until a call succeeds."""
        before, unfinished = self.kb, f"{call} for '{_text(kb_name)}'"
        if before and before.name != kb_name:
            self._unfinished = unfinished
        kb = find(kb_name)
        if before and str(before.id) != str(kb.id):
            self._unfinished = unfinished
        self.kb = kb
        return kb

    def _get_kb_from_name(self, kb_name: str) -> KnowledgeBaseConfig:
        """Resolve a Knowledge Base by exact name, with its current status."""
        kb = self._find_kb(kb_name)
        kb.status = self._get_kb_status(kb.id)
        return kb

    def _get_kb_status(self, kb_id) -> str:
        """The status the server reports now, or ``Unknown`` when it cannot be read.

        The file listing has the status. A failure here does not fail the lookup.
        """
        try:
            response = self.request(
                config=RequestConfig(
                    method=HttpMethod.POST,
                    url=self._base_url + "/" + Routes.knowledge_base_files.value,
                    json={"kb_id": str(kb_id), "page_number": 0, "page_size": 1},
                ),
                response_handler=KBResponseHandler,
            )
            status = response["result"].get("status")
        except Exception as e:
            if _refused(e) and not isinstance(e, ChangedWriteError):
                raise
            logging.warning("Could not read the status of Knowledge Base %s: %s", kb_id, e)
            status = None
        return status or StatusType.UNKNOWN.value

    def _find_kb(self, kb_name: str) -> KnowledgeBaseConfig:
        """Resolve a Knowledge Base by exact name. The list has no status, so it is ``Unknown``.

        Args:
            kb_name (str): Exact name of the Knowledge Base.

        Returns:
            KnowledgeBaseConfig: Matching Knowledge Base configuration.

        Raises:
            SDKException: If no Knowledge Base has the exact name, or if
                multiple Knowledge Bases share the exact name.
        """
        response = self.request(
            config=RequestConfig(
                method=HttpMethod.GET,
                url=self._base_url + "/" + Routes.knowledge_base_list.value,
                params={"search": kb_name},
            ),
            response_handler=KBResponseHandler,
        )
        data = response["result"].get("table_data") or []
        exact_matches = [
            item for item in data if isinstance(item, dict) and item.get("name") == kb_name
        ]
        if not exact_matches:
            raise _KnowledgeBaseNotFound(f"Knowledge Base with name '{kb_name}' not found.")
        if len(exact_matches) > 1:
            raise SDKException(
                f"Multiple Knowledge Bases found with name '{kb_name}' ({len(exact_matches)} matches). Nothing was "
                f"changed. Use the ID (one of {', '.join(str(item.get('id')) for item in exact_matches)}): "
                "delete_kb(kb_ids=...), or with fi.Client() file_knowledge_bases.update(kb_id=...) and "
                "file_knowledge_bases.files.delete(kb_id=..., file_names=...)."
            )
        match = exact_matches[0]
        return KnowledgeBaseConfig(
            id=match.get("id"), name=match.get("name"), status=StatusType.UNKNOWN.value
        )
