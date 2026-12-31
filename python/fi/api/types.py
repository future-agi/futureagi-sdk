from enum import Enum
from typing import Any, Dict, Optional, Tuple, Union

from pydantic import BaseModel, ConfigDict, Field


# Seconds for the connection and the answer, a ``(connect, read)`` pair, or ``None`` for no limit.
Timeout = Union[float, Tuple[float, float], None]


class HttpMethod(Enum):
    GET = "GET"
    POST = "POST"
    PUT = "PUT"
    DELETE = "DELETE"
    PATCH = "PATCH"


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
    # Whether a GET waits and is sent again after HTTP 429. A write never is.
    wait_on_rate_limit: bool = True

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
    VERTEX_AI = "vertex_ai"
    PALM = "palm"
    REPLICATE = "replicate"
    COHERE_CHAT = "cohere_chat"
    NLP_CLOUD = "nlp_cloud"
    OPENROUTER = "openrouter"
    ALEPH_ALPHA = "aleph_alpha"
    AI21 = "ai21"
    ELEVENLABS = "elevenlabs"
    DEEPGRAM = "deepgram"
    INWORLD = "inworld"
    RIME = "rime"
    NEUPHONIC = "neuphonic"
    HUME = "hume"
    CARTESIA = "cartesia"
    LMNT = "lmnt"
    TYPESAFE = "typesafe"


class ApiKey(BaseModel):
    provider: Optional[ModelProvider] = None
    key: Optional[str] = Field(default=None, repr=False)
