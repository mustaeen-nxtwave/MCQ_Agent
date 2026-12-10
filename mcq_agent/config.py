"""
Module: config.py
Loads application configuration from config.yaml and environment variables.

Per-stage model overrides
--------------------------
Each pipeline stage (analyzer, generator, critic) can use a different
provider + model. This is controlled by six new optional fields:

    analyzer_provider / analyzer_model
    generator_provider / generator_model
    critic_provider    / critic_model

If any of these is None it falls back to the global ``provider`` / ``model``.
This lets you run a premium model (Opus) for the once-cached Analyzer while
keeping a fast cheap model (Llama 8B) for the per-MCQ Critic.

Provider "auto" and default models
----------------------------------
``provider: auto`` (the default) picks the provider from the API keys present
after .env is loaded — see resolve_provider(). A stage with no explicit model
(``model`` or its per-stage model) uses ``default_models[<its provider>]``.

Pricing
-------
Cost reporting uses, per stage: the stage's pricing block if config.yaml sets
it explicitly, otherwise ``model_pricing[<stage model>]``. A model with no
known price is *unpriced*: reports show its tokens with "cost unknown" and a
null cost, never a guessed dollar figure.

SQLite concept-map cache
------------------------
The Analyzer result is cached in SQLite keyed by MD5 of the source file.
See storage.py for the full explanation.
"""

import os
import re
from enum import Enum
from pathlib import Path
from typing import Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .schemas import Difficulty, QuestionType


class Provider(str, Enum):
    ANTHROPIC  = "anthropic"
    GROQ       = "groq"
    OPENROUTER = "openrouter"
    OPENAI     = "openai"


AUTO_PROVIDER = "auto"


class Pricing(BaseModel):
    """USD per 1M tokens. None in either field = unpriced (cost unknown)."""
    model_config = ConfigDict(extra="forbid")
    input_per_million_tokens: float | None = 0.59
    output_per_million_tokens: float | None = 0.79

    @property
    def priced(self) -> bool:
        return (self.input_per_million_tokens is not None
                and self.output_per_million_tokens is not None)


UNPRICED = Pricing(input_per_million_tokens=None, output_per_million_tokens=None)

# Built-in default model per provider (config.yaml default_models entries are
# merged over these). Groq keeps its historical default.
DEFAULT_MODELS: dict[Provider, str] = {
    Provider.ANTHROPIC: "claude-opus-5-5",
    Provider.OPENAI: "gpt-6.2-sol",
    Provider.GROQ: "llama-3.3-70b-versatile",
}

# Built-in per-model prices (config.yaml model_pricing entries are merged over
# these). Only prices documented in this repo are filled in; the two default
# models have no official price here yet, so they are unpriced until supplied.
DEFAULT_MODEL_PRICING: dict[str, Pricing] = {
    "llama-3.3-70b-versatile": Pricing(input_per_million_tokens=0.59,
                                       output_per_million_tokens=0.79),
    "claude-opus-5-5": UNPRICED,
    "gpt-6.2-sol": UNPRICED,
}


class BloomTemperatures(BaseModel):
    """Per-Bloom-level generation temperature (GUI spec §3.4 / Open Item #5).

    Defines the schema the Model tab binds to. Defaults follow the spec matrix
    (lower = more constrained recall, higher = more creative synthesis).
    """
    model_config = ConfigDict(extra="forbid")
    remember: float = Field(default=0.5, ge=0.0, le=1.0)
    understand: float = Field(default=0.6, ge=0.0, le=1.0)
    apply: float = Field(default=0.7, ge=0.0, le=1.0)
    analyze: float = Field(default=0.7, ge=0.0, le=1.0)
    evaluate: float = Field(default=0.8, ge=0.0, le=1.0)
    create: float = Field(default=0.9, ge=0.0, le=1.0)


