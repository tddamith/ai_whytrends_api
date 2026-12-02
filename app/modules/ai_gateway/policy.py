"""Declarative access policy: the ONLY description of what AI callers may see.
Anything not listed here is unreachable."""
from dataclasses import dataclass
from typing import Dict, FrozenSet


@dataclass(frozen=True)
class DatasetPolicy:
    collection: str
    scope: str                     # scope the API key needs
    columns: FrozenSet[str]        # returnable fields (PII fields simply omitted)
    filterable: FrozenSet[str]
    sortable: FrozenSet[str]
    max_rows: int = 100


DATASETS: Dict[str, DatasetPolicy] = {
    "trends": DatasetPolicy(
        collection="trends",
        scope="ai:read:trends",
        columns=frozenset({"id", "keyword", "region", "score", "source", "created_at"}),
        filterable=frozenset({"keyword", "region", "score", "source", "created_at"}),
        sortable=frozenset({"score", "created_at", "keyword"}),
        max_rows=100,
    ),
    "trending_now": DatasetPolicy(
        collection="trending_now",
        scope="ai:read:trending",
        columns=frozenset({"geo", "title", "approx_traffic", "published_at", "news", "fetched_at"}),
        filterable=frozenset({"geo", "title", "approx_traffic", "published_at"}),
        sortable=frozenset({"approx_traffic", "published_at", "fetched_at"}),
        max_rows=100,
    ),
}
