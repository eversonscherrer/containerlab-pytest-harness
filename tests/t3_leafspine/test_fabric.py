"""T3, part 1: is the fabric healthy? (the old test.sh, as assertions)"""
import pytest

from harness.leafspine import ECMP_EXPECTED, EXPECTED_PEERS


@pytest.mark.parametrize("node", list(EXPECTED_PEERS))
def test_bgp_sessions_established(leafspine, node):
    states = leafspine.bgp_states(node)
    assert len(states) == EXPECTED_PEERS[node], f"{node}: expected {EXPECTED_PEERS[node]} peers, got {states}"
    down = {peer: s for peer, s in states.items() if s != "established"}
    assert not down, f"{node}: sessions not established: {down}"


@pytest.mark.parametrize("node,prefix", [(n, p) for n, ps in ECMP_EXPECTED.items() for p in ps])
def test_ecmp_over_both_spines(leafspine, node, prefix):
    hops = leafspine.next_hops(node, prefix)
    assert len(hops) == 2, f"{node}: {prefix} should have 2 next hops (one per spine), has {hops}"


@pytest.mark.parametrize("src,dst", [
    ("tc1", "192.168.21.10"),     # leaf1 -> spine -> leaf2
    ("tc2", "192.168.11.10"),     # and back
    ("client", "192.168.11.10"),  # dual-homed client, leg on leaf1
    ("client", "192.168.21.10"),  # dual-homed client, leg on leaf2
])
def test_ping_without_loss(leafspine, src, dst):
    tx, rx = leafspine.ping(src, dst, count=10, interval=0.1)
    assert rx == tx, f"{src} -> {dst}: {tx - rx} of {tx} pings lost"


def test_throughput_tc1_to_tc2(leafspine, request, record):
    minimum = request.config.getoption("--min-mbps")
    mbps = leafspine.iperf_mbps("tc1", "192.168.21.10", seconds=5)
    record(f"iperf3 tc1 -> tc2: {mbps:.1f} Mbit/s", mbps=round(mbps, 1))
    assert mbps >= minimum, f"{mbps:.1f} Mbit/s, expected at least {minimum}"
