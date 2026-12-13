"""T3, part 2: break the fabric on purpose and measure how long traffic suffers.

Outage = longest run of unanswered pings, probing every 10 ms with a tc1->tc2 address pair
chosen so that its packets cross the link being broken.
"""
import pytest

from harness.leafspine import LINKS, summarize
from harness.wait import wait_until

pytestmark = pytest.mark.failover

MULTIVENDOR = LINKS["spine2--leaf2"]  # FRR <-> SR Linux


def _line(kind, link, runs):
    o, e = summarize(runs, "outage_ms"), [r["ecmp_restored_s"] for r in runs]
    back = "never (within the wait)" if None in e else f"median {sorted(e)[len(e) // 2]:.1f} s"
    return (f"{kind:<22} {link:<14} outage median {o['median']:>6.0f} ms "
            f"(min {o['min']:.0f}, max {o['max']:.0f}, n={o['n']}) | both paths back: {back}")


def _hold_time_s(ls, link) -> float:
    """Negotiated BGP hold time on the link (read on the FRR side)."""
    frr, peer = (link.a, link.b_ip) if link.a in ("spine2", "border-leaf") else (link.b, link.a_ip)
    return ls.vtysh_json(frr, f"show bgp neighbors {peer}")[peer]["bgpTimerHoldTimeMsecs"] / 1000


@pytest.mark.parametrize("link_name", ["spine1--leaf2", "spine2--leaf2"])
def test_link_down(leafspine, record, repeats, link_name):
    """Cable pulled: both ends lose carrier at once, so BGP reacts without waiting for timers."""
    link = LINKS[link_name]
    runs = [leafspine.measure_outage(link, lambda: leafspine.set_link(link, False),
                                     lambda: leafspine.set_link(link, True), hold=5)
            for _ in range(repeats)]
    record(_line("link down", link_name, runs), kind="link-down", link=link_name, runs=runs)
    assert max(r["outage_ms"] for r in runs) < 1000, "carrier loss should reroute in well under a second"
    assert all(r["ecmp_restored_s"] is not None for r in runs), "fabric did not get both paths back"


def test_silent_failure_without_bfd(leafspine, record, repeats):
    """The link stays up but drops everything: only the BGP hold timer can notice."""
    link = MULTIVENDOR
    hold = _hold_time_s(leafspine, link)
    runs = [leafspine.measure_outage(link, lambda: leafspine.set_silent_failure(link, True),
                                     lambda: leafspine.set_silent_failure(link, False), hold=hold + 6)
            for _ in range(repeats)]
    record(_line("silent, no BFD", link.name, runs) + f" | BGP hold {hold:.0f} s",
           kind="silent-no-bfd", link=link.name, bgp_hold_s=hold, runs=runs)
    assert max(r["outage_ms"] for r in runs) <= (hold + 1) * 1000, "detection should be bounded by the hold time"


@pytest.fixture
def bfd(leafspine):
    link = MULTIVENDOR

    def up() -> dict:
        leafspine.set_bfd(link, True)
        wait_until(lambda: (leafspine.bfd_session(link) or {}).get("status") == "up", 60, what="BFD up")
        return leafspine.bfd_session(link)

    def unstick() -> None:
        """Observed interop issue: after a BFD-detected failure the session does not come back
        by itself. Removing BFD lets BGP re-establish; then BFD is enabled again."""
        leafspine.set_bfd(link, False)
        leafspine.wait_converged(timeout=180)
        up()

    session = up()
    yield link, session, unstick
    leafspine.set_bfd(link, False)
    leafspine.wait_converged(timeout=180)


def test_silent_failure_with_bfd(leafspine, record, repeats, bfd):
    """Same silent failure, with BFD on the link: detection = detect-multiplier x interval."""
    link, session, unstick = bfd
    interval_ms = max(session["local_tx_ms"], session["remote_tx_ms"] or 0)
    bound_ms = session["detect_mult"] * interval_ms + 1000
    runs = []
    for _ in range(repeats):
        r = leafspine.measure_outage(link, lambda: leafspine.set_silent_failure(link, True),
                                     lambda: leafspine.set_silent_failure(link, False),
                                     hold=10, recover_timeout=60)
        runs.append(r)
        if r["ecmp_restored_s"] is None:
            unstick()
    record(_line("silent, with BFD", link.name, runs) +
           f" | BFD tx {session['local_tx_ms']:g}/{session['remote_tx_ms']:g} ms x{session['detect_mult']}",
           kind="silent-bfd", link=link.name, bfd=session, runs=runs)
    assert max(r["outage_ms"] for r in runs) <= bound_ms, f"BFD should detect within ~{bound_ms} ms"


@pytest.mark.xfail(reason="observed with FRR 10.2.1 + SR Linux 25.3.3: after BFD takes the session down, "
                          "FRR keeps the peer Idle ('BFD Down') and SR Linux shows no BFD session, "
                          "so BGP never comes back on its own", strict=False)
def test_bfd_session_recovers_by_itself(leafspine, bfd):
    link, _, unstick = bfd
    r = leafspine.measure_outage(link, lambda: leafspine.set_silent_failure(link, True),
                                 lambda: leafspine.set_silent_failure(link, False),
                                 hold=10, recover_timeout=90)
    if r["ecmp_restored_s"] is None:
        unstick()  # leave the fabric healthy for whatever runs next
    assert r["ecmp_restored_s"] is not None, "BGP over the BFD-protected link did not come back within 90 s"