class DuplicateDetection(BaseModel):
    """In-run duplicate gate, applied before the (paid) Critic call.

    Layer 1 (wording): a candidate is a duplicate of an accepted question when
    ANY rule fires (rapidfuzz token_set_ratio scores, 0-100):
      1. stem+options composite  >= composite_threshold
      2. composite >= composite_with_answer_threshold
         AND correct-answer text >= answer_threshold
      3. stem >= stem_threshold AND composite >= stem_with_composite_threshold
    Defaults were calibrated on the 32-question Applied IoT benchmark
    (6/8 duplicate questions caught, 0 false positives) — re-tune per subject.
    """
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    composite_threshold: float = Field(default=80, ge=0, le=100)
    composite_with_answer_threshold: float = Field(default=70, ge=0, le=100)
    answer_threshold: float = Field(default=70, ge=0, le=100)
    stem_threshold: float = Field(default=88, ge=0, le=100)
    stem_with_composite_threshold: float = Field(default=75, ge=0, le=100)
    # Concept-level layer (similarity.find_concept_duplicate): content-word
    # overlap of concept_tested + stem + answer; uncertain pairs go to an LLM judge.
    concept_check: bool = True
    concept_overlap_threshold: float = Field(default=0.35, ge=0, le=1)
    concept_overlap_definite: float = Field(default=0.8, ge=0, le=1)   # used without a judge
    llm_judge: bool = True
    max_judge_calls_per_question: int = Field(default=2, ge=0, le=10)


