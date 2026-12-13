# pytest harness for containerlab network experiments

A small, reusable test harness that deploys containerlab topologies, asks the routers
whether they are healthy, breaks things on purpose and measures what happens, all from
one `pytest` command with a pass/fail report and a JSON file of measurements.

It contains two experiments:

- **T3, multivendor leaf-spine:** the fabric's health checks become assertions, and the
  harness measures how long traffic is interrupted when a link fails. It compares three
  kinds of failure: a pulled cable, a silent failure, and a silent failure with BFD.
- **T4, two paths, two users and a capacity drop:** a deadline-driven transfer and a bulk
  transfer with a guaranteed minimum share two 100 Mbit/s paths. In the middle of the run
  one path drops. A static assignment is compared with a deadline-aware scheduler, behind
  an interface that any other policy (including an AI agent) can implement.

Everything runs on a laptop (tested on an Apple Silicon Mac with Docker Desktop).

## Layout

```
topology/leaf-spine/     T3 lab: SR Linux + FRR leaf-spine (lab name harness-ls)
topology/two-path/       T4 lab: all-Linux two-path network (lab name harness-2p)
harness/
  lab.py                 deploy/destroy (containerlab runs in a container), docker exec
  wait.py                wait_until(): poll a condition instead of sleeping a fixed time
  leafspine.py           T3: BGP/route queries as JSON, link failures, BFD, outage probe
  twopath.py             T4: knobs (path per user, rate limits, capacity) and counters
  schedulers.py          T4: the scheduler interface + static and deadline-aware policies
  experiment.py          T4: one experiment run and its metrics
tests/
  conftest.py            fixtures: deploy a lab once per session, --keep-lab, results
  t3_leafspine/          test_fabric.py (health), test_failover.py (measurements)
  t4_scheduler/          test_scheduler.py
results/                 run-<timestamp>.json with every measurement (git-ignored)
plot_results.py          charts from a results file (docs/ holds the ones in this README)
watch_t4.sh              live view of the T4 lab: each user's path, capacities, limits
```

## Requirements

- Docker (Docker Desktop on macOS). containerlab is not installed: it runs from the
  `ghcr.io/srl-labs/clab` image.
- Python 3.9+ with `pip install -r requirements.txt` (pytest, plus matplotlib for the charts).
- About 4 GB of free memory for the leaf-spine lab (three SR Linux nodes). The two-path lab
  needs very little.

## Running

```bash
pytest                                   # everything (about 20 minutes)
pytest tests/t3_leafspine/test_fabric.py # health checks only (about 15 s once the lab is up)
pytest -m "not failover"                 # skip the slow link-failure measurements
pytest -m experiment                     # T4 only
pytest --keep-lab                        # leave the labs running afterwards
pytest --repeats 5                       # more repetitions per failure measurement
```

Charts: `python3 plot_results.py` draws the newest `results/run-*.json` into `results/*.png`
(needs matplotlib; it plots whatever the run contains). The charts below were made with
`python3 plot_results.py results/<full-run>.json --out docs`.

A lab is deployed only when a selected test needs it. If it is already running it is
reused and left running. At the end the harness prints a **measurements** section and
writes `results/run-<timestamp>.json`.

To deploy a lab by hand (to explore it), run containerlab the same way the harness does:

```bash
cd topology/leaf-spine
docker run --rm -it --privileged --network host --pid=host \
  -v /var/run/docker.sock:/var/run/docker.sock -v /run/netns:/run/netns \
  -v "$PWD":"$PWD" -w "$PWD" ghcr.io/srl-labs/clab:0.83.0 \
  containerlab deploy -t leaf-spine.clab.yml        # or: destroy --cleanup
```

## T3: leaf-spine health and failure recovery

