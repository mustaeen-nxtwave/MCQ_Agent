"""
Module: llm_client.py
Thin wrapper around the Anthropic, OpenAI, Groq, and OpenRouter SDKs +
instructor for structured-output calls.

Public API:
- TokenUsage        — Pydantic model for token usage metadata.
- LLMClient         — Abstract base with a unified .call() signature.
- AnthropicClient   — Concrete client for Anthropic Claude models.
- GroqClient        — Concrete client for Groq-hosted open-source models.
- OpenRouterClient  — Concrete client for OpenRouter (OpenAI-compatible).
- OpenAIClient      — Concrete client for the OpenAI API (GPT models).
- make_client()     — Factory that returns the right client based on provider.
- client_options()  — Client keyword arguments derived from Settings.
- sum_usage()       — Aggregate a list of TokenUsage records.
- usage_from_error() — Usage consumed by a call that raised.

Request handling
----------------
- Every request gets an explicit timeout: ``request_timeout`` if set, otherwise
  ``timeout_base + max_tokens / timeout_tokens_per_second``. A hung request
  fails within that bound instead of waiting for the SDK's 10-minute default,
  and the explicit timeout lifts the Anthropic SDK's non-streaming cap
  (~21K output tokens), so large structured outputs need no streaming.
- Transport errors are retried by tenacity only (SDK-internal retries are
  disabled) so every retry is counted in ``TokenUsage.retries``.
- instructor re-asks on schema-validation failures; each re-ask is a separate
  API request. instructor already accumulates their tokens into the final
  response's usage, and ``TokenUsage.api_calls`` counts every request.
"""

import re
import threading
import time
from abc import ABC, abstractmethod
from typing import TypeVar

import instructor
import structlog
from pydantic import BaseModel
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

log = structlog.get_logger(__name__)

T = TypeVar("T", bound=BaseModel)

# Prompt-cache pricing relative to the base input price (Anthropic).
CACHE_READ_MULTIPLIER = 0.1
CACHE_WRITE_MULTIPLIER = {"5m": 1.25, "1h": 2.0}


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


class TokenUsage(BaseModel):
    """Token usage metadata returned alongside every LLM response.

    input_tokens excludes prompt-cache reads/writes, which are reported
    separately because they are billed at different rates.
    """

    input_tokens: int
    output_tokens: int
    model: str
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    api_calls: int = 1      # requests sent, including instructor re-asks
    retries: int = 0        # transport retries (timeouts, rate limits, 5xx)

    @property
    def total_tokens(self) -> int:
        return (self.input_tokens + self.output_tokens
                + self.cache_read_tokens + self.cache_write_tokens)


# Sentinel returned when a cache hit means no LLM was called.
_NULL_USAGE = TokenUsage(input_tokens=0, output_tokens=0, model="cache", api_calls=0)


def sum_usage(usages: list[TokenUsage], model: str = "") -> TokenUsage:
    """Sum token/call counts of *usages* (cache and error sentinels add zero)."""
    return TokenUsage(
        input_tokens=sum(u.input_tokens for u in usages),
        output_tokens=sum(u.output_tokens for u in usages),
        cache_read_tokens=sum(u.cache_read_tokens for u in usages),
        cache_write_tokens=sum(u.cache_write_tokens for u in usages),
        api_calls=sum(u.api_calls for u in usages),
        retries=sum(u.retries for u in usages),
        model=model,
    )


def usage_from_error(exc: BaseException, model: str = "error") -> TokenUsage:
    """Usage attached to an exception raised by LLMClient.call(), or zero."""
    return getattr(exc, "usage", None) or TokenUsage(
        input_tokens=0, output_tokens=0, model=model, api_calls=0
    )


COST_UNKNOWN = "cost unknown"


def add_costs(*costs: float | None) -> float | None:
    """Sum of USD costs; None (unknown) if any part is unknown."""
    return None if any(c is None for c in costs) else sum(costs)


def round_cost(cost: float | None, digits: int = 6) -> float | None:
    return None if cost is None else round(cost, digits)


def format_cost(cost: float | None, digits: int = 5) -> str:
    """"$0.12345", or "cost unknown" for an unpriced model."""
    return COST_UNKNOWN if cost is None else f"${cost:.{digits}f}"


