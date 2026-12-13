"""The two-path network (T4): the knobs a scheduler can turn, and the telemetry it can read."""
from __future__ import annotations

import time
from typing import Dict, Optional

from .lab import Lab
from .wait import wait_until

DST = "192.168.3.10"
DST_NET = "192.168.3.0/24"
PATHS = {"p1": {"next_hop": "10.1.1.1", "edge_if": "eth3"},
         "p2": {"next_hop": "10.1.2.1", "edge_if": "eth4"}}
USERS = {"A": {"host": "userA", "src": "192.168.1.10", "table": 101, "port": 5201, "edge_if": "eth1"},
         "B": {"host": "userB", "src": "192.168.2.10", "table": 102, "port": 5202, "edge_if": "eth2"}}
NOMINAL_MBPS = 100


class TwoPath:
    def __init__(self, lab: Lab):
        self.lab = lab

    # ---- knobs -------------------------------------------------------------------
    def set_capacity(self, path: str, mbps: float) -> None:
        """Bottleneck of a path: token bucket on the path router's egress towards edge2."""
        self.lab.exec(path, "tc", "qdisc", "replace", "dev", "eth2", "root", "tbf",
                      "rate", f"{mbps}mbit", "burst", "128kb", "latency", "50ms")

    def set_path(self, user: str, path: str) -> None:
        u = USERS[user]
        self.lab.exec("edge1", "ip", "route", "replace", DST_NET, "via", PATHS[path]["next_hop"],
                      "table", str(u["table"]))

    def set_limit(self, user: str, mbps: Optional[float]) -> None:
        """Rate-limit a user at its own host (None = unlimited)."""
        host = USERS[user]["host"]
        if mbps is None:
            self.lab.exec(host, "tc", "qdisc", "del", "dev", "eth1", "root", check=False)
        else:
            self.lab.exec(host, "tc", "qdisc", "replace", "dev", "eth1", "root", "tbf",
                          "rate", f"{mbps:.1f}mbit", "burst", "128kb", "latency", "50ms")

    def reset(self) -> None:
        for p in PATHS:
            self.set_capacity(p, NOMINAL_MBPS)
        for u in USERS:
            self.set_limit(u, None)
        self.set_path("A", "p1")
        self.set_path("B", "p2")

    # ---- telemetry -----------------------------------------------------------------
    def counters(self) -> Dict[str, float]:
        """Byte counters on edge1, read in one exec: what each user sent (rx on its port)
        and what each path carried (tx towards p1/p2)."""
        names = {f"{u}_bytes": f"{v['edge_if']}/statistics/rx_bytes" for u, v in USERS.items()}
        names.update({f"{p}_bytes": f"{v['edge_if']}/statistics/tx_bytes" for p, v in PATHS.items()})
        out = self.lab.sh("edge1", " ".join(["cat"] + [f"/sys/class/net/{f}" for f in names.values()]))
        vals = dict(zip(names, (int(x) for x in out.split())))
        vals["t"] = time.monotonic()
        return vals

    def path_of(self, user: str) -> str:
        out = self.lab.exec("edge1", "ip", "route", "show", "table", str(USERS[user]["table"]))
        return next(p for p, v in PATHS.items() if v["next_hop"] in out)

    def wait_ready(self, timeout: float = 60) -> None:
        def ok() -> bool:
            return all(" 0% packet loss" in self.lab.exec(u["host"], "ping", "-c", "2", "-W", "1", DST, check=False)
                       for u in USERS.values())
        wait_until(ok, timeout, step=2, what="both users reach dst")
