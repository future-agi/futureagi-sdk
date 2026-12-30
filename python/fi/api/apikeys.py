from typing import Iterator, List, Optional, Tuple, Union

from requests import Response

from fi.api.auth import APIKeyAuth, ResponseHandler
from fi.utils._user_agent import handwritten_user_agent
from fi.api.types import ApiKey, HttpMethod, ModelProvider, RequestConfig
from fi.utils.routes import Routes


# The largest page the server gives; it holds one key for every provider.
_PAGE_SIZE = 100

# The server stores each of these providers under one name.
_SERVER_NAMES = {
    ModelProvider.GOOGLE: ModelProvider.GEMINI,
    ModelProvider.VERTEX_AI_TEXT: ModelProvider.VERTEX_AI,
    ModelProvider.VERTEX_AI_CHAT: ModelProvider.VERTEX_AI,
    ModelProvider.VERTEX_AI_CODE_TEXT: ModelProvider.VERTEX_AI,
}


def _canonical_provider(provider: ModelProvider) -> ModelProvider:
    return _SERVER_NAMES.get(provider, provider)


def _stored_provider(name: Optional[str]) -> Optional[ModelProvider]:
    """The provider of a stored key. A name newer than this SDK is still a ``ModelProvider`` with that value, but not
    a member of the enum, so ``ApiKey(provider=...)`` keeps refusing names the SDK does not know."""
    if name is None:
        return None
    try:
        return ModelProvider(name)
    except ValueError:
        provider = str.__new__(ModelProvider, name)
        provider._name_ = name.upper()
        provider._value_ = name
        return provider


class ProviderAPIKeyResponseHandler(ResponseHandler[ApiKey, None]):
    """Handles responses for API key operations"""

    @classmethod
    def _parse_success(cls, response: Response) -> Union[ApiKey, List[ApiKey]]:
        data = response.json()
        method = response.request.method
        if method == HttpMethod.POST.value:
            return {
                "success": True,
            }
        elif method == HttpMethod.GET.value:
            data = data["results"]
            result = []
            for api_key in data:
                result.append(ApiKey(**{**api_key, "provider": _stored_provider(api_key.get("provider"))}))
            return result
        else:
            return data

    @classmethod
    def _handle_error(cls, response: Response) -> None:
        if response.status_code >= 400:
            response.raise_for_status()


class _ProviderAPIKeyPageHandler(ProviderAPIKeyResponseHandler):
    """One page of stored keys, and whether another page follows."""

    @classmethod
    def _parse_success(cls, response: Response) -> Tuple[List[ApiKey], bool]:
        return super()._parse_success(response), bool(response.json().get("next"))


class ProviderAPIKeyClient(APIKeyAuth):
    """Client for API key operations

    This client can be used in two ways:
    1. As class methods for simple one-off operations:
        ProviderAPIKeyClient.set_api_key(api_key)

    2. As an instance for chained operations:
        client = ProviderAPIKeyClient(api_key)
        client.set().get()

    The server never returns a stored key: the results carry the provider, and ``key`` is ``None``.
    """

    def __init__(
        self,
        api_key: ApiKey,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
        **kwargs,
    ):
        """
        Initialize the ProviderAPIKeyClient

        Args:
            fi_api_key (str): The API key for the organization
            fi_secret_key (str): The secret key for the organization
            fi_base_url (str): The base URL for the organization
            api_key (ApiKey): The API key to set

        Returns:
            ProviderAPIKeyClient: The initialized client
        """
        kwargs.setdefault("user_agent", handwritten_user_agent())
        super().__init__(fi_api_key, fi_secret_key, fi_base_url, **kwargs)
        self.api_key = api_key

    # Instance methods for chaining
    def set(self) -> "ProviderAPIKeyClient":
        """Create a new API key and return self for chaining"""
        if self.api_key.key is None:
            raise ValueError("API key is required")
        if self.api_key.provider is None:
            raise ValueError("Provider is required")
        response = self._set_api_key(self.api_key)  # noqa: F841
        return self

    def get(self) -> Optional[ApiKey]:
        """The stored key of this client's provider, or ``None`` when none is stored"""
        response = self._get_api_key(self.api_key.provider)
        if response is not None:
            self.api_key = response
        return response

    # Protected internal methods
    def _set_api_key(self, api_key: ApiKey) -> ApiKey:
        """Internal method for setting API key"""
        response = self.request(
            config=RequestConfig(
                method=HttpMethod.POST,
                url=self._base_url + "/" + Routes.model_hub_api_keys.value,
                json={
                    "provider": _canonical_provider(api_key.provider).value,
                    "key": api_key.key,
                },
            ),
            response_handler=ProviderAPIKeyResponseHandler,
        )
        return response

    def _get_api_key(self, provider: ModelProvider) -> Optional[ApiKey]:
        """Internal method to get API key by provider"""
        canonical = _canonical_provider(provider)
        for api_key in self._stored_api_keys():
            if api_key.provider is not None and _canonical_provider(api_key.provider) == canonical:
                return api_key
        return None

    def _stored_api_keys(self) -> Iterator[ApiKey]:
        """Each stored key, from every page the server has."""
        page, more = 1, True
        while more:
            api_keys, more = self.request(
                config=RequestConfig(
                    method=HttpMethod.GET,
                    url=self._base_url + "/" + Routes.model_hub_api_keys.value,
                    params={"page": page, "limit": _PAGE_SIZE},
                ),
                response_handler=_ProviderAPIKeyPageHandler,
            )
            yield from api_keys
            page += 1

    # Class methods for simple operations
    @classmethod
    def _get_instance(cls, api_key: ApiKey, **kwargs) -> "ProviderAPIKeyClient":
        """Create a new ProviderAPIKeyClient instance"""
        instance = cls(api_key, **kwargs) if isinstance(cls, type) else cls
        instance.api_key = api_key
        return instance

    @classmethod
    def set_api_key(cls, api_key: ApiKey, **kwargs) -> "ProviderAPIKeyClient":
        """Store one API key and return the client that stored it"""
        instance = cls._get_instance(api_key, **kwargs)
        return instance.set()

    @classmethod
    def get_api_key(cls, provider: ModelProvider, **kwargs) -> Optional[ApiKey]:
        """Class method for simple API key retrieval"""
        api_key = ApiKey(provider=provider)
        instance = cls._get_instance(api_key, **kwargs)
        return instance.get()

    @classmethod
    def list_api_keys(cls, **kwargs) -> List[ApiKey]:
        """List all API keys for the organization"""
        instance = cls._get_instance(ApiKey(), **kwargs)
        return list(instance._stored_api_keys())