def client_options(settings) -> dict:
    """Keyword arguments for make_client() taken from a config.Settings."""
    return dict(
        max_retries=settings.api_max_retries,
        initial_backoff=settings.api_retry_initial_backoff,
        request_timeout=settings.request_timeout_seconds,
        timeout_base=settings.request_timeout_base_seconds,
        timeout_tokens_per_second=settings.request_timeout_min_tokens_per_second,
        prompt_cache_ttl=settings.prompt_cache_ttl if settings.prompt_caching else None,
    )


# ---------------------------------------------------------------------------
# Abstract base
# ---------------------------------------------------------------------------


class LLMClient(ABC):
    """
    Abstract base for LLM clients.

    Concrete subclasses wrap their respective SDKs but expose the same
    ``.call()`` signature so downstream code is provider-agnostic.
    """

    def __init__(
        self,
        api_key: str,
        default_model: str,
        max_retries: int = 3,
        initial_backoff: float = 2.0,
        request_timeout: float | None = None,
        timeout_base: float = 60.0,
        timeout_tokens_per_second: float = 40.0,
        prompt_cache_ttl: str | None = "5m",
    ) -> None:
        self._api_key = api_key
        self._default_model = default_model
        self._max_retries = max_retries
        self._initial_backoff = initial_backoff
        self._request_timeout = request_timeout
        self._timeout_base = timeout_base
        self._timeout_tokens_per_second = timeout_tokens_per_second
        self._prompt_cache_ttl = prompt_cache_ttl
        self._tls = threading.local()   # per-thread request counters
        self._clients: dict[str, object] = {}
        self._clients_lock = threading.Lock()
        self._client = self._instructor_client("default")
        self._retryable = self._build_retryable_exceptions()

    # -- subclass hooks ------------------------------------------------------

    @abstractmethod
    def _build_client(self, variant: str):
        """Construct the instructor-wrapped SDK client for *variant*."""

    @abstractmethod
    def _build_retryable_exceptions(self) -> tuple:
        """Return the tuple of exception types that should trigger retries."""

    @abstractmethod
    def _extract_usage(self, raw, model: str) -> TokenUsage:
        """Pull token counts out of a raw provider response."""

    @abstractmethod
    def _build_kwargs(
        self,
        *,
        model: str,
        max_tokens: int,
        temperature: float,
        prompt: str,
        system_prompt: str | None,
        response_model: type,
        cache_prefix: str | None,
    ) -> dict:
        """Build the kwargs dict passed to the SDK's .create() call."""

    def _client_variant(self, model: str) -> str:
        """Which instructor client handles *model* (see AnthropicClient)."""
        return "default"

    # -- internals -----------------------------------------------------------

    def _instructor_client(self, variant: str):
        with self._clients_lock:
            if variant not in self._clients:
                client = self._build_client(variant)
                client.on("completion:response", self._count_response)
                self._clients[variant] = client
            return self._clients[variant]

    def _count_response(self, *_args, **_kwargs) -> None:
        self._tls.responses = getattr(self._tls, "responses", 0) + 1

    def _timeout_for(self, max_tokens: int) -> float:
        if self._request_timeout is not None:
            return self._request_timeout
        return self._timeout_base + max_tokens / self._timeout_tokens_per_second

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def call(
        self,
        prompt: str,
        response_model: type[T],
        temperature: float,
        model: str | None = None,
        max_tokens: int = 8000,
        system_prompt: str | None = None,
        cache_prefix: str | None = None,
    ) -> tuple[T, TokenUsage]:
        """
        Send *prompt* to the provider and parse the response into *response_model*.

        cache_prefix, when given, must be a leading slice of *prompt* that is
        identical across calls (source text, concept map). Providers that
        support prompt caching cache it; others ignore it.

        Returns ``(parsed_response, token_usage)``.
        """
        resolved_model = model or self._default_model
        timeout = self._timeout_for(max_tokens)
        client = self._instructor_client(self._client_variant(resolved_model))
        self._tls.responses = 0
        self._tls.retries = 0

        def _note_retry(retry_state) -> None:
            self._tls.retries += 1
            log.warning(
                "llm_retry",
                provider=self.__class__.__name__,
                model=resolved_model,
                attempt=retry_state.attempt_number,
                error=type(retry_state.outcome.exception()).__name__,
            )

        @retry(
            retry=retry_if_exception_type(self._retryable),
            stop=stop_after_attempt(self._max_retries + 1),
            wait=wait_exponential(
                multiplier=self._initial_backoff,
                min=self._initial_backoff,
            ),
            before_sleep=_note_retry,
            reraise=True,
        )
        def _invoke() -> tuple[T, TokenUsage]:
            kwargs = self._build_kwargs(
                model=resolved_model,
                max_tokens=max_tokens,
                temperature=temperature,
                prompt=prompt,
                system_prompt=system_prompt,
                response_model=response_model,
                cache_prefix=cache_prefix if self._prompt_cache_ttl else None,
            )

            start_ms = time.monotonic()
            response, raw = client.chat.completions.create_with_completion(
                **kwargs, timeout=timeout
            )
            elapsed_ms = round((time.monotonic() - start_ms) * 1000)

            usage = self._extract_usage(raw, resolved_model).model_copy(update={
                "api_calls": max(1, self._tls.responses) + self._tls.retries,
                "retries": self._tls.retries,
            })

            log.info(
                "llm_call_complete",
                provider=self.__class__.__name__,
                model=resolved_model,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_tokens,
                cache_write_tokens=usage.cache_write_tokens,
                api_calls=usage.api_calls,
                retries=usage.retries,
                duration_ms=elapsed_ms,
            )

            return response, usage

        try:
            return _invoke()
        except Exception as exc:
            # Attach what the failed call consumed so callers that swallow the
            # error can still account for it (see usage_from_error()).
            # A schema failure (instructor exhausted its re-asks) carries
            # total_usage and every request got a response; a transport
            # failure's final request got none, so it is counted on top.
            total = getattr(exc, "total_usage", None)
            unanswered = 0 if total is not None else 1
            try:
                exc.usage = self._usage_from_totals(total, resolved_model).model_copy(update={
                    "api_calls": self._tls.responses + self._tls.retries + unanswered,
                    "retries": self._tls.retries,
                })
            except AttributeError:
                pass  # exception type does not accept attributes
            raise

    @staticmethod
    def _usage_from_totals(total, model: str) -> TokenUsage:
        """TokenUsage from an Anthropic- or OpenAI-shaped usage object (or None)."""
        if total is None:
            return TokenUsage(input_tokens=0, output_tokens=0, model=model)
        if getattr(total, "input_tokens", None) is not None:
            return TokenUsage(
                input_tokens=total.input_tokens or 0,
                output_tokens=total.output_tokens or 0,
                cache_read_tokens=getattr(total, "cache_read_input_tokens", None) or 0,
                cache_write_tokens=getattr(total, "cache_creation_input_tokens", None) or 0,
                model=model,
            )
        return TokenUsage(
            input_tokens=getattr(total, "prompt_tokens", 0) or 0,
            output_tokens=getattr(total, "completion_tokens", 0) or 0,
            model=model,
        )

    @staticmethod
    def estimate_cost(
        usage: TokenUsage,
        input_price_per_million: float | None,
        output_price_per_million: float | None,
        cache_write_multiplier: float = CACHE_WRITE_MULTIPLIER["5m"],
    ) -> float | None:
        """Estimate USD cost for the given token usage, including cache reads/writes.

        Returns None (cost unknown) when either price is missing, unless no
        tokens were used at all.
        """
        if input_price_per_million is None or output_price_per_million is None:
            return 0.0 if usage.total_tokens == 0 else None
        input_equivalent = (
            usage.input_tokens
            + usage.cache_read_tokens * CACHE_READ_MULTIPLIER
            + usage.cache_write_tokens * cache_write_multiplier
        )
        input_cost = (input_equivalent / 1_000_000) * input_price_per_million
        output_cost = (usage.output_tokens / 1_000_000) * output_price_per_million
        return input_cost + output_cost


