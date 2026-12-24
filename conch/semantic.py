"""Local sparse embeddings for small, private corpora.

Learn the query words' distributional (neighbour-word) vectors from the
*eligible* documents, not from a global index. Rank passages by lexical BM25
and cosine similarity to the learned context. No model files, downloads or
persistent copies of the text. Callers must filter the corpus before ranking.
"""
from __future__ import annotations

from collections import Counter
from heapq import nlargest
from math import log1p, sqrt
import re
from typing import Sequence


_WORD = re.compile(r"[^\W_]+(?:\+\+|#)?")
_STOP = frozenset("""
    a about am an and are as at be been but by can could did do does for from
    had has have he her here him his how i if in into is it its just like may
    me more my of on or our please should show so some tell that the their
    them then there these they this to us use using was we were what when
    where which who why will with would you your
""".split())
# Cold-start vocabulary: share a dimension for common aliases even before
# there are enough examples to learn their contexts locally.
_ALIASES = {
    word: group[0]
    for group in (
        ('auth', 'authentication', 'authenticate', 'login', 'signin'),
        ('db', 'database', 'databases'), ('k8s', 'kubernetes'),
        ('postgres', 'postgresql'), ('js', 'javascript'), ('py', 'python'),
        ('repo', 'repository'), ('cli', 'terminal', 'shell'),
        ('bug', 'bugs', 'defect'), ('error', 'errors', 'failure', 'exception'),
        ('deploy', 'deployment', 'deployments', 'deployed', 'deploying'),
        ('install', 'installing', 'installation'), ('remove', 'delete', 'erase'),
        ('find', 'search', 'locate'), ('restart', 'reboot'),
        ('fix', 'repair', 'resolve'), ('fast', 'quick', 'speedy'),
        ('brief', 'short', 'concise', 'terse'), ('answer', 'reply', 'response'),
        ('answers', 'replies', 'responses'), ('mail', 'email'),
        ('car', 'automobile', 'vehicle'), ('bike', 'bicycle'),
    )
    for word in group[1:]
}


def _terms(text: str):
    for match in _WORD.finditer(text):
        word = match[0].casefold()
        if word not in _STOP:
            yield _ALIASES.get(word, word)


def semantic_rank(query: str, documents: Sequence[str], limit: int = 5) -> list[tuple[int, float]]:
    """Return (index, score) for relevant documents, best first, stable ties.

    The sparse context vector uses a five-word radius. A second-order hit
    needs two independent shared neighbours and a meaningful cosine: one
    accidental overlap must not pull unrelated memories into a prompt.
    """
    if not documents or limit <= 0:
        return []
    terms = set(_terms(query))
    if not terms:
        return []
    prefixes = tuple(sorted(w for w in terms if len(w) >= 4))
    frequencies = Counter()
    context = Counter()
    counts = []
    total = 0
    for document in documents:
        words = list(_terms(document))
        total += len(words)
        bag = Counter(words)
        counts.append(bag)
        frequencies.update(bag.keys())
        for position, word in enumerate(words):
            if word in terms:
                for i in range(max(0, position - 5), min(len(words), position + 6)):
                    if words[i] not in terms:
                        context[words[i]] += 1 / abs(position - i)

    if not total:
        return []
    size = len(documents)
    average = total / size
    idf = {w: log1p((size - df + 0.5) / (df + 0.5)) for w, df in frequencies.items()}
    # Only shared neighbours can reach a document with no literal match.
    vector = {w: log1p(tf) * idf[w] for w, tf in context.items() if frequencies[w] > 1}
    norm = sqrt(sum(value * value for value in vector.values()))
    scores = []
    for index, bag in enumerate(counts):
        length = sum(bag.values())
        saturation = 1.2 * (0.25 + 0.75 * length / average)
        exact = 0.0
        for word, tf in bag.items():
            if word in terms or word.startswith(prefixes):
                weight = 1.0 if word in terms else 0.65
                exact += weight * idf[word] * tf * 2.2 / (tf + saturation)
        if exact:
            scores.append((index, 1 + exact))
        elif norm and len(bag.keys() & vector.keys()) >= 2:
            dot = magnitude = 0.0
            for word, tf in bag.items():
                value = log1p(tf) * idf[word]
                dot += vector.get(word, 0.0) * value
                magnitude += value * value
            similarity = dot / (norm * sqrt(magnitude))
            if similarity >= 0.30:
                scores.append((index, similarity))
    return nlargest(limit, scores, key=lambda row: row[1])
