"""Install one custom integration from a git repository into Home Assistant.

Only custom_components/<domain>/** of an exact commit is written (regular files, confined, capped). The new
tree replaces the live one by rename, Core restarts through the Supervisor, and the companion integration
must report that Core loaded <domain> with that commit; otherwise the previous tree comes back and Core
restarts again. Staging, previous and failed trees live in /homeassistant/.component_installer, never in
custom_components: Home Assistant loads every directory there by its manifest's domain.
"""

import hmac
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

COMPANION = "component_installer"
PORT = 8099
SHA = re.compile(r"[0-9a-f]{40}")
MAX_FILES, MAX_BYTES = 2000, 20 * 2**20
RESTART_TIMEOUT = 1800  # the Supervisor answers /core/restart once Core runs (it waits up to 15 min)
LOAD_TIMEOUT = 600  # then the companion's load report must arrive within this


class Refused(Exception):
    """An install or check that cannot proceed; nothing in custom_components changed."""


def confined(path: str, prefix: str) -> str:
    """The path below prefix, refusing anything that could name a file outside it."""
    if not path.startswith(prefix):
        raise Refused(f"outside {prefix}: {path!r}")
    parts = path[len(prefix):].split("/")
    if any(p in ("", ".", "..") or "\\" in p or "\0" in p for p in parts):
        raise Refused(f"unsafe path: {path!r}")
    return "/".join(parts)


