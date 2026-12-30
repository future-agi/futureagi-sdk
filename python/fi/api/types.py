from enum import Enum
from typing import Any, Dict, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic_core import (
    ErrorDetails,
    InitErrorDetails,
    PydanticCustomError,
    PydanticKnownError,
)
from typing_extensions import Self


class HttpMethod(Enum):
    GET = "GET"
    POST = "POST"
    PUT = "PUT"
    DELETE = "DELETE"
    PATCH = "PATCH"


def _without_value(found: ErrorDetails) -> InitErrorDetails:
    """The same rule, field and message, without the value that was given."""
    context = found.get("ctx")
    try:
        is_pydantic_rule = PydanticKnownError(found["type"], context).message() == found["msg"]  # type: ignore[arg-type]
    except (KeyError, TypeError):
        is_pydantic_rule = False
    if not is_pydantic_rule:
        # A subclass can raise a PydanticCustomError with a name and a message of its own.
        return InitErrorDetails(type=PydanticCustomError(found["type"], found["msg"], context), loc=found["loc"], input=None)
    details = InitErrorDetails(type=found["type"], loc=found["loc"], input=None)
    if context is not None:
        details["ctx"] = context
    return details


class _HoldsKeys(BaseModel):
    """A model that can hold keys: its validation errors name the field and the rule, without the value."""

    model_config = ConfigDict(hide_input_in_errors=True)

    @model_validator(mode="wrap")
    @classmethod
    def _errors_without_values(cls, value: Any, handler: Any) -> Any:
        # hide_input_in_errors covers the text of the error only; errors() and json() still have the value.
        try:
            return handler(value)
        except ValidationError as error:
            details = [_without_value(found) for found in error.errors(include_input=False)]
        raise ValidationError.from_exception_data(cls.__name__, details, hide_input=True)

    @classmethod
    def model_validate_json(cls, json_data: "str | bytes | bytearray", **options: Any) -> Self:
        try:
            return super().model_validate_json(json_data, **options)
        except ValidationError as error:
            found = error.errors(include_input=False)[0]
            # Text that is not JSON is refused before the validator above runs.
            if found["type"] not in ("json_invalid", "json_type"):
                raise
            details = [_without_value(found)]
        raise ValidationError.from_exception_data(cls.__name__, details, input_type="json", hide_input=True)


class RequestConfig(_HoldsKeys):
    """Configuration for an HTTP request"""

    method: HttpMethod
    url: str
    headers: Optional[Dict[str, str]] = {}
    params: Optional[Dict[str, Any]] = {}
    files: Optional[Dict[str, Any]] = {}
    data: Optional[Dict[str, Any]] = {}
    json_body: Optional[Dict[str, Any]] = Field(default_factory=dict, alias="json")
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


class ApiKey(_HoldsKeys):
    provider: Optional[ModelProvider] = None
    key: Optional[str] = Field(default=None, repr=False)
