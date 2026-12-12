"""LLM router with Groq primary models, Gemini fallback, tenacity retries, and structlog metrics."""

import asyncio
import time
from typing import Any, Literal

import httpx
import structlog
from langchain_core.messages import BaseMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_groq import ChatGroq
from pydantic import BaseModel
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from app.core.config import Settings, get_settings

logger = structlog.get_logger(__name__)

GROQ_PRIMARY_MODEL = "llama-3.3-70b-versatile"
GROQ_FAST_MODEL = "llama-3.1-8b-instant"
GEMINI_FALLBACK_MODEL = "gemini-2.5-flash"

LLMRole = Literal[
    "supervisor",
    "diagnostics",
    "research",
    "reporter",
    "input_guard",
    "summarizer",
]

ROLE_MODEL_MAP: dict[LLMRole, str] = {
    "supervisor": GROQ_PRIMARY_MODEL,
    "diagnostics": GROQ_PRIMARY_MODEL,
    "research": GROQ_PRIMARY_MODEL,
    "reporter": GROQ_PRIMARY_MODEL,
    "input_guard": GROQ_FAST_MODEL,
    "summarizer": GROQ_FAST_MODEL,
}


def is_transient_llm_error(exc: BaseException) -> bool:
    """Return True for HTTP 429, timeout, or connection errors eligible for retry/fallback."""
    if isinstance(
        exc,
        (
            TimeoutError,
            asyncio.TimeoutError,
            ConnectionError,
            httpx.TimeoutException,
            httpx.ConnectError,
            httpx.NetworkError,
        ),
    ):
        return True

    status_code = getattr(exc, "status_code", None)
    if status_code == 429:
        return True

    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "status_code", None) == 429:
        return True

    exc_name = type(exc).__name__.lower()
    if any(token in exc_name for token in ("ratelimit", "timeout", "apiconnection")):
        return True

    msg = str(exc).lower()
    return "429" in msg or "rate limit" in msg or "timed out" in msg or "connection error" in msg


def extract_token_usage(response: Any) -> dict[str, int]:
    """Extract normalized token usage counters from LangChain message or metadata."""
    usage = getattr(response, "usage_metadata", None)
    if isinstance(usage, dict):
        return {
            "input_tokens": int(usage.get("input_tokens", 0)),
            "output_tokens": int(usage.get("output_tokens", 0)),
            "total_tokens": int(usage.get("total_tokens", 0)),
        }

    resp_meta = getattr(response, "response_metadata", None)
    if isinstance(resp_meta, dict):
        token_usage = resp_meta.get("token_usage") or resp_meta.get("usage_metadata") or {}
        if isinstance(token_usage, dict):
            prompt_t = int(token_usage.get("prompt_tokens", token_usage.get("input_tokens", 0)))
            comp_t = int(token_usage.get("completion_tokens", token_usage.get("output_tokens", 0)))
            total_t = int(token_usage.get("total_tokens", prompt_t + comp_t))
            return {
                "input_tokens": prompt_t,
                "output_tokens": comp_t,
                "total_tokens": total_t,
            }

    return {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}


