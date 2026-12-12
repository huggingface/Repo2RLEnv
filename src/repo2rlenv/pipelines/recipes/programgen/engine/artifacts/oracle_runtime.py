# Adapted from LegoX/ProgramGen, Apache-2.0. See the ProgramGen recipe provenance.md.
#!/usr/bin/env python3
"""Standalone native reference service, also used to check export eligibility.

This file is copied verbatim into task artifacts. Keep it standard-library only.
The reference runs with another UID, execute-only permissions and Landlock;
the root supervisor never executes requests or imports from the shared workspace.
"""

from __future__ import annotations

import base64
import ctypes
import json
import math
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

if sys.platform != "win32":
    import resource

POLICY = "programgen.native-reference.v1"
SOCKET_PATH = os.environ.get(
    "PROGRAMGEN_REFERENCE_ORACLE_SOCKET", "/run/programgen-reference-oracle/oracle.sock"
)
REFERENCE_EXECUTABLE = os.environ.get(
    "PROGRAMGEN_REFERENCE_EXECUTABLE", "/opt/programgen-oracle/executable"
)
STATE_ROOT = "/var/lib/programgen-oracle"
EXECUTABLE = STATE_ROOT + "/reference/executable"
RUN_UID = 1000
MAX_FRAME = 48 * 1024 * 1024
MAX_INPUT = 8 * 1024 * 1024
MAX_OUTPUT = 16 * 1024 * 1024
MAX_WORKERS = 4
DEFAULT_TIMEOUT_SEC = 60.0
_ALLOWED_CWD_ROOTS = ("/workspace", "/tmp")
_ENV_ALLOWLIST = {"LANG", "LC_ALL"}


def inspect_native_reference(path: Path, dependencies=()) -> dict:
    """Fail closed on scripts, bundled runtimes and nonstandard ELF loaders.

    Eligibility is deliberately narrow: x86_64 Linux ELF, with only the system
    C/C++ runtime as dynamic dependencies. This is not a proof about arbitrary
    plugins or the behavior of untrusted native code.
    """

    def reject(reason):
        raise ValueError("unsupported-reference: " + reason)

    if dependencies:
        reject("private runtime bundles require a dedicated isolation adapter")
    if path.is_symlink() or not path.is_file():
        reject("reference must be a regular file")
    if path.stat().st_size > 512 * 1024 * 1024:
        reject("reference exceeds the 512 MiB inspection limit")
    data = path.read_bytes()
    if len(data) < 64 or data[:7] != b"\x7fELF\x02\x01\x01":
        reject("Reverse requires a native ELF; interpreted entrypoints cannot be promoted")
    kind, machine = struct.unpack_from("<HH", data, 16)
    if kind not in (2, 3) or machine != 62 or not struct.unpack_from("<Q", data, 24)[0]:
        reject("only Linux x86_64 executables are supported")
    for marker in (b"MEI\x0c\x0b\x0a\x0b\x0e", b"Py_Initialize", b"node::Start", b"NODE_SEA_BLOB"):
        if marker in data:
            reject("embedded interpreted runtime requires a dedicated adapter")
    offset = struct.unpack_from("<Q", data, 32)[0]
    size, count = struct.unpack_from("<HH", data, 54)
    if size != 56 or not 1 <= count <= 256 or offset + size * count > len(data):
        reject("invalid ELF program headers")
    headers = [struct.unpack_from("<IIQQQQQQ", data, offset + i * size) for i in range(count)]
    interpreter = None
    dynamic = []
    for tag, _flags, start, _address, _, length, _, _ in headers:
        if start + length > len(data):
            reject("invalid ELF segment")
        if tag == 3:
            interpreter = (
                data[start : start + length].rstrip(b"\0").decode("ascii", errors="replace")
            )
            if interpreter not in {
                "/lib64/ld-linux-x86-64.so.2",
                "/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2",
                "/lib/ld-musl-x86_64.so.1",
            }:
                reject("unsupported ELF interpreter")
        if tag == 2:
            if length % 16:
                reject("invalid ELF dynamic table")
            dynamic = [
                struct.unpack_from("<qQ", data, at) for at in range(start, start + length, 16)
            ]
    if any(tag in (15, 29) for tag, _ in dynamic):
        reject("custom library search paths require an isolation adapter")
    strings = next((value for tag, value in dynamic if tag == 5), None)
    needed = []
    for tag, value in dynamic:
        if tag != 1:
            continue
        segment = next(
            (
                h
                for h in headers
                if h[0] == 1 and strings is not None and h[3] <= strings < h[3] + h[5]
            ),
            None,
        )
        if segment is None:
            reject("invalid ELF string table")
        at = segment[2] + strings - segment[3] + value
        end = data.find(b"\0", at, at + 256)
        if end < 0:
            reject("invalid ELF library name")
        name = data[at:end].decode("ascii", errors="replace")
        if name not in {
            "libc.so.6",
            "libm.so.6",
            "libpthread.so.0",
            "libdl.so.2",
            "librt.so.1",
            "libgcc_s.so.1",
            "libstdc++.so.6",
            "ld-linux-x86-64.so.2",
            "libc.musl-x86_64.so.1",
        }:
            reject("library needs an isolation adapter: " + name)
        needed.append(name)
    return {
        "policy": POLICY,
        "kind": "linux-x86_64-elf",
        "interpreter": interpreter,
        "libraries": sorted(needed),
    }