```mermaid
flowchart TB
  BL["border-leaf<br/>FRR · AS 65000"]
  S1["spine1<br/>SR Linux · AS 65100"]
  S2["spine2<br/>FRR · AS 65100"]
  L1["leaf1<br/>SR Linux · AS 65101"]
  L2["leaf2<br/>SR Linux · AS 65102"]
  TC1["tc1<br/>192.168.11.10-14"]
  TC2["tc2<br/>192.168.21.10-14"]
  CL["client<br/>(dual-homed)"]
  BL --- S1 & S2
  S1 --- L1 & L2
  S2 --- L1
  S2 ===|"failures injected here (FRR ↔ SR Linux)"| L2
  L1 --- TC1 & CL
  L2 --- TC2 & CL
```

**Health (`test_fabric.py`)**
- Every BGP session on every router is Established.
- Host subnets have two next hops (ECMP over both spines).
- Pings between hosts lose nothing.
- iperf3 from tc1 to tc2 reaches a minimum rate (`--min-mbps`, default 20).

Routers are queried in JSON, never by grepping text:
- SR Linux: `sr_cli "info from state ... | as json"`
- FRR: `vtysh -c "... json"`

**Failure recovery (`test_failover.py`).** Each run follows the same steps:
1. Wait until the fabric is fully converged.
2. Pick a probe: tc1 and tc2 have five addresses each, so the harness tries the source and
   destination pairs and keeps one whose packets cross the link under test in both
   directions. It confirms this with the link's packet counters. ECMP hashing is stable
   per address pair, so the choice holds.
3. Ping every 10 ms, break the link, wait, then restore it.
4. Outage = the longest run of unanswered pings. The harness also records how long the
   fabric takes to have both paths again.

| Test | Failure | What can detect it |
|---|---|---|
| `test_link_down` | the interface goes down (the cable is pulled), on an SR Linux↔SR Linux and an FRR↔SR Linux link | both ends lose carrier immediately |
| `test_silent_failure_without_bfd` | the link stays up but drops everything (`tc` filters on both directions) | only the BGP hold timer (negotiated 9 s here: FRR `datacenter` defaults) |
| `test_silent_failure_with_bfd` | the same, with BFD on the link | BFD: detect multiplier × interval |
| `test_bfd_session_recovers_by_itself` | the same, then the failure is repaired | marked `xfail`: see the findings below |

## T4: a deadline-aware scheduler

```mermaid
flowchart LR
  A["userA<br/>375 MB before t = 45 s"] --> E1
  B["userB<br/>bulk, ≥ 20 Mbit/s always"] --> E1
  E1["edge1<br/>policy routing per user"] --> P1["p1<br/>100 → drops mid-run"] --> E2["edge2"]
  E1 --> P2["p2<br/>100 Mbit/s"] --> E2
  E2 --> D["dst<br/>iperf3 servers"]
  SCH(["scheduler<br/>every 1 s: observe → plan"]) -. "path per user,<br/>rate limits" .-> E1
  E1 -. "byte counters" .-> SCH
```

All nodes are plain Linux, so forwarding is never the bottleneck. Each path's capacity is
a `tc` token bucket on the path router. There is no routing protocol: **the scheduler is
the control plane.** It moves a user to another path with source-based policy routing on
edge1, and it can rate-limit a user at its host. The only telemetry it reads is byte
counters on edge1.

Timeline of one run (60 s):
- Both users start at t = 0: A on p1, B on p2.
- At t = 20 s the harness drops p1 to 30 Mbit/s, or to 15 Mbit/s in the second scenario.
- Every second the scheduler receives an `Observation` and returns a `Plan`. The harness
  applies whatever changed.