# ---------------------------------------------------------------------------
# Anthropic implementation
# ---------------------------------------------------------------------------

# Claude models that reject sampling parameters (non-default temperature) and
# forced tool_choice. They also think by default; JSON mode reads the final
# text block, so thinking blocks are ignored.
_NO_SAMPLING_MODELS = re.compile(
    r"^claude-(fable-|mythos-|opus-5|sonnet-5|opus-4-[78])"
)
_NO_FORCED_TOOL_MODELS = re.compile(
    r"^claude-(fable-5-1|mythos-5-1|opus-5-5|sonnet-5-5)"
)


class AnthropicClient(LLMClient):
    """
    LLM client backed by the Anthropic Claude API.

    Variants: "default" uses instructor's tool mode (forced tool call);
    "json" uses JSON mode for models that reject forced tool_choice.
    """

    def _build_client(self, variant: str):
        from anthropic import Anthropic

        sdk = Anthropic(api_key=self._api_key, max_retries=0)  # tenacity retries
        mode = instructor.Mode.JSON if variant == "json" else instructor.Mode.TOOLS
        return instructor.from_anthropic(sdk, mode=mode)

    def _client_variant(self, model: str) -> str:
        return "json" if _NO_FORCED_TOOL_MODELS.match(model) else "default"

    def _build_retryable_exceptions(self) -> tuple:
        import anthropic

        retryable = (
            anthropic.RateLimitError,
            anthropic.APITimeoutError,
            anthropic.APIConnectionError,
            anthropic.InternalServerError,  # 5xx
        )
        # 529 Overloaded is its own APIStatusError subclass, not an
        # InternalServerError — without it, an overload aborts the call.
        overloaded = getattr(anthropic, "OverloadedError", None)
        return retryable + ((overloaded,) if overloaded is not None else ())

    def _build_kwargs(
        self,
        *,
        model: str,
        max_tokens: int,
        temperature: float,
        prompt: str,
        system_prompt: str | None,
        response_model: type,
        cache_prefix: str | None,
    ) -> dict:
        if cache_prefix and prompt.startswith(cache_prefix) and len(prompt) > len(cache_prefix):
            cache_control = {"type": "ephemeral"}
            if self._prompt_cache_ttl == "1h":
                cache_control["ttl"] = "1h"
            content = [
                {"type": "text", "text": cache_prefix, "cache_control": cache_control},
                {"type": "text", "text": prompt[len(cache_prefix):]},
            ]
        else:
            content = prompt

        kwargs: dict = dict(
            model=model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": content}],
            response_model=response_model,
        )
        if not _NO_SAMPLING_MODELS.match(model):
            kwargs["temperature"] = temperature
        if system_prompt:
            kwargs["system"] = system_prompt
        return kwargs

    def _extract_usage(self, raw, model: str) -> TokenUsage:
        usage = raw.usage
        return TokenUsage(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=getattr(usage, "cache_read_input_tokens", None) or 0,
            cache_write_tokens=getattr(usage, "cache_creation_input_tokens", None) or 0,
            model=model,
        )


