"""LLM router with two-way Groq/Gemini fallback, tenacity retries, and structlog metrics."""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal

import httpx
import structlog
from langchain_core.messages import BaseMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_groq import ChatGroq
from pydantic import BaseModel
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from app.core.config import Settings, get_settings

logger = structlog.get_logger(__name__)

GROQ_PRIMARY_MODEL = "openai/gpt-oss-120b"
GROQ_FAST_MODEL = "openai/gpt-oss-20b"
GEMINI_FALLBACK_MODEL = "gemini-3.5-flash-lite"
MAX_RATE_LIMIT_WAIT = 20.0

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


def is_invalid_tool_call(exc: BaseException) -> bool:
    """Groq's 400 for a tool name the model invented."""
    msg = str(exc).lower()
    return "tool_use_failed" in msg or "tool call validation failed" in msg


def is_retryable_llm_error(exc: BaseException) -> bool:
    """Errors worth another attempt on the same model."""
    return is_transient_llm_error(exc) or is_invalid_tool_call(exc)


def retry_after_seconds(exc: BaseException) -> float:
    """Wait the provider asks for, e.g. Groq's 'Please try again in 4.5s' (0 if none)."""
    match = re.search(r"try again in (?:(\d+)m(?!s))?([\d.]+)(ms|s)", str(exc))
    if not match:
        return 0.0
    minutes, amount, unit = match.groups()
    return int(minutes or 0) * 60 + float(amount) / (1000 if unit == "ms" else 1)


def _status_code(exc: BaseException | None) -> int | None:
    """Find an HTTP status on the error or on the SDK error LangChain wrapped it around."""
    while exc is not None:
        response = getattr(exc, "response", None)
        for value in (
            getattr(exc, "status_code", None),
            getattr(response, "status_code", None),
            getattr(exc, "code", None),
        ):
            if isinstance(value, int):
                return value
        exc = exc.__cause__
    return None


def describe_llm_error(exc: BaseException) -> str:
    """Short reason shown to the operator; never includes the raw provider payload."""
    status = _status_code(exc)
    if status == 429:
        return "rate limited"
    if status in {503, 529}:
        return "overloaded"
    if status == 404:
        return "model not found"
    if status in {401, 403}:
        return "access denied"
    if status is not None and status >= 500:
        return "server error"
    if "timeout" in type(exc).__name__.lower():
        return "timed out"
    return "connection failed" if is_transient_llm_error(exc) else "request failed"


