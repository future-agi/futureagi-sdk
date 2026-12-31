import threading
from typing import Dict, List, Optional

from fi.api._server_errors import RequestRefused
from fi.api.auth import APIKeyAuth
from fi.utils._user_agent import handwritten_user_agent
from fi.api.types import HttpMethod, RequestConfig, Timeout
from fi.utils.constants import DEFAULT_TIMEOUT
from fi.utils.errors import PromptLabelNotFound, SDKException
from fi.utils.logging import logger
from fi.utils.routes import Routes
from fi.prompt.types import PromptTemplate

# Upper bound on pages read in one lookup, so a server that never ends its ``next`` chain cannot loop forever.
_MAX_PAGES = 1000

_NEW_TEMPLATES = threading.Lock()  # for ``_new_template_labels``: threads can share a client


class LookupRefused(SDKException, RequestRefused):
    """The server refused to look up a template or one of its versions by name."""

    def __init__(self, message: Optional[str] = None, response=None) -> None:
        SDKException.__init__(self, message)
        self.response = response
        self.request = getattr(response, "request", None)

    __reduce__ = RequestRefused.__reduce__  # as in InvalidAuthHTTPError


def _look_up(lookup, *args: str):
    """``lookup(*args)``, where a refusal of the server is also an ``SDKException``, which released callers catch."""
    try:
        return lookup(*args)
    except RequestRefused as exc:
        if isinstance(exc, SDKException):
            raise
        raise LookupRefused(str(exc), exc.response) from None


