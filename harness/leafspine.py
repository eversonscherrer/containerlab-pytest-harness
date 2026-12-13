"""The multivendor leaf-spine (T3): what it should look like, and how to poke it.

SR Linux nodes are queried with `sr_cli "info from state ... | as json"`, FRR nodes with
`vtysh -c "... json"`. Both answers are parsed as JSON, never grepped as text.
"""
from __future__ import annotations

import itertools
import json
import re
import statistics
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from .lab import Lab
from .wait import Timeout, wait_until

SRL = {"spine1", "leaf1", "leaf2"}
FRR = {"border-leaf", "spine2"}
ASN = {"border-leaf": 65000, "spine1": 65100, "spine2": 65100, "leaf1": 65101, "leaf2": 65102}
EXPECTED_PEERS = {"border-leaf": 2, "spine1": 3, "spine2": 3, "leaf1": 2, "leaf2": 2}

# Every host subnet must be reachable through BOTH spines from these routers (ECMP).
ECMP_EXPECTED = {
    "border-leaf": ["192.168.11.0/24", "192.168.21.0/24"],
    "leaf1": ["192.168.21.0/24"],
    "leaf2": ["192.168.11.0/24"],
}


@dataclass(frozen=True)
class Link:
    a: str
    a_if: str  # Linux name inside the container (SR Linux: e1-3 = ethernet-1/3)
    a_ip: str
    b: str
    b_if: str
    b_ip: str

    @property
    def name(self) -> str:
        return f"{self.a}--{self.b}"


LINKS = {l.name: l for l in [
    Link("border-leaf", "eth1", "10.0.0.0", "spine1", "e1-1", "10.0.0.1"),
    Link("border-leaf", "eth2", "10.0.0.2", "spine2", "eth1", "10.0.0.3"),
    Link("spine1", "e1-2", "10.0.1.0", "leaf1", "e1-49", "10.0.1.1"),
    Link("spine1", "e1-3", "10.0.1.2", "leaf2", "e1-49", "10.0.1.3"),
    Link("spine2", "eth2", "10.0.2.0", "leaf1", "e1-50", "10.0.2.1"),
    Link("spine2", "eth3", "10.0.2.2", "leaf2", "e1-50", "10.0.2.3"),
]}

# tc1 and tc2 carry 5 addresses each; every src/dst pair hashes onto its own ECMP path.
PROBE_SRCS = [f"192.168.11.{i}" for i in range(10, 15)]
PROBE_DSTS = [f"192.168.21.{i}" for i in range(10, 15)]


def srl_name(linux_if: str) -> str:
    m = re.fullmatch(r"e(\d+)-(\d+)", linux_if)
    if not m:
        raise ValueError(linux_if)
    return f"ethernet-{m.group(1)}/{m.group(2)}"


def parse_ping(out: str) -> Tuple[int, int, List[int]]:
    """Return (transmitted, received, sorted list of icmp_seq that got a reply)."""
    m = re.search(r"(\d+) packets transmitted, (\d+) (?:packets )?received", out)
    if not m:
        raise ValueError(f"cannot parse ping output:\n{out[-500:]}")
    seqs = sorted({int(s) for s in re.findall(r"icmp_seq=(\d+)", out)})
    return int(m.group(1)), int(m.group(2)), seqs


def gaps(seqs: List[int], sent: int) -> List[Tuple[int, int]]:
    """Runs of missing sequence numbers as (first_missing_seq, length). iputils counts from 1."""
    out, expected = [], 1
    for s in seqs + [sent + 1]:
        if s > expected:
            out.append((expected, s - expected))
        expected = s + 1
    return out