_STAGE_PRICING_FIELD = {"analyzer": "pricing", "generator": "generator_pricing",
                        "critic": "critic_pricing"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="forbid")

    # -- Global provider / model (fallback for any stage without an override) --
    # "auto" = choose from the API keys in .env (resolve_provider()).
    provider: Provider | Literal["auto"] = AUTO_PROVIDER
    # Used by "auto" when both ANTHROPIC_API_KEY and OPENAI_API_KEY are set.
    provider_preference: Provider = Provider.ANTHROPIC
    # None = default_models[<provider>].
    model: str | None = None
    default_models: dict[Provider, str] = Field(default_factory=lambda: dict(DEFAULT_MODELS))

    # -- Per-stage overrides (None = use global above) -------------------------
    analyzer_provider: Provider | None = None
    analyzer_model: str | None = None

    generator_provider: Provider | None = None
    generator_model: str | None = None

    critic_provider: Provider | None = None
    critic_model: str | None = None

    # -- Question generation --------------------------------------------------
    num_questions: int = Field(default=10, ge=1, le=500)
    difficulty: Difficulty = Difficulty.MEDIUM
    question_type: QuestionType = QuestionType.SINGLE_CORRECT
    num_options: int = Field(default=4, ge=3, le=6)
    include_explanations: bool = True
    topic_filter: list[str] | None = None
    over_generation_factor: float = Field(default=1.5, ge=1.0, le=3.0)
    max_regeneration_attempts: int = Field(default=1, ge=0, le=3)

    # -- Quality control ------------------------------------------------------
    source_grounding_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    duplicate_detection: DuplicateDetection = Field(default_factory=DuplicateDetection)
    # Rebalance the correct-answer position (A/B/C/D) across a run to remove
    # the LLM's B/C bias. Option-letter references in explanations are remapped.
    balance_answer_positions: bool = True

    # -- Temperatures ---------------------------------------------------------
    temperature: float = Field(default=0.7, ge=0.0, le=1.0)
    critic_temperature: float = Field(default=0.2, ge=0.0, le=1.0)
    analyzer_temperature: float = Field(default=0.2, ge=0.0, le=1.0)

    # Per-Bloom-level generation temperature (Model tab §3.4), consumed by the
    # Generator when enable_per_bloom_generation is True.
    bloom_temperatures: BloomTemperatures = Field(default_factory=BloomTemperatures)

    # When True, the Generator makes one call per active Bloom level (each at its
    # bloom_temperatures value). When False (default), it makes a single batched
    # call at the flat `temperature` — the original, cheaper behaviour. Toggle for
    # A/B testing the cost/quality trade-off (scripts/ab_bloom_tokens.py).
    enable_per_bloom_generation: bool = False

    # -- Token budgets --------------------------------------------------------
    max_tokens: int = Field(default=16000, ge=1)
    critic_max_tokens: int = Field(default=4000, ge=1)
    analyzer_max_tokens: int = Field(default=6000, ge=1)

    # -- Guarantee-n ----------------------------------------------------------
    guarantee_n_retries: int = Field(default=5, ge=0, le=20)
    # Number of questions to generate per concept-batch call.
    # The pipeline divides concepts into groups and runs one Generator call
    # per group, each targeting batch_size questions.
    # Keep at 15 — fits comfortably within 16k output token budget.
    batch_size: int = Field(default=15, ge=5, le=50)
    # Deprecated — superseded by batch_size. Kept for backwards compat.
    max_candidates_per_call: int = Field(default=20, ge=5, le=200)

    # -- Source linter thresholds ---------------------------------------------
    linter_min_words: int = Field(default=300, ge=0)
    linter_min_sections: int = Field(default=2, ge=0)
    linter_min_words_per_section: int = Field(default=50, ge=0)
    linter_min_concept_density: float = Field(default=0.3, ge=0.0)
    linter_fail_on_warn: bool = False

    # -- Retry / rate-limit / timeouts ----------------------------------------
    api_max_retries: int = Field(default=3, ge=0)
    api_retry_initial_backoff: float = Field(default=2.0, ge=0.0)
    # Per-request timeout. None = scale with the request's max_tokens:
    #   base + max_tokens / min_tokens_per_second
    # (critic 4000 → 160 s, generator 16000 → 460 s at the defaults). A request
    # exceeding it is retried (counted as a retry event) instead of hanging.
    request_timeout_seconds: float | None = Field(default=None, gt=0)
    request_timeout_base_seconds: float = Field(default=60.0, gt=0)
    request_timeout_min_tokens_per_second: float = Field(default=40.0, gt=0)

    # -- Prompt caching (Anthropic) -------------------------------------------
    # Caches the Generator's source + concept-map prefix, which is identical on
    # every generation call in a run. "1h" costs 2x on write (vs 1.25x) and
    # suits runs whose generation calls are more than 5 minutes apart.
    prompt_caching: bool = True
    prompt_cache_ttl: Literal["5m", "1h"] = "5m"

    # -- Chunked source analysis (objectives.py) ------------------------------
    # Sections are packed into chunks of at most this many characters (one
    # unit per chunk); each chunk is one small structured analysis call, so
    # long documents never need one enormous output.
    analysis_chunk_chars: int = Field(default=12000, ge=1000)
    # Per-chunk analysis output. Analysis v4 (variation, taught, derived) needs more than
    # the original 4000: live chunks of ~12K source chars were truncated at 4000.
    analysis_max_tokens: int = Field(default=8000, ge=500)
    analysis_max_concepts_per_chunk: int = Field(default=8, ge=1, le=30)
    analysis_max_objectives_per_chunk: int = Field(default=8, ge=1, le=30)
    # Ceiling on an objective's capacity (distinct assessment points → families);
    # the Analyzer's own estimate is used when lower. Conservative by design.
    analysis_max_objective_capacity: int = Field(default=5, ge=1, le=50)
    # Ceiling on an objective's variant feasibility (distinct versions per difficulty).
    analysis_max_variant_feasibility: int = Field(default=5, ge=1, le=20)

    # -- Blueprint-driven authoring (authoring.py) budgets ---------------------
    # Per question slot (one version of one family):
    #   generation_max_attempts — fresh generations (the first + regenerations)
    #   generation_max_repairs  — targeted repairs allowed within one generation
    #   critic_max_retries      — extra Critic calls when one fails (API/schema),
    #                             after the client's own transport retries
    # A slot that exhausts its budget is reported as failed, never substituted.
    generation_max_attempts: int = Field(default=3, ge=1, le=10)
    generation_max_repairs: int = Field(default=1, ge=0, le=5)
    # Correct-option shortening repairs per generation (used only when answer-length
    # imbalance is the sole failure; see authoring.shortening_problem).
    generation_max_length_repairs: int = Field(default=1, ge=0, le=3)
    critic_max_retries: int = Field(default=1, ge=0, le=5)

    # -- Throughput / repair ---------------------------------------------------
    # Independent questions are critiqued (and repaired) concurrently. 1 = serial.
    critic_concurrency: int = Field(default=4, ge=1, le=16)
    # Repair a failed question with a targeted fix (reframer class A-E) as soon
    # as it fails, instead of regenerating it or deferring to the end of the run.
    inline_repair: bool = True

    # -- Pricing ---------------------------------------------------------------
    # Per-model prices, looked up by each stage's resolved model.
    model_pricing: dict[str, Pricing] = Field(
        default_factory=lambda: dict(DEFAULT_MODEL_PRICING))
    # Per-stage overrides: used only when set explicitly in config.yaml.
    pricing: Pricing = Field(default_factory=Pricing)           # analyzer
    generator_pricing: Pricing = Field(default_factory=Pricing) # generator
    critic_pricing: Pricing = Field(default_factory=Pricing)    # critic

    # -- Question type mix ----------------------------------------------------
    # When True: generator produces a mix of single_correct, ordering, and
    # code-snippet-based questions instead of a single uniform type.
    # Ordering questions cover step-sequencing (procedures, workflows).
    # Code-snippet questions embed a code block in the question stem.
    # The primary question_type in MCQConfig becomes the majority type (~60%).
    mixed_question_types: bool = False

    # -- Cloud storage (Supabase) ---------------------------------------------
    # Set to true after configuring SUPABASE_URL and SUPABASE_KEY in .env
    enable_supabase: bool = False
    # Similarity score (0–100) above which a question is dropped by the gate.
    # Lower = stricter deduplication.  Matches the CLI tool's default.
    supabase_similarity_threshold: int = 80

    # -- Output ---------------------------------------------------------------
    output_format: str = "json"
    include_rejected_in_output: bool = False

    # -- Logging --------------------------------------------------------------
    log_level: str = "INFO"
    log_db_path: str = "logs/runs.db"

    # -- Paths ----------------------------------------------------------------
    # Assessment spec (subject, units, pools, tags, prompt examples). None = the
    # subject-neutral defaults in generator.DEFAULT_PROMPT_EXAMPLES.
    spec_file: str | None = None
    prompts_dir: str = "prompts"
    # None disables few-shot examples. A configured path that does not exist
    # is logged as a warning (it used to fall back to "[]" silently).
    few_shot_examples_file: str | None = "prompts/few_shot_examples.json"

    @field_validator("provider_preference", mode="after")
    @classmethod
    def _check_preference(cls, value: Provider) -> Provider:
        if value not in (Provider.ANTHROPIC, Provider.OPENAI):
            raise ValueError("provider_preference must be 'anthropic' or 'openai'")
        return value

    @field_validator("default_models", mode="after")
    @classmethod
    def _merge_default_models(cls, value: dict[Provider, str]) -> dict[Provider, str]:
        return {**DEFAULT_MODELS, **value}

    @field_validator("model_pricing", mode="after")
    @classmethod
    def _merge_model_pricing(cls, value: dict[str, Pricing]) -> dict[str, Pricing]:
        return {**DEFAULT_MODEL_PRICING, **value}

    # -----------------------------------------------------------------------
    # Stage resolution helpers
    # -----------------------------------------------------------------------

    def resolved_provider(self) -> Provider:
        if self.provider == AUTO_PROVIDER:
            raise RuntimeError("provider is 'auto' and has not been resolved yet — "
                               "call config.resolve_provider(settings) first")
        return self.provider

    def default_model_for(self, provider: Provider) -> str:
        try:
            return self.default_models[provider]
        except KeyError:
            raise ValueError(
                f"No model set for provider {provider.value!r}: set `model` (or a per-stage "
                f"model) in config.yaml, or add {provider.value} under default_models."
            ) from None

    def resolved_model(self) -> str:
        return self.model or self.default_model_for(self.resolved_provider())

    def resolved_analyzer_provider(self) -> Provider:
        return self.analyzer_provider or self.resolved_provider()

    def resolved_analyzer_model(self) -> str:
        return (self.analyzer_model or self.model
                or self.default_model_for(self.resolved_analyzer_provider()))

    def resolved_generator_provider(self) -> Provider:
        return self.generator_provider or self.resolved_provider()

    def resolved_generator_model(self) -> str:
        return (self.generator_model or self.model
                or self.default_model_for(self.resolved_generator_provider()))

    def resolved_critic_provider(self) -> Provider:
        return self.critic_provider or self.resolved_provider()

    def resolved_critic_model(self) -> str:
        return (self.critic_model or self.model
                or self.default_model_for(self.resolved_critic_provider()))

    # -----------------------------------------------------------------------
    # Pricing / reporting helpers
    # -----------------------------------------------------------------------

    def stage_pricing(self, stage: Literal["analyzer", "generator", "critic"]) -> Pricing:
        """Prices for *stage*: its explicit pricing block, else its model's entry
        in model_pricing, else UNPRICED (never a default guess)."""
        field = _STAGE_PRICING_FIELD[stage]
        if field in self.model_fields_set:
            return getattr(self, field)
        model = getattr(self, f"resolved_{stage}_model")()
        return self.model_pricing.get(model, UNPRICED)

    def models_report(self) -> dict[str, dict[str, str]]:
        """Provider and model per stage, as recorded in run metrics."""
        return {stage: {"provider": getattr(self, f"resolved_{stage}_provider")().value,
                        "model": getattr(self, f"resolved_{stage}_model")()}
                for stage in ("analyzer", "generator", "critic")}


