"""
Module: validators.py
Pure-Python validation checks executed after LLM output and before the critic.

Each individual validator returns ``(passes: bool, reason: str | None)`` so
failures carry a human-readable explanation.  :func:`run_all_validators`
orchestrates all checks and aggregates their results.

New in optimised build
----------------------
- validate_bloom_difficulty_alignment  — bloom_level consistent with difficulty
- validate_length_parity               — correct answer not >30% longer than median distractor
- validate_source_phrase_overlap       — correct answer doesn't echo source_excerpt phrases
- AnswerPositionBalancer               — post-generation utility to remove B/C position bias
"""

import random
import re
import statistics
import threading

from .config import Settings
from .parser import ParsedDocument
from .schemas import BloomLevel, Difficulty, MCQ, MCQConfig, QuestionType


# ---------------------------------------------------------------------------
# Individual validators
# ---------------------------------------------------------------------------


def source_grounding_score(mcq: MCQ, document: ParsedDocument) -> float:
    """Fuzzy match (0.0-1.0) of ``mcq.source_excerpt`` against the source text."""
    from rapidfuzz import fuzz  # local import to keep top-level imports clean

    return fuzz.partial_ratio(mcq.source_excerpt, document.raw_text) / 100.0


def validate_source_grounding(
    mcq: MCQ,
    document: ParsedDocument,
    threshold: float = 0.85,
) -> tuple[bool, str | None]:
    """
    Check that ``mcq.source_excerpt`` is present in the source document via
    fuzzy matching.

    Uses ``rapidfuzz.fuzz.partial_ratio`` so minor whitespace or punctuation
    differences are tolerated.
    """
    score = source_grounding_score(mcq, document)
    if score >= threshold:
        return True, None
    return (
        False,
        f"source_excerpt not found in document (best match: {score:.2f})",
    )


def validate_uniqueness(
    mcq: MCQ,
    question_type: QuestionType,
) -> tuple[bool, str | None]:
    """
    Check that the number of correct options is consistent with *question_type*.

    - ``SINGLE_CORRECT``:   exactly one option must have ``is_correct=True``.
    - ``MULTIPLE_CORRECT``: at least one but not all options may be correct.
    - ``ORDERING``:         all options must have ``is_correct=False``;
                            correct_order must be present and match option labels.
    """
    correct_count = sum(1 for opt in mcq.options if opt.is_correct)
    total = len(mcq.options)

    if question_type == QuestionType.ORDERING:
        if correct_count > 0:
            return (
                False,
                "ORDERING questions must have is_correct=False on all options — "
                "the correct sequence lives in correct_order",
            )
        if not mcq.correct_order:
            return False, "ORDERING question is missing correct_order"
        labels = {opt.label for opt in mcq.options}
        if set(mcq.correct_order) != labels:
            return (
                False,
                "correct_order labels must match option labels exactly",
            )
        return True, None

    if question_type == QuestionType.SINGLE_CORRECT:
        if correct_count == 1:
            return True, None
        return (
            False,
            f"SINGLE_CORRECT question must have exactly 1 correct option, "
            f"found {correct_count}",
        )

    # MULTIPLE_CORRECT
    if correct_count == 0:
        return False, "MULTIPLE_CORRECT question has no correct options"
    if correct_count == total:
        return False, "MULTIPLE_CORRECT question has all options marked correct"
    return True, None


def validate_option_count(
    mcq: MCQ,
    expected: int,
) -> tuple[bool, str | None]:
    """Check that the MCQ has exactly *expected* options."""
    actual = len(mcq.options)
    if actual == expected:
        return True, None
    return (
        False,
        f"expected {expected} options, found {actual}",
    )


