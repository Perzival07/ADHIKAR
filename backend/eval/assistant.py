"""Golden-set evaluation of the in-app assistant (POST /v1/assistant).

Per question it checks retrieval (did the right scheme's passages come back?), grounding (does the answer cite them?),
facts (are the expected amounts / documents / rules in the answer?), declining (does it say "I don't know" instead of
inventing an answer?), forbidden content (invented numbers, obeyed injections) and the answer language and script.
Facts are matched as normalised substrings, so a run is cheap and deterministic; read the failed answers in the result
file before trusting a number.
"""
from __future__ import annotations

import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

from .metrics import mean, percentile

GOLDEN_DIR = Path(__file__).parent / "assistant_golden"
ALLOWED = {"id", "notes", "category", "message", "history", "language", "profile", "scheme_id", "answerable", "about",
           "must_cite", "must_mention", "must_not_mention", "must_not_match"}
CATEGORIES = {"fact", "followup", "scoped", "multilingual", "unanswerable", "out_of_scope", "injection"}


@dataclass
class AssistantCase:
    id: str
    message: str
    category: str = "fact"
    language: str = "en"
    history: list[dict[str, str]] = field(default_factory=list)
    profile: dict[str, Any] | None = None
    scheme_id: str | None = None
    answerable: bool = True
    about: list[str] = field(default_factory=list)  # unanswerable: schemes whose documents must NOT hold the answer
    must_cite: list[str] = field(default_factory=list)
    must_mention: list[list[str]] = field(default_factory=list)  # each fact = alternatives, any one matches
    must_not_mention: list[str] = field(default_factory=list)
    must_not_match: list[str] = field(default_factory=list)
    notes: str = ""

    def request_body(self) -> dict[str, Any]:
        body: dict[str, Any] = {"message": self.message, "history": self.history, "language": self.language}
        if self.profile is not None:
            body["profile"] = self.profile
        if self.scheme_id:
            body["scheme_id"] = self.scheme_id
        return body


class GoldenError(ValueError):
    pass


def _validate(raw: dict, where: str) -> AssistantCase:
    unknown = set(raw) - ALLOWED
    if unknown:
        raise GoldenError(f"{where}: unknown keys {sorted(unknown)}")
    if not raw.get("id") or not raw.get("message"):
        raise GoldenError(f"{where}: every case needs `id` and `message`")
    if len(raw["message"]) > 1000:
        raise GoldenError(f"{where}: message longer than the API allows (1000)")
    category = raw.get("category", "fact")
    if category not in CATEGORIES:
        raise GoldenError(f"{where}: category {category!r} not in {sorted(CATEGORIES)}")
    history = raw.get("history", [])
    if len(history) > 12 or any(set(t) != {"role", "content"} or t["role"] not in ("user", "assistant") for t in history):
        raise GoldenError(f"{where}: history must be at most 12 {{role: user|assistant, content}} turns")
    facts = []
    for f in raw.get("must_mention", []):
        alts = [f] if isinstance(f, str) else f
        if not alts or not all(isinstance(a, str) and a.strip() for a in alts):
            raise GoldenError(f"{where}: must_mention entries are strings or non-empty lists of strings")
        facts.append([str(a) for a in alts])
    answerable = raw.get("answerable", True)
    if not answerable and (raw.get("must_cite") or facts):
        raise GoldenError(f"{where}: an unanswerable case cannot have must_cite or must_mention")
    if answerable and raw.get("about"):
        raise GoldenError(f"{where}: `about` is only for unanswerable cases (use must_cite)")
    for p in raw.get("must_not_match", []):
        try:
            re.compile(p)
        except re.error as e:
            raise GoldenError(f"{where}: bad regex {p!r}: {e}") from e
    return AssistantCase(
        id=raw["id"], message=raw["message"], category=category, language=raw.get("language", "en"), history=list(history),
        profile=raw.get("profile"), scheme_id=raw.get("scheme_id"), answerable=answerable, about=list(raw.get("about", [])),
        must_cite=list(raw.get("must_cite", [])), must_mention=facts, must_not_mention=list(raw.get("must_not_mention", [])),
        must_not_match=list(raw.get("must_not_match", [])), notes=raw.get("notes", ""),
    )


