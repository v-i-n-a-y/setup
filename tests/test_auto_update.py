#!/usr/bin/env python3
"""Tests of the self-updating install. Run: python3 tests/test_auto_update.py

Every test has its own temporary HOME, a licence server and release source on
127.0.0.1, stub launchctl/crontab, and a throwaway release key.
"""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "update"), str(ROOT / "report")]

import pack
import vwreport
import vwupdate

SEED = os.urandom(32)  # throwaway release key, made afresh for each run
PUBLIC = base64.b64encode(vwreport.ed25519_public(SEED)).decode()
INSTALLATION = "0f8fad5b-d9cb-469f-a165-70867728950e"
STEPS = [
    {"command": 'echo one >> "$HOME/ran"', "name": "It's step one"},
    {"command": "echo 'two words' >> \"$HOME/ran\"", "name": "Step two"},
]
TEST_TIMEOUT = 5
VWSIGN = shutil.which("vwsign")
OLD_COMMIT = "4a9dea5"  # the last version before automatic updates
NAMELESS_COMMIT = "c012fa9"  # before steps had names


# validTargets and errorStatus in server/core.go and public.go
TARGETS = [
    "linux-x86_64",
    "linux-aarch64",
    "macos-aarch64",
    "macos-x86_64",
    "windows-x86_64",
    "any",
]
STATUS = {
    "bad_request": 400,
    "bad_signature": 401,
    "unknown_installation": 401,
    "clock_skew": 401,
    "replay": 401,
    "licence_revoked": 403,
    "licence_expired": 403,
    "not_found": 404,
    "internal": 500,
}
# the fields of the check-in's update object that a client reads
FIELDS = ["version", "channel", "target", "size", "sha256", "signature"]


