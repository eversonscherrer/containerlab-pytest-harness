"""T4: two paths, two users, one capacity drop.

User A must move a fixed amount of data before a deadline; user B is a bulk transfer with a
guaranteed minimum rate. Both paths start at 100 Mbit/s; mid-run one of them drops.
Each (scenario, scheduler) pair runs once per session and every test reads its outcome.
"""
from typing import Dict, Tuple

import pytest

from harness import experiment
from harness.experiment import Scenario
from harness.schedulers import SCHEDULERS

pytestmark = pytest.mark.experiment

SCENARIOS = {
    # the degraded path still covers B's minimum: the smart move is to swap the users
    "drop-to-30": Scenario(drop_to_mbps=30),
    # the degraded path is below B's minimum: both users must share the good path, B capped
    "drop-to-15": Scenario(drop_to_mbps=15),
}
_cache: Dict[Tuple[str, str], dict] = {}


@pytest.fixture
def outcome(twopath, record, request):
    def get(scenario: str, scheduler: str) -> dict:
        key = (scenario, scheduler)
        if key not in _cache:
            r = experiment.run(twopath, SCHEDULERS[scheduler], SCENARIOS[scenario])
            _cache[key] = r
            sc = SCENARIOS[scenario]
            lat = "-" if r["decision_latency_s"] is None else f"{r['decision_latency_s']:.1f} s"
            record(f"{scenario:<11} {scheduler:<15} A done {r['a_finish_s']:>5.1f} s "
                   f"({'met' if r['a_met_deadline'] else 'MISSED'} {sc.a_deadline_s:g} s) | "
                   f"B {r['b_delivered_mb']:>6.1f} MB, min {r['b_min_observed_mbps']:>5.1f} Mbit/s, "
                   f"{r['b_seconds_below_min']} s below {sc.b_min_mbps:g} | decision {lat} after drop",
                   kind="t4", scenario_name=scenario, **r)
        return _cache[key]
    return get


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_static_misses_the_deadline(outcome, scenario):
    """Sanity check of the scenario itself: if doing nothing were good enough,
    the comparison would prove nothing."""
    assert not outcome(scenario, "static")["a_met_deadline"]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_deadline_aware_meets_the_deadline(outcome, scenario):
    r = outcome(scenario, "deadline-aware")
    assert r["a_met_deadline"], f"A finished at {r['a_finish_s']} s; decisions: {r['decisions']}"


@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("scheduler", SCHEDULERS)
def test_b_keeps_its_minimum(outcome, scenario, scheduler):
    """Allow up to 2 s below the minimum: the instant a flow changes path, TCP needs a moment."""
    r = outcome(scenario, scheduler)
    assert r["b_seconds_below_min"] <= 2, f"B under its minimum for {r['b_seconds_below_min']} s"


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_deadline_aware_reacts_within_5s(outcome, scenario):
    r = outcome(scenario, "deadline-aware")
    assert r["decision_latency_s"] is not None and r["decision_latency_s"] <= 5, r["decisions"]