| Scheduler | Policy |
|---|---|
| `static` | assigns the paths once and never looks again |
| `deadline-aware` | if A is behind schedule (A's rate < remaining data / time left × 1.15), A gets the path with the most estimated capacity. If the other path still covers B's minimum, B moves there; otherwise B shares A's path, limited to exactly its minimum until A finishes. A path's capacity is estimated from the rate it carries while an unlimited TCP user is on it. |

The metrics are the questions the experiment asks:
- Did A meet its deadline?
- How much did B deliver?
- Did B ever drop below its guarantee (seconds under 90% of the minimum)?
- How long after the drop did the scheduler act?

**Plugging in another policy (for example an agent).** Subclass `Scheduler` in
`harness/schedulers.py`, implement `decide(obs) -> Plan` and add it to `SCHEDULERS`. Every
T4 test then runs against it too. The scheduler never touches the network: it sees an
`Observation` (rates per user and per path, bytes sent, finished flags, current plan) and
returns, for each user, a path and an optional rate limit.

## Results

Full run on an Apple Silicon Mac (Docker Desktop, 8 CPUs, 8 GB): **28 passed, 1 xfailed,
20 minutes**, with 3 repetitions per failure measurement.

**T3: recovery after a failure** (tc1 → tc2 probe every 10 ms)

![T3: traffic interruption per failure type](docs/t3-recovery.png)

| Failure | Link | Outage, median (min–max) | Both paths back after repair |
|---|---|---|---|
| link down | spine1–leaf2 (SR Linux ↔ SR Linux) | 90 ms (80–130) | 43.9 s |
| link down | spine2–leaf2 (FRR ↔ SR Linux) | 50 ms (40–50) | 18.9 s |
| silent, no BFD | spine2–leaf2 | 8.0 s (6.3–8.1) | 5.9 s |
| silent, with BFD | spine2–leaf2 | 2.4 s (2.4–2.6) | did not recover by itself |

What these numbers show:
- **A pulled cable costs tens of milliseconds.** Both ends see the carrier drop and BGP
  withdraws the routes at once. While the withdrawal propagates, the spine that already
  lost the route answers "Destination Net Unreachable".
- **A silent failure is two orders of magnitude worse,** bounded by the 9 s hold timer.
- **BFD cuts that to about 2.4 s, not to 300 ms.** BFD was configured at 100 ms on both
  sides, but SR Linux in a container runs it at 1 s (FRR reports a remote interval of
  1000 ms), so detection takes 3 × 1 s.
- **Interop issue.** After BFD takes the FRR ↔ SR Linux session down, the session does not
  come back after the link is repaired: FRR keeps the peer Idle ("BFD Down") and SR Linux
  shows no BFD session for it. The harness has to remove BFD to let BGP re-establish.
  `test_bfd_session_recovers_by_itself` records this as an expected failure; it will show
  up as XPASS if a future version fixes it.

**T4: scheduler comparison** (A: 375 MB with a 45 s deadline; B: minimum 20 Mbit/s; p1 drops at t = 20 s)

![T4: per-user rate over time, static vs deadline-aware](docs/t4-scheduler.png)

| p1 drops to | Scheduler | A finishes | Deadline | B delivered | B lowest rate | Reaction |
|---|---|---|---|---|---|---|
| 30 Mbit/s | static | 58.0 s | missed | 717.8 MB | 98.2 Mbit/s | — |
| 30 Mbit/s | deadline-aware | 33.0 s | met | 627.0 MB | 29.4 Mbit/s | 2.0 s |
| 15 Mbit/s | static | 94.1 s | missed | 717.8 MB | 97.0 Mbit/s | — |
| 15 Mbit/s | deadline-aware | 36.0 s | met | 585.5 MB | 19.6 Mbit/s | 2.0 s |

The trade-off is explicit: meeting A's deadline costs B 13 to 18% of its volume, and B
never went under the 90% tolerance: its lowest one-second sample was 19.6 Mbit/s, while
it was capped at exactly 20 Mbit/s. The 2 s reaction time is the two-sample window the
scheduler averages over, at 1 s per sample.

## Notes

- **Versions:** SR Linux is pinned to 25.3.3, because 25.10 and 26.x crash on Docker
  Desktop for Mac. The FRR version is 10.2.1.
- **MTU:** interfaces facing SR Linux are set to 1500, because containerlab veths default
  to 9500.
- **Absolute numbers:** they come from containers on a laptop. Throughput through
  SR Linux is about 60 to 90 Mbit/s, and the timings are software timings. What carries
  over to real hardware is the method and the relative comparisons.
- **Failure injection:** a link is failed from one end (`ip link set ... down`, or
  `tc ... clsact` filters for a silent failure). Restoring always undoes exactly that.
