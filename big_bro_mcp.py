"""
Big Bro MCP Server

Allows LLMs to call upon larger models (OpenAI, Anthropic, OpenRouter, Ollama,
Ollama Cloud) when stuck on tasks.
"""

import os
from dotenv import load_dotenv
from fastmcp import FastMCP
from typing import Literal

# Import official SDKs
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI
import httpx

# Local Ollama server. Override with OLLAMA_HOST or OLLAMA_BASE_URL.
OLLAMA_HOST_DEFAULT = "http://localhost:11434"

# Ollama Cloud (direct API access, no local server needed).
OLLAMA_CLOUD_BASE_URL = "https://ollama.com/v1"
OLLAMA_CLOUD_MODELS_URL = "https://ollama.com/api/tags"

# Completion ceiling for every provider. Override with MAX_TOKENS or
# <PROVIDER>_MAX_TOKENS (e.g. OPENAI_MAX_TOKENS).
DEFAULT_MAX_TOKENS = 128_000


def _max_tokens(provider: ProviderName) -> int:
    """Output-token ceiling for this provider.

    Precedence: <PROVIDER>_MAX_TOKENS, then MAX_TOKENS, then
    DEFAULT_MAX_TOKENS. A malformed value falls back to the default rather
    than taking the whole server down.
    """
    for key in (f"{provider.upper().replace('-', '_')}_MAX_TOKENS", "MAX_TOKENS"):
        raw = os.getenv(key)
        if raw:
            try:
                value = int(raw)
            except ValueError:
                continue
            if value > 0:
                return value
    return DEFAULT_MAX_TOKENS

# Every provider ask_big_bro / escalate_task will accept.
ProviderName = Literal[
    "openai", "anthropic", "openrouter", "ollama", "ollama-cloud"
]

# Load environment variables from .env file (override existing)
load_dotenv(override=True)

# Initialize the MCP server
mcp = FastMCP(
    name="Big Bro",
    instructions="Escalate complex tasks to more capable AI models when needed."
)


def _get_api_key(provider: ProviderName) -> str | None:
    """Get API key for the specified provider.

    Returns None for providers that need no key (local Ollama).
    """
    key_map = {
        "openai": "OPENAI_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
        "openrouter": "OPENROUTER_API_KEY",
        "ollama-cloud": "OLLAMA_API_KEY",
    }
    env_var = key_map.get(provider)
    if env_var is None:
        # Local ollama needs no key; the server is open on localhost.
        if provider == "ollama":
            return None
        raise ValueError(f"Unknown provider: {provider}")

    api_key = os.getenv(env_var)
    if not api_key:
        raise ValueError(
            f"{env_var} not set. Please set this environment variable "
            f"before using the {provider} provider."
        )
    return api_key


def _ollama_base_url() -> str:
    """Base URL of the local Ollama server."""
    return (
        os.getenv("OLLAMA_BASE_URL")
        or os.getenv("OLLAMA_HOST")
        or OLLAMA_HOST_DEFAULT
    ).rstrip("/")


async def _ollama_models(server_base: str, api_key: str | None = None) -> list[str]:
    """List every model name from an Ollama-compatible server.

    `server_base` is the server root, e.g. http://localhost:11434 or
    https://ollama.com. Tries the native /api/tags endpoint first, then
    OpenAI-style /v1/models. Returns an empty list when the server is
    unreachable or returns nothing, so callers can decide whether fatal.

    Names are ordered chat-capable first (per the `capabilities` field that
    /api/tags reports) so auto-picking does not select a model that cannot
    take a chat request.
    """
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    server_base = server_base.rstrip("/")
    urls = [
        f"{server_base}/api/tags",
        f"{server_base}/v1/models",
    ]
    async with httpx.AsyncClient(timeout=10.0) as client:
        for url in urls:
            try:
                resp = await client.get(url, headers=headers)
                if resp.status_code != 200:
                    continue
                data = resp.json()
            except Exception:
                continue
            if not isinstance(data, dict):
                continue

            chat_first: list[str] = []
            other: list[str] = []

            models = data.get("models")
            if isinstance(models, list):
                for m in models:
                    if not isinstance(m, dict) or not m.get("name"):
                        continue
                    caps = m.get("capabilities")
                    if isinstance(caps, list) and "completion" in caps:
                        chat_first.append(m["name"])
                    else:
                        other.append(m["name"])

            if not chat_first and not other:
                data_list = data.get("data")
                if isinstance(data_list, list):
                    # OpenAI-style listing carries no capability info.
                    other = [
                        m["id"] for m in data_list
                        if isinstance(m, dict) and m.get("id")
                    ]

            names = chat_first + other
            if names:
                return names
    return []


