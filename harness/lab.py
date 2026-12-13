"""Drive a containerlab topology from Python.

containerlab itself runs in a container (the documented way on macOS + Docker Desktop),
and every command on a node goes through `docker exec`. Nothing is installed in the nodes.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import List, Optional

CLAB_IMAGE = "ghcr.io/srl-labs/clab:0.83.0"


class CmdError(RuntimeError):
    pass


def run(cmd: List[str], check: bool = True, timeout: Optional[float] = 60, stdin: Optional[str] = None) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=stdin)
    if check and p.returncode != 0:
        raise CmdError(f"{' '.join(cmd)}\n-> exit {p.returncode}\n{p.stdout}\n{p.stderr}")
    return p.stdout


class Lab:
    def __init__(self, topology: Path):
        self.topology = Path(topology).resolve()
        m = re.search(r"^name:\s*(\S+)", self.topology.read_text(), re.M)
        if not m:
            raise ValueError(f"no 'name:' in {self.topology}")
        self.name = m.group(1)

    # ---- lifecycle -------------------------------------------------------------
    def _clab(self, *args: str, timeout: float = 900) -> str:
        d = str(self.topology.parent)
        return run(["docker", "run", "--rm", "--privileged", "--network", "host", "--pid=host",
                    "-v", "/var/run/docker.sock:/var/run/docker.sock", "-v", "/run/netns:/run/netns",
                    "-v", f"{d}:{d}", "-w", d, CLAB_IMAGE,
                    "containerlab", *args, "-t", self.topology.name], timeout=timeout)

    def containers(self, all_states: bool = False) -> List[str]:
        out = run(["docker", "ps", *(["-a"] if all_states else []), "--format", "{{.Names}}",
                   "--filter", f"label=containerlab={self.name}"])
        return out.split()

    def is_running(self) -> bool:
        return bool(self.containers())

    def deploy(self) -> None:
        # Leftovers from an interrupted deploy make containerlab refuse to start: clear them first.
        if self.containers(all_states=True):
            self.destroy()
        self._clab("deploy")

    def destroy(self) -> None:
        self._clab("destroy", "--cleanup")
        leftovers = self.containers(all_states=True)
        if leftovers:
            run(["docker", "rm", "-f", *leftovers])

    # ---- talking to nodes ------------------------------------------------------
    def container(self, node: str) -> str:
        return f"clab-{self.name}-{node}"

    def exec(self, node: str, *cmd: str, check: bool = True, timeout: Optional[float] = 60,
             stdin: Optional[str] = None) -> str:
        return run(["docker", "exec", *(["-i"] if stdin is not None else []), self.container(node), *cmd],
                   check=check, timeout=timeout, stdin=stdin)

    def sh(self, node: str, script: str, **kw) -> str:
        return self.exec(node, "sh", "-c", script, **kw)

    def popen(self, node: str, *cmd: str) -> subprocess.Popen:
        """Start a long command on a node without waiting (iperf3, fast ping...)."""
        return subprocess.Popen(["docker", "exec", self.container(node), *cmd],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