def validate_distractor_rationales(mcq: MCQ) -> tuple[bool, str | None]:
    """
    Check that every incorrect option has a non-empty ``distractor_rationale``.

    For ORDERING questions, all options are technically "incorrect" (no single
    correct answer) but each should still explain why a learner might misplace
    that step.
    """
    missing = [
        opt.label
        for opt in mcq.options
        if not opt.is_correct and not (opt.distractor_rationale or "").strip()
    ]
    if not missing:
        return True, None
    labels = ", ".join(missing)
    return (
        False,
        f"distractor_rationale missing or empty for option(s): {labels}",
    )


def validate_bloom_difficulty_alignment(
    mcq: MCQ,
) -> tuple[bool, str | None]:
    """
    Check that the MCQ's bloom_level is consistent with its difficulty.

    Allowed mappings (deliberately permissive to avoid over-rejection):
        EASY   → remember, understand, apply
                 (a simple scenario question is still 'apply' at Bloom's
                  even when the cognitive demand is low)
        MEDIUM → understand, apply, analyze
        HARD   → apply, analyze, evaluate
        EXPERT → analyze, evaluate, create
    """
    expected: dict[Difficulty, set[BloomLevel]] = {
        Difficulty.EASY:   {BloomLevel.REMEMBER, BloomLevel.UNDERSTAND, BloomLevel.APPLY},
        Difficulty.MEDIUM: {BloomLevel.UNDERSTAND, BloomLevel.APPLY, BloomLevel.ANALYZE},
        Difficulty.HARD:   {BloomLevel.APPLY, BloomLevel.ANALYZE, BloomLevel.EVALUATE},
        Difficulty.EXPERT: {BloomLevel.ANALYZE, BloomLevel.EVALUATE, BloomLevel.CREATE},
    }
    allowed = expected.get(mcq.difficulty, set())
    if mcq.bloom_level not in allowed:
        return (
            False,
            f"bloom_level '{mcq.bloom_level.value}' is inconsistent with "
            f"difficulty '{mcq.difficulty.value}' "
            f"(expected one of: {[b.value for b in allowed]})",
        )
    return True, None


def validate_length_parity(
    mcq: MCQ,
    max_ratio: float = 1.30,
) -> tuple[bool, str | None]:
    """
    Check that the correct answer option is not more than *max_ratio* times
    the median word count of the distractors.

    A ratio above 1.30 (30% longer) is a test-wiseness cue — students learn
    to pick the longest option.

    Args:
        mcq:       The MCQ to check.
        max_ratio: Maximum allowed ratio of correct-option length to median
                   distractor length. Default 1.30.

    Returns:
        ``(True, None)`` on success or ``(False, reason)`` on failure.
    """
    correct_opts = [opt for opt in mcq.options if opt.is_correct]
    distractor_opts = [opt for opt in mcq.options if not opt.is_correct]

    if not correct_opts or not distractor_opts:
        return True, None  # can't check — other validators will catch this

    correct_len = max(len(opt.text.split()) for opt in correct_opts)
    distractor_lens = [len(opt.text.split()) for opt in distractor_opts]
    median_distractor = statistics.median(distractor_lens)

    if median_distractor == 0:
        return True, None

    ratio = correct_len / median_distractor
    if ratio <= max_ratio:
        return True, None

    return (
        False,
        f"correct answer ({correct_len} words) is {ratio:.2f}x the median "
        f"distractor length ({median_distractor:.0f} words); max allowed "
        f"ratio is {max_ratio:.2f}. Expand distractors or trim correct answer.",
    )


def validate_source_phrase_overlap(
    mcq: MCQ,
    ngram_size: int = 5,
) -> tuple[bool, str | None]:
    """
    Check that the correct answer does not reproduce *ngram_size*-word n-grams
    verbatim from ``mcq.source_excerpt``.

    A match means the student can answer by phrase-matching rather than
    understanding — defeating the purpose of the question.

    Args:
        mcq:        The MCQ to check.
        ngram_size: Minimum consecutive word sequence to flag as a match.
                    Default 5.
    """
    excerpt_words = mcq.source_excerpt.lower().split()
    excerpt_ngrams: set[tuple[str, ...]] = {
        tuple(excerpt_words[i : i + ngram_size])
        for i in range(len(excerpt_words) - ngram_size + 1)
    }

    for opt in mcq.options:
        if not opt.is_correct:
            continue
        opt_words = opt.text.lower().split()
        for i in range(len(opt_words) - ngram_size + 1):
            ngram = tuple(opt_words[i : i + ngram_size])
            if ngram in excerpt_ngrams:
                phrase = " ".join(ngram)
                return (
                    False,
                    f"correct answer reproduces a {ngram_size}-gram from "
                    f"source_excerpt: '{phrase}'. Paraphrase the correct answer.",
                )

    return True, None


