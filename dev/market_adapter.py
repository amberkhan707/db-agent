"""Optional local compatibility check using the sibling project's original factory.

Run from db-agent with PYTHONPATH=../market-agent/src python -m dev.market_adapter.
The production package never imports market_agent. No provider call or sibling .env.
"""
from market_agent.config import Settings as MarketSettings
from market_agent.llm_factory import build_llm_client

from backend.llm.client import LLMClient
from backend.settings import load_settings


def build_local_client() -> LLMClient:
    profile = load_settings().llm.planner
    return build_llm_client(MarketSettings(
        _env_file=None, llm_provider=profile.provider, llm_model=profile.model,
        llm_base_url=profile.base_url, llm_temperature=profile.temperature,
        llm_max_tokens=profile.max_output_tokens, llm_sdk_retries=0,
        llm_timeout_s=profile.timeout_seconds, llm_api_key="offline-construction-only",
        llm_extra_body=None, llm_top_p=None,
    ))


if __name__ == "__main__":
    print("Offline factory check", build_local_client().model_name)