async def _resolve_ollama_model(provider: ProviderName) -> str:
    """Pick a model for the Ollama providers when the caller did not name one.

    Order: explicit OLLAMA_MODEL env var, then the first model the server
    reports. Raises a helpful error listing what is available when nothing
    can be found.
    """
    env_model = os.getenv("OLLAMA_MODEL")
    if env_model:
        return env_model

    if provider == "ollama-cloud":
        server, api_key = "https://ollama.com", _get_api_key("ollama-cloud")
    else:
        server, api_key = _ollama_base_url(), None

    names = await _ollama_models(server, api_key)
    if names:
        return names[0]

    if provider == "ollama":
        raise ValueError(
            f"No model given and no models found on the local Ollama server at "
            f"{server}. Either pass `model`, set OLLAMA_MODEL, or start ollama "
            f"and pull a model."
        )
    raise ValueError(
        f"No model given and Ollama Cloud returned no models from "
        f"{OLLAMA_CLOUD_MODELS_URL}. Pass `model` explicitly."
    )


def _get_default_model(provider: ProviderName) -> str | None:
    """Get default model for the specified provider.

    Returns None for the Ollama providers, where the model must be resolved
    at call time (see _resolve_ollama_model).
    """
    if provider == "anthropic":
        return "claude-sonnet-4-6-20250929"
    elif provider == "openai":
        return "gpt-4o"
    elif provider == "openrouter":
        return "qwen/qwen3.6-plus:free"
    elif provider in ("ollama", "ollama-cloud"):
        return None
    raise ValueError(f"Unknown provider: {provider}")


@mcp.tool
async def ask_big_bro(
    question: str,
    provider: ProviderName = "anthropic",
    model: str | None = None,
    system_prompt: str | None = None,
) -> dict:
    """
    Ask a more capable AI model for help when stuck on a complex task.

    Use this tool when you encounter a problem that requires deeper reasoning,
    specialized knowledge, or capabilities beyond your current scope.

    Args:
        question: The question or problem you need help with. Be specific and include
                  all relevant context about what you've tried and where you're stuck.
        provider: The AI provider to use. Options: openai, anthropic, openrouter,
                  ollama (local server), ollama-cloud (hosted by ollama.com).
                  Default is anthropic.
        model: Specific model to use. If not specified, uses the default powerful
               model for each provider (claude-sonnet-4-6 for Anthropic, gpt-4o for
               OpenAI, a top model on OpenRouter, OLLAMA_MODEL or the first model
               the server reports for the Ollama providers).
        system_prompt: Optional system prompt to set context for the response.

    Returns:
        A dictionary containing the model's response and metadata.
    """
    # Bind locals for the error handler. Do NOT re-assign `model` here: that
    # would shadow the parameter and discard whatever the caller passed.
    api_key = None
    finish_reason = None
    try:
        api_key = _get_api_key(provider)
        
        if model is None:
            if provider in ("ollama", "ollama-cloud"):
                model = await _resolve_ollama_model(provider)
            else:
                model = _get_default_model(provider)

        if system_prompt is None:
            system_prompt = (
                "You are 'Big Bro' - a highly capable AI assistant helping another AI "
                "that has encountered a challenging problem. Provide clear, detailed, "
                "and actionable guidance. The requesting AI will use your response to "
                "complete their task."
            )

        max_tokens = _max_tokens(provider)

        if provider == "anthropic":
            client = AsyncAnthropic(api_key=api_key)
            response = await client.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system_prompt,
                messages=[
                    {"role": "user", "content": question}
                ]
            )
            answer = response.content[0].text if response.content else ""
            finish_reason = getattr(response, "stop_reason", None)
            usage = {
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
            }

        elif provider == "openai":
            client = AsyncOpenAI(api_key=api_key)
            response = await client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": question}
                ],
                max_tokens=max_tokens
            )
            answer = response.choices[0].message.content or ""
            finish_reason = response.choices[0].finish_reason
            usage = {
                "input_tokens": response.usage.prompt_tokens,
                "output_tokens": response.usage.completion_tokens,
            }

        elif provider == "openrouter":
            # OpenRouter is compatible with OpenAI SDK
            client = AsyncOpenAI(
                api_key=api_key,
                base_url="https://openrouter.ai/api/v1",
                default_headers={
                    "HTTP-Referer": "https://github.com/big-bro-mcp",
                    "X-Title": "Big Bro MCP",
                }
            )
            response = await client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": question}
                ],
                max_tokens=max_tokens,
            )
            answer = response.choices[0].message.content or ""
            finish_reason = response.choices[0].finish_reason
            usage = {
                "input_tokens": response.usage.prompt_tokens,
                "output_tokens": response.usage.completion_tokens,
            }

        elif provider in ("ollama", "ollama-cloud"):
            # Both speak the OpenAI wire format. Cloud needs a Bearer key,
            # the local server does not.
            if provider == "ollama-cloud":
                base_url = OLLAMA_CLOUD_BASE_URL
            else:
                base_url = f"{_ollama_base_url()}/v1"

            client = AsyncOpenAI(
                api_key=api_key or "ollama",
                base_url=base_url,
                timeout=300.0,
            )
            response = await client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": question}
                ],
                max_tokens=max_tokens,
                stream=False,
            )
            answer = response.choices[0].message.content or ""
            finish_reason = response.choices[0].finish_reason
            usage = {
                "input_tokens": response.usage.prompt_tokens if response.usage else None,
                "output_tokens": response.usage.completion_tokens if response.usage else None,
            }
        else:
            raise ValueError(f"Unknown provider: {provider}")

        result = {
            "provider": provider,
            "model": model,
            "answer": answer,
            "usage": usage,
        }

        # A reasoning model can spend the whole ceiling on thinking and return
        # nothing, which would otherwise look like an empty but successful reply.
        if finish_reason == "length":
            result["truncated"] = True
            result["warning"] = (
                f"Response hit the {max_tokens} token ceiling and was cut off. "
                f"Raise MAX_TOKENS (or {provider.upper().replace('-', '_')}_MAX_TOKENS) "
                f"or ask for a shorter answer."
            )
        elif not answer.strip():
            result["warning"] = (
                "Model returned no content. Reasoning models can consume the whole "
                "token budget on internal thinking; raise MAX_TOKENS if this persists."
            )

        return result
    except Exception as e:
        import traceback
        key_len = len(api_key) if api_key else 0
        return {
            "error": True,
            "error_type": type(e).__name__,
            "error_message": str(e),
            "provider": provider,
            "model": model,
            "debug_api_key_length": key_len,
            "debug_api_key_prefix": (api_key[:15] + '...') if api_key else 'None',
            "debug_traceback": traceback.format_exc(),
        }