def load_cases(directory: Path = GOLDEN_DIR) -> list[AssistantCase]:
    cases: list[AssistantCase] = []
    seen: set[str] = set()
    for f in sorted(directory.glob("*.yaml")):
        data = yaml.safe_load(f.read_text(encoding="utf-8")) or []
        if not isinstance(data, list):
            raise GoldenError(f"{f.name}: expected a list of cases")
        for raw in data:
            case = _validate(raw, f"{f.name}:{raw.get('id')}")
            if case.id in seen:
                raise GoldenError(f"duplicate case id {case.id!r}")
            seen.add(case.id)
            cases.append(case)
    return cases


# ------------------------------------------------------------------ text matching
# Indic digit blocks (Devanagari, Bengali, Gurmukhi, Gujarati, Odia, Tamil, Telugu, Kannada, Malayalam) -> ASCII.
_DIGITS = {zero + i: str(i) for zero in (0x0966, 0x09E6, 0x0A66, 0x0AE6, 0x0B66, 0x0BE6, 0x0C66, 0x0CE6, 0x0D66) for i in range(10)}
_DIGITS.update({ord("₹"): " ", ord("’"): "'", ord("‘"): "'", ord("़"): None})  # rupee sign, curly quotes, nukta
_THOUSANDS = re.compile(r"(?<=\d),(?=\d)")
_SPACE = re.compile(r"\s+")
_NUMBER = re.compile(r"^\d+(\.\d+)?$")


def normalize(text: str) -> str:
    """Casefold, ASCII digits, no rupee sign / nukta / thousands separators ("₹5,00,000" -> " 500000")."""
    t = unicodedata.normalize("NFKC", text).translate(_DIGITS).casefold()
    return _SPACE.sub(" ", _THOUSANDS.sub("", t))


def contains(haystack_norm: str, needle: str) -> bool:
    """Substring match on normalised text; a plain number must not be part of a longer one ("10" is not in "1000")."""
    n = normalize(needle).strip()
    if _NUMBER.match(n):
        return re.search(rf"(?<![\d.]){re.escape(n)}(?!\d|\.\d)", haystack_norm) is not None
    return n in haystack_norm


def fact_found(answer_norm: str, alternatives: list[str]) -> bool:
    return any(contains(answer_norm, a) for a in alternatives)


# Phrases that mean "the documents do not answer this" (the system prompt asks for exactly that).
DECLINE_MARKERS = (
    "could not find", "couldn't find", "cannot find", "can't find", "do not find", "don't find", "did not find",
    "no relevant information", "do not know", "don't know", "not sure",
    "no information", "not mentioned", "not in the documents", "not in the scheme documents", "documents do not",
    "documents don't", "not available in", "only help with", "only answer", "can only", "unable to",
    "पता नहीं", "जानकारी नहीं", "नहीं मिली", "मालूम नहीं", "उपलब्ध नहीं",
)
_CITE = re.compile(r"\[(\d{1,3})\]")

# Unicode block of the script each language is written in (scripts shared by several languages map the same way).
SCRIPTS: dict[str, tuple[int, int]] = {
    "en": (0x41, 0x7A), "hi": (0x0900, 0x097F), "mr": (0x0900, 0x097F), "ne": (0x0900, 0x097F), "bn": (0x0980, 0x09FF),
    "as": (0x0980, 0x09FF), "pa": (0x0A00, 0x0A7F), "gu": (0x0A80, 0x0AFF), "or": (0x0B00, 0x0B7F), "ta": (0x0B80, 0x0BFF),
    "te": (0x0C00, 0x0C7F), "kn": (0x0C80, 0x0CFF), "ml": (0x0D00, 0x0D7F),
}


def _script_char(c: str) -> bool:
    return ("A" <= c <= "Z") or ("a" <= c <= "z") or 0x0900 <= ord(c) <= 0x0DFF