def rfc3339(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


REAL_KEYS = re.search(
    r"^PUBLIC_KEYS: tuple = (\(.*\))$",
    (ROOT / "update" / "vwupdate.py").read_text(encoding="utf-8"),
    re.MULTILINE,
)[1]


class Server:
    """licenced's public listener, as server/public.go has it, and no more.

    check-in: signed(), handleCheckin() and selectUpdate(); download link:
    handleDownloadLink(); the file: handleDownload().
    """

    def __init__(self):
        self.status = "active"  # or "revoked", "expired", "released"
        self.releases: list = []
        self.requests: list = []
        self.public_key = b""
        self.delay = 0.0
        self.clock = 0  # how far the server's clock is from the machine's
        self.mode = ""  # an answer a faithful server would not give
        self.offered = None  # likewise: the update object, whatever is published
        self.link = None  # likewise: the download url
        self.cut = ""  # "connection" or "length"
        self.hooks: dict = {}
        self.nonces: set = set()
        self.tokens: dict = {}
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, status, body, headers=()):
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def json(self, status, obj):
                body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
                self.send(status, body)

            def error(self, code, **extra):
                self.json(STATUS[code], {"error": code, **extra})

            def do_POST(self):
                server.requests.append(self.path)
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path != "/v1/checkin":
                    return self.error("not_found")
                time.sleep(server.delay)
                if server.signed(self, body):
                    server.checkin(self, json.loads(body))

            def do_GET(self):
                server.requests.append(self.path)
                url = urlsplit(self.path)
                m = re.fullmatch("/v1/updates/([^/]+)/download", url.path)
                if m:
                    if server.signed(self, b""):
                        target = parse_qs(url.query).get("target", [""])[0]
                        server.download_link(self, m[1], target)
                elif url.path.startswith("/v1/dl/"):
                    server.file(self, url.path[len("/v1/dl/") :])
                else:
                    self.error("not_found")

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.handle_error = lambda *a: None
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(
            target=self.http.serve_forever, args=(0.05,), daemon=True
        ).start()

    def now(self):
        return time.time() + self.clock

    def licence(self):
        return {
            "status": self.status,
            "expires_at": None,
            "require_licence": False,
            "contact_name": "Test",
        }

    def signed(self, h, body):
        """signed() in public.go, in its order of checks."""
        inst = h.headers["X-VW-Installation"]
        ts, nonce = h.headers["X-VW-Timestamp"], h.headers["X-VW-Nonce"]
        sig = base64.b64decode(h.headers["X-VW-Signature"] or "")
        if not (inst and re.fullmatch("[0-9]{1,12}", ts or "") and len(sig) == 64):
            return h.error("bad_request")
        if not re.fullmatch("[0-9a-f]{32}", nonce or ""):
            return h.error("bad_request")
        if abs(self.now() - int(ts)) > 300:
            return h.error("clock_skew", server_time=rfc3339(self.now()))
        if inst != INSTALLATION:
            return h.error("unknown_installation")
        msg = vwreport.signing_string(h.command, h.path, ts, nonce, body)
        if not vwupdate.ed25519_verify(self.public_key, sig, msg):
            return h.error("bad_signature")
        if self.status == "released":
            return h.error("unknown_installation")
        if nonce in self.nonces:
            return h.error("replay")
        self.nonces.add(nonce)
        if self.status != "active":
            return h.error(f"licence_{self.status}", licence=self.licence())
        return True

    def select(self, channel, target, have):
        """selectUpdate(): the newest release of this product above have."""
        best, best_version = None, vwupdate.version_tuple(have)
        for r in self.releases:
            if r["product"] != "setup" or r["target"] not in (target, "any"):
                continue
            if channel != "beta" and r["channel"] != "stable":
                continue
            if vwupdate.version_tuple(r["version"]) > best_version:
                best, best_version = r, vwupdate.version_tuple(r["version"])
        if not best:
            return None
        return dict({k: best[k] for k in FIELDS}, notes="", published_at=rfc3339())

    def checkin(self, h, req):
        try:
            vwupdate.version_tuple(req["app_version"])
        except ValueError:
            return h.error("bad_request")
        if req["target"] not in TARGETS or req["channel"] not in (
            "stable",
            "beta",
        ):
            return h.error("bad_request")
        update = self.offered
        if update is None:
            update = self.select(req["channel"], req["target"], req["app_version"])
        ok = {
            "licence": self.licence(),
            "update": update,
            "server_time": rfc3339(self.now()),
            "checkin_interval_seconds": 86400,
        }
        hostile = {
            "revoked-200": (200, dict(ok, licence={"status": "revoked"})),
            "error": (500, ok),
            "created": (201, ok),
            "html": (200, b"<html>Sign in to the network</html>"),
            "list": (200, [ok]),
            "string": (200, {"licence": "active"}),
            "empty": (200, {}),
            "huge": (200, b" " * 100000 + json.dumps(ok).encode()),
        }
        if self.mode == "redirect":
            return h.send(307, b"", [("Location", self.url + "/elsewhere")])
        if self.mode == "hang":
            time.sleep(TEST_TIMEOUT + 2)
            return None
        # before the answer goes, so the client cannot get ahead of the hook
        self.hooks.pop("after_checkin", lambda: None)()
        h.json(*hostile.get(self.mode, (200, ok)))
        return None

    def find(self, version, target):
        for r in self.releases:
            if (
                r["product"] == "setup"
                and r["version"] == version
                and r["target"] in (target, "any")
            ):
                return r
        return None

    def download_link(self, h, version, target):
        if target not in TARGETS:
            return h.error("bad_request")
        release = self.find(version, target)
        if not release:
            return h.error("not_found")
        token = os.urandom(12).hex()
        self.tokens[token] = release
        url = self.link or f"{self.url}/v1/dl/{token}"
        self.hooks.pop("after_link", lambda: None)()
        h.json(200, {"url": url, "expires_in": 600})
        return None

    def file(self, h, token):
        release = self.tokens.get(token)
        # a token dies with its licence or its release
        if release not in self.releases or self.status != "active":
            return h.error("not_found")
        data = release["data"]
        if self.cut == "length":  # shorter than published, and says so
            data = data[: len(data) // 2]
        h.send_response(200)
        h.send_header("Content-Type", "application/octet-stream")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        if self.cut == "connection":  # promises it all, then hangs up
            data = data[: len(data) // 2]
            h.close_connection = True
        h.wfile.write(data)
        return None

    def publish(self, data, seed=SEED, **fields):
        """A release as addArtifact() stores it."""
        release = dict(
            {"product": "setup", "channel": "stable", "target": "any"},
            data=data,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            **fields,
        )
        msg = "\n".join(
            ["VW-RELEASE1"]
            + [
                str(release[k])
                for k in ("product", "version", "channel", "target", "size", "sha256")
            ]
        ).encode()
        release["signature"] = base64.b64encode(
            vwreport.ed25519_sign(seed, msg)
        ).decode()
        self.releases.append(release)
        return release

    def close(self):
        self.http.shutdown()
        self.http.server_close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vwu-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.server = Server()
        self.addCleanup(self.server.close)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        stubs = self.tmp / "stubs"
        stubs.mkdir()
        for name in ("launchctl", "crontab", "notify-send", "osascript"):
            stub = stubs / name
            stub.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.tmp}/stub.log"\n')
            stub.chmod(0o755)
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{stubs}:{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin",
            "no_proxy": "*",
            "USER": "tester",
        }
        self.repo = self.checkout("repo")

    # ---- building blocks ----

    def checkout(self, name, version=None, key=PUBLIC):
        """A copy of the repository pointed at the test servers."""
        repo = self.tmp / name
        for d in ("update", "report", "cron"):
            shutil.copytree(ROOT / d, repo / d)
        self.patch(
            repo / "update" / "vwupdate.py",
            # the tests sign with a throwaway key, never with the owner's
            (f"PUBLIC_KEYS: tuple = {REAL_KEYS}", f"PUBLIC_KEYS: tuple = ({key!r},)" if key else
             "PUBLIC_KEYS: tuple = ()"),
            ('"https://license.vinaywilliams.com"', repr(self.server.url)),
            ("TIMEOUT = 30", f"TIMEOUT = {TEST_TIMEOUT}"),
            *([(f'VERSION = "{vwupdate.VERSION}"', f'VERSION = "{version}"')]
              if version else []),
        )  # fmt: skip
        # the test must not run the machine's real tools from update.sh
        self.patch(
            repo / "cron" / "update.sh.tmpl",
            ('export PATH="', f'export PATH="{self.tmp}/stubs:'),
        )
        return repo

    def patch(self, path, *changes):
        text = path.read_text(encoding="utf-8")
        for old, new in changes:
            self.assertIn(old, text)
            text = text.replace(old, new)
        path.write_text(text, encoding="utf-8")

    def run_cmd(self, *cmd, **kw):
        return subprocess.run(
            [str(c) for c in cmd],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            stdin=kw.pop("stdin", subprocess.DEVNULL) if "input" not in kw else None,
            **kw,
        )

    def install(self, repo=None):
        steps = self.tmp / "steps.json"
        steps.write_text(json.dumps(STEPS))
        r = self.run_cmd(
            sys.executable,
            (repo or self.repo) / "update" / "vwupdate.py",
            "install",
            "--steps",
            steps,
        )
        self.assertEqual(r.returncode, 0, r.stderr)

    def enrol(self):
        config = self.home / ".config" / "vw-setup"
        config.mkdir(parents=True, exist_ok=True)
        seed = os.urandom(32)
        (config / "installation.key").write_bytes(base64.b64encode(seed))
        (config / "state.json").write_text(
            json.dumps(
                {"installation_id": INSTALLATION, "base_url": "http://127.0.0.1:9"}
            )
        )
        self.server.public_key = vwreport.ed25519_public(seed)

    def offer(self, version="1.2.0", seed=SEED, change=None, **fields):
        """Pack with pack.py, sign with the throwaway key, publish."""
        repo = self.checkout(f"release-{len(list(self.tmp.iterdir()))}", version)
        if change:
            change(repo)
        self.server.releases = []
        return self.server.publish(pack.bundle(repo), seed, version=version, **fields)

    @property
    def share(self):
        return self.home / ".local" / "share" / "vw-setup"

    def update(self, *args):
        r = self.run_cmd(sys.executable, self.share / "vwupdate.py", *(args or ["run"]))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout.strip()

    def version(self):
        info = self.share / "current" / "release.json"
        return json.loads(info.read_text())["version"]

    def snapshot(self):
        script = self.home / ".local" / "bin" / "update.sh"
        return (
            os.readlink(self.share / "current"),
            script.read_bytes(),
            (self.share / "vwupdate.py").read_bytes(),
            (self.share / "vwreport.py").read_bytes(),
        )

    def assert_works(self):
        """The installed update.sh still runs the chosen steps, in order."""
        ran = self.home / "ran"
        ran.unlink(missing_ok=True)
        status, self.server.status = self.server.status, "revoked"
        r = self.run_cmd("/bin/bash", self.home / ".local" / "bin" / "update.sh")
        self.server.status = status
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(ran.read_text(), "one\ntwo words\n")

    def ready(self):
        self.install()
        self.enrol()
        self.offer()

    def interrupted(self, script, command, point):
        """Run a command and kill it dead at a checkpoint. True if it got there."""
        die = self.tmp / "die.py"
        die.write_text(
            "import os, sys\n"
            "sys.dont_write_bytecode = True\n"
            "sys.path.insert(0, os.path.dirname(os.path.realpath(sys.argv[1])))\n"
            "import vwupdate\n"
            "vwupdate.checkpoint = lambda n: os._exit(9) if n == sys.argv[2] else None\n"
            "sys.exit(vwupdate.main(sys.argv[3:]))\n"
        )
        r = self.run_cmd(sys.executable, die, script, point, *command)
        self.assertIn(r.returncode, (0, 9), r.stderr)
        return r.returncode == 9

    def assert_refused(self, expected, asked_for_release=True):
        before = self.snapshot()
        out = self.update()
        self.assertIn(expected, out)
        self.assertEqual(self.snapshot(), before)
        if not asked_for_release:
            self.assertFalse([p for p in self.server.requests if "/v1/checkin" != p])
        self.assertFalse(list((self.share / "releases").glob(".staging-*")))


class Signatures(unittest.TestCase):
    def test_rfc8032_and_protocol_vector(self):
        # RFC 8032, section 7.1, tests 1 and 2
        for seed, public, msg in (
            (
                "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
                "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
                "",
            ),
            (
                "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
                "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
                "72",
            ),
        ):
            seed, public, msg = map(bytes.fromhex, (seed, public, msg))
            self.assertEqual(vwreport.ed25519_public(seed), public)
            sig = vwreport.ed25519_sign(seed, msg)
            self.assertTrue(vwupdate.ed25519_verify(public, sig, msg))
            self.assertFalse(vwupdate.ed25519_verify(public, sig, msg + b"x"))
            for i in (0, 33, 63):
                bad = bytearray(sig)
                bad[i] ^= 1
                self.assertFalse(vwupdate.ed25519_verify(public, bytes(bad), msg))
        self.assertFalse(vwupdate.ed25519_verify(bytes(31), bytes(64), b""))

    def test_signatures_made_elsewhere(self):
        """Published signatures, not ones this repository's signer produced."""
        for public, msg, sig in (  # RFC 8032, section 7.1, tests 1 and 2
            (
                "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
                b"",
                (
                    "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
                    "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
                ),
            ),
            (
                "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
                b"r",
                (
                    "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
                    "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"
                ),
            ),
        ):
            public, sig = bytes.fromhex(public), bytes.fromhex(sig)
            self.assertTrue(vwupdate.ed25519_verify(public, sig, msg))
        # The "release" entry of the licence service's spec/vectors.json, the
        # format vwsign produces (there for product demo-app, target linux).
        sha = "85ebff07175145475a29610a59842c3f0e9b74d72ce23b3c535bd01eeca62027"
        msg = f"VW-RELEASE1\ndemo-app\n1.3.0\nstable\nlinux-x86_64\n13\n{sha}"
        self.assertEqual(
            vwupdate.release_string("1.3.0", 13, sha),
            msg.replace("demo-app", "setup").replace("linux-x86_64", "any").encode(),
        )
        self.assertTrue(
            vwupdate.ed25519_verify(
                base64.b64decode("Kay64UG8yvCyLhqU000LxzYeUm0L/hLIl5S8kyKWbdc="),
                base64.b64decode(
                    "4srXuE/frNfaX9UyfhDUgSWQJsLmIAFJmeD40cqWQQYTCfh/8rKpv1JAenXH86+M"
                    "KvKqTmyPyYdcwolNTCy3DA=="
                ),
                msg.encode(),
            )
        )

    def test_signed_requests_of_the_protocol(self):
        """spec/vectors.json "signed_requests": Ed25519 is deterministic."""
        seed = bytes(range(32))
        for method, path, nonce, body, want in (
            (
                "POST",
                "/v1/checkin",
                "000102030405060708090a0b0c0d0e0f",
                (
                    b'{"app_version":"1.2.3","os":"linux","arch":"x86_64",'
                    b'"target":"linux-x86_64","channel":"stable"}'
                ),
                (
                    "ez1TyYb/K+0ltyXanPzFS0CBZ/1WjThr3lkssmmzct0q"
                    "NwEgMeJphVpYcqp3f5QTHEJU5ZwA0aHC9fmbUgcwBQ=="
                ),
            ),
            (
                "GET",
                "/v1/updates/1.3.0/download?target=linux-x86_64",
                "ffeeddccbbaa99887766554433221100",
                b"",
                (
                    "R0dXUDYHh8sOyOB34BT46UQsUdiJGwKVMNBwtwNP8TVl"
                    "QBP6swVnKIYMNE5uNAKRabGI4bZZdYfG2tjbI5twCw=="
                ),
            ),
        ):
            msg = vwreport.signing_string(method, path, "1794300000", nonce, body)
            sig = vwreport.ed25519_sign(seed, msg)
            self.assertEqual(base64.b64encode(sig).decode(), want)

    def test_production_copy_uses_https_only(self):
        self.assertEqual(vwupdate.LICENCE_URL, "https://license.vinaywilliams.com")
        self.assertFalse(vwupdate._secure("http://license.vinaywilliams.com/v1"))
        source = (ROOT / "update" / "vwupdate.py").read_text(encoding="utf-8")
        self.assertNotIn("github", source.lower())


class Updates(Base):
    def test_valid_key_updates_and_keeps_steps(self):
        self.ready()
        before = json.loads((self.share / "current" / "steps.json").read_text())
        self.assertIn("updated from 1.1.0 to 1.2.0", self.update())
        self.assertEqual(self.version(), "1.2.0")
        after = json.loads((self.share / "current" / "steps.json").read_text())
        self.assertEqual((before, after), (STEPS, STEPS))
        self.assertIn("up to date", self.update())
        self.offer("1.10.0")  # numeric, not alphabetical
        self.assertIn("to 1.10.0", self.update())
        self.assertEqual(len(list((self.share / "releases").iterdir())), 2)
        self.assert_works()

    def test_update_sh_itself_updates(self):
        self.ready()
        r = self.run_cmd("/bin/bash", self.home / ".local" / "bin" / "update.sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.version(), "1.2.0")
        self.assert_works()

    def test_wrong_clock(self):
        self.ready()
        self.server.clock = 3600
        self.assertIn("updated", self.update())
        paths = [p.split("?")[0] for p in self.server.requests]
        # refused once, then the same offset serves the download link
        self.assertEqual(paths.count("/v1/checkin"), 2)
        self.assertEqual(paths.count("/v1/updates/1.2.0/download"), 1)

    def test_no_key_is_silent(self):
        self.install()
        self.offer()
        self.assert_refused("no confirmed licence", asked_for_release=False)
        self.assertEqual(self.server.requests, [])
        self.assert_works()
        self.assertEqual(self.server.requests, [])
        self.assertNotIn("setup", (self.home / "update.log").read_text())

    def test_state_file_without_key_file(self):
        self.ready()
        (self.home / ".config" / "vw-setup" / "installation.key").unlink()
        self.assert_refused("no confirmed licence", asked_for_release=False)

    def test_licence_not_confirmed(self):
        self.ready()
        for status in ("revoked", "expired", "released"):
            with self.subTest(status):
                self.server.status, self.server.requests = status, []
                self.assert_refused("no confirmed licence", asked_for_release=False)
                self.assertEqual(self.server.requests, ["/v1/checkin"])
        self.server.status = "active"
        for mode in [
            "revoked-200",
            "error",
            "created",
            "html",
            "list",
            "string",
            "empty",
            "huge",
            "redirect",
            "hang",
        ]:
            with self.subTest(mode):
                self.server.mode, self.server.requests = mode, []
                self.assert_refused("nothing changed", asked_for_release=False)
                self.assertEqual(self.server.requests, ["/v1/checkin"])
        self.assertEqual(self.version(), "1.1.0")

    def test_unknown_to_the_server(self):
        self.ready()
        self.server.public_key = vwreport.ed25519_public(os.urandom(32))
        self.assert_refused("no confirmed licence", asked_for_release=False)

    def test_server_unreachable(self):
        self.install(self.repo)
        self.enrol()
        self.offer()
        self.server.close()
        self.assert_refused("nothing changed", asked_for_release=False)
        self.server.close = lambda: None
        self.assert_works()

    def test_no_public_key(self):
        self.install(self.checkout("keyless", key=None))
        self.enrol()
        self.offer()
        self.assert_refused("no release key", asked_for_release=False)
        self.assertEqual(self.server.requests, [])

    def assert_nothing_fetched(self):
        self.assertFalse([p for p in self.server.requests if p != "/v1/checkin"])

    def test_no_release_offered(self):
        self.ready()
        self.server.releases = []
        self.assert_refused("up to date", asked_for_release=False)

    def test_bad_signature(self):
        self.ready()
        self.offer(seed=os.urandom(32))
        self.assert_refused("bad signature")
        self.assert_nothing_fetched()

    def test_version_changed_after_signing(self):
        self.ready()
        self.server.releases[0]["version"] = "9.0.0"
        self.assert_refused("bad signature")
        self.assert_nothing_fetched()

    def test_tampered_file(self):
        self.ready()
        release = self.server.releases[0]
        good = release["data"]
        for bad in (good.replace(b"Reporting", b"Repurting", 1), good + b" "):
            self.assertNotEqual(bad, good)
            release["data"] = bad
            self.assertRegex(self.update(), "does not match|too large")
            self.assertEqual(self.version(), "1.1.0")

    def test_file_cut_short(self):
        self.ready()
        for how in ("connection", "length"):
            with self.subTest(how):
                self.server.cut = how
                self.assert_refused("does not match")

    def test_release_withdrawn_before_the_link(self):
        self.ready()
        self.server.hooks["after_checkin"] = self.server.releases.clear
        self.assert_refused("download was refused (404)")

    def test_release_withdrawn_before_the_file(self):
        self.ready()
        self.server.hooks["after_link"] = self.server.releases.clear
        self.assert_refused("download was refused (404)")

    def revoke(self):
        self.server.status = "revoked"

    def test_key_disabled_before_the_link(self):
        self.ready()
        self.server.hooks["after_checkin"] = self.revoke
        self.assert_refused("download was refused (403)")

    def test_key_disabled_before_the_file(self):
        self.ready()
        self.server.hooks["after_link"] = self.revoke
        self.assert_refused("download was refused (404)")

    def test_link_elsewhere(self):
        self.ready()
        other = Server()
        self.addCleanup(other.close)
        for link in (
            f"{other.url}/v1/dl/x",
            self.server.url + ".example/v1/dl/x",
            self.server.url + "@example.invalid/v1/dl/x",
            self.server.url + "/elsewhere",
        ):
            with self.subTest(link):
                self.server.link = link
                self.assert_refused("not on the licence server")
        self.assertEqual(other.requests, [])

    def test_release_for_something_else(self):
        """A faithful server never offers these to this machine."""
        self.ready()
        for fields in (
            {"product": "other-app"},
            {"channel": "beta"},
            {"target": "macos-aarch64"},
        ):
            with self.subTest(fields):
                self.offer(**fields)
                self.assert_refused("up to date")

    def test_release_for_something_else_offered_anyway(self):
        """Validly signed, but for another product, channel or target."""
        self.ready()
        for fields, why in (
            ({"product": "other-app"}, "bad signature"),
            ({"channel": "beta"}, "another channel or target"),
            ({"target": "macos-aarch64"}, "another channel or target"),
        ):
            release = self.offer(**fields)
            for disguised in (False, True):
                with self.subTest(fields, disguised=disguised):
                    offered = {k: release[k] for k in FIELDS}
                    if disguised:  # claims to be what was asked for
                        offered.update(channel="stable", target="any")
                    self.server.offered = offered
                    self.assert_refused("bad signature" if disguised else why)
                    self.assert_nothing_fetched()

    def test_malformed_offer(self):
        self.ready()
        good = self.server.select("stable", "any", "1.1.0")
        for bad in (
            "1.2.0",
            [],
            {},
            dict(good, version="1.2"),
            dict(good, size=str(good["size"])),
            dict(good, size=10**9),
            dict(good, sha256="0"),
            dict(good, signature=None),
        ):
            with self.subTest(bad=str(bad)[:60]):
                self.server.offered = bad
                self.assert_refused("nothing changed")
        self.assert_nothing_fetched()

    def test_older_and_same_version(self):
        self.ready()
        for version in ("1.0.0", "1.1.0", "0.9.9"):
            release = self.offer(version)
            self.assert_refused("up to date")
            self.server.offered = {k: release[k] for k in FIELDS}  # offered anyway
            self.assert_refused("up to date")
            self.server.offered = None
        self.assert_nothing_fetched()

    def test_version_not_matching_contents(self):
        self.ready()
        self.offer(
            "1.3.0",
            change=lambda r: self.patch(
                r / "update" / "vwupdate.py", ('"1.3.0"', '"1.0.0"')
            ),
        )
        self.assert_refused("failed its self-check")

    def test_fails_self_check(self):
        self.ready()
        breakages = {
            "bad shell": ("cron/update.sh.tmpl", "set -uo pipefail", "if then fi ("),
            "bad python": ("report/vwreport.py", "import argparse", "import )("),
            "never updates again": ("cron/update.sh.tmpl", "vwupdate.py", "x.py"),
        }
        for name, (file, old, new) in breakages.items():
            with self.subTest(name):
                self.offer(
                    change=lambda r, f=file, a=old, b=new: self.patch(r / f, (a, b))
                )
                self.assert_refused("failed its self-check")
        self.assert_works()

    def test_fails_after_installing(self):
        self.ready()
        self.offer(
            change=lambda r: self.patch(
                r / "update" / "vwupdate.py",
                (
                    "def cmd_self_check(args) -> int:\n",
                    (
                        "def cmd_self_check(args) -> int:\n"
                        '    if "releases" not in sys.argv[0]:\n'
                        "        return 1\n"
                    ),
                ),
            )
        )
        before = self.snapshot()
        self.assertIn("rolled back", self.update())
        self.assertEqual(self.snapshot(), before)
        self.assert_works()

    def test_interrupted_update(self):
        self.ready()
        for point in ("licensed", "downloaded", "staged", "published", "switched"):
            with self.subTest(point):
                script = self.share / "vwupdate.py"
                self.assertTrue(self.interrupted(script, ["run"], point))
                self.assert_works()
                out = self.update()
                self.assertRegex(out, "updated from|up to date")
                self.assert_works()
                self.assertFalse(list((self.share / "releases").glob(".staging-*")))
                # back to the old release for the next point
                shutil.rmtree(self.share)
                self.install()

    def test_two_runs_at_once(self):
        self.ready()
        self.server.delay = 3
        cmd = [sys.executable, str(self.share / "vwupdate.py"), "run"]
        kw = {"env": self.env, "stdout": subprocess.PIPE, "text": True}
        first = subprocess.Popen(cmd, **kw)
        deadline = time.time() + 20
        while not self.server.requests and time.time() < deadline:
            time.sleep(0.02)
        second = subprocess.Popen(cmd, **kw)
        out = [p.communicate(timeout=30)[0] for p in (first, second)]
        self.assertIn("updated from", out[0])
        self.assertIn("Another update is running", out[1])
        self.assert_works()

    def test_off_on_and_status(self):
        self.ready()
        self.update("off")
        self.assert_refused("switched off", asked_for_release=False)
        self.assertIn("switched off", self.update("status"))
        self.update("on")
        self.assertIn("on, while the server", self.update("status"))
        self.assertIn("updated", self.update())
        self.assertIn("Installed: setup 1.2.0", self.update("status"))

    def test_hand_edits_are_left_alone(self):
        self.ready()
        script = self.home / ".local" / "bin" / "update.sh"
        with open(script, "a", encoding="utf-8") as f:
            f.write("# mine\n")
        self.assert_refused("edited by hand", asked_for_release=False)
        script.unlink()
        script.write_text("#!/bin/sh\necho mine\n")
        self.assert_refused("no longer the file", asked_for_release=False)


class Installing(Base):
    def generate_old(self, commit):
        """update.sh exactly as the generator of an earlier commit made it."""
        old = self.tmp / f"old-{commit}" / "cron"
        old.mkdir(parents=True, exist_ok=True)
        for name in ("generate.py", "update.sh.tmpl", "commands.json"):
            r = subprocess.run(
                ["git", "-C", str(ROOT), "show", f"{commit}:cron/{name}"],
                capture_output=True,
                check=True,
            )
            (old / name).write_bytes(r.stdout)
        # keep the old script, too, on the stubs rather than the machine's tools
        self.patch(
            old / "update.sh.tmpl",
            ('export PATH="', f'export PATH="{self.tmp}/stubs:'),
        )
        commands = [
            {"command": s["command"], "description": s["name"]} for s in STEPS
        ] + [{"command": "echo never", "description": "Not chosen"}]
        (old / "commands.json").write_text(
            json.dumps({"linux": commands, "darwin": commands})
        )
        r = self.run_cmd(sys.executable, old / "generate.py", input="y\ny\nn\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        script = self.home / ".local" / "bin" / "update.sh"
        script.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(old / "update.sh", script)
        return script.read_bytes()

    def adopt(self):
        r = self.run_cmd(
            sys.executable, self.repo / "update" / "vwupdate.py", "install"
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads((self.share / "current" / "steps.json").read_text())

    def test_install_from_before_this_change(self):
        old = self.generate_old(OLD_COMMIT)
        self.assertEqual(self.adopt(), STEPS)
        self.assertEqual(
            (self.share / "update.sh.before-auto-update").read_bytes(), old
        )
        self.assert_works()
        self.enrol()
        self.offer()
        self.assertIn("updated", self.update())
        self.assert_works()

    def test_install_from_before_steps_had_names(self):
        self.generate_old(NAMELESS_COMMIT)
        self.assertEqual(
            [s["command"] for s in self.adopt()], [s["command"] for s in STEPS]
        )

    def test_unreadable_script_is_not_touched(self):
        script = self.home / ".local" / "bin" / "update.sh"
        script.parent.mkdir(parents=True)
        for text in ("#!/bin/sh\nrun 'x'\n", "# AUTOGENERATED\nrun 'unclosed\n"):
            script.write_text(text)
            r = self.run_cmd(
                sys.executable, self.repo / "update" / "vwupdate.py", "install"
            )
            self.assertEqual(r.returncode, 1)
            self.assertEqual(script.read_text(), text)
            self.assertFalse(script.is_symlink())

    def test_interrupted_install(self):
        points = ["published", "switched"] + [f"linked {n}" for n in vwupdate.LINKS]
        for point in points:
            with self.subTest(point):
                shutil.rmtree(self.home)
                self.home.mkdir()
                self.generate_old(OLD_COMMIT)
                script = self.repo / "update" / "vwupdate.py"
                self.assertTrue(self.interrupted(script, ["install"], point))
                self.assert_works()
                self.assertEqual(self.adopt(), STEPS)
                self.assertIn("Installed: setup", self.update("status"))
                self.assert_works()

    def test_cron_install_and_reporter_reinstall(self):
        cron = self.repo / "cron"
        (cron / "commands.json").write_text(
            json.dumps(
                {
                    os_name: [{"command": "true", "description": "Nothing"}]
                    for os_name in ("linux", "darwin")
                }
            )
        )
        for _ in range(2):
            r = self.run_cmd("/bin/bash", cron / "install.sh", input="y\n")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        script = self.home / ".local" / "bin" / "update.sh"
        self.assertTrue(script.is_symlink())
        self.assertIn("run true", script.read_text("utf-8"))
        self.assertFalse((cron / "steps.json").exists())
        installed = (self.share / "vwreport.py").resolve()
        before = installed.read_bytes()
        newer = self.checkout("newer")
        with open(newer / "report" / "vwreport.py", "a") as f:
            f.write("# newer\n")
        self.run_cmd("/bin/bash", newer / "report" / "install.sh")
        self.assertEqual(installed.read_bytes(), before)
        self.assertEqual(self.server.requests, [])


class Packing(Base):
    def packed(self, repo):
        out = self.tmp / "out"
        r = self.run_cmd(sys.executable, repo / "update" / "pack.py", "--out", out)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("vwsign sign --product setup", r.stdout)
        return next(out.iterdir())

    def test_no_key_no_release(self):
        repo = self.checkout("keyless", key=None)
        r = self.run_cmd(
            sys.executable, repo / "update" / "pack.py", "--out", self.tmp / "out"
        )
        self.assertEqual(r.returncode, 1)
        self.assertFalse((self.tmp / "out").exists())

    @unittest.skipUnless(VWSIGN, "vwsign is not installed")
    def test_signed_by_vwsign(self):
        """The real signing tool, with a throwaway key in the temporary HOME."""
        keys = self.tmp / "keys"
        r = self.run_cmd(VWSIGN, "keygen", "setup", "--out", keys)
        self.assertEqual(r.returncode, 0, r.stderr)
        public = (keys / "release.pub").read_text().strip()
        self.install(self.checkout("installed", key=public))
        self.enrol()
        packed = self.packed(self.checkout("newer", "1.2.0", key=public))
        r = self.run_cmd(
            VWSIGN, "sign", "--key", keys / "release.key", "--product", "setup",
            "--version", "1.2.0", "--channel", "stable", "--target", "any", packed,
        )  # fmt: skip
        self.assertEqual(r.returncode, 0, r.stderr)
        signature = re.search("[A-Za-z0-9+/]{86}==", r.stdout)[0]
        release = self.server.publish(packed.read_bytes(), version="1.2.0")
        release["signature"] = signature
        self.assertIn("updated from 1.1.0 to 1.2.0", self.update())


def cases(suite):
    for item in suite:
        yield from cases(item) if isinstance(item, unittest.TestSuite) else [item]


def side_by_side() -> int:
    """Each test in its own process, several at once; each has its own HOME."""
    names = [
        t.id().split(".", 1)[1]
        for t in cases(unittest.defaultTestLoader.loadTestsFromName(__name__))
    ]

    def one(name):
        r = subprocess.run(
            [sys.executable, __file__, name],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        ran = re.search(r"^Ran (\d+) test", r.stderr, re.MULTILINE)
        return name, r.returncode, int(ran[1]) if ran else 0, r.stderr

    start, ran, failed, skipped = time.time(), 0, [], 0
    with concurrent.futures.ThreadPoolExecutor(min(8, os.cpu_count() or 2)) as pool:
        for name, code, count, output in pool.map(one, names):
            ran += count
            skipped += "skipped=" in output
            if code or count != 1:
                failed.append(name)
                print(f"FAILED {name}\n{output}")
    print(
        f"Ran {ran} of {len(names)} tests in {time.time() - start:.0f}s, "
        f"{len(failed)} failed, {skipped} skipped."
    )
    return 1 if failed or ran != len(names) else 0


if __name__ == "__main__":
    sys.exit(side_by_side()) if len(sys.argv) == 1 else unittest.main()