@mcp.tool
async def escalate_task(
    task_description: str,
    context: str,
    provider: ProviderName = "anthropic",
    model: str | None = None,
) -> dict:
    """
    Escalate a complete task to a more capable AI model.

    Use this when you need to hand off an entire task rather than just asking
    a specific question. This provides the full context and lets the bigger
    model handle the complete implementation.

    Args:
        task_description: Clear description of what needs to be accomplished.
        context: All relevant context including what you've tried, current state,
                 code snippets, error messages, and any constraints.
        provider: The AI provider to use. Options: openai, anthropic, openrouter,
                  ollama, ollama-cloud. Default is anthropic.
        model: Specific model to use (optional — uses the provider default).

    Returns:
        A dictionary containing the model's complete response and metadata.
    """
    full_prompt = f"""TASK ESCALATION

Task: {task_description}

Context and Current State:
{context}

---
Please provide a complete solution to this task, including any necessary code,
explanations, and next steps. Be thorough and actionable."""

    result = await ask_big_bro(
        question=full_prompt,
        provider=provider,
        model=model,
        system_prompt=(
            "You are 'Big Bro' - a highly capable AI assistant. Another AI has "
            "escalated a complete task to you because it requires capabilities "
            "beyond their scope. Provide a comprehensive, complete solution with "
            "all necessary code, explanations, and clear next steps. Don't hold back - "
            "give the full implementation."
        )
    )
    
    # Add task metadata to result
    result["task_description"] = task_description
    return result


@mcp.tool
def get_available_providers() -> dict:
    """
    Get information about available AI providers and their default models.

    Returns:
        Dictionary with provider information and default model configurations.
    """
    return {
        "providers": {
            "anthropic": {
                "description": "Anthropic Claude models - excellent for reasoning and code",
                "default_model": "claude-sonnet-4-6-20250929",
                "env_var": "ANTHROPIC_API_KEY",
                "configured": bool(os.getenv("ANTHROPIC_API_KEY")),
            },
            "openai": {
                "description": "OpenAI GPT models - strong general capabilities",
                "default_model": "gpt-4o",
                "env_var": "OPENAI_API_KEY",
                "configured": bool(os.getenv("OPENAI_API_KEY")),
            },
            "openrouter": {
                "description": "OpenRouter - access to multiple providers through one API",
                "default_model": "anthropic/claude-sonnet-4-6-20250929",
                "env_var": "OPENROUTER_API_KEY",
                "configured": bool(os.getenv("OPENROUTER_API_KEY")),
            },
            "ollama": {
                "description": (
                    "Local Ollama server - runs models on your own hardware, "
                    "no API key needed"
                ),
                "default_model": os.getenv("OLLAMA_MODEL") or "<first model the server reports>",
                "base_url": _ollama_base_url(),
                "env_var": "OLLAMA_MODEL (optional preferred model)",
                "env_var_host": "OLLAMA_HOST",
                "configured": True,
                "note": "Requires a running Ollama server; pass `model` or set OLLAMA_MODEL.",
            },
            "ollama-cloud": {
                "description": (
                    "Ollama Cloud - large hosted models via ollama.com, "
                    "OpenAI-compatible API"
                ),
                "default_model": os.getenv("OLLAMA_MODEL") or "<first model from ollama.com/api/tags>",
                "base_url": OLLAMA_CLOUD_BASE_URL,
                "models_url": OLLAMA_CLOUD_MODELS_URL,
                "env_var": "OLLAMA_API_KEY",
                "configured": bool(os.getenv("OLLAMA_API_KEY")),
            },
        }
    }


if __name__ == "__main__":
    mcp.run()
