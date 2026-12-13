"""Fixtures shared by the T3 and T4 tests.

A lab is deployed only if a selected test needs it, and only once per pytest session.
If the lab is already running it is reused and left running; a lab the session deployed
is destroyed at the end unless --keep-lab is given.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Callable, Dict, List

import pytest

from harness.lab import Lab
from harness.leafspine import LeafSpine
from harness.twopath import TwoPath

ROOT = Path(__file__).resolve().parents[1]
RESULTS: List[dict] = []


def pytest_addoption(parser):
    g = parser.getgroup("lab harness")
    g.addoption("--keep-lab", action="store_true",
                help="leave labs running at the end (a lab that was already running is never destroyed)")
    g.addoption("--repeats", type=int, default=3, help="repetitions of each failover measurement (default 3)")
    g.addoption("--min-mbps", type=float, default=20.0, help="minimum iperf3 throughput tc1->tc2 (default 20)")


def _lab(request, topology: Path):
    lab = Lab(topology)
    reused = lab.is_running()
    if not reused:
        lab.deploy()
    yield lab
    if not reused and not request.config.getoption("--keep-lab"):
        lab.destroy()


@pytest.fixture(scope="session")
def leafspine(request) -> LeafSpine:
    gen = _lab(request, ROOT / "topology/leaf-spine/leaf-spine.clab.yml")
    ls = LeafSpine(next(gen))
    ls.wait_converged(timeout=300)  # SR Linux takes 30 s to 3 min to boot
    yield ls
    next(gen, None)


@pytest.fixture(scope="session")
def twopath(request) -> TwoPath:
    gen = _lab(request, ROOT / "topology/two-path/two-path.clab.yml")
    net = TwoPath(next(gen))
    net.wait_ready()
    yield net
    next(gen, None)


@pytest.fixture
def repeats(request) -> int:
    return request.config.getoption("--repeats")


@pytest.fixture
def record(request) -> Callable[..., None]:
    """Store a measurement; all of them go to results/run-<timestamp>.json and to the
    summary printed at the end. `line` is the one-line human summary."""
    def _record(line: str, **data) -> None:
        RESULTS.append({"test": request.node.nodeid, "line": line, **data})
    return _record


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    if not RESULTS:
        return
    out = ROOT / "results" / f"run-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(RESULTS, indent=2))
    tr = terminalreporter
    tr.section("measurements")
    for r in RESULTS:
        tr.write_line(r["line"])
    tr.write_line(f"\nfull data: {out.relative_to(ROOT)}")
