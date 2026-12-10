"""Provider chosen by API key, default models, OpenAI client and unpriced models.

All offline: environments are passed as dicts (or a temp .env), and keys are
fake strings — no API calls are made.
"""

import sqlite3
from types import SimpleNamespace

import pytest

from mcq_agent.authoring import AuthoringMetrics
from mcq_agent.config import (
    Pricing,
    Provider,
    Settings,
    load_config,
    load_dotenv_and_get_api_key,
    resolve_provider,
)
from mcq_agent.llm_client import (
    COST_UNKNOWN,
    AnthropicClient,
    GroqClient,
    LLMClient,
    OpenAIClient,
    OpenRouterClient,
    TokenUsage,
    add_costs,
    format_cost,
    make_client,
    openai_request_params,
)

ANTHROPIC = "sk-ant-api03-FAKEFAKEFAKE"
OPENAI = "sk-proj-FAKEFAKEFAKE"


def _resolve(env, **settings):
    resolved, line = resolve_provider(Settings(**settings), env=env)
    return resolved, line


# ---------------------------------------------------------------------------
# provider: auto
# ---------------------------------------------------------------------------


def test_auto_is_the_default():
    assert Settings().provider == "auto"


def test_auto_only_anthropic_key():
    s, line = _resolve({"ANTHROPIC_API_KEY": ANTHROPIC})
    assert s.provider is Provider.ANTHROPIC and s.resolved_model() == "claude-opus-5-5"
    assert line == "Provider: anthropic (from ANTHROPIC_API_KEY), model: claude-opus-5-5"


def test_auto_only_openai_key():
    s, line = _resolve({"OPENAI_API_KEY": OPENAI})
    assert s.provider is Provider.OPENAI and s.resolved_model() == "gpt-6.2-sol"
    assert line == "Provider: openai (from OPENAI_API_KEY), model: gpt-6.2-sol"


@pytest.mark.parametrize("preference, expected, model", [
    (None, Provider.ANTHROPIC, "claude-opus-5-5"),          # default preference
    ("anthropic", Provider.ANTHROPIC, "claude-opus-5-5"),
    ("openai", Provider.OPENAI, "gpt-6.2-sol"),
])
def test_auto_both_keys_follow_preference(preference, expected, model):
    extra = {} if preference is None else {"provider_preference": preference}
    s, line = _resolve({"ANTHROPIC_API_KEY": ANTHROPIC, "OPENAI_API_KEY": OPENAI}, **extra)
    assert s.provider is expected and s.resolved_model() == model
    assert "both keys set" in line


def test_preference_must_be_anthropic_or_openai():
    with pytest.raises(ValueError):
        Settings(provider_preference="groq")


@pytest.mark.parametrize("env", [
    {},
    {"ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": "   "},
    {"ANTHROPIC_API_KEY": "sk-ant-xxxxxxxxxxxxxxxx", "OPENAI_API_KEY": "your-key"},
    {"ANTHROPIC_API_KEY": "sk-ant-your-real-key-here"},
    {"GROQ_API_KEY": "gsk_realLookingKey123"},             # auto never picks groq
])
def test_auto_without_usable_key_names_both_variables(env):
    with pytest.raises(EnvironmentError) as caught:
        _resolve(env)
    assert "ANTHROPIC_API_KEY" in str(caught.value) and "OPENAI_API_KEY" in str(caught.value)


@pytest.mark.parametrize("placeholder", ["", "sk-ant-xxxxxxxx", "your-key", "<your key>"])
def test_placeholder_anthropic_key_is_ignored_when_openai_is_real(placeholder):
    s, _ = _resolve({"ANTHROPIC_API_KEY": placeholder, "OPENAI_API_KEY": OPENAI})
    assert s.provider is Provider.OPENAI


def test_auto_reads_the_dotenv_file(tmp_path, monkeypatch):
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(var, "x")      # record the original state so teardown
        monkeypatch.delenv(var)           # removes whatever load_dotenv sets
    env_file = tmp_path / ".env"
    env_file.write_text(f"ANTHROPIC_API_KEY=\nOPENAI_API_KEY={OPENAI}\n", encoding="utf-8")
    s, line = resolve_provider(Settings(), env_path=env_file)
    assert s.provider is Provider.OPENAI
    assert OPENAI not in line                                # keys are never echoed


def test_startup_line_never_contains_a_key():
    _s, line = _resolve({"ANTHROPIC_API_KEY": ANTHROPIC, "OPENAI_API_KEY": OPENAI})
    assert ANTHROPIC not in line and OPENAI not in line


def test_unresolved_auto_is_an_error_not_a_guess():
    with pytest.raises(RuntimeError, match="resolve_provider"):
        Settings().resolved_generator_provider()


def test_shipped_config_yaml_uses_auto_and_the_two_defaults():
    s = load_config()
    assert s.provider == "auto" and s.model is None
    assert s.default_models[Provider.ANTHROPIC] == "claude-opus-5-5"
    assert s.default_models[Provider.OPENAI] == "gpt-6.2-sol"
    assert s.analyzer_model is s.generator_model is s.critic_model is None