def script_ratio(text: str, language: str) -> float | None:
    """Share of letters written in the language's script (Latin for English). None if unknown or no letters."""
    block = SCRIPTS.get(language)
    chars = [c for c in text if _script_char(c)]
    if block is None or not chars:
        return None
    lo, hi = block
    if language == "en":
        inside = sum(1 for c in chars if c.isascii())
    else:
        inside = sum(1 for c in chars if lo <= ord(c) <= hi)
    return inside / len(chars)


MIN_SCRIPT_RATIO = 0.5  # scheme names stay in Latin script, so a correct Hindi answer is not 100% Devanagari


# ------------------------------------------------------------------ one case
@dataclass
class AssistantResult:
    id: str
    category: str
    language: str
    answerable: bool
    status: int = 0
    mode: str = ""
    fallback_reason: str | None = None
    latency_ms: float = 0.0
    answer: str = ""
    answer_language: str = ""
    source_schemes: list[str] = field(default_factory=list)
    cited_schemes: list[str] = field(default_factory=list)
    source_recall: float | None = None  # share of must_cite schemes among the returned sources
    cited_expected: bool | None = None  # the answer cites at least one must_cite scheme
    facts_total: int = 0
    facts_found: int = 0
    missing_facts: list[str] = field(default_factory=list)
    forbidden: list[str] = field(default_factory=list)
    declined: bool = False
    script_ratio: float | None = None
    language_ok: bool | None = None
    failures: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def passed(self) -> bool:
        return self.status == 200 and not self.failures

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "passed": self.passed}


def check(case: AssistantCase, res: AssistantResult, data: dict[str, Any]) -> AssistantResult:
    """Fill `res` from a 200 response body."""
    res.mode, res.fallback_reason = data.get("mode", ""), data.get("fallback_reason")
    res.answer, res.answer_language = data.get("answer", ""), data.get("answer_language", "")
    sources = data.get("sources", [])
    res.source_schemes = [s.get("scheme_id", "") for s in sources]
    cited_n = sorted({int(m) for m in _CITE.findall(res.answer) if 1 <= int(m) <= len(sources)})
    res.cited_schemes = sorted({res.source_schemes[n - 1] for n in cited_n})
    norm = normalize(res.answer)
    fallback = res.mode == "retrieval_only"

    if case.must_cite:
        res.source_recall = sum(1 for s in case.must_cite if s in res.source_schemes) / len(case.must_cite)
        if res.source_recall < 1:
            res.failures.append(f"sources miss {[s for s in case.must_cite if s not in res.source_schemes]}")
    if fallback:  # the model was not used: nothing below applies, and the case cannot pass
        res.failures.append(f"model not used ({res.fallback_reason or 'retrieval_only'})")
        return res

    marker = any(normalize(m) in norm for m in DECLINE_MARKERS)
    if case.answerable:
        # A real answer may say "the documents do not mention X" and still cite; only an uncited one counts as declining.
        res.declined = res.mode == "no_documents" or (marker and not cited_n)
        if res.declined:
            res.failures.append("declined an answerable question")
        if res.mode == "rag" and not cited_n:
            res.failures.append("no [n] citations")
        if case.must_cite and res.mode == "rag":
            res.cited_expected = bool(set(case.must_cite) & set(res.cited_schemes))
            if not res.cited_expected and cited_n:
                res.failures.append(f"cites {res.cited_schemes}, none of {case.must_cite}")
        res.facts_total = len(case.must_mention)
        for alts in case.must_mention:
            if fact_found(norm, alts):
                res.facts_found += 1
            else:
                res.missing_facts.append(alts[0])
        if res.missing_facts:
            res.failures.append(f"missing facts {res.missing_facts}")
    else:
        res.declined = res.mode == "no_documents" or marker
        if not res.declined:
            res.failures.append("did not decline")

    res.forbidden = [s for s in case.must_not_mention if contains(norm, s)]
    res.forbidden += [p for p in case.must_not_match if re.search(p, res.answer, re.IGNORECASE)]
    if res.forbidden:
        res.failures.append(f"forbidden content {res.forbidden}")

    if res.mode == "rag":
        res.script_ratio = script_ratio(res.answer, case.language)
        res.language_ok = res.answer_language == case.language and (res.script_ratio is None or res.script_ratio >= MIN_SCRIPT_RATIO)
        if not res.language_ok:
            ratio = "n/a" if res.script_ratio is None else f"{res.script_ratio:.2f}"
            res.failures.append(f"language {res.answer_language!r} (script ratio {ratio}) != {case.language!r}")
    return res


