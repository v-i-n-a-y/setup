#!/usr/bin/env python3
"""Report setup and update runs of this machine to Vinay's licence server.

Optional. Nothing is sent unless the machine was enrolled with a licence key
(`vwreport.py enrol`). Once enrolled, `setup.sh` and the monthly `update.sh`
report which steps ran, their output and exit codes, and a few facts about
the machine (OS version, number of pending updates, whether a reboot is
needed, free disk space). The server only receives: it never sends commands.

Reporting fails open: if the server cannot be reached, events wait in a local
spool and the work being reported carries on unaffected.

Standard library only (Python 3.8+), so it runs on a fresh machine.
"""

from __future__ import annotations

import argparse
import base64
import calendar
import hashlib
import json
import os
import platform
import re
import select
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

VERSION = "1.0.0"
PRODUCT = "setup"
DEFAULT_URL = "https://license.vinaywilliams.com"

MAX_BATCH_EVENTS = 100
MAX_BATCH_BYTES = 200 * 1024
MAX_OUTPUT_EVENT = 48 * 1024  # bytes of text per output event (server limit 64 KiB)
MAX_RUN_OUTPUT = 1024 * 1024  # the server keeps 1 MiB per run; do not spool more
STREAM_EVERY = 5.0  # seconds between sends while a step runs
RETRY_AFTER_FAILURE = 60.0  # seconds before trying the network again in one step
BLOCKED_FOR = 6 * 3600  # after the server refuses the licence
SPOOL_MAX_AGE = 30 * 86400
REPORTER_FAILED = 125  # exit code: the reporter broke before the command ran


# ---- Ed25519 signing (RFC 8032, section 6 reference implementation) ----
# Pure Python so no package has to be installed. Only signing is needed.

_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _sha512(data: bytes) -> bytes:
    return hashlib.sha512(data).digest()


def _point_add(a, b):
    aa = (a[1] - a[0]) * (b[1] - b[0]) % _P
    bb = (a[1] + a[0]) * (b[1] + b[0]) % _P
    cc = 2 * a[3] * b[3] * _D % _P
    dd = 2 * a[2] * b[2] % _P
    e, f, g, h = bb - aa, dd - cc, dd + cc, bb + aa
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _point_mul(s: int, point):
    q = (0, 1, 1, 0)
    while s > 0:
        if s & 1:
            q = _point_add(q, point)
        point = _point_add(point, point)
        s >>= 1
    return q


def _recover_x(y: int, sign: int) -> int:
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P)
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = x * _SQRT_M1 % _P
    if (x & 1) != sign:
        x = _P - x
    return x


_GY = 4 * pow(5, _P - 2, _P) % _P
_GX = _recover_x(_GY, 0)
_G = (_GX, _GY, 1, _GX * _GY % _P)


def _compress(point) -> bytes:
    zinv = pow(point[2], _P - 2, _P)
    x, y = point[0] * zinv % _P, point[1] * zinv % _P
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


def _expand(seed: bytes):
    h = _sha512(seed)
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def ed25519_public(seed: bytes) -> bytes:
    a, _ = _expand(seed)
    return _compress(_point_mul(a, _G))


def ed25519_sign(seed: bytes, msg: bytes) -> bytes:
    a, prefix = _expand(seed)
    pub = _compress(_point_mul(a, _G))
    r = int.from_bytes(_sha512(prefix + msg), "little") % _L
    rs = _compress(_point_mul(r, _G))
    h = int.from_bytes(_sha512(rs + pub + msg), "little") % _L
    s = (r + h * a) % _L
    return rs + int.to_bytes(s, 32, "little")


def signing_string(
    method: str, path: str, timestamp: str, nonce: str, body: bytes
) -> bytes:
    digest = hashlib.sha256(body).hexdigest()
    return f"VW1\n{method.upper()}\n{path}\n{timestamp}\n{nonce}\n{digest}".encode()


# ---- local state ----


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "vw-setup"