def supervisor(method: str, path: str, body: dict | None = None, timeout: float = 30) -> dict:
    request = urllib.request.Request(
        "http://supervisor" + path, method=method, data=json.dumps(body or {}).encode(),
        headers={"Authorization": "Bearer " + os.environ["SUPERVISOR_TOKEN"], "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


class Installer:
    def __init__(self, options: dict, data: Path = Path("/data"), config: Path = Path("/homeassistant"),
                 companion: Path = Path("/companion"), restart=None):
        self.repository, self.domain, self.branch = options["repository"], options["domain"], options["branch"]
        if not re.fullmatch(r"[a-z0-9_]+", self.domain) or self.domain == COMPANION:
            raise Refused(f"bad domain {self.domain!r}")
        if not re.fullmatch(r"[A-Za-z0-9._/-]+", self.branch) or ".." in self.branch or self.branch[0] == "-":
            raise Refused(f"bad branch {self.branch!r}")
        if self.repository.startswith("-"):
            raise Refused("bad repository")
        self.data, self.config, self.companion = data, config, companion
        self.live = config / "custom_components" / self.domain
        self.work = config / ".component_installer"
        self.key, self.git_dir = data / "deploy_key", data / "repo.git"
        self.restart = restart or (lambda: supervisor("POST", "/core/restart", timeout=RESTART_TIMEOUT))
        self.state = json.loads((data / "state.json").read_text()) if (data / "state.json").exists() else {}
        self.lock = threading.Lock()  # one install at a time
        self.reports = threading.Condition()
        self.report: dict | None = None  # the first report of the Core started after `since`
        self.since = float("inf")
        self.thread: threading.Thread | None = None
        data.mkdir(parents=True, exist_ok=True)
        (data / "known_hosts").write_text(options.get("known_hosts", "").strip() + "\n")
        if not self.key.exists():
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", COMPANION, "-f", str(self.key)],
                           check=True)
        if not (self.git_dir / "HEAD").exists():
            subprocess.run(["git", "init", "-q", "--bare", str(self.git_dir)], check=True)
        token = data / "token"
        if not token.exists():
            token.touch(mode=0o600)
            token.write_text(secrets.token_urlsafe(32))
        self.token = token.read_text()

    def companion_restarted(self) -> None:
        """Core has restarted since this companion version was installed: no further restart for it."""
        self.state["companion_restarted"] = self.companion_digest
        self.save()

    def save(self) -> None:
        (self.data / "state.tmp").write_text(json.dumps(self.state))
        os.replace(self.data / "state.tmp", self.data / "state.json")

    def run_git(self, *args: str) -> subprocess.CompletedProcess:
        ssh = (f"ssh -i {self.key} -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes"
               f" -o UserKnownHostsFile={self.data / 'known_hosts'} -o BatchMode=yes")
        try:
            return subprocess.run(["git", "--git-dir", str(self.git_dir), *args], capture_output=True, timeout=300,
                                  env={**os.environ, "GIT_SSH_COMMAND": ssh, "GIT_TERMINAL_PROMPT": "0",
                                       "GIT_ALLOW_PROTOCOL": "ssh:file"})
        except (subprocess.TimeoutExpired, OSError) as err:
            raise Refused(f"git {args[0]}: {err}") from None

    def git(self, *args: str) -> bytes:
        result = self.run_git(*args)
        if result.returncode:
            raise Refused(f"git {args[0]}: {result.stderr.decode(errors='replace').strip()[-300:]}")
        return result.stdout

    def check(self) -> str:
        """Fetch the branch and record its head (and subject) as the latest version."""
        try:
            self.git("fetch", "-q", "--no-tags", self.repository, f"+refs/heads/{self.branch}:refs/heads/{self.branch}")
            head = self.git("rev-parse", f"refs/heads/{self.branch}").decode().strip()
            subject = self.git("log", "-1", "--format=%s", head).decode().strip()
        except Refused as err:
            self.state["check_error"] = str(err)
            self.save()
            raise
        self.state.update(latest=head, latest_subject=subject, check_error=None, checked=time.time())
        self.save()
        return head

    def check_now(self) -> dict:
        """Fetch unless an install runs, then the first install if due. A failed fetch is part of the status
        (check_error), so the public key shows before it is registered."""
        if self.lock.acquire(blocking=False):
            try:
                self.check()
                fetched = True
            except Refused:
                fetched = False
            finally:
                self.lock.release()
            if fetched:
                self.first_install()
        return self.status()

    def installed(self) -> str | None:
        marker = self.live / ".installed_commit"
        if marker.is_file():
            return marker.read_text().strip()
        return "unmanaged" if self.live.exists() else None

    def status(self) -> dict:
        installed = self.installed()
        return {"domain": self.domain, "installed": installed, "dev": installed is not None and installed == self.state.get("dev"),
                "latest": self.state.get("latest"), "latest_subject": self.state.get("latest_subject"),
                "check_error": self.state.get("check_error"), "last_result": self.state.get("last_result"),
                "public_key": (self.data / "deploy_key.pub").read_text().strip(), "busy": self.lock.locked()}

    def extract(self, commit: str) -> Path:
        """custom_components/<domain>/** of the commit, as regular files only, into a fresh staging tree."""
        prefix = f"custom_components/{self.domain}/"
        files, total = [], 0
        for record in self.git("ls-tree", "-r", "-l", "-z", "--full-tree", commit, "--", prefix).split(b"\0"):
            if record:
                meta, path = record.split(b"\t", 1)
                mode, kind, blob, size = meta.decode().split()
                relative = confined(path.decode(errors="replace"), prefix)
                if kind != "blob" or mode not in ("100644", "100755"):
                    raise Refused(f"not a regular file: {path.decode(errors='replace')!r}")
                total += int(size)
                files.append((relative, blob, mode == "100755"))
        if not files:
            raise Refused(f"{prefix} is not in {commit}")
        if len(files) > MAX_FILES or total > MAX_BYTES:
            raise Refused(f"{len(files)} files, {total} bytes: over the cap")
        staging = self.work / f"{self.domain}.staging"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        for relative, blob, executable in files:
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o755 if executable else 0o644)
            with os.fdopen(fd, "wb") as out:
                out.write(self.git("cat-file", "blob", blob))
        try:
            manifest = json.loads((staging / "manifest.json").read_text())
        except (OSError, ValueError) as err:
            raise Refused(f"no readable manifest.json: {err}") from None
        if manifest.get("domain") != self.domain:
            raise Refused(f"manifest domain {manifest.get('domain')!r} is not {self.domain!r}")
        (staging / ".installed_commit").write_text(commit + "\n")
        return staging

    def install(self, version: str | None = None) -> tuple[str, bool]:
        """Resolve, fetch and stage now (errors go to the caller); swap, restart and verify in the background."""
        if version is not None and not isinstance(version, str):
            raise Refused("version must be a string")
        if not self.lock.acquire(blocking=False):
            raise Refused("an install is running")
        try:
            head = self.check()
            version = (version or "latest").removeprefix("dev-")
            if version == "latest":
                commit = head
            elif re.fullmatch(r"[0-9a-f]{7,40}", version):
                if self.run_git("rev-parse", "-q", "--verify", f"{version}^{{commit}}").returncode and SHA.fullmatch(version):
                    self.git("fetch", "-q", "--no-tags", self.repository, version)  # a commit off the branch
                found = self.run_git("rev-parse", "-q", "--verify", f"{version}^{{commit}}")
                if found.returncode:
                    raise Refused(f"unknown commit {version}: give the full 40-hex id of a commit off {self.branch}")
                commit = found.stdout.decode().strip()
            else:
                raise Refused("version must be 'latest' or a commit id (hex)")
            dev = self.run_git("merge-base", "--is-ancestor", commit, head).returncode != 0
            staging = self.extract(commit)
        except BaseException:
            self.lock.release()
            raise
        self.thread = threading.Thread(target=self.activate, args=(commit, dev, staging), daemon=True)
        self.thread.start()
        return commit, dev

    def activate(self, commit: str, dev: bool, staging: Path) -> None:
        previous = self.installed()
        previous_dev = self.state.get("dev")
        prev, failed = self.work / f"{self.domain}.prev", self.work / f"{self.domain}.failed"
        try:
            if prev.exists():
                shutil.rmtree(prev)
            if self.live.exists():
                os.rename(self.live, prev)
            self.live.parent.mkdir(parents=True, exist_ok=True)
            os.rename(staging, self.live)
            self.state["dev"] = commit if dev else None
            ok, detail = self.restart_and_wait(commit)
            result = "installed"
            if not ok:
                if failed.exists():
                    shutil.rmtree(failed)
                os.rename(self.live, failed)
                result = "removed"
                if prev.exists():
                    os.rename(prev, self.live)
                    result = "restored"
                self.state["dev"] = previous_dev
                detail += "; after " + result + ": " + self.restart_and_wait(None)[1]
        except Exception as err:  # noqa: BLE001  (reported, never raised: this is the background half)
            result, detail = "error", repr(err)
            if not self.live.exists() and prev.exists():
                os.rename(prev, self.live)
        self.state["last_result"] = {"result": result, "commit": commit, "dev": dev, "previous": previous,
                                     "detail": detail, "at": time.time()}
        try:
            self.save()
        except OSError as err:
            print(f"state not saved: {err}", flush=True)
        finally:
            self.lock.release()

    def restart_and_wait(self, expected: str | None) -> tuple[bool, str]:
        """Restart Core, then wait for the companion's load report from the restarted Core: the first report
        whose `started` (when that Core process started) is after the restart was requested.
        Reports of the Core that was running before (an entry reload, the first check) never count."""
        with self.reports:
            self.since, self.report = time.time(), None
        try:
            self.restart()
        except Exception as err:  # noqa: BLE001
            return False, f"Core restart failed: {err}"
        deadline = time.monotonic() + LOAD_TIMEOUT
        with self.reports:
            while (report := self.report) is None:
                if (left := deadline - time.monotonic()) <= 0:
                    return False, f"no load report from the restarted Core within {LOAD_TIMEOUT} s"
                self.reports.wait(left)
        if not report.get("ok"):
            return False, f"{self.domain} did not load: {report.get('detail')}"
        if expected and report.get("commit") != expected:
            return False, f"Core loaded {report.get('commit')}, not {expected}"
        return True, f"loaded {report.get('commit')}"

    def receive(self, report: dict) -> None:
        started = report.get("started")
        with self.reports:
            if (report.get("domain") == self.domain and isinstance(started, (int, float)) and started > self.since
                    and self.report is None):
                self.report = report
                self.reports.notify_all()

    def first_install(self) -> bool:
        """Install the branch head once when nothing is installed; True when an install started. A failed
        first install is not retried by itself (no restart loop on a broken head)."""
        if self.state.get("first_install_done") or self.live.exists():
            return False
        try:
            self.install(None)
        except Refused as err:
            print(f"first install not possible yet: {err}", flush=True)
            return False
        self.state["first_install_done"] = True
        return True

    def ensure_companion(self) -> bool:
        """Install or refresh the companion integration; True while Core has not been restarted successfully since
        this companion version was installed (a failed restart is retried at the next start)."""
        live = self.config / "custom_components" / COMPANION

        def tree(root: Path) -> dict:
            return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
                    if p.is_file() and "__pycache__" not in p.parts}

        wanted = tree(self.companion)
        self.companion_digest = hashlib.sha256(json.dumps(sorted((k, v.hex()) for k, v in wanted.items())).encode()).hexdigest()
        if live.is_dir() and not live.is_symlink() and tree(live) == wanted:
            return self.state.get("companion_restarted") != self.companion_digest
        staging, prev = self.work / f"{COMPANION}.staging", self.work / f"{COMPANION}.prev"
        for old in (staging, prev):
            if old.exists():
                shutil.rmtree(old)
        shutil.copytree(self.companion, staging, ignore=shutil.ignore_patterns("__pycache__"))
        if live.exists() or live.is_symlink():
            os.rename(live, prev)
        live.parent.mkdir(parents=True, exist_ok=True)
        os.rename(staging, live)
        return True