# ---------------------------------------------------------------------------
# Provider → env var mapping
# ---------------------------------------------------------------------------

_PROVIDER_KEY_ENV: dict[Provider, tuple[str, str]] = {
    Provider.ANTHROPIC:  ("ANTHROPIC_API_KEY",  "sk-ant-"),
    Provider.GROQ:       ("GROQ_API_KEY",        "gsk_"),
    Provider.OPENROUTER: ("OPENROUTER_API_KEY",  "sk-or-"),
    Provider.OPENAI:     ("OPENAI_API_KEY",      "sk-"),
}

# Template values such as "sk-ant-xxxxxxxx" or "your-key" count as unset.
_PLACEHOLDER_KEY = re.compile(
    r"x{6,}|^your[-_ ]|your[-_ ]?(?:[a-z]+[-_ ])*key|change[-_ ]?me|replace[-_ ]?me|^<.*>$|^\.\.\.$",
    re.IGNORECASE,
)


def _usable_key(value: str | None) -> bool:
    value = (value or "").strip().strip("\"'")
    return bool(value) and not _PLACEHOLDER_KEY.search(value)


def _auto_choice(settings: "Settings", env: dict[str, str]) -> tuple[Provider, str]:
    """(provider, reason) for provider "auto" given the environment *env*."""
    anthropic_var = _PROVIDER_KEY_ENV[Provider.ANTHROPIC][0]
    openai_var = _PROVIDER_KEY_ENV[Provider.OPENAI][0]
    has_anthropic = _usable_key(env.get(anthropic_var))
    has_openai = _usable_key(env.get(openai_var))
    if has_anthropic and has_openai:
        preferred = Provider(settings.provider_preference)
        return preferred, f"both keys set; provider_preference={preferred.value}"
    if has_anthropic:
        return Provider.ANTHROPIC, f"from {anthropic_var}"
    if has_openai:
        return Provider.OPENAI, f"from {openai_var}"
    raise EnvironmentError(
        f"provider is 'auto' but no API key was found: set {anthropic_var} or {openai_var} "
        "in .env (empty and placeholder values are ignored), or set provider explicitly "
        "in config.yaml."
    )


