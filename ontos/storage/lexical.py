"""BM25 lexical ranking shared by every GraphStore backend (#119 phase 1).

Corpus statistics (document count, average length, document frequency)
are computed over the facts the caller may see at the requested time,
never over the whole store. With global statistics a forbidden fact would
change the scores and therefore the ranks of visible ones, which leaks its
existence. This is why the backends score here instead of using a
store-wide full-text index such as Neo4j's Lucene index.

Both backends hand this module the same field lists for the same fact, so
NetworkX and Neo4j return identical scores and orderings.
"""

from __future__ import annotations

import math
import unicodedata
from collections import Counter
from collections.abc import Hashable, Iterable, Sequence
from typing import Literal

SearchMode = Literal["substring", "lexical"]
# What callers and configuration may ask for. `auto` is resolved by the
# runtime: lexical today, hybrid once an embedding backend exists (#119).
RequestedSearchMode = Literal["auto", "substring", "lexical"]


def resolve_search_mode(requested: str) -> SearchMode:
    """Map a requested mode to one every backend implements."""
    if requested == "auto":
        return "lexical"
    if requested == "lexical":
        return "lexical"
    if requested == "substring":
        return "substring"
    raise ValueError(f"unknown search mode: {requested!r}")


# Okapi BM25 defaults.
K1 = 1.2
B = 0.75


def tokenize(text: str) -> list[str]:
    """Casefolded word tokens; punctuation, underscores and spaces split.

    NFKC first so composed and decomposed spellings match. Combining marks
    stay inside a word: Indic vowel signs are marks, and splitting on them
    reduces words to single consonants that match unrelated words.
    """
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return "".join(
        ch if ch.isalnum() or unicodedata.category(ch).startswith("M") else " " for ch in normalized
    ).split()


class LexicalIndex[Key: Hashable]:
    """BM25 term index and corpus statistics over one fixed set of documents.

    Build one per visibility scope: the statistics are only correct for the
    exact documents it was built from, so an index must never be reused for
    a caller who sees a different set of facts.
    """

    def __init__(self, documents: Iterable[tuple[Key, Sequence[str]]]) -> None:
        self._postings: dict[str, list[tuple[Key, int]]] = {}
        lengths: dict[Key, int] = {}
        for key, fields in documents:
            tokens = [token for field in fields for token in tokenize(field)]
            lengths[key] = len(tokens)
            for term, frequency in Counter(tokens).items():
                self._postings.setdefault(term, []).append((key, frequency))
        self._count = len(lengths)
        average_length = sum(lengths.values()) / max(self._count, 1) or 1.0
        self._norms = {
            key: K1 * (1 - B + B * length / average_length) for key, length in lengths.items()
        }

    def rank(self, query: str) -> list[tuple[float, Key]]:
        """Score every indexed document against `query`.

        Returns only documents sharing at least one token with the query,
        unordered; callers sort with their backend-independent tie-break.
        The idf variant is non-negative, so every matching document scores > 0.
        """
        scores: dict[Key, float] = {}
        # Terms in sorted order so each document's sum is accumulated in the
        # same order whichever path scores it: identical floats, identical ranks.
        for term in sorted(set(tokenize(query))):
            postings = self._postings.get(term)
            if not postings:
                continue
            df = len(postings)
            idf = math.log(1 + (self._count - df + 0.5) / (df + 0.5))
            for key, frequency in postings:
                gain = idf * frequency * (K1 + 1) / (frequency + self._norms[key])
                scores[key] = scores.get(key, 0.0) + gain
        return [(score, key) for key, score in scores.items()]


def rank_bm25[Key: Hashable](
    query: str,
    documents: Iterable[tuple[Key, Sequence[str]]],
) -> list[tuple[float, Key]]:
    """Score each (key, fields) document against `query` with a one-off index."""
    return LexicalIndex(documents).rank(query)