def handler(installer: Installer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        timeout = 30  # seconds of inactivity per socket read: a stalled or short body does not hold a thread
        def reply(self, code: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def authorized(self) -> bool:
            given = self.headers.get("Authorization", "").encode()
            if hmac.compare_digest(given, b"Bearer " + installer.token.encode()):
                return True
            self.reply(401, {"error": "unauthorized"})
            return False

        def do_GET(self) -> None:
            if not self.authorized():
                return
            if self.path == "/status":
                return self.reply(200, installer.status())
            self.reply(404, {"error": "no"})

        def do_POST(self) -> None:
            if not self.authorized():
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 <= length <= 65536:
                    raise ValueError
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except OSError:  # the read timed out or the client went away
                return None
            except ValueError:
                return self.reply(400, {"error": "one JSON object, at most 64 KiB"})
            try:
                if self.path == "/check":
                    return self.reply(200, installer.check_now())
                if self.path == "/install":
                    commit, dev = installer.install(body.get("version"))
                    return self.reply(202, {"commit": commit, "dev": dev})
                if self.path == "/report":
                    installer.receive(body)
                    return self.reply(200, {})
                self.reply(404, {"error": "no"})
            except Refused as err:
                self.reply(409, {"error": str(err), **installer.status()})

        def log_message(self, *args) -> None:
            pass

    return Handler


def main() -> None:
    installer = Installer(json.loads(Path("/data/options.json").read_text()))
    changed = installer.ensure_companion()
    try:
        supervisor("POST", "/discovery", {"service": COMPANION, "config": {
            "host": socket.gethostname(), "port": PORT, "token": installer.token, "domain": installer.domain}})
    except Exception as err:  # noqa: BLE001
        print(f"discovery failed: {err}", flush=True)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), handler(installer))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if installer.first_install():
        installer.companion_restarted()
    elif changed:
        print("companion not loaded yet: restarting Core", flush=True)
        try:
            installer.restart()
            installer.companion_restarted()
        except Exception as err:  # noqa: BLE001
            print(f"Core restart failed: {err}", flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    main()