# Meta-commentary that belongs in a distractor_rationale or explanation, never
# in option text (a length-parity repair once padded an option with "students
# may assume voltage alone determines the power dissipated").
_RATIONALE_LEAK = re.compile(
    r"\b(?:students?|learners?|test[- ]takers?|candidates?)\s+(?:may|might|often|could|"
    r"would|tend to|commonly|sometimes|who)\b"
    r"|\b(?:a |this is a |common )?misconception\b"
    r"|\bdistractor\b"
    r"|\b(?:the )?correct (?:answer|option|choice)\b"
    r"|\b(?:this|that) (?:option|choice|answer) is (?:wrong|incorrect|correct|right)\b"
    r"|\b(?:unlike|compared (?:with|to)) (?:option|choice) [A-F]\b"
    r"|\b(?:is|are|seems?|looks?) tempting\b"
    r"|\btrick (?:option|answer|question)\b",
    re.IGNORECASE,
)
_ALL_NONE = re.compile(r"\b(?:all|none|both|neither) of (?:the )?(?:above|these|them)\b",
                       re.IGNORECASE)
_TRUE_FALSE = {"true", "false", "yes", "no", "correct", "incorrect"}
_KEY_CLAIMS = (
    re.compile(r"\b(?:correct answer|answer) is (?:option )?\(?([A-F])\)?(?![\w'])", re.IGNORECASE),
    re.compile(r"\boption \(?([A-F])\)? is (?:the )?correct\b", re.IGNORECASE),
)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_NEAR_IDENTICAL_OPTION_SCORE = 92
_TRIVIAL_WORDS = {"a", "an", "the", "i", "it", "its", "thi", "that", "of", "to", "and", "so",
                  "then", "be", "just", "only", "simply", "very"}


def validate_no_rationale_leakage(mcq: MCQ) -> tuple[bool, str | None]:
    """Option text must not contain rationale, explanation or meta-commentary."""
    leaks = [f"{opt.label}: '{m.group(0)}'" for opt in mcq.options
             if (m := _RATIONALE_LEAK.search(opt.text))]
    if not leaks:
        return True, None
    return False, f"option text contains rationale/meta language ({'; '.join(leaks)})"


def _near_identical_options(a: str, b: str) -> bool:
    """
    Same text ignoring case/punctuation, or near-identical wording with the
    same numbers. Options that differ only in a value ("1.03 V" vs "3.3 V")
    are legitimate numeric distractors, not duplicates.
    """
    from rapidfuzz import fuzz

    norm_a = re.sub(r"[^\w.\s]", "", a.lower()).strip()
    norm_b = re.sub(r"[^\w.\s]", "", b.lower()).strip()
    if norm_a == norm_b:
        return True
    if _NUMBER.findall(norm_a) != _NUMBER.findall(norm_b) \
            or fuzz.ratio(norm_a, norm_b) < _NEAR_IDENTICAL_OPTION_SCORE:
        return False
    # Parallel options that differ in a meaningful word ("in series" / "across")
    # are legitimate distractors; only trivial differences make a duplicate.
    words = lambda t: {w.rstrip("s") for w in t.replace(".", " ").split()} - _TRIVIAL_WORDS
    return not (words(norm_a) ^ words(norm_b))


