#!/usr/bin/env python3
"""Tests of the self-updating install. Run: python3 tests/test_auto_update.py

Every test has its own temporary HOME, a licence server and release source on
127.0.0.1, stub launchctl/crontab, and a throwaway release key.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "update"), str(ROOT / "report")]

import release
import vwreport
import vwupdate

SEED = os.urandom(32)  # throwaway release key, made afresh for each run
PUBLIC = release.public_of(SEED)
INSTALLATION = "0f8fad5b-d9cb-469f-a165-70867728950e"
STEPS = [
    {"command": 'echo one >> "$HOME/ran"', "name": "It's step one"},
    {"command": "echo 'two words' >> \"$HOME/ran\"", "name": "Step two"},
]
OLD_COMMIT = "4a9dea5"  # the last version before automatic updates
NAMELESS_COMMIT = "c012fa9"  # before steps had names


class Server:
    """A licence server (check-in as licenced validates it) and release assets."""

    def __init__(self):
        self.mode = "active"
        self.assets: dict = {}
        self.requests: list = []
        self.public_key = b""
        self.delay = 0.0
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

            def do_POST(self):
                server.requests.append(self.path)
                body = self.rfile.read(int(self.headers["Content-Length"]))
                server.checkin(self, body)

            def do_GET(self):
                server.requests.append(self.path)
                time.sleep(server.delay)
                prefix = "/releases/latest/download/"
                if self.path.startswith(prefix):  # redirects, as GitHub does
                    target = "/releases/asset/" + self.path[len(prefix) :]
                    return self.send(302, b"", [("Location", target)])
                name = self.path.rsplit("/", 1)[1]
                if name not in server.assets:
                    return self.send(404, b"")
                self.send(200, server.assets[name])

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.handle_error = lambda *a: None
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(
            target=self.http.serve_forever, args=(0.05,), daemon=True
        ).start()

    def checkin(self, h, body):
        def answer(status, obj):
            h.send(status, obj if isinstance(obj, bytes) else json.dumps(obj).encode())

        # The same checks as the real server's signed() and handleCheckin().
        ts, nonce = h.headers["X-VW-Timestamp"], h.headers["X-VW-Nonce"]
        msg = vwreport.signing_string("POST", h.path, ts, nonce, body)
        sig = base64.b64decode(h.headers["X-VW-Signature"])
        req = json.loads(body)
        if h.path != "/v1/checkin" or len(nonce) != 32:
            return answer(400, {"error": "bad_request"})
        if h.headers["X-VW-Installation"] != INSTALLATION:
            return answer(401, {"error": "unknown_installation"})
        if not vwupdate.ed25519_verify(self.public_key, sig, msg):
            return answer(401, {"error": "bad_signature"})
        vwupdate.version_tuple(req["app_version"])
        if req["target"] != "any" or req["channel"] != "stable":
            return answer(400, {"error": "bad_request"})
        mode = self.mode
        if mode == "skew":
            if abs(int(ts) - (time.time() + 3600)) > 300:
                later = time.gmtime(time.time() + 3600)
                return answer(
                    401,
                    {
                        "error": "clock_skew",
                        "server_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", later),
                    },
                )
            mode = "active"
        ok = {"licence": {"status": "active"}, "update": None}
        answers = {
            "active": (200, ok),
            "disabled": (403, {"error": "licence_revoked"}),
            "expired": (403, {"error": "licence_expired"}),
            "released": (401, {"error": "unknown_installation"}),
            "revoked-200": (200, {"licence": {"status": "revoked"}}),
            "error": (500, ok),
            "created": (201, ok),
            "html": (200, b"<html>Sign in to the network</html>"),
            "list": (200, [ok]),
            "string": (200, {"licence": "active"}),
            "empty": (200, {}),
            "huge": (200, b" " * 100000 + json.dumps(ok).encode()),
        }
        if mode == "redirect":
            return h.send(307, b"", [("Location", self.url + "/elsewhere")])
        if mode == "hang":
            time.sleep(3)
            return None
        return answer(*answers[mode])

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
            ("PUBLIC_KEYS: tuple = ()", f"PUBLIC_KEYS: tuple = ({key!r},)" if key else
             "PUBLIC_KEYS: tuple = ()"),
            ('"https://license.vinaywilliams.com"', repr(self.server.url)),
            ('"https://github.com/v-i-n-a-y/setup/releases"',
             repr(self.server.url + "/releases")),
            ("TIMEOUT = 30", "TIMEOUT = 1"),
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

    def offer(self, version="1.2.0", seed=SEED, change=None):
        """Sign a release with the real signing tool and put it on the server."""
        repo = self.checkout(f"release-{len(list(self.tmp.iterdir()))}", version)
        if change:
            change(repo)
        files = {
            "vwupdate.py": repo / "update" / "vwupdate.py",
            "vwreport.py": repo / "report" / "vwreport.py",
            "update.sh.tmpl": repo / "cron" / "update.sh.tmpl",
        }
        bundle = json.dumps(
            {"files": {n: p.read_text("utf-8") for n, p in files.items()}}
        ).encode()
        sha = hashlib.sha256(bundle).hexdigest()
        sig = vwreport.ed25519_sign(
            seed, vwupdate.release_string(version, len(bundle), sha)
        )
        self.server.assets = {
            vwupdate.BUNDLE_NAME: bundle,
            vwupdate.MANIFEST_NAME: json.dumps(
                {
                    "version": version,
                    "size": len(bundle),
                    "sha256": sha,
                    "signature": base64.b64encode(sig).decode(),
                }
            ).encode(),
        }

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
        mode, self.server.mode = self.server.mode, "disabled"
        r = self.run_cmd("/bin/bash", self.home / ".local" / "bin" / "update.sh")
        self.server.mode = mode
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
            self.assertFalse([p for p in self.server.requests if "releases" in p])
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

    def test_production_copy_refuses_plain_http(self):
        for base in (vwupdate.RELEASES_URL, vwupdate.LICENCE_URL):
            self.assertTrue(base.startswith("https://"))
            self.assertFalse(vwupdate._scheme_ok("http://127.0.0.1:1/x", base))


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
        self.server.mode = "skew"
        self.assertIn("updated", self.update())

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
        for mode in [
            "disabled",
            "expired",
            "released",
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
                self.assertIn("/v1/checkin", self.server.requests)
                self.assertNotIn("/elsewhere", self.server.requests)
                self.assertEqual(self.version(), "1.1.0")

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

    def test_bad_signature(self):
        self.ready()
        self.offer(seed=os.urandom(32))
        self.assert_refused("bad signature")
        self.assertFalse([p for p in self.server.requests if "bundle" in p])

    def test_version_changed_after_signing(self):
        self.ready()
        m = json.loads(self.server.assets[vwupdate.MANIFEST_NAME])
        m["version"] = "9.0.0"
        self.server.assets[vwupdate.MANIFEST_NAME] = json.dumps(m).encode()
        self.assert_refused("bad signature")

    def test_tampered_file(self):
        self.ready()
        bundle = self.server.assets[vwupdate.BUNDLE_NAME]
        for bad in (bundle.replace(b"Reporting", b"Repurting", 1), bundle + b" "):
            self.assertNotEqual(bad, bundle)
            self.server.assets[vwupdate.BUNDLE_NAME] = bad
            out = self.update()
            self.assertRegex(out, "does not match|too large")
            self.assertEqual(self.version(), "1.1.0")

    def test_malformed_manifest(self):
        self.ready()
        for bad in (b"<html>", b"[]", b"{}", b'{"version":"1.2"}', b"\xff"):
            self.server.assets[vwupdate.MANIFEST_NAME] = bad
            self.assert_refused("nothing changed")

    def test_older_and_same_version(self):
        self.ready()
        for version in ("1.0.0", "1.1.0", "0.9.9"):
            self.offer(version)
            self.assert_refused("up to date")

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
        self.server.delay = 0.4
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


class SigningTool(Base):
    def test_keygen_and_build(self):
        key = self.tmp / "keys" / "release.key"
        tool = self.repo / "update" / "release.py"
        r = self.run_cmd(sys.executable, tool, "keygen", "--key", key)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            self.run_cmd(sys.executable, tool, "keygen", "--key", key).returncode, 1
        )
        build = [sys.executable, tool, "build", "--key", key, "--out", self.tmp / "out"]
        self.assertEqual(self.run_cmd(*build).returncode, 1)  # key not built in
        public = key.with_suffix(".pub").read_text().strip()
        self.patch(self.repo / "update" / "vwupdate.py", (PUBLIC, public))
        r = self.run_cmd(*build)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.patch(
            self.repo / "update" / "vwupdate.py",
            (f'VERSION = "{vwupdate.VERSION}"', 'VERSION = "1.0.5"'),
        )
        self.install()
        self.enrol()
        self.server.assets = {
            p.name: p.read_bytes() for p in (self.tmp / "out").iterdir()
        }
        self.assertIn("updated from 1.0.5 to 1.1.0", self.update())


if __name__ == "__main__":
    unittest.main()