class LeafSpine:
    def __init__(self, lab: Lab):
        self.lab = lab

    # ---- control plane ---------------------------------------------------------
    def srl_state(self, node: str, path: str):
        return json.loads(self.lab.exec(node, "sr_cli", f"info from state {path} | as json"))

    def srl_commit(self, node: str, *lines: str) -> None:
        script = "\n".join(["enter candidate", *lines, "commit now"]) + "\n"
        self.lab.exec(node, "sr_cli", "-ed", stdin=script)

    def vtysh_json(self, node: str, cmd: str):
        return json.loads(self.lab.exec(node, "vtysh", "-c", f"{cmd} json"))

    def vtysh_conf(self, node: str, *lines: str) -> None:
        args = ["vtysh", "-c", "conf t"]
        for l in lines:
            args += ["-c", l]
        self.lab.exec(node, *args)

    def bgp_states(self, node: str) -> Dict[str, str]:
        """peer address -> session state, lowercase ('established', 'active', ...)."""
        if node in FRR:
            peers = self.vtysh_json(node, "show bgp summary").get("ipv4Unicast", {}).get("peers", {})
            return {ip: p["state"].lower() for ip, p in peers.items()}
        data = self.srl_state(node, "network-instance default protocols bgp neighbor * session-state")
        return {n["peer-address"]: n["session-state"].lower() for n in data.get("neighbor", [])}

    def next_hops(self, node: str, prefix: str) -> List[str]:
        if node in FRR:
            routes = self.vtysh_json(node, f"show ip route {prefix}").get(prefix, [])
            return sorted(nh["ip"] for r in routes if r.get("selected") for nh in r["nexthops"]
                          if nh.get("active") and "ip" in nh)
        data = json.loads(self.lab.exec(
            node, "sr_cli", f"show network-instance default route-table ipv4-unicast prefix {prefix} | as json"))
        hops: List[str] = []
        for inst in data.get("instance", []):
            for r in inst.get("ip route", []):
                if r.get("Active") == "True":
                    hops += [h.split()[0].split("/")[0] for h in r["Next-hop (Type)"].splitlines() if h.strip()]
        return sorted(hops)

    def bgp_converged(self) -> bool:
        return all(list(self.bgp_states(n).values()).count("established") >= k
                   for n, k in EXPECTED_PEERS.items())

    def ecmp_ok(self) -> bool:
        return all(len(self.next_hops(n, p)) >= 2 for n, ps in ECMP_EXPECTED.items() for p in ps)

    def wait_converged(self, timeout: float = 300) -> float:
        t = wait_until(self.bgp_converged, timeout, step=3, what="all BGP sessions Established")
        return t + wait_until(self.ecmp_ok, 120, step=1, what="ECMP over both spines")

    # ---- data plane ------------------------------------------------------------
    def ping(self, src: str, dst: str, count: int = 5, interval: float = 0.2,
             src_ip: Optional[str] = None) -> Tuple[int, int]:
        args = ["ping", "-n", "-c", str(count), "-i", str(interval), "-W", "1"]
        if src_ip:
            args += ["-I", src_ip]
        tx, rx, _ = parse_ping(self.lab.exec(src, *args, dst, check=False, timeout=count * interval + 30))
        return tx, rx

    def iperf_mbps(self, src: str, dst_ip: str, seconds: int = 5) -> float:
        out = self.lab.exec(src, "iperf3", "-c", dst_ip, "-t", str(seconds), "-J", timeout=seconds + 30)
        return json.loads(out)["end"]["sum_received"]["bits_per_second"] / 1e6

    # ---- failures --------------------------------------------------------------
    def link_packets(self, link: Link) -> int:
        out = self.lab.sh(link.a, f"cat /sys/class/net/{link.a_if}/statistics/tx_packets "
                                  f"/sys/class/net/{link.a_if}/statistics/rx_packets")
        return sum(int(x) for x in out.split())

    def set_link(self, link: Link, up: bool) -> None:
        """Cable pulled / plugged back: both ends see the carrier change immediately."""
        self.lab.exec(link.a, "ip", "link", "set", link.a_if, "up" if up else "down")

    def set_silent_failure(self, link: Link, on: bool) -> None:
        """The link stays UP but drops everything in both directions (a broken optic, a bad
        middlebox). Only a protocol timer (BGP hold, BFD) can notice."""
        i = link.a_if
        if on:
            self.lab.sh(link.a, f"tc qdisc add dev {i} clsact && "
                                f"tc filter add dev {i} ingress matchall action drop && "
                                f"tc filter add dev {i} egress matchall action drop")
        else:
            self.lab.sh(link.a, f"tc qdisc del dev {i} clsact", check=False)

    def find_probe(self, link: Link, count: int = 30) -> Tuple[str, str, int]:
        """Pick a tc1->tc2 address pair whose ping crosses `link` (ideally both directions).

        Returns (src_ip, dst_ip, directions) with directions = 2 (request and reply cross the
        link), 1 (only one of them) or 0 (no pair found)."""
        best = (PROBE_SRCS[0], PROBE_DSTS[0], 0)
        for s, d in itertools.product(PROBE_SRCS, PROBE_DSTS):
            before = self.link_packets(link)
            self.ping("tc1", d, count=count, interval=0.01, src_ip=s)
            crossed = self.link_packets(link) - before
            dirs = 2 if crossed >= 1.8 * count else 1 if crossed >= 0.8 * count else 0
            if dirs == 2:
                return s, d, 2
            if dirs > best[2]:
                best = (s, d, dirs)
        return best

    def measure_outage(self, link: Link, fail: Callable[[], None], restore: Callable[[], None],
                       hold: float, interval: float = 0.01, pre: float = 2.0,
                       recover_timeout: float = 120) -> dict:
        """Fast ping across `link`, fail it, keep it failed `hold` seconds, restore it.

        Outage = longest run of unanswered pings x interval. Gaps are split into the one
        caused by the failure and the one (if any) caused by the restoration.
        `ecmp_restored_s` is None when the fabric did not get both paths back within
        `recover_timeout` after the restoration (the caller decides what that means)."""
        self.wait_converged(timeout=180)  # every run starts from a fully converged fabric
        src, dst, dirs = self.find_probe(link)
        if dirs == 0:
            raise RuntimeError(f"no probe pair crosses {link.name}")
        # -c, not -w: with a deadline iputils ping quits on the first ICMP error, and during a
        # failure a spine that already lost the route answers "Destination Net Unreachable".
        p = self.lab.popen("tc1", "ping", "-n", "-i", str(interval), "-W", "1",
                           "-c", str(int((pre + hold + 150) / interval)), "-I", src, dst)
        t0 = time.monotonic()
        time.sleep(pre)
        fail()
        time.sleep(hold)
        restore()
        try:
            ecmp_back_s: Optional[float] = wait_until(self.ecmp_ok, recover_timeout, step=0.5, what="ECMP restored")
        except Timeout:
            ecmp_back_s = None
        time.sleep(2)
        exited_early = p.poll() is not None
        self.lab.exec("tc1", "pkill", "-INT", "-x", "ping", check=False)
        out, err = p.communicate(timeout=30)
        sent, received, seqs = parse_ping(out)
        expected = (time.monotonic() - t0) / interval
        if exited_early or sent < 0.5 * expected:
            raise RuntimeError(f"probe ping stopped early ({sent} sent, ~{expected:.0f} expected): {err[-300:]}")
        restore_seq = int((pre + hold) / interval)
        fail_gaps = [n for first, n in gaps(seqs, sent) if first < restore_seq]
        restore_gaps = [n for first, n in gaps(seqs, sent) if first >= restore_seq]
        return {
            "link": link.name, "probe": f"{src}->{dst}", "probe_directions": dirs,
            "interval_ms": interval * 1000, "sent": sent, "lost": sent - received,
            "outage_ms": max(fail_gaps, default=0) * interval * 1000,
            "unanswered_ms": sum(fail_gaps) * interval * 1000,
            "restore_glitch_ms": max(restore_gaps, default=0) * interval * 1000,
            "ecmp_restored_s": None if ecmp_back_s is None else round(ecmp_back_s, 2),
        }

    # ---- BFD -------------------------------------------------------------------
    def _bfd_side(self, node: str, my_if: str, peer_ip: str, enable: bool, interval_ms: int) -> None:
        if node in FRR:
            if enable:
                self.vtysh_conf(node, "bfd", "profile harness", f"transmit-interval {interval_ms}",
                                f"receive-interval {interval_ms}", "exit", "exit",
                                f"router bgp {ASN[node]}", f"neighbor {peer_ip} bfd profile harness")
            else:
                self.vtysh_conf(node, f"router bgp {ASN[node]}", f"no neighbor {peer_ip} bfd")
        else:
            sub = f"{srl_name(my_if)}.0"
            us = interval_ms * 1000
            if enable:
                self.srl_commit(node,
                                f"set / bfd subinterface {sub} admin-state enable desired-minimum-transmit-interval {us} "
                                f"required-minimum-receive {us} detection-multiplier 3",
                                f"set / network-instance default protocols bgp neighbor {peer_ip} failure-detection enable-bfd true")
            else:
                self.srl_commit(node,
                                f"delete / network-instance default protocols bgp neighbor {peer_ip} failure-detection",
                                f"delete / bfd subinterface {sub}")

    def set_bfd(self, link: Link, enable: bool, interval_ms: int = 100) -> None:
        self._bfd_side(link.a, link.a_if, link.b_ip, enable, interval_ms)
        self._bfd_side(link.b, link.b_if, link.a_ip, enable, interval_ms)

    def bfd_session(self, link: Link) -> Optional[dict]:
        """State of the BFD session on the link, with the intervals actually in use (ms)."""
        if link.a in FRR:
            for p in self.vtysh_json(link.a, "show bfd peers"):
                if p.get("peer") == link.b_ip:
                    return {"status": p["status"],
                            "local_tx_ms": p["transmit-interval"],
                            "remote_tx_ms": p["remote-transmit-interval"],
                            "detect_mult": p["detect-multiplier"]}
            return None
        data = self.srl_state(link.a, "bfd network-instance default peer *")
        for p in data.get("peer", []):
            if p.get("remote-address") == link.b_ip:
                return {"status": p["session-state"].lower(),
                        "local_tx_ms": int(p["active-transmit-interval"]) / 1000,
                        "remote_tx_ms": None, "detect_mult": p.get("remote-multiplier")}
        return None


def summarize(runs: List[dict], key: str) -> dict:
    vals = [r[key] for r in runs]
    return {"median": statistics.median(vals), "min": min(vals), "max": max(vals), "n": len(vals)}