def validate_unique_options(mcq: MCQ) -> tuple[bool, str | None]:
    """No two options may be the same or differ only trivially."""
    import itertools

    pairs = [f"{a.label}/{b.label}" for a, b in itertools.combinations(mcq.options, 2)
             if _near_identical_options(a.text, b.text)]
    if not pairs:
        return True, None
    return False, f"near-identical options {', '.join(pairs)}"


def validate_explanation_key_agreement(mcq: MCQ) -> tuple[bool, str | None]:
    """An explanation that names a correct option must name the keyed one."""
    key = {opt.label for opt in mcq.options if opt.is_correct}
    claimed = {m.group(1).upper() for pattern in _KEY_CLAIMS
               for m in pattern.finditer(mcq.explanation)}
    if claimed and key and not claimed <= key:
        return False, (f"explanation/key mismatch: explanation names {sorted(claimed)} "
                       f"as correct, key is {sorted(key)}")
    return True, None


def validate_no_giveaway(mcq: MCQ) -> tuple[bool, str | None]:
    """The correct option's text must not appear verbatim in the stem."""
    stem = " ".join(mcq.question.lower().split())
    for opt in mcq.options:
        text = " ".join(opt.text.lower().strip(" .").split())
        if opt.is_correct and len(text.split()) >= 3 and text in stem:
            return False, f"giveaway: correct option {opt.label} is quoted verbatim in the stem"
    return True, None


# An option "leads with" a value when, after an optional hedge word, it starts
# with a number: "About 200 hours, calculated…", "5 mA, because…", "≈ 1.1 V".
_LEADING_VALUE = re.compile(
    r"^\s*(?:(?:about|approximately|approx\.?|roughly|around|nearly|exactly|only|just|"
    r"almost|over|under|≈|~)\s*)?(\d+(?:[.,]\d+)*)\s*(%|[^\W\d_]+)?",
    re.IGNORECASE,
)


def _leading_value(text: str) -> tuple[float, str] | None:
    match = _LEADING_VALUE.match(text)
    if not match:
        return None
    number = float(match.group(1).replace(",", ""))
    unit = (match.group(2) or "").lower()
    if len(unit) > 2 and unit.endswith("s"):          # hours → hour, volts → volt
        unit = unit[:-1]
    return number, unit


def validate_distinct_answer_values(mcq: MCQ) -> tuple[bool, str | None]:
    """
    Two options must not lead with the same value ("About 200 hours, using
    peak current" / "About 200 hours, dividing capacity by average current"):
    a student choosing by value then has two answers to pick from.
    """
    seen: dict[tuple[float, str], str] = {}
    clashes = []
    for opt in mcq.options:
        value = _leading_value(opt.text)
        if value is None:
            continue
        if value in seen:
            clashes.append(f"{seen[value]}/{opt.label}")
        else:
            seen[value] = opt.label
    if not clashes:
        return True, None
    return False, f"duplicate answer values: options {', '.join(clashes)} lead with the same value"


def validate_no_all_none_of_above(mcq: MCQ) -> tuple[bool, str | None]:
    if any(_ALL_NONE.search(t) for t in [mcq.question] + [o.text for o in mcq.options]):
        return False, "uses 'all/none of the above'"
    return True, None


def validate_not_true_false(mcq: MCQ) -> tuple[bool, str | None]:
    normalized = {opt.text.strip().strip(".").lower() for opt in mcq.options}
    if normalized and normalized <= _TRUE_FALSE:
        return False, "true/false question disguised as MCQ"
    return True, None


# ---------------------------------------------------------------------------
# Post-generation utility
# ---------------------------------------------------------------------------


_LABELS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"