# ---------------------------------------------------------------------------
# Groq implementation
# ---------------------------------------------------------------------------


def _openai_style_messages(prompt: str, system_prompt: str | None) -> list[dict]:
    messages: list[dict] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})
    return messages


class GroqClient(LLMClient):
    """
    LLM client backed by the Groq API.

    Groq is OpenAI-compatible, so we use instructor's `from_groq` adapter
    with JSON mode. System prompts go inside the messages list (no separate
    top-level parameter), and usage fields follow the OpenAI shape
    (``prompt_tokens`` / ``completion_tokens``). cache_prefix is ignored.
    """

    def _build_client(self, variant: str):
        from groq import Groq

        return instructor.from_groq(
            Groq(api_key=self._api_key, max_retries=0),
            mode=instructor.Mode.JSON,
        )

    def _build_retryable_exceptions(self) -> tuple:
        import groq

        return (
            groq.RateLimitError,
            groq.APITimeoutError,
            groq.APIConnectionError,
            groq.InternalServerError,
        )

    def _build_kwargs(
        self,
        *,
        model: str,
        max_tokens: int,
        temperature: float,
        prompt: str,
        system_prompt: str | None,
        response_model: type,
        cache_prefix: str | None,
    ) -> dict:
        return dict(
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            messages=_openai_style_messages(prompt, system_prompt),
            response_model=response_model,
        )

    def _extract_usage(self, raw, model: str) -> TokenUsage:
        # Groq follows OpenAI's usage shape.
        return TokenUsage(
            input_tokens=raw.usage.prompt_tokens,
            output_tokens=raw.usage.completion_tokens,
            model=model,
        )


# ---------------------------------------------------------------------------
# OpenRouter implementation
# ---------------------------------------------------------------------------


