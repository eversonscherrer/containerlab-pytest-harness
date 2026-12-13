"""Schedulers for the two-path experiment (T4).

The interface is deliberately small, so that any policy (a heuristic, an optimizer, an
AI agent) can be dropped in and compared on exactly the same experiment:

    plan = scheduler.initial_plan()
    every second:  plan = scheduler.decide(observation)

A Plan says, for each user, which path it uses and an optional rate limit. The harness
applies whatever changed; the scheduler never touches the network itself.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass(frozen=True)
class Assignment:
    path: str
    limit_mbps: Optional[float] = None


Plan = Dict[str, Assignment]  # user -> assignment


@dataclass(frozen=True)
class Jobs:
    """What the users asked for."""
    a_bytes: int          # user A: transfer this much...
    a_deadline_s: float   # ...before this time (seconds from the start)
    b_min_mbps: float     # user B: bulk transfer that must always get at least this rate


@dataclass
class Observation:
    t: float                         # seconds since the start
    user_mbps: Dict[str, float]      # rate each user achieved over the last tick
    path_mbps: Dict[str, float]      # rate each path carried over the last tick
    sent_bytes: Dict[str, int]       # bytes each user sent since the start
    done: Dict[str, bool]            # transfer finished?
    plan: Plan                       # plan currently applied


class Scheduler:
    name = "base"

    def __init__(self, jobs: Jobs, paths: List[str], nominal_mbps: float):
        self.jobs, self.paths, self.nominal = jobs, paths, nominal_mbps

    def initial_plan(self) -> Plan:
        return {"A": Assignment(self.paths[0]), "B": Assignment(self.paths[1])}

    def decide(self, obs: Observation) -> Plan:
        raise NotImplementedError


class StaticScheduler(Scheduler):
    """Today's default: assign once at the start, never look again."""
    name = "static"

    def decide(self, obs: Observation) -> Plan:
        return obs.plan


@dataclass
class _History:
    user: Dict[str, List[float]] = field(default_factory=lambda: {"A": [], "B": []})
    path: Dict[str, List[float]] = field(default_factory=dict)


class DeadlineAwareScheduler(Scheduler):
    """Watches whether A is on track for its deadline; if not, gives A the path with the
    most capacity. B goes to the other path if that still covers B's minimum; otherwise
    B shares A's path, rate-limited to exactly its minimum until A finishes.

    It only uses what the network shows: per-user and per-path byte counters. A path's
    capacity is estimated from the rate it carries while an unlimited (TCP, backlogged)
    user is on it; until then the nominal capacity is assumed.
    """
    name = "deadline-aware"

    def __init__(self, jobs: Jobs, paths: List[str], nominal_mbps: float,
                 warmup_s: float = 3.0, window: int = 2, margin: float = 1.15):
        super().__init__(jobs, paths, nominal_mbps)
        self.warmup_s, self.window, self.margin = warmup_s, window, margin
        self.capacity = {p: float(nominal_mbps) for p in paths}
        self.h = _History(path={p: [] for p in paths})

    def _avg(self, xs: List[float]) -> float:
        tail = xs[-self.window:]
        return sum(tail) / len(tail) if tail else 0.0

    def required_mbps(self, obs: Observation) -> float:
        remaining = max(self.jobs.a_bytes - obs.sent_bytes["A"], 0)
        time_left = max(self.jobs.a_deadline_s - obs.t, 0.5)
        return remaining * 8 / 1e6 / time_left * self.margin

    def decide(self, obs: Observation) -> Plan:
        for u in ("A", "B"):
            self.h.user[u].append(obs.user_mbps[u])
        for p in self.paths:
            self.h.path[p].append(obs.path_mbps[p])
            on_path = [u for u, a in obs.plan.items() if a.path == p and not obs.done.get(u)]
            if obs.t > self.warmup_s and on_path and all(obs.plan[u].limit_mbps is None for u in on_path):
                self.capacity[p] = self._avg(self.h.path[p])

        best = max(self.paths, key=lambda p: self.capacity[p])
        other = next(p for p in self.paths if p != best)

        if obs.done["A"]:  # A is finished: B may use the best path, unlimited
            return {"A": obs.plan["A"], "B": Assignment(best)}
        if obs.t < self.warmup_s:
            return obs.plan
        need = self.required_mbps(obs)
        if self._avg(self.h.user["A"]) >= need:
            return obs.plan  # on track: leave things alone (no flapping)

        # A is behind schedule: A gets the best path.
        if self.capacity[other] >= self.jobs.b_min_mbps:
            return {"A": Assignment(best), "B": Assignment(other)}
        # The other path cannot even give B its minimum: both share the best path and B is
        # held at exactly its guarantee until A is done. (Capping B at "capacity - what A
        # needs" instead leaves no headroom: progress is measured in wire bytes, headers
        # included, so A looks further along than it is, and it missed the deadline by <1 s.)
        return {"A": Assignment(best), "B": Assignment(best, self.jobs.b_min_mbps)}


SCHEDULERS = {s.name: s for s in (StaticScheduler, DeadlineAwareScheduler)}