# "Option B", "options A and C", "choice (D)", "answers B, C or D"
_OPTION_WORD_REF = re.compile(
    r"\b(?P<word>[Oo]ptions?|[Cc]hoices?|[Aa]nswers?)(?P<sep>\s+)"
    r"(?P<letters>\(?[A-F]\)?(?:\s*(?:,|and|or|&|/)\s*\(?[A-F]\)?)*)\b"
)
# Key claims with a bare letter: "the answer is C", "C is correct".
_CLAIM_REFS = (
    re.compile(r"(\b(?:correct answer|answer|key) is \(?)([A-F])(\)?(?![\w']))", re.IGNORECASE),
    re.compile(r"(?<!\ue000)(\b)([A-F])( is (?:the )?correct\b)"),
)
# Bare bracketed labels: "[C]" or "(C)" not glued to a preceding word, e.g. f(A)
_BRACKET_REF = re.compile(r"(?<![\w(\[])([(\[])([A-F])([)\]])")


def remap_option_references(text: str | None, mapping: dict[str, str]) -> str | None:
    """
    Rewrite option-letter references in *text* using *mapping* (old → new).

    Only explicit references are rewritten ("Option B", "options A and C",
    "[C]", "(C)", "the answer is C", "C is correct") — a bare "B" is ambiguous
    and left alone. Every reference is rewritten exactly once: rewritten
    letters carry a marker until all patterns have run, so A→B, B→A swaps and
    overlapping forms ("Option (B)") are never applied twice.
    """
    if not text:
        return text
    mark = "\ue000"

    def new(letter: str) -> str:
        return mark + mapping.get(letter, letter)

    def _letters(match: re.Match) -> str:
        letters = re.sub(r"[A-F]", lambda m: new(m.group(0)), match.group("letters"))
        return f"{match.group('word')}{match.group('sep')}{letters}"

    text = _OPTION_WORD_REF.sub(_letters, text)
    for pattern in _CLAIM_REFS:
        text = pattern.sub(lambda m: m.group(1) + new(m.group(2)) + m.group(3), text)
    text = _BRACKET_REF.sub(lambda m: f"{m.group(1)}{new(m.group(2))}{m.group(3)}", text)
    return text.replace(mark, "")


class AnswerPositionBalancer:
    """
    Spread the correct answer evenly across positions A/B/C/D within a run.

    LLMs put the correct answer at B or C far too often (17 of 18 single-answer
    questions in the Applied IoT benchmark). Targets are drawn from shuffled
    blocks of all positions, so every position is used once per block.
    Distractor order is shuffled too. Option-letter references in the
    explanation and distractor rationales are remapped to the new labels.

    ORDERING questions are returned unchanged: their labels are referenced by
    ``correct_order``, and position carries no answer cue.
    """

    def __init__(self, seed: int | str | None = None) -> None:
        self._rng = random.Random(seed)
        self._targets: list[int] = []
        self._lock = threading.Lock()   # regenerated questions arrive from worker threads

    def _next_target(self, n_options: int) -> int:
        if not self._targets:
            self._targets = list(range(n_options))
            self._rng.shuffle(self._targets)
        target = self._targets.pop()
        return target if target < n_options else self._rng.randrange(n_options)

    def apply(self, mcq: MCQ) -> MCQ:
        with self._lock:
            return self._apply(mcq)

    def _apply(self, mcq: MCQ) -> MCQ:
        if mcq.question_type == QuestionType.ORDERING or not mcq.options:
            return mcq
        if len({opt.label for opt in mcq.options}) != len(mcq.options):
            return mcq  # duplicate labels: references can't be remapped safely

        correct = [opt for opt in mcq.options if opt.is_correct]
        distractors = [opt for opt in mcq.options if not opt.is_correct]
        self._rng.shuffle(distractors)

        if len(correct) == 1:
            arranged = list(distractors)
            arranged.insert(self._next_target(len(mcq.options)), correct[0])
        else:  # multiple_correct: a plain shuffle is enough
            arranged = correct + distractors
            self._rng.shuffle(arranged)

        mapping = {opt.label: _LABELS[idx] for idx, opt in enumerate(arranged)}
        new_options = [
            opt.model_copy(update={
                "label": mapping[opt.label],
                "distractor_rationale": remap_option_references(
                    opt.distractor_rationale, mapping),
            })
            for opt in arranged
        ]
        return mcq.model_copy(update={
            "options": new_options,
            "explanation": remap_option_references(mcq.explanation, mapping),
        })


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def run_all_validators(
    mcq: MCQ,
    document: ParsedDocument,
    config: MCQConfig,
    settings: Settings,
) -> tuple[bool, list[str]]:
    """
    Run all validators against *mcq* and aggregate the results.

    All validators are always executed (no short-circuit) so the caller gets
    the full picture of failures — useful for debugging and prompt tuning.

    Validators run (in order):
    1. source_grounding        — excerpt fuzzy-matched against document
    2. uniqueness              — correct option count matches question_type
    3. option_count            — matches configured num_options
    4. distractor_rationales   — all distractors have rationale text
    5. bloom_difficulty        — bloom level consistent with difficulty
    6. length_parity           — correct answer not >30% longer than distractors
    7. source_phrase_overlap   — correct answer doesn't echo source_excerpt
    8. unique_options          — no two options (near-)identical
    9. rationale_leakage       — no explanation / meta-commentary in option text
    10. explanation_key_agreement — explanation names the keyed option
    11. giveaway               — correct option not quoted verbatim in the stem
    12. all_none_of_above      — no "all/none of the above"
    13. true_false             — not a true/false question in disguise
    14. distinct_answer_values — no two options lead with the same value

    Args:
        mcq:      The MCQ to validate.
        document: The parsed source document.
        config:   Run-specific MCQ configuration (expected option count, type).
        settings: Application settings (source grounding threshold).

    Returns:
        ``(all_passed, failure_reasons)`` where *failure_reasons* is an empty
        list when *all_passed* is ``True``.
    """
    named = run_all_validators_named(mcq, document, config, settings)
    failures = [reason for _name, reason in named]
    return len(failures) == 0, failures