class LabelManagementMixin:
    """Mixin providing label management functionality for Prompt client."""

    # ------------------------------------------------------------------
    # Label management helpers
    # ------------------------------------------------------------------

    def list_labels(self) -> Dict:
        """List available labels (system + custom for org). Returns raw JSON."""
        response = self.request(
            config=RequestConfig(
                method=HttpMethod.GET,
                url=self._base_url + "/" + Routes.prompt_labels.value,
            ),
            response_handler=self._get_simple_json_response_handler(),
        )
        return response

    def _iter_label_pages(self):
        """Yield label rows page by page until the API reports no ``next`` page."""
        url = self._base_url + "/" + Routes.prompt_labels.value
        for page in range(1, _MAX_PAGES + 1):
            data = self.request(
                config=RequestConfig(
                    method=HttpMethod.GET,
                    url=url,
                    params={"page": page},
                ),
                response_handler=self._get_simple_json_response_handler(),
            )
            if isinstance(data, list):
                yield from data
                return
            if not isinstance(data, dict):
                return
            items = data.get("results")
            if not isinstance(items, list):
                return
            yield from items
            if not data.get("next"):
                return

    def get_label_by_name(self, name: str) -> Optional[Dict]:
        """Fetch a label by case-insensitive name, reading every page of the label list."""
        for item in self._iter_label_pages():
            if str(item.get("name", "")).lower() == name.lower():
                return item
        return None

    def _resolve_template_id_by_name(self, template_name: str) -> str:
        """Resolve a template id by exact name, reading every page of the search results."""
        url = self._base_url + "/" + Routes.get_template_id_by_name.value
        for page in range(1, _MAX_PAGES + 1):
            # The handler checks the status, so an error page raises instead of ending the walk.
            data = self.request(
                config=RequestConfig(
                    method=HttpMethod.GET,
                    url=url,
                    params={"search": template_name, "page": page},
                ),
                response_handler=self._get_simple_json_response_handler(),
            )
            for item in data.get("results", []):
                if item["name"] == template_name:
                    return str(item["id"])
            if not data.get("next"):
                break
        raise PromptLabelNotFound("template", template_name, f"No template found with name: {template_name}")

    def _find_version_entry(self, template_id: str, version: str) -> Optional[Dict]:
        """Find a version's history row by name, filtering on the server and reading every page."""
        from fi.prompt.client import VersionListResponseHandler  # here, because that module imports this one

        url = self._base_url + "/" + Routes.get_template_version_history.value
        for page in range(1, _MAX_PAGES + 1):
            data = self.request(
                config=RequestConfig(
                    method=HttpMethod.GET,
                    url=url,
                    params={"template_id": template_id, "template_version": version, "page": page},
                ),
                response_handler=VersionListResponseHandler,
            )
            for entry in data.get("results", []):
                if str(entry.get("template_version")) == version:
                    return entry
            if not data.get("next"):
                break
        return None

    @staticmethod
    def _entry_version_id(entry: Dict) -> Optional[str]:
        for key in ("id", "version_id", "execution_id"):
            if entry.get(key):
                return str(entry[key])
        return None

    def _waiting_labels(self, template: Optional[PromptTemplate] = None) -> List[str]:
        """The labels that wait for the commit of ``template``, else of the current one. A client may work on several."""
        template = self.template if template is None else template
        if template.id:
            return self._pending_labels.setdefault(str(template.id), [])
        # Not created yet: the labels belong to this very object, because another one can have the same name.
        with _NEW_TEMPLATES:
            for known, labels in self._new_template_labels:
                if known is template:
                    return labels
            labels = []
            self._new_template_labels.append((template, labels))
            return labels

    def _move_waiting_labels(self, template: PromptTemplate, stored: PromptTemplate) -> None:
        """Let the labels given to ``template`` without an id wait for ``stored``, the same prompt on the server."""
        with _NEW_TEMPLATES:
            waiting = [label for known, labels in self._new_template_labels if known is template for label in labels]
            self._new_template_labels = [entry for entry in self._new_template_labels if entry[0] is not template]
        for label in waiting:
            self._queue_label(label, stored)

    def _queue_label(self, label: str, template: Optional[PromptTemplate] = None) -> None:
        """Remember ``label`` for the next commit of ``template``, else of the current one. Case does not matter."""
        waiting = self._waiting_labels(template)
        if label.lower() not in (queued.lower() for queued in waiting):
            waiting.append(label)

    def _unqueue_label(self, label: str, version: Optional[str]) -> bool:
        """Forget a label that waits for the commit of the current draft. False when it does not wait."""
        waiting = self._waiting_labels()
        kept = [queued for queued in waiting if queued.lower() != label.lower()]
        if version != self.template.version or len(kept) == len(waiting):
            return False
        waiting[:] = kept
        return True

    def assign_label(self, label: str, *, version: Optional[str] = None) -> Dict:
        """Assign a label by name to the given or current version (creates the label if missing).

        A draft gets its labels when it is committed: every label assigned to it before, and the one given to
        ``commit_current_version``. ``remove_label`` takes a waiting label back.
        """
        # Prevent assignment to drafts
        is_current = version is None or version == (self.template.version if self.template else None)
        if is_current and self._current_version_is_draft():
            self._queue_label(label)
            return {"detail": "Label will be assigned after commit", "queued": True}
        return self._assign_label_by_name(label, version=version)

    def remove_label_from_current_version(self, label: str) -> Dict:
        """Detach a label by name from the client's current version."""
        if not self.template or not self.template.id or not self.template.version:
            raise ValueError("Template and current version must be loaded")
        if self._unqueue_label(label, self.template.version):
            return {"detail": "Label will not be assigned after commit", "queued": False}
        return self._remove_label_by_name(label, self.template.version)

    def remove_label(self, label: str, *, version: Optional[str] = None) -> Dict:
        """Detach a label by name from the given or current version."""
        if not self.template or not self.template.id:
            raise ValueError("Template must be loaded")
        version_name = version or self.template.version
        if not version_name:
            raise ValueError("Version must be specified or available on the client")
        if self._unqueue_label(label, version_name):
            return {"detail": "Label will not be assigned after commit", "queued": False}
        return self._remove_label_by_name(label, version_name)

    @classmethod
    def assign_label_to_template_version(
        cls,
        *,
        template_name: str,
        version: str,
        label: str,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
        allow_insecure_http: Optional[bool] = None,
        timeout: Timeout = DEFAULT_TIMEOUT,
    ) -> Dict:
        """Assign a label by name to a template/version using only names."""
        client = cls(
            fi_api_key=fi_api_key,
            fi_secret_key=fi_secret_key,
            fi_base_url=fi_base_url,
            allow_insecure_http=allow_insecure_http,
            timeout=timeout,
        )
        try:
            return client._assign_label_to_template_version_by_names(template_name, version, label)
        finally:
            client.close()

    @classmethod
    def remove_label_from_template_version(
        cls,
        *,
        template_name: str,
        version: str,
        label: str,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
        allow_insecure_http: Optional[bool] = None,
        timeout: Timeout = DEFAULT_TIMEOUT,
    ) -> Dict:
        """Remove a label by name from a template/version using only names."""
        client = cls(
            fi_api_key=fi_api_key,
            fi_secret_key=fi_secret_key,
            fi_base_url=fi_base_url,
            allow_insecure_http=allow_insecure_http,
            timeout=timeout,
        )
        try:
            return client._remove_label_from_template_version_by_names(template_name, version, label)
        finally:
            client.close()

    @classmethod
    def set_default_version(
        cls,
        *,
        template_name: str,
        version: str,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
        allow_insecure_http: Optional[bool] = None,
        timeout: Timeout = DEFAULT_TIMEOUT,
    ) -> Dict:
        """Set default version for a template by name."""
        client = APIKeyAuth(
            fi_api_key=fi_api_key,
            fi_secret_key=fi_secret_key,
            fi_base_url=fi_base_url,
            allow_insecure_http=allow_insecure_http,
            timeout=timeout,
            user_agent=handwritten_user_agent(),
        )
        try:
            response = client.request(
                config=RequestConfig(
                    method=HttpMethod.POST,
                    url=client._base_url + "/" + Routes.prompt_label_set_default.value,
                    json={"template_name": template_name, "version": version},
                ),
                response_handler=cls._get_simple_json_response_handler(),
            )
            return response
        finally:
            client.close()

    @classmethod
    def get_template_labels(
        cls,
        *,
        template_name: Optional[str] = None,
        template_id: Optional[str] = None,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
        allow_insecure_http: Optional[bool] = None,
        timeout: Timeout = DEFAULT_TIMEOUT,
    ) -> Dict:
        """List versions and labels for a template by name or id. Returns raw JSON."""
        if not template_name and not template_id:
            raise ValueError("template_name or template_id is required")
        client = APIKeyAuth(
            fi_api_key=fi_api_key,
            fi_secret_key=fi_secret_key,
            fi_base_url=fi_base_url,
            allow_insecure_http=allow_insecure_http,
            timeout=timeout,
            user_agent=handwritten_user_agent(),
        )
        try:
            params = {"template_name": template_name} if template_name else {"template_id": template_id}
            response = client.request(
                config=RequestConfig(
                    method=HttpMethod.GET,
                    url=client._base_url + "/" + Routes.prompt_label_template_labels.value,
                    params=params,
                ),
                response_handler=cls._get_simple_json_response_handler(),
            )
            return response
        finally:
            client.close()

    # ------------------------------------------------------------------
    # Internal label helpers
    # ------------------------------------------------------------------

    def _get_label_id(self, name: str) -> Optional[str]:
        """Get label ID by name (case-insensitive). Returns None if not found."""
        item = self.get_label_by_name(name)
        if item and item.get("id"):
            return str(item["id"])
        return None

    def create_label(self, name: str) -> Dict:
        """Create a custom label with the given name. Returns raw JSON."""
        response = self.request(
            config=RequestConfig(
                method=HttpMethod.POST,
                url=self._base_url + "/" + Routes.prompt_labels.value,
                json={"name": name, "type": "custom"},
            ),
            response_handler=self._get_simple_json_response_handler(),
        )
        return response

    def _assign_label_by_name(self, name: str, *, version: Optional[str] = None) -> Dict:
        """Internal: assign label by name to version."""
        label_id = self._get_label_id(name)
        if not label_id:
            raise PromptLabelNotFound(
                "label", name, f"Label '{name}' not found. Create it first, then assign."
            )

        tpl_id = str(self.template.id) if self.template and self.template.id else None
        ver = version or (self.template.version if self.template else None)
        if not tpl_id or not ver:
            raise ValueError("template_id and version are required")
        
        response = self.request(
            config=RequestConfig(
                method=HttpMethod.POST,
                url=self._base_url + "/" + Routes.prompt_label_assign_by_id.value.format(template_id=tpl_id, label_id=label_id),
                json={"version": ver},
            ),
            response_handler=self._get_simple_json_response_handler(),
        )
        return response

    def _remove_label_by_name(self, label_name: str, version_name: str) -> Dict:
        """Internal: remove label by name from version by name."""
        # Get version_id
        version_id = self._get_version_id_by_name(version_name)
        if not version_id:
            raise PromptLabelNotFound(
                "version", version_name, f"Could not resolve version_id for version '{version_name}'"
            )

        # Get label_id
        item = self.get_label_by_name(label_name)
        if not item or not item.get("id"):
            raise PromptLabelNotFound("label", label_name, f"Label '{label_name}' not found")
        
        response = self.request(
            config=RequestConfig(
                method=HttpMethod.POST,
                url=self._base_url + "/" + Routes.prompt_label_remove.value,
                json={"label_id": str(item["id"]), "version_id": str(version_id)},
            ),
            response_handler=self._get_simple_json_response_handler(),
        )
        return response

    def _assign_label_to_template_version_by_names(self, template_name: str, version: str, label: str) -> Dict:
        """Internal: assign label to template/version using only names."""
        
        # 1) Resolve template_id
        template_id = _look_up(self._resolve_template_id_by_name, template_name)

        # 2) Ensure version exists and is not draft
        matched = _look_up(self._find_version_entry, template_id, version)
        if not matched:
            raise PromptLabelNotFound(
                "version", version, f"No version '{version}' found for template '{template_name}'"
            )
        is_draft = matched.get("is_draft")
        if is_draft:
            raise SDKException("Cannot assign label to a draft version. Commit the version first.")

        # 3) Resolve label_id
        label_id = self._get_label_id(label)
        if not label_id:
            raise PromptLabelNotFound(
                "label", label, f"Label '{label}' not found. Create it first, then assign."
            )

        # 4) Assign
        resp = self.request(
            config=RequestConfig(
                method=HttpMethod.POST,
                url=self._base_url + "/" + Routes.prompt_label_assign_by_id.value.format(template_id=template_id, label_id=label_id),
                json={"version": version},
            ),
            response_handler=self._get_simple_json_response_handler(),
        )
        return resp

    def _remove_label_from_template_version_by_names(self, template_name: str, version: str, label: str) -> Dict:
        """Internal: remove label from template/version using only names."""
        
        # 1) Resolve template_id
        template_id = _look_up(self._resolve_template_id_by_name, template_name)

        # 2) Resolve version_id
        entry = _look_up(self._find_version_entry, template_id, version)
        version_id = self._entry_version_id(entry) if entry else None
        if not version_id:
            raise PromptLabelNotFound(
                "version", version, f"No version '{version}' found for template '{template_name}'"
            )

        # 3) Resolve label_id
        item = self.get_label_by_name(label)
        if not item or not item.get("id"):
            raise PromptLabelNotFound("label", label, f"Label '{label}' not found")

        # 4) Remove
        resp = self.request(
            config=RequestConfig(
                method=HttpMethod.POST,
                url=self._base_url + "/" + Routes.prompt_label_remove.value,
                json={"label_id": str(item["id"]), "version_id": version_id},
            ),
            response_handler=self._get_simple_json_response_handler(),
        )
        return resp

    def _get_version_id_by_name(self, version_name: str) -> Optional[str]:
        """Lookup internal version_id by version name via history endpoint."""
        if not self.template or not self.template.id:
            raise ValueError("Template must be loaded")
        entry = self._find_version_entry(str(self.template.id), version_name)
        return self._entry_version_id(entry) if entry else None

    @staticmethod
    def _get_simple_json_response_handler():
        """Return the SimpleJsonResponseHandler class for use in requests."""
        # Import here to avoid circular imports
        from fi.prompt.client import SimpleJsonResponseHandler
        return SimpleJsonResponseHandler
