"""Dynamic service dependency graph discovery from distributed spans."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from schemas.models import SpanRecord


@dataclass(frozen=True)
class EdgeStats:
    src: str
    dst: str
    call_count: int
    call_weight: float  # calls(src->dst) / total_requests(src)
    mean_duration_ms: float

    @property
    def edge_id(self) -> str:
        return f"{self.src}->{self.dst}"


@dataclass
class DependencyGraph:
    """Directed weighted service dependency graph inferred dynamically from spans."""

    nodes: set[str] = field(default_factory=set)
    edges: dict[str, EdgeStats] = field(default_factory=dict)
    children: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    parents: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))

    def ancestors(self, node: str) -> set[str]:
        """Return all upstream callers that transitively depend on ``node``."""
        visited: set[str] = set()
        stack = list(self.parents.get(node, []))
        while stack:
            cur = stack.pop()
            if cur not in visited:
                visited.add(cur)
                stack.extend(self.parents.get(cur, []))
        return visited

    def descendants(self, node: str) -> set[str]:
        """Return all downstream callees transitively invoked by ``node``."""
        visited: set[str] = set()
        stack = list(self.children.get(node, []))
        while stack:
            cur = stack.pop()
            if cur not in visited:
                visited.add(cur)
                stack.extend(self.children.get(cur, []))
        return visited

    def edge_weight(self, src: str, dst: str) -> float:
        e = self.edges.get(f"{src}->{dst}")
        return e.call_weight if e is not None else 0.0


def discover_dependency_graph(spans: list[SpanRecord], min_calls: int = 1) -> DependencyGraph:
    """Construct a ``DependencyGraph`` from ``SpanRecord`` parent-child linkage."""
    span_service = {s.span_id: s.service for s in spans}
    svc_counts: dict[str, int] = defaultdict(int)
    edge_durations: dict[tuple[str, str], list[float]] = defaultdict(list)

    for s in spans:
        svc_counts[s.service] += 1
        src = s.peer_service
        if src is None and s.parent_span_id is not None:
            src = span_service.get(s.parent_span_id)
        if src and src != s.service:
            edge_durations[(src, s.service)].append(s.duration_ms)

    graph = DependencyGraph(nodes=set(svc_counts.keys()))
    for (src, dst), durs in sorted(edge_durations.items()):
        if len(durs) < min_calls:
            continue
        graph.nodes.add(src)
        graph.nodes.add(dst)
        denom = max(1, svc_counts.get(src, len(durs)))
        weight = min(2.0, len(durs) / float(denom))
        edge_id = f"{src}->{dst}"
        graph.edges[edge_id] = EdgeStats(
            src=src,
            dst=dst,
            call_count=len(durs),
            call_weight=round(weight, 4),
            mean_duration_ms=round(sum(durs) / len(durs), 3),
        )
        graph.children[src].append(dst)
        graph.parents[dst].append(src)

    return graph
