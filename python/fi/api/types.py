from enum import Enum
from functools import partial
from typing import Any, Callable, Dict, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError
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


def _call(validate: Callable[[], Any], input_type: Literal["python", "json"] = "python") -> Any:
    """Call ``validate``; a ``ValidationError`` it raises comes back without the values that were given."""
    try:
        return validate()
    except ValidationError as error:
        details = [_without_value(found) for found in error.errors(include_input=False)]
        title = error.title
    # Raised here and not in the handler above, so that the first error is not kept as its context.
    raise ValidationError.from_exception_data(title, details, input_type=input_type, hide_input=True)


class _HoldsKeys(BaseModel):
    """A model that can hold keys. When one of the calls below refuses its input, the error names the field and the rule,
    without the value.

    There is no validator on the model or its fields: it would change which member of a ``Union`` pydantic picks. So the
    errors of a model or a ``TypeAdapter`` that has this one inside are those of pydantic.
    """

    # For the other errors, such as an assignment that is refused: this hides the value in the text only.
    model_config = ConfigDict(hide_input_in_errors=True)

    def __init__(self, /, **data: Any) -> None:
        _call(partial(super().__init__, **data))

    # With this mark, which BaseModel.__init__ has too, pydantic does not call __init__ for a model inside another one.
    __init__.__pydantic_base_init__ = True  # type: ignore[attr-defined]

    @classmethod
    def model_validate(cls, obj: Any, **options: Any) -> Self:
        return _call(partial(super().model_validate, obj, **options))

    @classmethod
    def model_validate_json(cls, json_data: "str | bytes | bytearray", **options: Any) -> Self:
        return _call(partial(super().model_validate_json, json_data, **options), "json")

    @classmethod
    def model_validate_strings(cls, obj: Any, **options: Any) -> Self:
        return _call(partial(super().model_validate_strings, obj, **options))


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
