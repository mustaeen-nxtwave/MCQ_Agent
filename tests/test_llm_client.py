"""LLM client: timeouts, call/retry accounting, cost, model compatibility, cache keys."""

from types import SimpleNamespace

import pytest

from mcq_agent.analyzer import cache_key_parts
from mcq_agent.llm_client import AnthropicClient, LLMClient, TokenUsage, usage_from_error
from mcq_agent.parser import parse_markdown
from mcq_agent.storage import concept_map_cache_key

from tests.fakes import FIXTURE_LESSON, make_settings


class _FakeInstructor:
    """Plays back a script; each step is an exception or (responses, raw usage)."""

    def __init__(self, script):
        self.script = list(script)
        self.handlers = []
        self.kwargs = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(
            create_with_completion=self._create))

    def on(self, _name, handler):
        self.handlers.append(handler)

    def _create(self, **kwargs):
        self.kwargs.append(kwargs)
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        responses, usage = step
        for _ in range(responses):          # instructor fires once per raw response
            for handler in self.handlers:
                handler(None)
        return "parsed", SimpleNamespace(usage=usage)


class _ScriptedClient(LLMClient):
    script: list = []

    def _build_client(self, variant):
        self.fake = _FakeInstructor(self.script)
        return self.fake

    def _build_retryable_exceptions(self):
        return (TimeoutError,)

    def _build_kwargs(self, **kwargs):
        return {"model": kwargs["model"]}

    def _extract_usage(self, raw, model):
        return TokenUsage(input_tokens=raw.usage["in"], output_tokens=raw.usage["out"], model=model)


def _client(script, **options):
    _ScriptedClient.script = script
    return _ScriptedClient(api_key="k", default_model="m", initial_backoff=0, **options)


def test_reasks_and_transport_retries_are_counted_as_api_calls():
    client = _client([TimeoutError("hung"), (2, {"in": 100, "out": 10})])

    _parsed, usage = client.call("p", response_model=object, temperature=0.2, max_tokens=4000)

    assert usage.api_calls == 3   # 1 timed out + 2 responses (1 schema re-ask)
    assert usage.retries == 1
    assert client.fake.kwargs[0]["timeout"] == 60 + 4000 / 40


def test_fixed_request_timeout_overrides_scaling():
    client = _client([(1, {"in": 1, "out": 1})], request_timeout=30)
    client.call("p", response_model=object, temperature=0.2, max_tokens=16000)
    assert client.fake.kwargs[0]["timeout"] == 30


def test_failed_call_reports_consumed_usage():
    error = ValueError("schema never validated")
    error.total_usage = SimpleNamespace(input_tokens=500, output_tokens=40,
                                        cache_read_input_tokens=0, cache_creation_input_tokens=0)
    client = _client([error])

    with pytest.raises(ValueError) as caught:
        client.call("p", response_model=object, temperature=0.2)

    usage = usage_from_error(caught.value)
    assert (usage.input_tokens, usage.output_tokens) == (500, 40)
    assert usage_from_error(RuntimeError("no usage")).api_calls == 0


def test_cost_prices_cache_reads_and_writes():
    usage = TokenUsage(input_tokens=1_000_000, output_tokens=0, model="m",
                       cache_read_tokens=1_000_000, cache_write_tokens=1_000_000)
    # $3/M input: 1.0 + 0.1 (read) + 1.25 (5-minute write) = 2.35 M input-equivalent
    assert LLMClient.estimate_cost(usage, 3.0, 15.0) == pytest.approx(3.0 * 2.35)


@pytest.mark.parametrize("model, sends_temperature, variant", [
    ("claude-sonnet-4-6", True, "default"),
    ("claude-haiku-4-5", True, "default"),
    ("claude-sonnet-5-5", False, "json"),
    ("claude-opus-5-5", False, "json"),
    ("claude-opus-4-8", False, "default"),
])
def test_anthropic_model_compatibility(model, sends_temperature, variant):
    client = AnthropicClient(api_key="sk-ant-test", default_model=model)
    kwargs = client._build_kwargs(model=model, max_tokens=100, temperature=0.7, prompt="hi",
                                  system_prompt=None, response_model=object, cache_prefix=None)
    assert ("temperature" in kwargs) is sends_temperature
    assert client._client_variant(model) == variant


def test_anthropic_cache_prefix_becomes_cached_block():
    client = AnthropicClient(api_key="sk-ant-test", default_model="claude-sonnet-4-6")
    kwargs = client._build_kwargs(model="claude-sonnet-4-6", max_tokens=100, temperature=0.7,
                                  prompt="SOURCE</concept_map> rest", system_prompt=None,
                                  response_model=object, cache_prefix="SOURCE</concept_map>")
    first, second = kwargs["messages"][0]["content"]
    assert first == {"type": "text", "text": "SOURCE</concept_map>",
                     "cache_control": {"type": "ephemeral"}}
    assert second["text"] == " rest" and "cache_control" not in second


def test_concept_map_cache_key_changes_with_model_and_prompt(tmp_path):
    doc = parse_markdown(FIXTURE_LESSON)
    base = cache_key_parts(doc, make_settings(tmp_path), "PROMPT v1")
    other_model = cache_key_parts(doc, make_settings(tmp_path, analyzer_model="other"), "PROMPT v1")
    other_prompt = cache_key_parts(doc, make_settings(tmp_path), "PROMPT v2")

    keys = {concept_map_cache_key(p) for p in (base, other_model, other_prompt)}
    assert len(keys) == 3
    assert concept_map_cache_key(base) == concept_map_cache_key(dict(base))