class OpenRouterClient(LLMClient):
    """
    LLM client backed by OpenRouter (https://openrouter.ai).

    OpenRouter is OpenAI-API-compatible, so we use instructor's
    ``from_openai`` adapter pointed at the OpenRouter base URL.

    Usage fields follow the OpenAI shape (``prompt_tokens`` /
    ``completion_tokens``).  A ``site_url`` and ``app_name`` are sent as
    custom HTTP headers for OpenRouter analytics — harmless to omit.
    cache_prefix is ignored.

    Set in .env:
        OPENROUTER_API_KEY=sk-or-...

    Example models (pass as ``model`` in config.yaml):
        openai/gpt-4o
        anthropic/claude-sonnet-4-6          # billed via OpenRouter
        meta-llama/llama-4-scout-17b-16e-instruct
        mistralai/mistral-7b-instruct
    """

    OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

    def _build_client(self, variant: str):
        from openai import OpenAI

        raw_client = OpenAI(
            api_key=self._api_key,
            base_url=self.OPENROUTER_BASE_URL,
            max_retries=0,
            default_headers={
                "HTTP-Referer": "https://nxtwave.com",
                "X-Title": "MCQ-Pipeline",
            },
        )
        return instructor.from_openai(raw_client, mode=instructor.Mode.JSON)

    def _build_retryable_exceptions(self) -> tuple:
        import openai

        return (
            openai.RateLimitError,
            openai.APITimeoutError,
            openai.APIConnectionError,
            openai.InternalServerError,
        )

    def _build_kwargs(
        self,
        *,
        model: str,
        max_tokens: int,
        temperature: float,
        prompt: str,
        system_prompt: str | None,
        response_model: type,
        cache_prefix: str | None,
    ) -> dict:
        return dict(
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            messages=_openai_style_messages(prompt, system_prompt),
            response_model=response_model,
        )

    def _extract_usage(self, raw, model: str) -> TokenUsage:
        # OpenRouter follows OpenAI's usage shape.
        return TokenUsage(
            input_tokens=raw.usage.prompt_tokens,
            output_tokens=raw.usage.completion_tokens,
            model=model,
        )


# ---------------------------------------------------------------------------
# OpenAI implementation
# ---------------------------------------------------------------------------

# OpenAI models that accept a non-default temperature. Reasoning-era models
# (o-series, gpt-5 and later) reject it, so anything not listed here is sent
# without one and runs at the model's default.
_OPENAI_SAMPLING_MODELS = re.compile(r"^(gpt-3\.5|gpt-4)")

# Parameter names the API may reject per model; a 400 naming one of these is
# answered once by dropping it for that model (OpenAIClient.call).
_OPENAI_DROPPABLE_PARAMS = ("temperature", "max_completion_tokens")


def openai_request_params(model: str, max_tokens: int, temperature: float,
                          rejected: frozenset[str] = frozenset()) -> dict:
    """The sampling / length parameters sent to OpenAI for *model*.

    The single place that decides them: ``max_completion_tokens`` (the
    current name; ``max_tokens`` is rejected by reasoning models), and
    ``temperature`` only for models known to accept it. *rejected* holds
    parameters the API has already refused for this model.
    """
    params: dict = {"max_completion_tokens": max_tokens}
    if _OPENAI_SAMPLING_MODELS.match(model):
        params["temperature"] = temperature
    return {k: v for k, v in params.items() if k not in rejected}


def _rejected_param(exc: BaseException, sent: dict) -> str | None:
    """Name of a sent parameter that an OpenAI 400 error says is unsupported."""
    body = getattr(exc, "body", None)
    param = body.get("param") if isinstance(body, dict) else None
    if param is None and isinstance(body, dict) and isinstance(body.get("error"), dict):
        param = body["error"].get("param")
    if param in sent:
        return param
    message = str(exc).lower()
    if "unsupported" in message or "not supported" in message:
        for name in sent:
            if f"'{name}'" in message or f'"{name}"' in message:
                return name
    return None


