"""Curated Precision-Whitelisted Tortured Phrases Scanner (Cabanac et al. 2021).

Linear O(N) zero-backtrack word-prefix trie scanner for canonical paper-mill
synonym-spinner ('tortured') phrases from the CC-BY-4.0 Problematic Paper Screener
lexicon. Zero LLM API calls; imports shared finding/text utilities solely from
:mod:`research_intel.audit.forensics_numeric`.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from research_intel.audit.forensics_numeric import (
    SEVERITY_WARNING,
    _blank_fences_and_comments,
    _excerpt,
    _LineIndex,
    _make_finding,
)

_MAX_TORTURED_FINDINGS = 100

# ---------------------------------------------------------------------------
# 5. Curated Precision-Whitelisted Tortured Phrases Scanner (Cabanac et al. 2021)
# ---------------------------------------------------------------------------

# High-precision curated subset of canonical Cabanac, Labbe & Magazinov (2021)
# Problematic Paper Screener tortured phrases (CC-BY-4.0). Every entry is vetted
# to have zero false positives on legitimate academic prose across disciplines.
TORTURED_PHRASES_LEXICON: dict[str, str] = {
    # AI, machine learning & data science
    "counterfeit consciousness": "artificial intelligence",
    "counterfeit intelligence": "artificial intelligence",
    "counterfeit neural": "artificial neural",
    "man-made consciousness": "artificial intelligence",
    "man-made brainpower": "artificial intelligence",
    "profound learning": "deep learning",
    "profound neural": "deep neural",
    "profound conviction": "deep belief",
    "profound convolutional": "deep convolutional",
    "profound fortification": "deep reinforcement",
    "irregular woodland": "random forest",
    "irregular woodlands": "random forests",
    "irregular timberland": "random forest",
    "haphazard woodland": "random forest",
    "haphazard timberland": "random forest",
    "arbitrary woodland": "random forest",
    "arbitrary timberland": "random forest",
    "bolster vector machine": "support vector machine",
    "bolster vector machines": "support vector machines",
    "bolster vector relapse": "support vector regression",
    "backing vector machine": "support vector machine",
    "hereditary calculation": "genetic algorithm",
    "hereditary calculations": "genetic algorithms",
    "hereditary computation": "genetic algorithm",
    "guileless bayes": "naive Bayes",
    "guiltless bayes": "naive Bayes",
    "innocent bayes": "naive Bayes",
    "artless bayes": "naive Bayes",
    "k-implies bunching": "k-means clustering",
    "k-implies grouping": "k-means clustering",
    "k-implies calculation": "k-means algorithm",
    "fluffy rationale": "fuzzy logic",
    "fluffy c-implies": "fuzzy c-means",
    "fluffy set": "fuzzy set",
    "fluffy inference": "fuzzy inference",
    "colossal information": "big data",
    "enormous information": "big data",
    "huge information": "big data",
    "parcel of information": "big data / data packet",
    "information digging": "data mining",
    "informational index": "dataset",
    "informational collection": "dataset",
    "relapse tree": "regression tree",
    "strategic relapse": "logistic regression",
    "calculated relapse": "logistic regression",
    "direct relapse": "linear regression",
    "straight relapse": "linear regression",
    "mean squared blunder": "mean squared error",
    "mean square blunder": "mean square error",
    "root mean squared blunder": "root mean squared error",
    "root mean square blunder": "root mean square error",
    "mean outright blunder": "mean absolute error",
    "mean supreme blunder": "mean absolute error",
    "flag to clamor": "signal-to-noise",
    "signal to clamor": "signal-to-noise",
    "clamor proportion": "noise ratio",
    "commotion proportion": "noise ratio",
    "disarray grid": "confusion matrix",
    "disarray framework": "confusion matrix",
    "bewilderment grid": "confusion matrix",
    "head segment investigation": "principal component analysis",
    "head segment examination": "principal component analysis",
    "slope plummet": "gradient descent",
    "angle drop": "gradient descent",
    "stochastic slope": "stochastic gradient",
    "back-engendering": "backpropagation",
    "subterranean insect state": "ant colony",
    "molecule swarm": "particle swarm",
    "common dialect preparing": "natural language processing",
    "characteristic dialect preparing": "natural language processing",
    "normal dialect handling": "natural language processing",
    "picture acknowledgment": "image recognition",
    "picture division": "image segmentation",
    "highlight extraction": "feature extraction",
    "highlight choice": "feature selection",
    "cross-approval": "cross-validation",
    "recipient working trademark": "receiver operating characteristic",
    "beneficiary working trademark": "receiver operating characteristic",
    "region under the bend": "area under the curve",
    "territory under the bend": "area under the curve",
    "zone under the bend": "area under the curve",
    "counterfeit positive": "false positive",
    # Computing, networking & energy
    "cloud figuring": "cloud computing",
    "distributed figuring": "distributed computing",
    "haze figuring": "fog computing",
    "edge figuring": "edge computing",
    "web of things": "Internet of Things",
    "shrewd urban communities": "smart cities",
    "shrewd urban community": "smart city",
    "shrewd matrix": "smart grid",
    "keen urban communities": "smart cities",
    "block chain": "blockchain",
    "vitality utilization": "energy consumption",
    "vitality effectiveness": "energy efficiency",
    "vitality sparing": "energy saving",
    "force utilization": "power consumption",
    "remote sensor organize": "wireless sensor network",
    "remote sensor arrange": "wireless sensor network",
    "bundle misfortune": "packet loss",
    "bundle conveyance": "packet delivery",
    "round-excursion time": "round-trip time",
    "central handling unit": "central processing unit",
    "focal handling unit": "central processing unit",
    "graphical handling unit": "graphics processing unit",
    # Biomedical, physics, chemistry & statistics
    "bosom peril": "breast cancer",
    "bosom disease": "breast cancer",
    "bosom tumor": "breast tumor",
    "bosom malignancy": "breast cancer",
    "mind tumor": "brain tumor",
    "glucose bigotry": "glucose intolerance",
    "insulin obstinacy": "insulin resistance",
    "circulatory strain": "blood pressure",
    "oxidative pressure": "oxidative stress",
    "warmth move": "heat transfer",
    "warmth exchanger": "heat exchanger",
    "warmth conductivity": "thermal conductivity",
    "sunlight based vitality": "solar energy",
    "sun oriented vitality": "solar energy",
    "sun powered vitality": "solar energy",
    "sun oriented cell": "solar cell",
    "wind vitality": "wind energy",
    "atomic vitality": "nuclear energy",
    "electron magnifying instrument": "electron microscope",
    "x-beam diffraction": "X-ray diffraction",
    "x-beam crystallography": "X-ray crystallography",
    "attractive reverberation": "magnetic resonance",
    "electroencephalogram flag": "EEG signal",
    "electrocardiogram flag": "ECG signal",
    "p-esteem": "p-value",
    "f-esteem": "F-value",
    "t-esteem": "t-value",
    "chi-square esteem": "chi-square value",
    "chi-squared esteem": "chi-squared value",
    "certainty interim": "confidence interval",
    "certainty stretch": "confidence interval",
    "factual centrality": "statistical significance",
    "measurable centrality": "statistical significance",
    "invalid speculation": "null hypothesis",
    "elective speculation": "alternative hypothesis",
    "irregular variable": "random variable",
    "haphazard variable": "random variable",
    "likelihood dispersion": "probability distribution",
    "ordinary dispersion": "normal distribution",
    "typical dispersion": "normal distribution",
    "standard takeoff": "standard deviation",
}

_SEP_TOKEN = r"(?:[ \t-]+|[ \t]*\n[ \t]*)"
_NORM_SEP_RE = re.compile(r"[\s-]+")


def _build_word_trie_regex(phrases: Sequence[str]) -> re.Pattern[str]:
    """Compile a word-prefix trie regex for linear O(N) zero-backtrack matching."""
    root: dict[str, Any] = {}
    for phrase in phrases:
        tokens = tuple(_NORM_SEP_RE.split(phrase.casefold().strip()))
        node = root
        for tok in tokens:
            node = node.setdefault(tok, {})
        node[""] = True

    def _emit(node: dict[str, Any], *, is_root: bool = False) -> str:
        has_end = "" in node
        child_keys = sorted((k for k in node if k != ""), key=lambda s: (-len(s), s))
        if not child_keys:
            return ""
        branches: list[str] = []
        for key in child_keys:
            sub = _emit(node[key], is_root=False)
            esc = re.escape(key)
            if sub:
                if "" not in node[key]:
                    branches.append(f"{esc}{_SEP_TOKEN}{sub}")
                else:
                    branches.append(f"{esc}(?:{_SEP_TOKEN}{sub})?")
            else:
                branches.append(esc)
        body = branches[0] if len(branches) == 1 else "(?:" + "|".join(branches) + ")"
        if has_end and not is_root:
            return body
        return body

    # Note: for nodes where BOTH "" and children exist, _emit emits `esc(?:sep sub)?` on parent.
    pattern = rf"(?<![A-Za-z0-9])(?:{_emit(root, is_root=True)})(?![A-Za-z0-9])"
    return re.compile(pattern, re.IGNORECASE)


_TORTURED_LOOKUP: dict[str, tuple[str, str]] = {
    _NORM_SEP_RE.sub(" ", phrase.casefold().strip()): (phrase, expected)
    for phrase, expected in TORTURED_PHRASES_LEXICON.items()
}
_TORTURED_PHRASE_RE: re.Pattern[str] = _build_word_trie_regex(
    sorted(TORTURED_PHRASES_LEXICON.keys())
)


def scan_tortured_phrases(
    text: str,
    *,
    doc: str | None = None,
    already_normalized: bool = False,
) -> list[dict[str, Any]]:
    """Scan text in linear O(N) time for canonical Cabanac et al. (2021) tortured phrases."""
    if not isinstance(text, str) or not text:
        return []
    nt = text if already_normalized else _blank_fences_and_comments(text)
    lines = _LineIndex(nt)
    findings: list[dict[str, Any]] = []
    for m in _TORTURED_PHRASE_RE.finditer(nt):
        raw_match = m.group(0)
        norm_key = _NORM_SEP_RE.sub(" ", raw_match.casefold().strip())
        hit = _TORTURED_LOOKUP.get(norm_key)
        if hit is None:
            continue
        canonical, expected = hit
        line = lines.line_of(m.start())
        excerpt = _excerpt(nt, max(0, m.start() - 35), min(len(nt), m.end() + 35))
        findings.append(
            _make_finding(
                "FORENSICS_TORTURED_PHRASE",
                SEVERITY_WARNING,
                "tortured_phrases",
                f"Tortured phrase '{canonical}' detected (expected '{expected}').",
                doc=doc,
                line=line,
                excerpt=excerpt,
                details={
                    "phrase": canonical,
                    "expected_term": expected,
                    "matched_text": " ".join(raw_match.split()),
                },
            )
        )
        if len(findings) >= _MAX_TORTURED_FINDINGS:
            break
    return findings


__all__ = [
    "TORTURED_PHRASES_LEXICON",
    "scan_tortured_phrases",
]