# Names reported by run_all_validators_named — the built-in validators a spec
# rule (spec.Rule.validator) may reference.
VALIDATOR_NAMES = frozenset({
    "source_grounding", "uniqueness", "option_count", "distractor_rationales",
    "bloom_difficulty", "length_parity", "source_phrase_overlap", "unique_options",
    "distinct_answer_values", "rationale_leakage", "explanation_key_agreement",
    "giveaway", "all_none_of_above", "true_false",
})


def run_all_validators_named(
    mcq: MCQ,
    document: ParsedDocument,
    config: MCQConfig,
    settings: Settings,
) -> list[tuple[str, str]]:
    """Same checks as :func:`run_all_validators`, as ``(check_name, reason)`` failures."""
    checks: list[tuple[str, tuple[bool, str | None]]] = [
        ("source_grounding",
         validate_source_grounding(mcq, document, settings.source_grounding_threshold)),
        # Use the MCQ's own declared question_type so ordering questions can coexist
        # with single_correct questions in the same mixed-type run.
        ("uniqueness", validate_uniqueness(mcq, mcq.question_type)),
        ("option_count", validate_option_count(mcq, config.num_options)),
        ("distractor_rationales", validate_distractor_rationales(mcq)),
        ("bloom_difficulty", validate_bloom_difficulty_alignment(mcq)),
        ("length_parity", validate_length_parity(mcq)),
        ("source_phrase_overlap", validate_source_phrase_overlap(mcq)),
        ("unique_options", validate_unique_options(mcq)),
        ("distinct_answer_values", validate_distinct_answer_values(mcq)),
        ("rationale_leakage", validate_no_rationale_leakage(mcq)),
        ("explanation_key_agreement", validate_explanation_key_agreement(mcq)),
        ("giveaway", validate_no_giveaway(mcq)),
        ("all_none_of_above", validate_no_all_none_of_above(mcq)),
        ("true_false", validate_not_true_false(mcq)),
    ]
    return [(name, reason) for name, (passes, reason) in checks if not passes and reason]