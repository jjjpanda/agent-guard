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
        for name, start, end, *values in scanners.complexity(path, text)
        for (key, metric), value in zip(LIMITS, values)
        if cfg[key] and value > cfg[key]
    ]


def describe(score: Score) -> str:
    return f"{score.name} has {score.metric} {score.value} (max {score.limit})"


def worse(path: str, before: str, after: str, cfg: dict) -> list[Score]:
    old = {(s.name, s.metric): s.value for s in over(path, before, cfg)}
    return [s for s in over(path, after, cfg) if s.value > old.get((s.name, s.metric), 0)]
