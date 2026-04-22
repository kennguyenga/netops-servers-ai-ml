"""
Past-incident retrieval (RAG).

Every resolved incident becomes a searchable document: symptoms + root
cause + fix. When a new alert fires, we retrieve the top-k most similar
past incidents and inject them into the LLM prompt as grounded examples.

Default implementation uses a hand-rolled TF-IDF + cosine store so the
whole project has zero ML-infra dependencies beyond scikit-learn. Swap
`TfidfVectorizer` for `sentence-transformers` and the store for Qdrant
or pgvector in production — the interface stays the same.
"""
from __future__ import annotations

import json
import pickle
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity


@dataclass
class Incident:
    id: str
    label: str                 # ddos_syn / ddos_amp / link_down / ...
    symptoms: str              # prose description of what was observed
    root_cause: str            # what turned out to be true
    fix: str                   # what resolved it
    tags: list[str]            # additional facets

    def to_doc(self) -> str:
        """The text we actually index."""
        return (
            f"Label: {self.label}. "
            f"Symptoms: {self.symptoms} "
            f"Root cause: {self.root_cause} "
            f"Fix: {self.fix} "
            f"Tags: {', '.join(self.tags)}"
        )


class IncidentStore:
    def __init__(self, path: str | Path = "data/incidents.pkl"):
        self.path = Path(path)
        self.items: list[Incident] = []
        self.vectorizer: Optional[TfidfVectorizer] = None
        self.matrix = None
        if self.path.exists():
            self._load()

    def add(self, incident: Incident) -> None:
        self.items.append(incident)

    def build_index(self) -> None:
        if not self.items:
            return
        self.vectorizer = TfidfVectorizer(ngram_range=(1, 2), min_df=1, stop_words="english")
        self.matrix = self.vectorizer.fit_transform([i.to_doc() for i in self.items])

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("wb") as f:
            pickle.dump({
                "items": [asdict(i) for i in self.items],
                "vectorizer": self.vectorizer,
                "matrix": self.matrix,
            }, f)

    def _load(self) -> None:
        with self.path.open("rb") as f:
            blob = pickle.load(f)
        self.items = [Incident(**d) for d in blob["items"]]
        self.vectorizer = blob["vectorizer"]
        self.matrix = blob["matrix"]

    def topk(self, query: str, k: int = 3,
             filter_label: Optional[str] = None) -> list[tuple[Incident, float]]:
        if not self.items or self.vectorizer is None:
            return []
        qv = self.vectorizer.transform([query])
        sims = cosine_similarity(qv, self.matrix).ravel()
        order = sims.argsort()[::-1]
        out: list[tuple[Incident, float]] = []
        for i in order:
            inc = self.items[i]
            if filter_label and inc.label != filter_label:
                continue
            out.append((inc, float(sims[i])))
            if len(out) >= k:
                break
        return out