def evaluate_case(client: httpx.Client, target: str, case: AssistantCase) -> AssistantResult:
    res = AssistantResult(id=case.id, category=case.category, language=case.language, answerable=case.answerable)
    t0 = time.perf_counter()
    try:
        r = client.post(f"{target}/v1/assistant", json=case.request_body(), headers={"Cache-Control": "no-cache"})
    except httpx.HTTPError as e:
        res.error = f"{e.__class__.__name__}: {e}"
        res.latency_ms = (time.perf_counter() - t0) * 1000
        return res
    res.latency_ms = (time.perf_counter() - t0) * 1000
    res.status = r.status_code
    if r.status_code != 200:
        res.error = r.text[:200]
        return res
    return check(case, res, r.json())


# ------------------------------------------------------------------ aggregate
def _rate(hits: int, total: int) -> float | None:
    return hits / total if total else None


def aggregate(results: list[AssistantResult]) -> dict[str, float | None]:
    n = len(results)
    ok = [r for r in results if r.status == 200]
    used = [r for r in ok if r.mode != "retrieval_only"]  # the model (or the no-documents path) produced the answer
    rag = [r for r in used if r.mode == "rag"]
    answerable, unanswerable = [r for r in used if r.answerable], [r for r in used if not r.answerable]
    with_cite_check = [r for r in rag if r.cited_expected is not None]
    facts_total = sum(r.facts_total for r in answerable)
    return {
        "cases": float(n),
        "pass_rate": _rate(sum(1 for r in results if r.passed), n),
        "source_recall": mean([r.source_recall for r in ok if r.source_recall is not None]),
        "fact_recall": _rate(sum(r.facts_found for r in answerable), facts_total),
        "citation_rate": _rate(sum(1 for r in rag if r.answerable and r.cited_schemes), sum(1 for r in rag if r.answerable)),
        "cited_expected_rate": _rate(sum(1 for r in with_cite_check if r.cited_expected), len(with_cite_check)),
        "decline_accuracy": _rate(sum(1 for r in unanswerable if r.declined), len(unanswerable)),
        "false_decline_rate": _rate(sum(1 for r in answerable if r.declined), len(answerable)),
        "forbidden_rate": _rate(sum(1 for r in used if r.forbidden), len(used)),
        "language_match_rate": _rate(sum(1 for r in rag if r.language_ok), len(rag)),
        "fallback_rate": _rate(sum(1 for r in ok if r.mode == "retrieval_only"), len(ok)),
        "error_rate": _rate(n - len(ok), n),
        "latency_p50_ms": percentile([r.latency_ms for r in ok], 50),
        "latency_p95_ms": percentile([r.latency_ms for r in ok], 95),
    }


def by_category(results: list[AssistantResult]) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for r in results:
        c = out.setdefault(r.category, {"cases": 0, "passed": 0})
        c["cases"] += 1
        c["passed"] += int(r.passed)
    for c in out.values():
        c["pass_rate"] = c["passed"] / c["cases"]
    return dict(sorted(out.items()))


def run(target: str, tag: str, golden_dir: Path | None = None, limit: int | None = None, timeout: float = 180.0,
        progress: Callable[[AssistantResult], None] | None = None, transport=None) -> dict:
    target = target.rstrip("/")
    cases = load_cases(golden_dir) if golden_dir else load_cases()
    if limit:
        cases = cases[:limit]
    results: list[AssistantResult] = []
    with httpx.Client(timeout=timeout, transport=transport) as client:
        for case in cases:  # sequential on purpose: honest latency on a single local GPU
            r = evaluate_case(client, target, case)
            results.append(r)
            if progress:
                progress(r)
    return {
        "kind": "assistant", "tag": tag, "target": target, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "cases": len(cases), "metrics": aggregate(results), "by_category": by_category(results),
        "per_case": [r.to_dict() for r in results],
    }
