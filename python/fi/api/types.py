from collections.abc import Mapping
from enum import Enum
from typing import Any, Dict, Optional

from pydantic import BaseModel, ConfigDict, Field


class HttpMethod(Enum):
    GET = "GET"
    POST = "POST"
    PUT = "PUT"
    DELETE = "DELETE"
    PATCH = "PATCH"


def _body_by_field_name(update: Any) -> Any:
    """`update` with the body as `json_body`: pydantic copies by field name, and a `json` would have no effect."""
    if not update or "json" not in update:
        return update
    return {**{name: value for name, value in update.items() if name != "json"}, "json_body": update["json"]}


class RequestConfig(BaseModel):
    """Configuration for an HTTP request"""

    method: HttpMethod
    url: str
    # Headers and bodies can hold keys, so they are left out of the repr.
    headers: Optional[Dict[str, str]] = Field(default={}, repr=False)
    params: Optional[Dict[str, Any]] = {}
    files: Optional[Dict[str, Any]] = Field(default={}, repr=False)
    data: Optional[Dict[str, Any]] = Field(default={}, repr=False)
    json_body: Optional[Dict[str, Any]] = Field(default_factory=dict, alias="json", repr=False)
    timeout: Optional[int] = None
    retry_attempts: int = 3
    retry_delay: float = 1.0

    # Use `json_body` with `alias="json"` so RequestConfig does not trigger
    # Pydantic field-name shadowing warnings while remaining compatible with
    # `RequestConfig(json=...)` and `config.json`.
    model_config = ConfigDict(protected_namespaces=(), populate_by_name=True)

    @property
    def json(self) -> Optional[Dict[str, Any]]:  # type: ignore[override]
        """The JSON request body."""
        return self.json_body

    @json.setter
    def json(self, value: Optional[Dict[str, Any]]) -> None:
        self.json_body = value

    def model_copy(self, *, update: Optional[Mapping[str, Any]] = None, deep: bool = False) -> "RequestConfig":
        """Copy the request; `update` takes the body as `json` or as `json_body`."""
        return super().model_copy(update=_body_by_field_name(update), deep=deep)

    def copy(self, *, update: Optional[Dict[str, Any]] = None, **kwargs: Any) -> "RequestConfig":
        """The older name of `model_copy`."""
        return super().copy(update=_body_by_field_name(update), **kwargs)

    def model_dump(self, *, by_alias: bool = True, **kwargs: Any) -> Dict[str, Any]:
        """Serialize with the request's wire keys by default."""
        return super().model_dump(by_alias=by_alias, **kwargs)

    def model_dump_json(self, *, by_alias: bool = True, **kwargs: Any) -> str:
        """Serialize to JSON with the request's wire keys by default."""
        return super().model_dump_json(by_alias=by_alias, **kwargs)


class ModelProvider(str, Enum):
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GOOGLE = "google"
    GEMINI = "gemini"
    AZURE = "azure"
    AWS = "aws"
    COHERE = "cohere"
    FIREWORKS = "fireworks_ai"
    ANYSCALE = "anyscale"
    PERPLEXITY = "perplexity"
    DEEPINFRA = "deepinfra"
    OLLAMA = "ollama"
    CLOUDFLARE = "cloudflare"
    VOYAGE = "voyage"
    DATABRICKS = "databricks"
    TEXT_COMPLETION_OPENAI = "text-completion-openai"
    TEXT_COMPLETION_CODESTRAL = "text-completion-codestral"
    FIREWORKS_EMBEDDING = "fireworks_ai-embedding-models"
    VERTEX_AI_TEXT = "vertex_ai-text-models"
    VERTEX_AI_CHAT = "vertex_ai-chat-models"
    VERTEX_AI_CODE_TEXT = "vertex_ai-code-text-models"
    SAGEMAKER = "sagemaker"
    BEDROCK = "bedrock"
    TOGETHER_AI = "together_ai"
    MISTRAL = "mistral"
    DEEPSEEK = "deepseek"
    CODESTRAL = "codestral"
    GROQ = "groq"
    CEREBRAS = "cerebras"
    FRIENDLIAI = "friendliai"
    AZURE_AI = "azure_ai"
    HUGGINGFACE = "huggingface"


class ApiKey(BaseModel):
    provider: Optional[ModelProvider] = None
    key: Optional[str] = Field(default=None, repr=False)