# ---------------------------------------------------------------------------
# Explicit provider / model overrides
# ---------------------------------------------------------------------------


def test_explicit_provider_is_kept_whatever_keys_exist():
    s, line = _resolve({"ANTHROPIC_API_KEY": ANTHROPIC}, provider="openai")
    assert s.provider is Provider.OPENAI and s.resolved_model() == "gpt-6.2-sol"
    assert "set in config.yaml" in line


def test_explicit_groq_keeps_its_default_model():
    s, _ = _resolve({}, provider="groq")
    assert s.resolved_model() == "llama-3.3-70b-versatile"


def test_explicit_openrouter_without_model_asks_for_one():
    with pytest.raises(ValueError, match="No model set for provider 'openrouter'"):
        _resolve({}, provider="openrouter")


def test_explicit_model_wins_for_every_stage():
    s, line = _resolve({"ANTHROPIC_API_KEY": ANTHROPIC}, model="claude-sonnet-5-5")
    assert {s.resolved_analyzer_model(), s.resolved_generator_model(),
            s.resolved_critic_model()} == {"claude-sonnet-5-5"}
    assert line.endswith("model: claude-sonnet-5-5")


def test_per_stage_model_and_provider_override_defaults():
    s, _ = _resolve({"OPENAI_API_KEY": OPENAI},
                    analyzer_model="gpt-4.1",
                    critic_provider="groq",
                    generator_provider="anthropic")
    assert (s.resolved_analyzer_provider(), s.resolved_analyzer_model()) == \
        (Provider.OPENAI, "gpt-4.1")
    assert (s.resolved_generator_provider(), s.resolved_generator_model()) == \
        (Provider.ANTHROPIC, "claude-opus-5-5")             # stage provider's default model
    assert (s.resolved_critic_provider(), s.resolved_critic_model()) == \
        (Provider.GROQ, "llama-3.3-70b-versatile")


def test_default_models_in_config_merge_over_builtins():
    s = Settings(default_models={"openai": "gpt-custom"})
    assert s.default_models[Provider.OPENAI] == "gpt-custom"
    assert s.default_models[Provider.ANTHROPIC] == "claude-opus-5-5"


def test_metrics_models_block_records_provider_and_model():
    s, _ = _resolve({"OPENAI_API_KEY": OPENAI}, critic_provider="groq")
    assert s.models_report() == {
        "analyzer": {"provider": "openai", "model": "gpt-6.2-sol"},
        "generator": {"provider": "openai", "model": "gpt-6.2-sol"},
        "critic": {"provider": "groq", "model": "llama-3.3-70b-versatile"},
    }


# ---------------------------------------------------------------------------
# API key lookup
# ---------------------------------------------------------------------------


def test_api_key_lookup_supports_openai_and_rejects_placeholders(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI)
    assert load_dotenv_and_get_api_key(Provider.OPENAI, env_path=env_file) == OPENAI
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-xxxxxxxxxxxx")
    with pytest.raises(EnvironmentError, match="ANTHROPIC_API_KEY"):
        load_dotenv_and_get_api_key(Provider.ANTHROPIC, env_path=env_file)


# ---------------------------------------------------------------------------
# Pricing: unpriced models report "cost unknown"
# ---------------------------------------------------------------------------


def test_default_models_are_unpriced():
    for model in ("claude-opus-5-5", "gpt-6.2-sol"):
        s, _ = _resolve({}, provider="anthropic", model=model)
        assert not s.stage_pricing("generator").priced


def test_unknown_model_is_unpriced_never_a_default_price():
    s, _ = _resolve({}, provider="anthropic", model="claude-some-new-model")
    assert s.stage_pricing("critic").input_per_million_tokens is None


def test_model_pricing_and_explicit_stage_pricing():
    s, _ = _resolve({}, provider="anthropic",
                    model_pricing={"claude-opus-5-5": {"input_per_million_tokens": 1.0,
                                                       "output_per_million_tokens": 2.0}},
                    critic_pricing={"input_per_million_tokens": 9.0,
                                    "output_per_million_tokens": 9.0})
    assert s.stage_pricing("generator") == Pricing(input_per_million_tokens=1.0,
                                                   output_per_million_tokens=2.0)
    assert s.stage_pricing("critic").input_per_million_tokens == 9.0   # explicit wins


def test_unpriced_cost_is_none_and_formats_as_cost_unknown():
    usage = TokenUsage(input_tokens=1000, output_tokens=500, model="gpt-6.2-sol")
    cost = LLMClient.estimate_cost(usage, None, None)
    assert cost is None
    assert format_cost(cost) == COST_UNKNOWN == "cost unknown"
    assert add_costs(0.5, None) is None and add_costs(0.5, 0.25) == 0.75
    # No tokens used → nothing to price, even without a price.
    assert LLMClient.estimate_cost(TokenUsage(input_tokens=0, output_tokens=0, model="m"),
                                   None, None) == 0.0