def is_fallback_eligible_error(exc: BaseException) -> bool:
    """Return True when primary LLM failure should fail over to a secondary model/provider."""
    if is_retryable_llm_error(exc):
        return True

    if _status_code(exc) in {401, 403, 404, 429, 500, 502, 503, 504, 529}:
        return True

    exc_name = type(exc).__name__.lower()
    if any(
        token in exc_name
        for token in ("notfound", "authentication", "permissiondenied", "internalserver", "service")
    ):
        return True

    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "model_not_found",
            "model_decommissioned",
            "does not exist",
            "do not have access",
            "service unavailable",
        )
    )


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
        # Called with (task_id, notice) each time a call moves to the next model.
        self.on_fallback: Callable[[str, dict[str, str]], Awaitable[None]] | None = None

    def _resolve_model_name(self, role: LLMRole) -> str:
        if role in ("input_guard", "summarizer"):
            return self.settings.groq_fast_model or GROQ_FAST_MODEL
        return self.settings.groq_primary_model or GROQ_PRIMARY_MODEL

    def _get_groq_model_by_name(self, model_name: str) -> Any:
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

    def get_primary_model(self, role: LLMRole) -> Any:
        """Return primary Groq model instance (or injected test override) for the given role."""
        if role in self._primary_overrides:
            return self._primary_overrides[role]

        model_name = self._resolve_model_name(role)
        return self._get_groq_model_by_name(model_name)

    def get_fallback_model(self) -> Any | None:
        """Return Gemini model (or None if unconfigured)."""
        if self._fallback_override is not None:
            return self._fallback_override
        if not self.settings.gemini_api_key:
            return None
        if self._fallback_model is None:
            fallback_name = self.settings.gemini_fallback_model or GEMINI_FALLBACK_MODEL
            self._fallback_model = ChatGoogleGenerativeAI(
                model=fallback_name,
                google_api_key=self.settings.gemini_api_key,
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

    async def _invoke_with_retry(
        self, runnable: Any, messages: list[BaseMessage], *, last_model: bool
    ) -> Any:
        backoff = wait_exponential(
            multiplier=self.retry_min_wait,
            min=self.retry_min_wait,
            max=self.retry_max_wait,
        )

        def wait(state: RetryCallState) -> float:
            # Only the last model waits out a rate limit; earlier ones switch quickly instead.
            hint = retry_after_seconds(state.outcome.exception()) if last_model else 0.0
            return max(backoff(state), min(hint, MAX_RATE_LIMIT_WAIT))

        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(self.max_attempts + (2 if last_model else 0)),
            wait=wait,
            sleep=asyncio.sleep,
            before_sleep=lambda state: logger.info(
                "llm_retrying",
                attempt=state.attempt_number,
                wait_s=round(state.next_action.sleep, 2),
                reason=describe_llm_error(state.outcome.exception()),
            ),
            retry=retry_if_exception(is_retryable_llm_error),
            reraise=True,
        ):
            with attempt:
                return await runnable.ainvoke(messages)
        raise RuntimeError("Retry loop exited unexpectedly.")

    def _model_chain(self, role: LLMRole) -> list[tuple[str, str, Any]]:
        """Ordered (provider, model name, model) candidates for one call."""
        model_name = self._resolve_model_name(role)
        primary_groq_name = self.settings.groq_primary_model or GROQ_PRIMARY_MODEL
        gemini_name = self.settings.gemini_fallback_model or GEMINI_FALLBACK_MODEL
        overridden = role in self._primary_overrides
        gemini = self.get_fallback_model()
        gemini_first = (
            self.settings.llm_primary_provider == "gemini"
            and not overridden
            and model_name not in self._primary_overrides
            and gemini is not None
        )

        chain: list[tuple[str, str, Any]] = []
        if not gemini_first or self.settings.groq_api_key:
            chain.append(("groq", model_name, self.get_primary_model(role)))
        # Then the other Groq models: each has its own rate limit.
        if not overridden and self.settings.groq_api_key:
            fast_name = self.settings.groq_fast_model or GROQ_FAST_MODEL
            for name in dict.fromkeys((primary_groq_name, fast_name)):
                if name != model_name:
                    chain.append(("groq", name, self._get_groq_model_by_name(name)))
        if gemini is not None:
            chain.insert(0 if gemini_first else len(chain), ("gemini", gemini_name, gemini))
        return chain

    async def _notify_fallback(self, task_id: str | None, notice: dict[str, str]) -> None:
        if self.on_fallback is None or task_id is None:
            return
        try:
            await self.on_fallback(task_id, notice)
        except Exception as exc:  # a lost notice must not fail the LLM call
            logger.warning("llm_fallback_notice_failed", task_id=task_id, error=str(exc))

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
        """Invoke each model in the chain, with backoff, until one succeeds."""
        chain = self._model_chain(role)
        for index, (provider, model_name, model) in enumerate(chain):
            started = time.perf_counter()
            try:
                runnable = self._prepare_runnable(
                    model, structured_schema=structured_schema, tools=tools
                )
                result = await self._invoke_with_retry(
                    runnable, messages, last_model=index + 1 == len(chain)
                )
            except Exception as exc:
                if not is_fallback_eligible_error(exc):
                    raise
                if index + 1 == len(chain):
                    logger.error(
                        "llm_all_models_failed",
                        task_id=task_id,
                        node=node or role,
                        model=model_name,
                        error=str(exc),
                    )
                    raise
                next_provider, next_model, _ = chain[index + 1]
                logger.warning(
                    "llm_falling_back",
                    task_id=task_id,
                    node=node or role,
                    failed_model=model_name,
                    next_model=next_model,
                    error=str(exc),
                )
                await self._notify_fallback(
                    task_id,
                    {
                        "node": node or role,
                        "failed_provider": provider,
                        "failed_model": model_name,
                        "next_provider": next_provider,
                        "next_model": next_model,
                        "reason": describe_llm_error(exc),
                    },
                )
                continue

            logger.info(
                "llm_call_completed",
                task_id=task_id,
                node=node or role,
                provider=provider,
                model=model_name,
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                token_usage=extract_token_usage(result),
            )
            return result
        raise RuntimeError("No LLM model is configured.")
