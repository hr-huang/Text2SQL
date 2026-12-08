"""OpenAI-compatible calls with per-task accounting and bounded retries."""

from functools import lru_cache
import json
import os
from pathlib import Path
from time import monotonic, sleep
from typing import Any

from dotenv import load_dotenv
import httpx
from openai import APIConnectionError, APIStatusError, OpenAI

from app.core.errors import ServiceError
from app.core.run_scope import current_scope, time_left

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

PROVIDER_BLOCKS = {
    401: ("MODEL_AUTH_FAILED", "模型服务拒绝了当前凭据。"),
    402: ("MODEL_BALANCE_EXHAUSTED", "模型服务额度不足。"),
    403: ("MODEL_AUTH_FAILED", "当前凭据没有模型访问权限。"),
}


@lru_cache(maxsize=8)
def _client(api_key: str, base_url: str | None, proxy: str) -> OpenAI:
    http_client = httpx.Client(proxy=proxy, timeout=120.0) if proxy else None
    return OpenAI(api_key=api_key, base_url=base_url, max_retries=0, http_client=http_client)


class LLMService:
    def __init__(self, preset: str | None = None):
        preset = (preset or os.getenv("LLM_PRESET", "deepseek_v4_flash")).upper()
        api_key = os.getenv(f"{preset}_KEY", os.getenv("LLM_API_KEY", "")).strip()
        base_url = os.getenv(f"{preset}_URL", os.getenv("LLM_BASE_URL"))
        self.model = os.getenv(f"{preset}_MODEL", os.getenv("LLM_MODEL", "deepseek-v4-flash"))
        if not api_key or api_key in {"sk-xxx", "your_api_key_here"} or api_key.startswith("sk-your_"):
            raise ServiceError("MODEL_NOT_CONFIGURED", "请先在项目 .env 中配置模型 API Key。")
        proxy = os.getenv(f"{preset}_PROXY", os.getenv("LLM_PROXY", "")).strip()
        self.client = _client(api_key, base_url, proxy)

        self.extra_body = {}
        if "deepseek" in self.model.lower():
            thinking = os.getenv("LLM_THINKING", "disabled")
            if thinking in {"enabled", "disabled"}:
                self.extra_body["thinking"] = {"type": thinking}
            if thinking == "enabled":
                self.extra_body["reasoning_effort"] = os.getenv("LLM_REASONING_EFFORT", "medium")

    def _completion(self, system_prompt: str, user_prompt: str, **options):
        kwargs = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0,
            **options,
        }
        if self.extra_body:
            kwargs["extra_body"] = self.extra_body

        scope = current_scope()
        for attempt in range(2):
            timeout = time_left(float(os.getenv("TEXT2SQL_MODEL_TIMEOUT", "90")))
            if scope:
                scope.reserve_model(self.model, len(system_prompt) + len(user_prompt))
            start = monotonic()
            error = None
            usage = None
            retry = False
            try:
                response = self.client.chat.completions.create(timeout=timeout, **kwargs)
                usage = response.usage
                time_left(timeout)
                return response.choices[0].message
            except (APIConnectionError, APIStatusError) as exc:
                status = getattr(exc, "status_code", 0) or 0
                if status in PROVIDER_BLOCKS:
                    error, message = PROVIDER_BLOCKS[status]
                    raise ServiceError(error, message) from None
                retry = isinstance(exc, APIConnectionError) or status in (408, 429) or status >= 500
                error = "MODEL_UNAVAILABLE" if retry else "MODEL_REQUEST_FAILED"
            except Exception as exc:
                error = getattr(exc, "code", type(exc).__name__)
                raise
            finally:
                if scope:
                    input_tokens = (usage.prompt_tokens or 0) if usage else 0
                    output_tokens = (usage.completion_tokens or 0) if usage else 0
                    scope.input_tokens += input_tokens
                    scope.output_tokens += output_tokens
                    scope.emit("llm_finished", model=self.model,
                               duration_ms=round((monotonic() - start) * 1000, 2),
                               input_tokens=input_tokens, output_tokens=output_tokens,
                               error_type=error)
            if attempt or not retry:
                raise ServiceError(error, "模型请求失败，请检查配置或稍后重试。")
            sleep(time_left(0.25))

    def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        message = self._completion(
            system_prompt, user_prompt, response_format={"type": "json_object"},
        )
        return self._loads_json(message.content)

    def generate_with_tools(
        self,
        system_prompt: str,
        user_prompt: str,
        tools: list[dict],
        tool_choice: str = "auto",
    ) -> dict[str, Any]:
        message = self._completion(system_prompt, user_prompt, tools=tools, tool_choice=tool_choice)
        if message.tool_calls:
            tool = message.tool_calls[0].function
            return {"tool_name": tool.name, "arguments": self._loads_json(tool.arguments)}
        return {"tool_name": None, "content": message.content or ""}

    @staticmethod
    def _loads_json(raw: str | None) -> dict[str, Any]:
        try:
            parsed = json.loads(raw or "")
        except (TypeError, ValueError):
            raise ServiceError("INVALID_MODEL_RESPONSE", "模型返回的 JSON 无法解析。") from None
        if not isinstance(parsed, dict):
            raise ServiceError("INVALID_MODEL_RESPONSE", "模型需要返回 JSON 对象。")
        return parsed
