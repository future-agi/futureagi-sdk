import uuid
from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator


def _checked_content(content: Union[str, List[Dict[str, Any]]]) -> Union[str, List[Dict[str, Any]]]:
    """Text without the space around it, or content parts as they are."""
    if isinstance(content, str):
        content = content.strip()
    if not content:
        raise ValueError("Message content cannot be empty.")
    return content


# Base class for all messages
class MessageBase(BaseModel):
    # Preserve provider fields such as tool_call_id when parsing saved messages.
    model_config = ConfigDict(extra="allow")

    role: str
    content: Union[str, List[Dict[str, Any]]]


# UserMessage class with variable handling
class UserMessage(MessageBase):
    role: str = "user"
    content: Union[str, List[Dict[str, Any]]]
    variable_names: Optional[List[str]] = []

    @field_validator("content")
    def validate_content(
        cls, v: Union[str, List[Dict[str, Any]]]
    ) -> Union[str, List[Dict[str, Any]]]:
        """Validate user message content."""
        return _checked_content(v)

    def model_post_init(self, __context: Any) -> None:
        """Initialize variable names by inferring them from the content if not already set."""
        if self.variable_names == []:
            # Extract variable names from content by looking for {{name}} patterns
            content = self.content
            if not isinstance(content, str):
                content = "\n".join(str(part.get("text") or "") for part in content)
            var_names = []
            parts = content.split("{{")
            for part in parts[1:]:  # Skip first part before any {{
                if "}}" in part:
                    var_name = part.split("}}")[0].strip()
                    var_names.append(var_name)
            self.variable_names = var_names


# SystemMessage class
class SystemMessage(MessageBase):
    role: str = "system"
    content: Union[str, List[Dict[str, Any]]]

    @field_validator("content")
    def validate_content(
        cls, v: Union[str, List[Dict[str, Any]]]
    ) -> Union[str, List[Dict[str, Any]]]:
        """Validate system message content."""
        return _checked_content(v)


# AssistantMessage class
class AssistantMessage(MessageBase):
    role: str = "assistant"
    content: Union[str, List[Dict[str, Any]]]

    @field_validator("content")
    def validate_content(
        cls, v: Union[str, List[Dict[str, Any]]]
    ) -> Union[str, List[Dict[str, Any]]]:
        """Validate assistant message content."""
        return _checked_content(v)


class ModelConfig(BaseModel):
    model_name: str = "gpt-4o-mini"
    temperature: Optional[float] = Field(default=0.7, ge=0, le=2)
    frequency_penalty: Optional[float] = Field(default=0, ge=-2, le=2)
    presence_penalty: Optional[float] = Field(default=0, ge=-2, le=2)
    max_tokens: Optional[int] = Field(default=1000, gt=0)
    top_p: Optional[float] = Field(default=1.0, ge=0, le=1)
    response_format: Optional[Union[dict, str]] = None
    tool_choice: Optional[Union[str, dict]] = None
    tools: Optional[List[dict]] = None

    model_config = ConfigDict(frozen=True)


class PromptTemplate(BaseModel):
    id: Optional[uuid.UUID] = None
    name: Optional[str] = None
    messages: Optional[List[Union[MessageBase, Dict[str, Any]]]] = []
    model_configuration: Optional[ModelConfig] = ModelConfig()
    variable_names: Optional[Dict[str, List[str]]] = {}
    description: Optional[str] = None
    version: Optional[str] = None
    is_default: bool = True
    evaluation_configs: Optional[List[Dict]] = None
    status: Optional[str] = None
    error_message: Optional[str] = None
    # Arbitrary metadata such as deployment labels
    metadata: Optional[Any] = None
    placeholders: Optional[Union[Dict[str, List[Dict[str, Any]]], List[str]]] = {}
    # Whether the server answered with an uncommitted version.
    _is_draft: bool = PrivateAttr(default=False)

    @field_validator("name")
    def validate_name(cls, v: Optional[str]) -> Optional[str]:
        """Ensure name is valid."""
        if v is None:
            return v
        if not v.strip():
            raise ValueError("Prompt name cannot be empty.")
        if len(v) > 255:
            raise ValueError("Prompt name is too long (max 255 characters).")
        return v.strip()

    @field_validator("model_configuration", mode="before")
    def validate_model_configuration(cls, v):
        """Ensure model_configuration is provided as a ModelConfig instance, not a raw dict."""
        if v is None:
            # Allow None – will be validated elsewhere if required
            return v
        if isinstance(v, dict):
            raise TypeError(
                "model_configuration must be an instance of ModelConfig. "
                "Please construct a ModelConfig() object instead of passing a raw dict."
            )
        if not isinstance(v, ModelConfig):
            raise TypeError("model_configuration must be a ModelConfig instance. please import ModelConfig from fi.prompt.types")
        # Require an explicit model_name; prevent accidental reliance on defaults
        if not v.model_name:
            raise ValueError("model_configuration.model_name must be provided.")
        return v

    @field_validator("placeholders", mode="before")
    def validate_placeholders(cls, v):
        """Handle list of strings from API and convert to dict."""
        if isinstance(v, list):
            return {name: [] for name in v}
        return v or {}

    @field_validator("metadata", mode="before")
    def validate_metadata(cls, v):
        """Handle metadata potentially being a list with a single dict."""
        if isinstance(v, list) and len(v) == 1 and isinstance(v[0], dict):
            return v[0]
        return v or {}

    def model_post_init(self, __context: Any) -> None:
        """Initialize variable names by inferring them from the content if not already set."""
        if self.variable_names == {}:
            # extract variable names from messages
            for message in self.messages or []:
                if isinstance(message, UserMessage):
                    for var_name in message.variable_names:
                        if var_name not in self.variable_names:
                            self.variable_names[var_name] = []
