from collections import Counter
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


def scores(path: str, text: str, cfg: dict):
    seen = Counter()
    for name, start, end, *values in scanners.complexity(path, text) or ():
        seen[name] += 1
        for (key, metric), value in zip(LIMITS, values):
            if cfg[key] and value > cfg[key]:
                yield seen[name], Score(name, start, end, metric, value, cfg[key])


def over(path: str, text: str, cfg: dict) -> list[Score]:
    return [s for _, s in scores(path, text, cfg)]


def describe(score: Score) -> str:
    return f"{score.name} has {score.metric} {score.value} (max {score.limit})"


def worse(path: str, before: str, after: str, cfg: dict) -> list[Score]:
    if scanners.complexity(path, before) is None:
        return []
    old = {(n, s.name, s.metric): s.value for n, s in scores(path, before, cfg)}
    return [s for n, s in scores(path, after, cfg) if s.value > old.get((n, s.name, s.metric), 0)]