class LLMRouter:
    """Routes LLM calls to Groq primary models with tenacity retries and Gemini fallback."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        primary_overrides: dict[str, Any] | None = None,
        fallback_override: Any | None = None,
        max_attempts: int = 3,
        retry_min_wait: float = 0.25,
        retry_max_wait: float = 4.0,
    ) -> None:
        self.settings = settings or get_settings()
        self._primary_overrides = primary_overrides or {}
        self._fallback_override = fallback_override
        self._primary_cache: dict[str, Any] = {}
        self._fallback_model: Any | None = None
        self.max_attempts = max_attempts
        self.retry_min_wait = retry_min_wait
        self.retry_max_wait = retry_max_wait

    def get_primary_model(self, role: LLMRole) -> Any:
        """Return primary Groq model instance (or injected test override) for the given role."""
        if role in self._primary_overrides:
            return self._primary_overrides[role]

        model_name = ROLE_MODEL_MAP[role]
        if model_name in self._primary_overrides:
            return self._primary_overrides[model_name]

        if model_name not in self._primary_cache:
            self._primary_cache[model_name] = ChatGroq(
                model=model_name,
                api_key=self.settings.groq_api_key,
                temperature=0.0,
                timeout=30.0,
                max_retries=0,
            )
        return self._primary_cache[model_name]

    def get_fallback_model(self) -> Any | None:
        """Return Gemini 2.5 Flash fallback model (or None if unconfigured)."""
        if self._fallback_override is not None:
            return self._fallback_override
        if not self.settings.gemini_api_key:
            return None
        if self._fallback_model is None:
            self._fallback_model = ChatGoogleGenerativeAI(
                model=GEMINI_FALLBACK_MODEL,
                google_api_key=self.settings.gemini_api_key,
                temperature=0.0,
                timeout=30.0,
                max_retries=0,
            )
        return self._fallback_model

    def _prepare_runnable(
        self,
        model: Any,
        *,
        structured_schema: type[BaseModel] | None = None,
        tools: list[Any] | None = None,
    ) -> Any:
        runnable = model
        if tools:
            runnable = runnable.bind_tools(tools)
        if structured_schema is not None:
            runnable = runnable.with_structured_output(structured_schema)
        return runnable

    async def _invoke_with_retry(self, runnable: Any, messages: list[BaseMessage]) -> Any:
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(self.max_attempts),
            wait=wait_exponential(
                multiplier=self.retry_min_wait,
                min=self.retry_min_wait,
                max=self.retry_max_wait,
            ),
            retry=retry_if_exception(is_transient_llm_error),
            reraise=True,
        ):
            with attempt:
                return await runnable.ainvoke(messages)
        raise RuntimeError("Retry loop exited unexpectedly.")

    async def ainvoke(
        self,
        role: LLMRole,
        messages: list[BaseMessage],
        *,
        structured_schema: type[BaseModel] | None = None,
        tools: list[Any] | None = None,
        task_id: str | None = None,
        node: str | None = None,
    ) -> Any:
        """Invoke primary LLM with exponential backoff; fall back to Gemini on transient error."""
        primary = self.get_primary_model(role)
        primary_runnable = self._prepare_runnable(
            primary,
            structured_schema=structured_schema,
            tools=tools,
        )
        model_name = ROLE_MODEL_MAP[role]
        started = time.perf_counter()

        try:
            result = await self._invoke_with_retry(primary_runnable, messages)
            latency_ms = round((time.perf_counter() - started) * 1000, 2)
            logger.info(
                "llm_call_completed",
                task_id=task_id,
                node=node or role,
                provider="groq",
                model=model_name,
                latency_ms=latency_ms,
                token_usage=extract_token_usage(result),
            )
            return result
        except Exception as exc:
            if not is_transient_llm_error(exc):
                raise

            fallback = self.get_fallback_model()
            if fallback is None:
                logger.error(
                    "llm_primary_failed_no_fallback",
                    task_id=task_id,
                    node=node or role,
                    model=model_name,
                    error=str(exc),
                )
                raise

            logger.warning(
                "llm_falling_back_to_gemini",
                task_id=task_id,
                node=node or role,
                primary_model=model_name,
                fallback_model=GEMINI_FALLBACK_MODEL,
                error=str(exc),
            )
            fallback_runnable = self._prepare_runnable(
                fallback,
                structured_schema=structured_schema,
                tools=tools,
            )
            fb_started = time.perf_counter()
            result = await self._invoke_with_retry(fallback_runnable, messages)
            latency_ms = round((time.perf_counter() - fb_started) * 1000, 2)
            logger.info(
                "llm_call_completed",
                task_id=task_id,
                node=node or role,
                provider="gemini",
                model=GEMINI_FALLBACK_MODEL,
                latency_ms=latency_ms,
                token_usage=extract_token_usage(result),
            )
            return result
