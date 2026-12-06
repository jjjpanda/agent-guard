from collections import defaultdict
from typing import NamedTuple

from .. import scanners

LIMITS = (("max_complexity", "complexity"), ("max_nesting", "nesting"))


class Score(NamedTuple):
    name: str
    start: int
    end: int
    metric: str
    value: int
    limit: int


def over(path: str, text: str, cfg: dict) -> list[Score]:
    return [
        Score(name, start, end, metric, value, cfg[key])
        for name, start, end, *values in scanners.complexity(path, text) or ()
        for (key, metric), value in zip(LIMITS, values)
        if cfg[key] and value > cfg[key]
    ]


def ranked(path: str, text: str, cfg: dict):
    groups = defaultdict(list)
    for s in over(path, text, cfg):
        groups[s.name, s.metric].append(s)
    for key, group in groups.items():
        for rank, s in enumerate(sorted(group, key=lambda s: -s.value)):
            yield (rank, *key), s


def describe(score: Score) -> str:
    return f"{score.name} has {score.metric} {score.value} (max {score.limit})"


def worse(path: str, before: str, after: str, cfg: dict) -> list[Score]:
    if scanners.complexity(path, before) is None:
        return []
    old = {k: s.value for k, s in ranked(path, before, cfg)}
    return sorted((s for k, s in ranked(path, after, cfg) if s.value > old.get(k, 0)), key=lambda s: s.start)