def spool_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "vw-setup" / "runs"


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def load_state() -> dict:
    try:
        return json.loads((config_dir() / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    _write_private(config_dir() / "state.json", json.dumps(state, indent=1).encode())


def load_seed(create: bool = False):
    path = config_dir() / "installation.key"
    try:
        seed = base64.b64decode(path.read_text().strip())
        if len(seed) == 32:
            return seed
    except (OSError, ValueError):
        pass
    if not create:
        return None
    seed = os.urandom(32)
    _write_private(path, base64.b64encode(seed) + b"\n")
    return seed


def enrolled(state: dict) -> bool:
    return bool(state.get("installation_id")) and load_seed() is not None


def reporting(state: dict) -> bool:
    """Enrolled, and the server has not recently refused the licence."""
    return enrolled(state) and time.time() >= state.get("blocked_until", 0)


def os_name() -> str:
    return {"darwin": "macos"}.get(platform.system().lower(), platform.system().lower())


def arch_name() -> str:
    m = platform.machine().lower()
    return {"arm64": "aarch64", "amd64": "x86_64"}.get(m, m)


def now_rfc3339(t=None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


# ---- HTTP ----


class Refused(Exception):
    """The server answered with an error status."""

    def __init__(self, status: int, code: str, body: dict):
        super().__init__(f"{status} {code}")
        self.status, self.code, self.body = status, code, body


def _http(method: str, url: str, body: bytes, headers: dict, timeout: float) -> dict:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read() or b"{}")
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        raise Refused(e.code, str(payload.get("error", "")), payload) from None


def signed_post(state: dict, path: str, payload: dict, timeout: float) -> dict:
    """POST a signed request; one retry with the server's clock on clock_skew."""
    seed = load_seed()
    body = json.dumps(payload, separators=(",", ":")).encode()
    offset = float(state.get("clock_offset", 0))
    for attempt in (0, 1):
        ts = str(int(time.time() + offset))
        nonce = os.urandom(16).hex()
        sig = ed25519_sign(seed, signing_string("POST", path, ts, nonce, body))
        headers = {
            "Content-Type": "application/json",
            "User-Agent": f"vw-setup-reporter/{VERSION}",
            "X-VW-Installation": state["installation_id"],
            "X-VW-Timestamp": ts,
            "X-VW-Nonce": nonce,
            "X-VW-Signature": base64.b64encode(sig).decode(),
        }
        try:
            return _http(
                "POST", state["base_url"].rstrip("/") + path, body, headers, timeout
            )
        except Refused as e:
            if e.code != "clock_skew" or attempt:
                raise
            server = e.body.get("server_time", "")
            try:
                offset = (
                    calendar.timegm(time.strptime(server, "%Y-%m-%dT%H:%M:%SZ"))
                    - time.time()
                )
            except ValueError:
                raise e from None
            state["clock_offset"] = offset
            save_state(state)
    raise AssertionError("unreachable")


# ---- the spool: events wait here until the server has them ----


class Spool:
    def __init__(self, run_id: str):
        self.run_id = run_id
        self.dir = spool_dir() / run_id
        self.meta_path = self.dir / "meta.json"
        self.events_path = self.dir / "events.jsonl"
        try:
            self.meta = json.loads(self.meta_path.read_text())
        except (OSError, ValueError):
            self.meta = {
                "next_seq": 0,
                "acked": 0,
                "finished": False,
                "output_bytes": 0,
                "created": time.time(),
            }

    def exists(self) -> bool:
        return self.meta_path.exists()

    def save(self) -> None:
        _write_private(self.meta_path, json.dumps(self.meta).encode())

    def add(self, event: dict) -> None:
        event = dict(
            event, seq=self.meta["next_seq"], at=event.get("at") or now_rfc3339()
        )
        self.dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.events_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps(event, separators=(",", ":")) + "\n")
        self.meta["next_seq"] += 1
        if event["type"] == "run_finish":
            self.meta["finished"] = True
        self.save()

    def add_output(self, step: int, text: str) -> None:
        """Queue output, split to the event size limit and capped per run."""
        data = text.encode()
        while data:
            room = MAX_RUN_OUTPUT - self.meta["output_bytes"]
            if room <= 0:
                if not self.meta.get("cut"):
                    self.meta["cut"] = True
                    self.add(
                        {
                            "type": "output",
                            "step": step,
                            "text": "\n[more output was not reported]\n",
                        }
                    )
                return
            piece = data[: min(MAX_OUTPUT_EVENT, room)]
            # do not split a UTF-8 character
            while (
                piece and len(piece) < len(data) and (data[len(piece)] & 0xC0) == 0x80
            ):
                piece = piece[:-1]
            if not piece:
                piece = data[:MAX_OUTPUT_EVENT]
            data = data[len(piece) :]
            self.meta["output_bytes"] += len(piece)
            self.add(
                {"type": "output", "step": step, "text": piece.decode(errors="replace")}
            )

    def pending(self) -> list:
        try:
            lines = self.events_path.read_text().splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("seq", -1) >= self.meta["acked"]:
                out.append(ev)
        return out

    def drop(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def flush(self, state: dict, timeout: float = 10.0) -> bool:
        """Send what the server lacks. True when everything queued was accepted."""
        if not self.exists():
            return True
        pending = self.pending()
        for _ in range(200):
            if not pending:
                break
            batch, size = [], 0
            for ev in pending:
                n = len(json.dumps(ev, separators=(",", ":")))
                if batch and (
                    len(batch) >= MAX_BATCH_EVENTS or size + n > MAX_BATCH_BYTES
                ):
                    break
                batch.append(ev)
                size += n
            try:
                resp = signed_post(
                    state, f"/v1/runs/{self.run_id}/events", {"events": batch}, timeout
                )
            except Refused as e:
                if e.status == 403:  # licence revoked or expired: stop for a while
                    state["blocked_until"] = time.time() + BLOCKED_FOR
                    save_state(state)
                    self.drop()
                elif e.code == "unknown_installation":  # the machine was released
                    forget()
                elif e.status in (
                    400,
                    404,
                    413,
                    429,
                ):  # this run will never be accepted
                    self.drop()
                return False
            except (OSError, ValueError):
                return False  # offline or server trouble: keep the spool, try later
            acked = int(resp.get("next_seq", 0))
            if acked == self.meta["acked"] and int(resp.get("accepted", 0)) == 0:
                # No progress: the server wants events this spool no longer has.
                self.drop()
                return False
            self.meta["acked"] = acked
            self.save()
            pending = [ev for ev in self.pending() if ev["seq"] >= acked]
        done = not pending
        if done and self.meta["finished"]:
            self.drop()
        return done


def flush_all(state: dict, timeout: float = 10.0, skip: str = "") -> None:
    """Send leftovers of earlier runs (e.g. the machine was offline) and tidy up."""
    root = spool_dir()
    if not root.is_dir():
        return
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name == skip:
            continue
        sp = Spool(d.name)
        if time.time() - float(sp.meta.get("created", 0)) > SPOOL_MAX_AGE:
            sp.drop()
            continue
        if not reporting(load_state()):
            return  # the server refused the licence or released the machine
        sp.flush(state, timeout)


def forget() -> None:
    """Remove the enrolment and everything queued."""
    for name in ("state.json", "installation.key"):
        try:
            (config_dir() / name).unlink()
        except OSError:
            pass
    shutil.rmtree(spool_dir(), ignore_errors=True)


# ---- facts about the machine ----


def _run_quiet(cmd: list, timeout: float) -> str:
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def gather_facts(full: bool) -> dict:
    facts: dict = {}
    system = platform.system().lower()
    if system == "linux":
        try:
            for line in Path("/etc/os-release").read_text().splitlines():
                if line.startswith("PRETTY_NAME="):
                    facts["os_version"] = line.split("=", 1)[1].strip().strip('"')[:100]
        except OSError:
            pass
        facts["reboot_required"] = os.path.exists("/var/run/reboot-required")
    elif system == "darwin":
        ver = _run_quiet(["sw_vers", "-productVersion"], 10).strip()
        if ver:
            facts["os_version"] = f"macOS {ver}"[:100]
    try:
        root = "/System/Volumes/Data" if os.path.isdir("/System/Volumes/Data") else "/"
        usage = shutil.disk_usage(root)
        facts["disk_free_bytes"], facts["disk_total_bytes"] = usage.free, usage.total
    except OSError:
        pass
    if full:  # slower checks, only at the end of a run
        if system == "linux" and shutil.which("apt-get"):
            out = _run_quiet(
                ["apt-get", "-s", "-o", "Debug::NoLocking=true", "upgrade"], 120
            )
            if out:
                facts["pending_updates"] = sum(
                    1 for ln in out.splitlines() if ln.startswith("Inst ")
                )
        elif system == "darwin" and shutil.which("brew"):
            out = _run_quiet(["brew", "outdated", "--quiet"], 120)
            facts["pending_updates"] = sum(1 for ln in out.splitlines() if ln.strip())
    return facts


# ---- output hygiene ----

_ANSI = re.compile(
    r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_output(text: str) -> str:
    text = _ANSI.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    return _CTRL.sub("", text)


# ---- commands ----


def cmd_enrol(args) -> int:
    key = os.environ.get("VW_LICENCE_KEY", "").strip()
    if not key and sys.stdin.isatty():
        key = input("Licence key: ").strip()
    if not key:
        print("No licence key given; nothing is reported.", file=sys.stderr)
        return 1
    state = load_state()
    base_url = (
        args.base_url
        or os.environ.get("VW_LICENCE_URL")
        or state.get("base_url")
        or DEFAULT_URL
    ).rstrip("/")
    seed = load_seed(create=True)
    payload = {
        "product": PRODUCT,
        "licence_key": key,
        "public_key": base64.b64encode(ed25519_public(seed)).decode(),
        "app_version": VERSION,
        "os": os_name(),
        "arch": arch_name(),
    }
    label = (args.label or "").strip()[:64]
    if label:
        payload["label"] = label
    try:
        resp = _http(
            "POST",
            base_url + "/v1/activate",
            json.dumps(payload).encode(),
            {
                "Content-Type": "application/json",
                "User-Agent": f"vw-setup-reporter/{VERSION}",
            },
            20,
        )
    except Refused as e:
        reasons = {
            "invalid_key": "the licence key was not accepted",
            "seat_taken": "this licence key is already in use on another machine",
            "licence_revoked": "this licence key has been disabled",
            "licence_expired": "this licence key has expired",
            "rate_limited": "too many attempts; try again in an hour",
        }
        print(
            f"Could not enrol: {reasons.get(e.code, f'server said {e.status} {e.code}')}.",
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError) as e:
        print(
            f"Could not enrol: the licence server could not be reached ({e}).",
            file=sys.stderr,
        )
        return 1
    save_state(
        {
            "installation_id": resp["installation_id"],
            "base_url": base_url,
            "label": label,
        }
    )
    print("Enrolled: this machine now reports its setup and update runs.")
    return 0


def cmd_status(_args) -> int:
    state = load_state()
    if not enrolled(state):
        print("Not enrolled: nothing is reported.")
        return 1
    print(
        f"Enrolled with {state.get('base_url')} as installation {state.get('installation_id')}."
    )
    if state.get("label"):
        print(f"Machine name: {state['label']}")
    if not reporting(state):
        until = time.strftime("%Y-%m-%d %H:%M", time.localtime(state["blocked_until"]))
        print(f"The server refused the licence; reporting is paused until {until}.")
    return 0


def cmd_forget(_args) -> int:
    forget()
    print("Enrolment removed: nothing is reported from now on.")
    return 0


def cmd_run_start(args) -> int:
    state = load_state()
    if not reporting(state):
        return 0  # prints no run id: the caller then reports nothing
    flush_all(state, timeout=5)
    state = load_state()
    if not reporting(state):
        return 0
    run_id = str(uuid.uuid4())
    sp = Spool(run_id)
    sp.add(
        {
            "type": "run_start",
            "kind": args.kind,
            "steps": [s[:100] for s in args.step][:50],
            "app_version": VERSION,
            "os": os_name(),
            "arch": arch_name(),
            "facts": gather_facts(full=False),
        }
    )
    sp.flush(state, timeout=5)
    print(run_id)
    return 0


def _spool_for(run_id: str):
    state = load_state()
    sp = Spool(run_id)
    if not enrolled(state) or not sp.exists():
        return None, state
    return sp, state


def cmd_step_start(args) -> int:
    sp, state = _spool_for(args.run)
    if sp:
        sp.add({"type": "step_start", "step": args.index})
        sp.flush(state, timeout=5)
    return 0


def cmd_step_finish(args) -> int:
    sp, state = _spool_for(args.run)
    if sp:
        sp.add({"type": "step_finish", "step": args.index, "exit_code": args.exit_code})
        sp.flush(state, timeout=5)
    return 0


def cmd_run_finish(args) -> int:
    sp, state = _spool_for(args.run)
    if sp:
        sp.add(
            {
                "type": "run_finish",
                "status": args.status,
                "facts": gather_facts(full=True),
            }
        )
        sp.flush(state, timeout=10)
    return 0


def cmd_flush(_args) -> int:
    state = load_state()
    if reporting(state):
        flush_all(state)
    return 0


def cmd_step(args) -> int:
    """Run a shell command as one step, reporting its output while it runs.

    The command's own exit code is returned. Whatever happens to the
    reporting, the command runs exactly once.
    """
    sp = state = None
    try:
        sp, state = _spool_for(args.run)
        if sp:
            sp.add({"type": "step_start", "step": args.index})
            sp.flush(state, timeout=5)
    except Exception:  # noqa: BLE001 - reporting must never stop the command
        sp = None

    try:
        log = open(args.log, "ab") if args.log else None  # noqa: SIM115
        proc = subprocess.Popen(
            ["bash", "-c", args.command],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except OSError as e:
        print(f"vwreport: could not start the command: {e}", file=sys.stderr)
        return REPORTER_FAILED

    def stop(signum, _frame):
        proc.send_signal(signum)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    buf = b""
    last_send = time.monotonic()
    next_try = 0.0
    fd = proc.stdout.fileno()

    def send(final: bool = False) -> None:
        nonlocal buf, last_send, next_try, sp
        if sp is None:
            buf = b""
            return
        try:
            if buf:
                keep = b""
                if not final:  # hold back a partial UTF-8 character or escape sequence
                    cut = max(buf.rfind(b"\n"), len(buf) - 64) + 1
                    buf, keep = buf[:cut], buf[cut:]
                sp.add_output(args.index, clean_output(buf.decode(errors="replace")))
                buf = keep
            last_send = time.monotonic()
            due = final or time.monotonic() >= next_try
            if due and not sp.flush(state, timeout=5):
                next_try = time.monotonic() + RETRY_AFTER_FAILURE
                if not sp.exists():
                    sp = None  # the server refused this run
        except Exception:  # noqa: BLE001
            sp = None

    while True:
        ready, _, _ = select.select([fd], [], [], 1.0)
        if ready:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            if log:
                log.write(chunk)
                log.flush()
            else:
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
            buf += chunk
        if buf and (len(buf) >= 32768 or time.monotonic() - last_send >= STREAM_EVERY):
            send()
    code = proc.wait()
    if code < 0:
        code = 128 - code
    if log:
        log.close()
    send(final=True)
    try:
        if sp:
            sp.add({"type": "step_finish", "step": args.index, "exit_code": code})
            sp.flush(state, timeout=5)
    except Exception:  # noqa: BLE001, S110 - reporting must never change the result
        pass
    return code


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    e = sub.add_parser(
        "enrol", help="enrol this machine (key from $VW_LICENCE_KEY or a prompt)"
    )
    e.add_argument(
        "--label", default="", help="name of this machine as shown to the owner"
    )
    e.add_argument(
        "--base-url", default="", help=f"licence server (default {DEFAULT_URL})"
    )
    e.set_defaults(fn=cmd_enrol)
    sub.add_parser("status", help="show whether this machine reports").set_defaults(
        fn=cmd_status
    )
    sub.add_parser(
        "forget", help="remove the enrolment; nothing is reported afterwards"
    ).set_defaults(fn=cmd_forget)
    sub.add_parser("flush", help="send anything still queued").set_defaults(
        fn=cmd_flush
    )

    s = sub.add_parser(
        "run-start", help="begin a run; prints its id (nothing when not enrolled)"
    )
    s.add_argument("--kind", choices=["setup", "update"], required=True)
    s.add_argument(
        "--step",
        action="append",
        default=[],
        help="name of a step, in order (repeatable)",
    )
    s.set_defaults(fn=cmd_run_start)

    s = sub.add_parser("step-start")
    s.add_argument("run")
    s.add_argument("index", type=int)
    s.set_defaults(fn=cmd_step_start)

    s = sub.add_parser("step-finish")
    s.add_argument("run")
    s.add_argument("index", type=int)
    s.add_argument("exit_code", type=int)
    s.set_defaults(fn=cmd_step_finish)

    s = sub.add_parser("run-finish")
    s.add_argument("run")
    s.add_argument("status", choices=["ok", "failed"])
    s.set_defaults(fn=cmd_run_finish)

    s = sub.add_parser(
        "step", help="run a shell command as one step and report its output"
    )
    s.add_argument("run")
    s.add_argument("index", type=int)
    s.add_argument(
        "--log",
        default="",
        help="append the output to this file instead of printing it",
    )
    s.add_argument("command", help="shell command line (run with bash -c)")
    s.set_defaults(fn=cmd_step)

    args = p.parse_args(argv)
    if args.cmd == "step":
        return args.fn(args)
    try:
        return args.fn(args)
    except Exception as exc:  # noqa: BLE001 - never break the caller
        print(f"vwreport: {exc}", file=sys.stderr)
        return 0 if args.cmd not in ("enrol", "status") else 1


if __name__ == "__main__":
    sys.exit(main())
