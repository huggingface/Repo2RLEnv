"""Credential-free cloud probes for ProgramGen's Linux isolation contracts.

This module dispatches through RemoteWorker; it never runs Docker locally.
The checks follow LegoX/ProgramGen's diagnostics at revision
4b766f9110b5439a882946492c8f2d72f7bb0451. See provenance.md.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from repo2rlenv.execution.base import RemoteWorker

# Check the same restricted container profile used by the reference service.
# A kernel version alone is insufficient: seccomp or disabled LSMs can deny it.
LANDLOCK_PROBE = """import ctypes, json, os
libc = ctypes.CDLL(None, use_errno=True)
abi = libc.syscall(444, 0, 0, 1)
if abi < 3:
    print(json.dumps({'abi': abi, 'errno': ctypes.get_errno()}))
    raise SystemExit(1)
class Ruleset(ctypes.Structure):
    _fields_ = [('handled_access_fs', ctypes.c_uint64)]
attributes = Ruleset(4)
fd = libc.syscall(444, ctypes.byref(attributes), ctypes.sizeof(attributes), 0)
if fd < 0 or libc.prctl(38, 1, 0, 0, 0) != 0 or libc.syscall(446, fd, 0) != 0:
    print(json.dumps({'abi': abi, 'errno': ctypes.get_errno()}))
    raise SystemExit(1)
os.close(fd)
try:
    open('/etc/passwd').close()
except PermissionError:
    print(json.dumps({'abi': abi, 'denies_unlisted_file': True}))
else:
    print(json.dumps({'abi': abi, 'denies_unlisted_file': False}))
    raise SystemExit(1)
"""


@dataclass(frozen=True)
class Probe:
    name: str
    passed: bool
    returncode: int
    output: str


@dataclass(frozen=True)
class PreflightResult:
    worker_id: str
    probes: tuple[Probe, ...]

    @property
    def forward_ready(self) -> bool:
        required = {"linux_x86_64", "docker", "bubblewrap"}
        passed = {probe.name for probe in self.probes if probe.passed}
        return required <= passed

    @property
    def reverse_ready(self) -> bool:
        passed = {probe.name for probe in self.probes if probe.passed}
        return self.forward_ready and {"compose", "image", "landlock"} <= passed

    def as_dict(self) -> dict:
        return {
            **asdict(self),
            "forward_ready": self.forward_ready,
            "reverse_ready": self.reverse_ready,
            "task_quality": "unverified",
        }


def check_capabilities(worker: RemoteWorker, *, image: str) -> PreflightResult:
    """Probe an already provisioned worker; never install or weaken isolation.

    ``image`` must already contain Python and /etc/passwd. Docker may pull it,
    so this call belongs inside a reserved, time-bounded cloud operation.
    """
    commands = (
        (
            "linux_x86_64",
            [
                "python3",
                "-c",
                "import platform; print(platform.platform()); "
                "raise SystemExit(0 if platform.system() == 'Linux' and "
                "platform.machine() == 'x86_64' else 1)",
            ],
        ),
        ("docker", ["docker", "info", "--format", "{{.ServerVersion}}"]),
        (
            "bubblewrap",
            [
                "bwrap",
                "--unshare-all",
                "--die-with-parent",
                "--new-session",
                "--cap-drop",
                "ALL",
                "--ro-bind",
                "/",
                "/",
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                "--",
                "/bin/true",
            ],
        ),
        ("compose", ["docker", "compose", "version", "--short"]),
        ("image", ["docker", "pull", "--quiet", image]),
        (
            "landlock",
            [
                "docker",
                "run",
                "--pull=never",
                "--rm",
                "--network",
                "none",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                image,
                "python3",
                "-c",
                LANDLOCK_PROBE,
            ],
        ),
    )
    probes = []
    for name, argv in commands:
        result = worker.exec(argv, timeout=180 if name in {"image", "landlock"} else 30)
        output = (result.stdout + "\n" + result.stderr).strip()[-4000:]
        passed = result.returncode == 0
        if name == "landlock" and passed:
            try:
                report = json.loads(result.stdout)
                passed = report["abi"] >= 3 and report["denies_unlisted_file"] is True
            except (KeyError, TypeError, ValueError):
                passed = False
        probes.append(Probe(name, passed, result.returncode, output))
    return PreflightResult(worker.id, tuple(probes))
