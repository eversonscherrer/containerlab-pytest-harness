"""One run of the two-path experiment (T4): start both users, drop a path's capacity
mid-run, let the scheduler react every tick, and measure what each user got."""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from typing import List, Optional, Type

from .schedulers import Jobs, Observation, Plan, Scheduler
from .twopath import DST, NOMINAL_MBPS, PATHS, USERS, TwoPath


@dataclass(frozen=True)
class Scenario:
    a_mb: int = 375               # user A transfer size, MB (10^6 bytes)
    a_deadline_s: float = 45      # ...and its deadline
    b_min_mbps: float = 20        # user B guaranteed minimum
    duration_s: int = 60          # how long user B runs (= experiment length)
    drop_path: str = "p1"
    drop_at_s: float = 20
    drop_to_mbps: float = 30
    tick_s: float = 1.0
    b_tolerance: float = 0.9      # B counts as below its minimum under 90% of it

    @property
    def jobs(self) -> Jobs:
        return Jobs(a_bytes=self.a_mb * 10**6, a_deadline_s=self.a_deadline_s, b_min_mbps=self.b_min_mbps)


def _apply(net: TwoPath, old: Optional[Plan], new: Plan) -> None:
    for user, a in new.items():
        if old is None or old[user].path != a.path:
            net.set_path(user, a.path)
        if old is None or old[user].limit_mbps != a.limit_mbps:
            net.set_limit(user, a.limit_mbps)


def _plan_str(plan: Plan) -> str:
    return ", ".join(f"{u}->{a.path}" + (f"@{a.limit_mbps:g}M" if a.limit_mbps else "") for u, a in plan.items())


def run(net: TwoPath, scheduler_cls: Type[Scheduler], sc: Scenario) -> dict:
    net.reset()
    sched = scheduler_cls(sc.jobs, list(PATHS), NOMINAL_MBPS)
    plan = sched.initial_plan()
    _apply(net, None, plan)

    pa = net.lab.popen("userA", "iperf3", "-c", DST, "-p", str(USERS["A"]["port"]),
                       "-n", str(sc.a_mb * 10**6), "-J")
    pb = net.lab.popen("userB", "iperf3", "-c", DST, "-p", str(USERS["B"]["port"]),
                       "-t", str(sc.duration_s), "-J")
    first = prev = net.counters()
    t0 = prev["t"]
    timeline: List[dict] = []
    decisions: List[dict] = []
    drop_t: Optional[float] = None
    a_done_t: Optional[float] = None

    while True:
        next_tick = t0 + (len(timeline) + 1) * sc.tick_s
        time.sleep(max(0.0, next_tick - time.monotonic()))
        c = net.counters()
        t, dt = c["t"] - t0, c["t"] - prev["t"]
        if drop_t is None and t >= sc.drop_at_s:
            net.set_capacity(sc.drop_path, sc.drop_to_mbps)
            drop_t = t
        if a_done_t is None and pa.poll() is not None:
            a_done_t = t
        obs = Observation(
            t=t,
            user_mbps={u: (c[f"{u}_bytes"] - prev[f"{u}_bytes"]) * 8 / 1e6 / dt for u in USERS},
            path_mbps={p: (c[f"{p}_bytes"] - prev[f"{p}_bytes"]) * 8 / 1e6 / dt for p in PATHS},
            sent_bytes={u: int(c[f"{u}_bytes"] - first[f"{u}_bytes"]) for u in USERS},
            done={"A": a_done_t is not None, "B": pb.poll() is not None},
            plan=plan,
        )
        new = sched.decide(obs)
        if new != plan:
            _apply(net, plan, new)
            decisions.append({"t": round(t, 2), "plan": _plan_str(new)})
            plan = new
        timeline.append({"t": round(t, 2), **{f"{k}_mbps": round(v, 1) for k, v in obs.user_mbps.items()},
                         **{f"{k}_mbps": round(v, 1) for k, v in obs.path_mbps.items()}, "plan": _plan_str(plan)})
        prev = c
        if obs.done["B"] and obs.done["A"]:
            break
        if t > sc.duration_s + 120:
            pa.kill(); pb.kill()
            raise RuntimeError("experiment did not finish")

    a_json = json.loads(pa.communicate()[0])
    b_json = json.loads(pb.communicate()[0])
    net.reset()

    a_finish = a_json["end"]["sum_received"]["seconds"]
    b_rates = [row["B_mbps"] for row in timeline
               if 2 * sc.tick_s < row["t"] <= sc.duration_s - sc.tick_s]  # skip TCP start and the last partial tick
    violations = sum(1 for r in b_rates if r < sc.b_min_mbps * sc.b_tolerance)
    after_drop = [d for d in decisions if drop_t is not None and d["t"] >= drop_t]
    return {
        "scheduler": sched.name,
        "scenario": asdict(sc),
        "a_finish_s": round(a_finish, 1),
        "a_met_deadline": a_finish <= sc.a_deadline_s,
        "b_delivered_mb": round(b_json["end"]["sum_received"]["bytes"] / 1e6, 1),
        "b_avg_mbps": round(b_json["end"]["sum_received"]["bits_per_second"] / 1e6, 1),
        "b_min_observed_mbps": round(min(b_rates), 1) if b_rates else None,
        "b_seconds_below_min": violations,
        "drop_at_s": round(drop_t, 2) if drop_t is not None else None,
        "decision_latency_s": round(after_drop[0]["t"] - drop_t, 2) if after_drop else None,
        "decisions": decisions,
        "timeline": timeline,
    }