def resolve_provider(
    settings: "Settings",
    env_path: Path = Path(".env"),
    env: dict[str, str] | None = None,
) -> tuple["Settings", str]:
    """
    Return (settings with a concrete provider, startup line).

    provider "auto": only an Anthropic key → anthropic; only an OpenAI key →
    openai; both → provider_preference; neither → EnvironmentError naming both
    variables. An explicit provider is kept. *env* defaults to os.environ after
    loading *env_path*. Keys are only tested for presence, never echoed.
    """
    if env is None:
        load_dotenv(dotenv_path=env_path)
        env = dict(os.environ)
    if settings.provider == AUTO_PROVIDER:
        provider, reason = _auto_choice(settings, env)
        settings = settings.model_copy(update={"provider": provider})
    else:
        reason = "set in config.yaml"
    line = (f"Provider: {settings.resolved_provider().value} ({reason}), "
            f"model: {settings.resolved_model()}")
    return settings, line


def load_config(config_path: Path = Path("config.yaml")) -> Settings:
    if not config_path.exists():
        raise FileNotFoundError(f"Configuration file not found: {config_path}")
    with config_path.open("r", encoding="utf-8") as fh:
        raw: dict = yaml.safe_load(fh) or {}
    return Settings.model_validate(raw)


def load_dotenv_and_get_api_key(
    provider: Provider,
    env_path: Path = Path(".env"),
) -> str:
    load_dotenv(dotenv_path=env_path)
    env_var, expected_prefix = _PROVIDER_KEY_ENV[Provider(provider)]
    api_key = os.environ.get(env_var, "").strip()
    if not _usable_key(api_key):
        raise EnvironmentError(
            f"{env_var} is not set (or is a placeholder). "
            f"Add it to .env (expected prefix: {expected_prefix!r})."
        )
    return api_key