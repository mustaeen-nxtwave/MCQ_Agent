"""
Module: arithmetic.py
Deterministic verification of stated calculations in generated text.

    "P = 12 V × 0.5 A = 6 W"   "24 × 16 / 24 = 16 V"   "(10 × 20) / (10 + 20) ≈ 6.67 Ω"

Text is tokenised (numbers, + − × ÷ * / ·, parentheses, = ≈, %, and one unit
word directly after a number) and every "=" / "≈" is checked by evaluating the
complete expression on each side with a small recursive-descent parser:
operator precedence, parentheses, unary signs and percentages are supported;
nothing is ever passed to eval or executed.

Each equality ends up as one of
  verified    — both sides parse fully and agree (within rounding of the stated
                value, 2 %, or a unit-prefix factor of 10^±3 / 10^±6);
  wrong       — both sides parse fully and disagree;
  unverified  — something the parser cannot read with confidence is involved
                (powers such as 12², roots, functions, a dangling operator, a
                division by zero …). Unverified is never reported as wrong.
Equalities between a variable name and a value ("R = 10 Ω"), or between two
plain numbers, are not calculations and are skipped. A statement never continues
across a line break, and a "- " / "* " opening a line is a bullet, not an operator.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_TOKEN = re.compile(r"""
    (?P<num>\d+(?:\.\d+)?)
  | (?P<op>[+\-−×*/÷·⋅])
  | (?P<lp>\()
  | (?P<rp>\))
  | (?P<eq>[=≈])
  | (?P<pct>%)
  | (?P<sup>[²³¹⁰⁴⁵⁶⁷⁸⁹^√∛π∑∫!√])
  | (?P<word>[^\W\d_][\wΩµμ°']*)
  | (?P<nl>\n)
  | (?P<space>[^\S\n]+)
  | (?P<other>.)
""", re.VERBOSE)
_OPS = {"+": "+", "-": "-", "−": "-", "×": "*", "*": "*", "·": "*", "⋅": "*", "/": "/", "÷": "/",
        "x": "*", "X": "*"}
# Words that follow numbers in prose but are never units ("33.3 and 5 × 2 = 11").
# ("a" is deliberately absent: A is amperes.)
_NOT_UNITS = {"and", "or", "but", "so", "the", "an", "is", "are", "was", "were", "be",
              "to", "of", "in", "on", "at", "for", "by", "as", "if", "then", "than", "with",
              "which", "that", "this", "from", "into", "per", "because", "while", "when",
              "where", "since", "giving", "gives", "yields", "making", "means", "not", "times"}
_THOUSANDS = re.compile(r"(?<=\d)[,    ](?=\d{3}(?!\d))")


@dataclass
class _Tok:
    kind: str          # num op lp rp eq pct sup unit word other
    text: str
    start: int


@dataclass
class ArithmeticReport:
    wrong: list[str] = field(default_factory=list)
    verified: list[str] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)
    verified_values: list[float] = field(default_factory=list)   # both sides of verified ones


class _Unparsable(Exception):
    pass


def _tokenise(text: str) -> list[_Tok]:
    raw = [_Tok(m.lastgroup, m.group(), m.start()) for m in _TOKEN.finditer(text)
           if m.lastgroup != "space"]
    # A line break ends a statement; "- ", "* " or "− " opening a line is a bullet
    # marker, not an operator ("1200 ÷ 8 = 150\n- 30 hours" is two lines, not 150 − 30).
    for i, tok in enumerate(raw):
        if tok.kind == "op" and tok.text in "-−*" and (i == 0 or raw[i - 1].kind == "nl") \
                and text[tok.start + 1: tok.start + 2] in (" ", "\t"):
            tok.kind = "other"
    for i, tok in enumerate(raw):                        # "5 x 3": x as multiplication
        if tok.kind == "word" and tok.text in ("x", "X") and 0 < i < len(raw) - 1 \
                and raw[i - 1].kind in ("num", "word", "rp", "pct") \
                and raw[i + 1].kind in ("num", "lp"):
            if raw[i - 1].kind != "word" or (i > 1 and raw[i - 2].kind == "num"):
                tok.kind = "op"
    for i, tok in enumerate(raw):                        # one unit word right after a number
        if tok.kind == "word" and i > 0 and raw[i - 1].kind in ("num", "pct", "rp")                 and tok.text.lower() not in _NOT_UNITS:
            tok.kind = "unit"
    return raw


class _Parser:
    """Recursive descent over tokens[lo:hi]; each method returns (value, next index, had_op)."""

    def __init__(self, toks: list[_Tok], hi: int) -> None:
        self.t, self.hi = toks, hi

    def kind(self, i: int) -> str | None:
        return self.t[i].kind if i < self.hi else None

    def expr(self, i: int):
        value, i, had = self.term(i)
        while self.kind(i) == "op" and _OPS[self.t[i].text] in "+-":
            try:
                rhs, j, _ = self.term(i + 1)
            except _Unparsable:
                break
            value = value + rhs if _OPS[self.t[i].text] == "+" else value - rhs
            i, had = j, True
        return value, i, had

    def term(self, i: int):
        value, i, had = self.factor(i)
        while self.kind(i) == "op" and _OPS[self.t[i].text] in "*/":
            try:
                rhs, j, _ = self.factor(i + 1)
            except _Unparsable:
                break
            if _OPS[self.t[i].text] == "/":
                if rhs == 0:
                    raise _Unparsable("division by zero")
                value /= rhs
            else:
                value *= rhs
            i, had = j, True
        return value, i, had

    def factor(self, i: int):
        kind = self.kind(i)
        if kind == "op" and _OPS[self.t[i].text] in "+-":
            value, j, had = self.factor(i + 1)
            return (-value if _OPS[self.t[i].text] == "-" else value), j, had
        if kind == "num":
            value, i = float(self.t[i].text), i + 1
        elif kind == "lp":
            value, i, had = self.expr(i + 1)
            if self.kind(i) != "rp":
                raise _Unparsable("unbalanced parenthesis")
            i += 1
            if self.kind(i) == "unit":
                i += 1
            return value, i, had
        else:
            raise _Unparsable(f"unexpected {self.t[i].text if kind else 'end'}")
        if self.kind(i) == "pct":
            value, i = value / 100, i + 1
        if self.kind(i) == "unit":
            i += 1
        return value, i, False


_BOUNDARY = {"eq", "word", "other", "lp", "nl"}


def _left(toks: list[_Tok], eq: int, floor: int):
    """The longest complete expression ending just before toks[eq] → (value, start, had_op);
    None when the left side is not a number-like expression; raises _Unparsable when it
    looks like a calculation that cannot be read with confidence."""
    best = None
    for start in range(eq - 1, floor - 1, -1):
        if start > 0 and toks[start - 1].kind not in _BOUNDARY:
            continue
        prev = toks[start - 1] if start > 0 else None
        if prev is not None and prev.kind == "word" and toks[start].kind == "lp"                 and prev.start + len(prev.text) == toks[start].start:
            raise _Unparsable("function call")          # sqrt(16), sin(30) …
        try:
            value, end, had = _Parser(toks, eq).expr(start)
        except _Unparsable:
            continue
        if end == eq:
            best = (value, start, had)
    if best is not None:
        return best
    numeric = any(t.kind == "num" for t in toks[max(floor, eq - 8):eq])
    if numeric and toks[eq - 1].kind in ("num", "unit", "rp", "pct", "sup"):
        raise _Unparsable("left side")
    return None


def _right(toks: list[_Tok], eq: int):
    """The longest complete expression starting just after toks[eq] → (value, end, had_op)."""
    if eq + 1 >= len(toks) or toks[eq + 1].kind not in ("num", "lp", "op"):
        return None
    value, end, had = _Parser(toks, len(toks)).expr(eq + 1)
    if end < len(toks) and (toks[end].kind == "sup" or (
            toks[end].kind == "op" and _OPS[toks[end].text] in "*/")):
        raise _Unparsable("right side continues")
    return value, end, had


def _agree(actual: float, claimed: float, claimed_text: str, percent: bool) -> bool:
    single = re.fullmatch(r"\s*-?\d+(?:\.(\d+))?\s*\S{0,3}\s*%?\s*", claimed_text)
    decimals = len(single.group(1) or "") if single else 2
    candidates = [claimed] + ([claimed * 100] if percent else [])
    for value in candidates:
        tolerance = max(0.5 * 10 ** -decimals, 0.02 * abs(actual))
        for k in (0, 3, -3, 6, -6):
            if abs(actual * 10 ** k - value) <= max(tolerance * 10 ** k, 0.5 * 10 ** -decimals):
                return True
    return False


def verify_arithmetic(text: str) -> ArithmeticReport:
    """Check every stated equality in *text* (see module docstring)."""
    report = ArithmeticReport()
    text = _THOUSANDS.sub("", text)
    toks = _tokenise(text)
    floor = 0
    for eq, tok in enumerate(toks):
        if tok.kind != "eq":
            continue
        snippet_start = toks[max(floor, eq - 12)].start
        try:
            left = _left(toks, eq, floor) if eq > floor else None
            right = _right(toks, eq)
        except _Unparsable:
            end = toks[min(eq + 4, len(toks) - 1)]
            report.unverified.append(text[snippet_start:end.start + len(end.text)].strip())
            floor = eq + 1
            continue
        floor = eq + 1
        if left is None or right is None or not (left[2] or right[2]):
            continue                                    # assignment / plain values
        (lv, ls, _), (rv, re_, _) = left, right
        statement = text[toks[ls].start:toks[re_ - 1].start + len(toks[re_ - 1].text)].strip()
        claimed_text = text[toks[eq + 1].start:toks[re_ - 1].start + len(toks[re_ - 1].text)]
        percent = toks[re_ - 1].kind == "pct" or (
            re_ - 2 > eq and toks[re_ - 1].kind == "unit" and toks[re_ - 2].kind == "pct")
        if _agree(lv, rv, claimed_text, percent) or _agree(rv, lv, "", False):
            report.verified.append(statement)
            report.verified_values += [lv, rv]
        else:
            report.wrong.append(f"{statement} (left side is {lv:g}, right side is {rv:g})")
    return report


def check_arithmetic(text: str) -> list[str]:
    """Stated calculations that are wrong (unverifiable ones are never included)."""
    return verify_arithmetic(text).wrong