def _checked(value):
    if value < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return value


def _restrict_filesystem(home, temporary):
    """Landlock denies procfs, private control files and writes outside scratch.

    READ_FILE on the reference is necessary for Linux executable loading;
    independent DAC permissions deny userspace reads of that same file.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    abi = _checked(libc.syscall(444, 0, 0, 1))
    if abi < 3:
        raise RuntimeError("Reverse oracle requires Landlock ABI 3 or newer")
    rights = (1 << 15) - 1

    class Ruleset(ctypes.Structure):
        _fields_ = [("handled", ctypes.c_uint64)]

    class Rule(ctypes.Structure):
        _pack_ = 1
        _fields_ = [("allowed", ctypes.c_uint64), ("parent", ctypes.c_int)]

    attributes = Ruleset(rights)
    ruleset = _checked(libc.syscall(444, ctypes.byref(attributes), ctypes.sizeof(attributes), 0))

    def allow(path, access):
        if not os.path.exists(path):
            return
        descriptor = os.open(path, os.O_PATH | os.O_CLOEXEC)
        try:
            rule = Rule(access, descriptor)
            _checked(libc.syscall(445, ruleset, 1, ctypes.byref(rule), 0))
        finally:
            os.close(descriptor)

    try:
        for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc"):
            allow(path, 1 | 4 | 8)
        for path in ("/dev/null", "/dev/zero", "/dev/random", "/dev/urandom"):
            allow(path, 2 | 4)
        for path in (*_ALLOWED_CWD_ROOTS, home, temporary):
            allow(path, rights & ~(1 << 6) & ~(1 << 11))  # no device creation
        allow(EXECUTABLE, 1 | 4)
        _checked(libc.prctl(38, 1, 0, 0, 0))  # no_new_privs
        _checked(libc.syscall(446, ruleset, 0))
    finally:
        os.close(ruleset)


def _exec_request(path):
    request = json.loads(Path(path).read_text())
    home, temporary = request["home"], request["temporary"]
    os.chdir(request["cwd"])
    os.setgroups([])
    os.setgid(RUN_UID)
    os.setuid(RUN_UID)
    os.umask(0)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_OUTPUT, MAX_OUTPUT))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
    _restrict_filesystem(home, temporary)
    env = {
        **request["env"],
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": home,
        "TMPDIR": temporary,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CEILING_DIRECTORIES": "/",
        "RAYON_NUM_THREADS": "4",
    }
    os.execve(EXECUTABLE, [os.fsdecode(base64.b64decode(arg)) for arg in request["argv_b64"]], env)


def _response(stdout=b"", stderr=b"", return_code=0):
    return {
        "stdout_b64": base64.b64encode(stdout).decode("ascii"),
        "stderr_b64": base64.b64encode(stderr).decode("ascii"),
        "return_code": int(return_code),
    }


def _handle_request(request):
    if not isinstance(request, dict):
        raise ValueError("request must be an object")
    args = request.get("argv_b64")
    if not isinstance(args, list) or not 1 <= len(args) <= 256:
        raise ValueError("expected 1 to 256 arguments")
    for value in args:
        arg = base64.b64decode(value, validate=True)
        if len(arg) > 131072 or b"\0" in arg:
            raise ValueError("invalid argument")
    cwd = os.path.realpath(request.get("cwd") or "/workspace")
    if not any(
        cwd == root or cwd.startswith(root + os.sep) for root in _ALLOWED_CWD_ROOTS
    ) or not os.path.isdir(cwd):
        raise ValueError("oracle rejected cwd")
    env = request.get("env") or {}
    if not isinstance(env, dict) or any(
        not isinstance(v, str) or "\0" in v or len(v) > 4096 for v in env.values()
    ):
        raise ValueError("invalid environment")
    stdin = base64.b64decode(request.get("stdin_b64", ""), validate=True)
    if len(stdin) > MAX_INPUT:
        raise ValueError("stdin exceeds 8 MiB")
    with tempfile.TemporaryDirectory(prefix="request-", dir=STATE_ROOT) as directory:
        root = Path(directory)
        root.chmod(0o711)
        for name in ("home", "tmp"):
            (root / name).mkdir(mode=0o700)
            os.chown(root / name, RUN_UID, RUN_UID)
        config = root / "request.json"
        config.write_text(
            json.dumps(
                {
                    "argv_b64": args,
                    "cwd": cwd,
                    "env": {k: v for k, v in env.items() if k in _ENV_ALLOWLIST},
                    "home": str(root / "home"),
                    "temporary": str(root / "tmp"),
                }
            )
        )
        config.chmod(0o600)
        with tempfile.TemporaryFile(dir=root) as out, tempfile.TemporaryFile(dir=root) as err:
            process = subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__).resolve()), "--exec", str(config)],
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=err,
                start_new_session=True,
                cwd="/",
                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
            )
            timed_out = False
            try:
                process.communicate(input=stdin, timeout=DEFAULT_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()
            if out.tell() >= MAX_OUTPUT or err.tell() >= MAX_OUTPUT:
                return _response(
                    stderr=b"oracle output exceeds 16 MiB per stream\n", return_code=125
                )
            out.seek(0)
            err.seek(0)
            stderr = err.read()
            if timed_out:
                stderr += b"reference oracle timed out\n"
            return _response(out.read(), stderr, 124 if timed_out else process.returncode)


def _read_exact(sock, size):
    chunks = []
    while size:
        chunk = sock.recv(min(size, 65536))
        if not chunk:
            raise ValueError("incomplete oracle frame")
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


def _serve_connection(conn, slots):
    try:
        conn.settimeout(10)
        size = struct.unpack(">Q", _read_exact(conn, 8))[0]
        if size > MAX_FRAME:
            raise ValueError("oracle request exceeds frame limit")
        response = _handle_request(json.loads(_read_exact(conn, size)))
    except Exception as exc:
        response = _response(
            stderr=("oracle rejected request: " + str(exc) + "\n").encode(), return_code=126
        )
    try:
        payload = json.dumps(response, separators=(",", ":")).encode()
        conn.sendall(struct.pack(">Q", len(payload)) + payload)
    except OSError:
        pass
    finally:
        conn.close()
        slots.release()


def main():
    global DEFAULT_TIMEOUT_SEC
    DEFAULT_TIMEOUT_SEC = float(os.environ.get("PROGRAMGEN_REFERENCE_ORACLE_TIMEOUT_SEC", "60"))
    if os.geteuid() != 0:
        raise RuntimeError("oracle supervisor must start as root to isolate its worker UID")
    if not math.isfinite(DEFAULT_TIMEOUT_SEC) or not 0 < DEFAULT_TIMEOUT_SEC <= 3600:
        raise ValueError("invalid oracle timeout")
    source = Path(REFERENCE_EXECUTABLE)
    inspect_native_reference(source, ["runtime"] if (source.parent / "runtime").exists() else ())
    Path(EXECUTABLE).parent.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_ROOT, 0o711)
    shutil.copyfile(source, EXECUTABLE)
    os.chown(EXECUTABLE, 0, 0)
    os.chmod(EXECUTABLE, 0o511)
    # Check the kernel policy before advertising readiness, without executing
    # the reference. Failure must never silently fall back to unrestricted I/O.
    probe = os.fork()
    if probe == 0:
        try:
            _restrict_filesystem("/tmp", "/tmp")
        except Exception as exc:
            print(str(exc), file=sys.stderr, flush=True)
            os._exit(1)
        os._exit(0)
    if os.waitpid(probe, 0)[1]:
        raise RuntimeError("required Landlock isolation is unavailable")
    Path(SOCKET_PATH).parent.mkdir(parents=True, exist_ok=True)
    Path(SOCKET_PATH).unlink(missing_ok=True)
    slots = threading.BoundedSemaphore(MAX_WORKERS)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(SOCKET_PATH)
        os.chmod(SOCKET_PATH, 0o666)
        sock.listen(MAX_WORKERS)
        while True:
            slots.acquire()
            try:
                conn, _ = sock.accept()
                threading.Thread(target=_serve_connection, args=(conn, slots), daemon=True).start()
            except BaseException:
                slots.release()
                raise


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--exec":
        _exec_request(sys.argv[2])
    else:
        main()