class OpenAIClient(LLMClient):
    """
    LLM client backed by the OpenAI API (default base URL).

    Uses instructor's ``from_openai`` adapter in JSON mode, like
    OpenRouterClient. Usage fields follow the OpenAI shape; cached prompt
    tokens are counted as ordinary input (no cache discount assumed), and
    cache_prefix is ignored (OpenAI caches long prefixes automatically).

    Request parameters come from openai_request_params(). If the API still
    rejects one of them for a model, the call is repeated once without it and
    the parameter stays dropped for that model.

    Set in .env:
        OPENAI_API_KEY=sk-...
    """

    def __init__(self, *args, **kwargs) -> None:
        self._rejected: dict[str, set[str]] = {}
        super().__init__(*args, **kwargs)

    def _build_client(self, variant: str):
        from openai import OpenAI

        raw_client = OpenAI(api_key=self._api_key, max_retries=0)  # tenacity retries
        return instructor.from_openai(raw_client, mode=instructor.Mode.JSON)

    def _build_retryable_exceptions(self) -> tuple:
        import openai

        return (
            openai.RateLimitError,
            openai.APITimeoutError,
            openai.APIConnectionError,
            openai.InternalServerError,
        )

    def _build_kwargs(
        self,
        *,
        model: str,
        max_tokens: int,
        temperature: float,
        prompt: str,
        system_prompt: str | None,
        response_model: type,
        cache_prefix: str | None,
    ) -> dict:
        return dict(
            model=model,
            messages=_openai_style_messages(prompt, system_prompt),
            response_model=response_model,
            **openai_request_params(model, max_tokens, temperature,
                                    frozenset(self._rejected.get(model, ()))),
        )

    def _extract_usage(self, raw, model: str) -> TokenUsage:
        return TokenUsage(
            input_tokens=raw.usage.prompt_tokens,
            output_tokens=raw.usage.completion_tokens,
            model=model,
        )

    def call(self, prompt, response_model, temperature, model=None, max_tokens=8000,
             system_prompt=None, cache_prefix=None):
        import openai

        resolved_model = model or self._default_model
        try:
            return super().call(prompt, response_model, temperature, model=model,
                                max_tokens=max_tokens, system_prompt=system_prompt,
                                cache_prefix=cache_prefix)
        except openai.BadRequestError as exc:
            sent = openai_request_params(resolved_model, max_tokens, temperature,
                                         frozenset(self._rejected.get(resolved_model, ())))
            param = _rejected_param(exc, {k: v for k, v in sent.items()
                                          if k in _OPENAI_DROPPABLE_PARAMS})
            if param is None:
                raise
            self._rejected.setdefault(resolved_model, set()).add(param)
            log.warning("llm_param_rejected", provider=self.__class__.__name__,
                        model=resolved_model, param=param)
            failed = usage_from_error(exc, resolved_model)
            response, usage = super().call(prompt, response_model, temperature, model=model,
                                           max_tokens=max_tokens, system_prompt=system_prompt,
                                           cache_prefix=cache_prefix)
            return response, usage.model_copy(update={
                "api_calls": usage.api_calls + failed.api_calls})


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

_CLIENTS: dict[str, type[LLMClient]] = {
    "anthropic": AnthropicClient,
    "groq": GroqClient,
    "openrouter": OpenRouterClient,
    "openai": OpenAIClient,
}


def make_client(
    provider: str,
    api_key: str,
    default_model: str,
    max_retries: int = 3,
    initial_backoff: float = 2.0,
    **options,
) -> LLMClient:
    """
    Build the right concrete client for *provider*.

    Args:
        provider:        ``"anthropic"``, ``"openai"``, ``"groq"``, or
                         ``"openrouter"`` (case-insensitive).
        api_key:         Provider API key.
        default_model:   Model identifier used when no override is passed.
        max_retries:     Maximum retry attempts on transient errors.
        initial_backoff: Initial backoff duration (seconds).
        **options:       request_timeout, timeout_base, timeout_tokens_per_second,
                         prompt_cache_ttl — see LLMClient (client_options()
                         builds them from Settings).

    Raises:
        ValueError: if *provider* is not recognised.
    """
    client_cls = _CLIENTS.get(str(getattr(provider, "value", provider)).strip().lower())
    if client_cls is None:
        raise ValueError(
            f"Unknown provider: {provider!r}. "
            f"Must be one of: {', '.join(repr(name) for name in _CLIENTS)}."
        )
    return client_cls(
        api_key=api_key,
        default_model=default_model,
        max_retries=max_retries,
        initial_backoff=initial_backoff,
        **options,
    )