def test_authoring_metrics_show_tokens_with_unknown_cost():
    s, _ = _resolve({"OPENAI_API_KEY": OPENAI})
    metrics = AuthoringMetrics()
    metrics.usage("generate", TokenUsage(input_tokens=1200, output_tokens=300, model="gpt-6.2-sol"))
    metrics.usage("critic", TokenUsage(input_tokens=800, output_tokens=100, model="gpt-6.2-sol"))
    metrics.count("slots_requested")
    metrics.count("accepted")
    m = metrics.to_dict(s)
    assert m["total_tokens"] == 2400
    assert m["cost_usd"] is None and m["cost_per_accepted_usd"] is None
    assert m["cost_by_stage_usd"]["generate"] is None
    assert m["models"]["generator"] == {"provider": "openai", "model": "gpt-6.2-sol"}


def test_unknown_cost_is_stored_as_null_after_migrating_old_db(tmp_path):
    from mcq_agent import storage

    db = tmp_path / "runs.db"
    with sqlite3.connect(db) as conn:          # a database from before this change
        conn.execute(storage._CREATE_RUNS.replace(
            "cost_usd              REAL,", "cost_usd              REAL NOT NULL,"))
        conn.execute("INSERT INTO runs VALUES ('r1','2026-01-01','in.md','{}',1,1,10,10,0.5,1)")
    storage.init_db(db)
    with sqlite3.connect(db) as conn:
        notnull = {r[1]: r[3] for r in conn.execute("PRAGMA table_info(runs)")}
        assert notnull["cost_usd"] == 0
        conn.execute("INSERT INTO runs VALUES ('r2','2026-01-02','in.md','{}',1,1,10,10,NULL,2)")
        rows = dict(conn.execute("SELECT run_id, cost_usd FROM runs").fetchall())
    assert rows == {"r1": 0.5, "r2": None}
    assert format_cost(storage.list_recent_runs(db)[0]["cost_usd"]) == COST_UNKNOWN


# ---------------------------------------------------------------------------
# Client factory and OpenAI request parameters
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider, cls", [
    ("anthropic", AnthropicClient),
    ("openai", OpenAIClient),
    ("groq", GroqClient),
    ("openrouter", OpenRouterClient),
    (Provider.OPENAI, OpenAIClient),
])
def test_factory_returns_the_right_client_class(provider, cls):
    client = make_client(provider=provider, api_key="fake-key", default_model="m")
    assert type(client) is cls


def test_openai_client_uses_default_base_url():
    client = make_client(provider="openai", api_key="fake-key", default_model="gpt-6.2-sol")
    assert "api.openai.com" in str(client._client.client.base_url)


@pytest.mark.parametrize("model, sends_temperature", [
    ("gpt-6.2-sol", False),
    ("gpt-5", False),
    ("o3", False),
    ("gpt-4.1", True),
    ("gpt-4o-mini", True),
])
def test_openai_request_params(model, sends_temperature):
    params = openai_request_params(model, max_tokens=4000, temperature=0.7)
    assert params["max_completion_tokens"] == 4000 and "max_tokens" not in params
    assert ("temperature" in params) is sends_temperature


def test_openai_kwargs_use_messages_and_request_params():
    client = OpenAIClient(api_key="fake-key", default_model="gpt-6.2-sol")
    kwargs = client._build_kwargs(model="gpt-6.2-sol", max_tokens=100, temperature=0.7,
                                  prompt="hi", system_prompt="sys", response_model=object,
                                  cache_prefix="hi")
    assert kwargs["messages"] == [{"role": "system", "content": "sys"},
                                  {"role": "user", "content": "hi"}]
    assert kwargs["max_completion_tokens"] == 100 and "temperature" not in kwargs


class _FakeOpenAICompletions:
    """Rejects 'temperature' once, like the API does for reasoning models."""

    def __init__(self):
        self.kwargs = []
        self.handlers = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(
            create_with_completion=self._create))

    def on(self, _name, handler):
        self.handlers.append(handler)

    def _create(self, **kwargs):
        import httpx
        import openai

        self.kwargs.append(kwargs)
        if "temperature" in kwargs:
            request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
            raise openai.BadRequestError(
                "Unsupported parameter: 'temperature' is not supported with this model.",
                response=httpx.Response(400, request=request),
                body={"message": "Unsupported parameter", "param": "temperature",
                      "code": "unsupported_parameter"})
        for handler in self.handlers:
            handler(None)
        return "parsed", SimpleNamespace(usage=SimpleNamespace(prompt_tokens=10,
                                                               completion_tokens=5))


def test_openai_drops_a_rejected_parameter_once_and_remembers(monkeypatch):
    fake = _FakeOpenAICompletions()
    monkeypatch.setattr(OpenAIClient, "_build_client", lambda self, variant: fake)
    client = OpenAIClient(api_key="fake-key", default_model="gpt-4o", initial_backoff=0)

    parsed, usage = client.call("p", response_model=object, temperature=0.7)
    assert parsed == "parsed" and usage.api_calls == 2           # rejected + retried
    assert "temperature" in fake.kwargs[0] and "temperature" not in fake.kwargs[1]

    client.call("p", response_model=object, temperature=0.7)
    assert "temperature" not in fake.kwargs[2]                   # remembered for the model
    assert len(fake.kwargs) == 3
