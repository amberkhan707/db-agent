"""Standalone extraction of market-agent's LangChain provider factory and adapter."""
from __future__ import annotations

from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import SecretStr

from backend.llm.client import LLMReply
from backend.settings import ConfigurationError, LLMProfile, StrictModel
from backend.util.recall import Reference


def normalize_base_url(url: str) -> str:
    return url.strip().rstrip("/").removesuffix("/chat/completions").rstrip("/")


def build_chat_model(settings: LLMProfile, api_key: SecretStr | None, *,
                     schema: type[StrictModel] = Reference) -> BaseChatModel:
    settings = LLMProfile.model_validate(settings)
    options = {}
    if settings.provider == "local":
        # Never pass an IFM key to the local OpenAI-compatible endpoint.
        api_key = SecretStr("local")
        options["model_kwargs"] = {"response_format": {
            "type": "json_schema",
            "json_schema": {"name": schema.__name__.lower(), "strict": True, "schema": schema.model_json_schema()},
        }}
    if not isinstance(api_key, SecretStr) or not api_key.get_secret_value().strip():
        raise ConfigurationError("Missing LLM API key")
    return init_chat_model(
        settings.model, model_provider="openai", **options,
        base_url=normalize_base_url(settings.base_url), api_key=api_key.get_secret_value(),
        timeout=settings.timeout_seconds, max_retries=0, temperature=settings.temperature,
        max_tokens=settings.max_output_tokens,
    )


class LangChainClient:
    def __init__(self, model: BaseChatModel, model_name: str) -> None:
        self._model = model
        self.model_name = model_name

    def complete(self, system: str, user: str) -> LLMReply:
        message = self._model.invoke([SystemMessage(content=system), HumanMessage(content=user)])
        content = message.content
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict) and block.get("type") == "text":
                    parts.append(block.get("text", ""))
            content = "".join(parts)
        usage = message.usage_metadata or {}
        return LLMReply(content, usage.get("input_tokens"), usage.get("output_tokens"),
                        message.response_metadata.get("finish_reason"))


def build_llm_client(settings: LLMProfile, api_key: SecretStr | None = None, *,
                     schema: type[StrictModel] = Reference) -> LangChainClient:
    return LangChainClient(build_chat_model(settings, api_key, schema=schema),
                           model_name=f"{settings.provider}:{settings.model}")
