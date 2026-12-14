"""The add-on, offline: a local git repository stands in for the SSH remote, and a fake restart plays Core
(it reads what is on disk and reports like the companion would)."""

import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

import installer
from installer import Installer, Refused, confined

DOMAIN = "demo"


def git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env,
                          text=True).stdout.strip()


def commit(repo: Path, files: dict[str, str | None], message: str = "change") -> str:
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def component(version: str, domain: str = DOMAIN) -> dict[str, str]:
    return {f"custom_components/{domain}/manifest.json": json.dumps({"domain": domain, "version": version}),
            f"custom_components/{domain}/__init__.py": f"VERSION = {version!r}\n"}


class Core:
    """A fake Core restart: it loads what is on disk and reports as the companion would."""

    def __init__(self) -> None:
        self.inst: Installer | None = None
        self.restarts = 0
        self.broken: set[str] = set()  # commits whose import fails
        self.silent = False  # Core never comes up far enough to report
        self.fail = False  # the Supervisor refuses the restart

    def __call__(self) -> None:
        self.restarts += 1
        if self.fail:
            raise RuntimeError("Supervisor said no")
        if self.silent:
            return
        marker = self.inst.live / ".installed_commit"
        commit = marker.read_text().strip() if marker.exists() else None
        if not self.inst.live.exists() or commit in self.broken:
            self.inst.receive({"domain": DOMAIN, "started": time.time(), "ok": False, "commit": None,
                               "detail": "import failed"})
        else:
            self.inst.receive({"domain": DOMAIN, "started": time.time(), "ok": True, "commit": commit,
                               "detail": "1 entries set up"})


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "remote"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    return repo


@pytest.fixture
def make(tmp_path, repo):
    companion = tmp_path / "companion"
    companion.mkdir()
    (companion / "manifest.json").write_text('{"domain": "component_installer"}')

    def make(core=None, **options) -> Installer:
        core = core or Core()
        inst = Installer({"repository": str(repo), "domain": DOMAIN, "branch": "main", "known_hosts": "h k", **options},
                         data=tmp_path / "data", config=tmp_path / "config", companion=companion, restart=core)
        core.inst = inst
        return inst

    return make


def install(inst: Installer, version=None):
    result = inst.install(version)
    inst.thread.join(10)
    return result


def live_commit(inst: Installer) -> str:
    return (inst.live / ".installed_commit").read_text().strip()


# --- extraction confinement ---------------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "custom_components/demo/../../secrets.yaml", "custom_components/demo/a/../../x", "custom_components/demo/./x",
    "custom_components/demo//x", "custom_components/demo/a\\..\\x", "custom_components/other/x",
    "secrets.yaml", "custom_components/demo",
])
def test_confined_refuses_paths_outside(path):
    with pytest.raises(Refused):
        confined(path, "custom_components/demo/")


def test_only_the_domain_tree_is_written(make, repo):
    head = commit(repo, {**component("1"), "secrets.yaml": "x", "custom_components/other/manifest.json": "{}",
                         f"custom_components/{DOMAIN}/sub/deep.py": "y = 1\n"})
    inst = make()
    install(inst)
    written = sorted(p.relative_to(inst.config).as_posix() for p in inst.config.rglob("*") if p.is_file())
    assert written == [f"custom_components/{DOMAIN}/.installed_commit", f"custom_components/{DOMAIN}/__init__.py",
                       f"custom_components/{DOMAIN}/manifest.json", f"custom_components/{DOMAIN}/sub/deep.py"]
    assert live_commit(inst) == head


def test_symlink_is_refused_and_nothing_changes(make, repo):
    commit(repo, component("1"))
    (repo / f"custom_components/{DOMAIN}/link").symlink_to("/etc/passwd")
    commit(repo, {})
    inst = make()
    with pytest.raises(Refused, match="not a regular file"):
        inst.install()
    assert not inst.live.exists() and not inst.lock.locked()


def test_domain_dir_as_symlink_is_refused(make, repo):
    commit(repo, {"real/manifest.json": json.dumps({"domain": DOMAIN})})
    (repo / "custom_components").mkdir()
    (repo / f"custom_components/{DOMAIN}").symlink_to("../real")
    commit(repo, {})
    with pytest.raises(Refused, match="is not in"):
        make().install()


def test_crafted_traversal_entry_is_refused(make, repo):
    """A tree entry named '..' cannot come from a work tree; build it with git mktree."""
    commit(repo, component("1"))
    blob = git(repo, "hash-object", "-w", "--stdin")  # empty blob
    inner = subprocess.run(["git", "-C", str(repo), "mktree"], input=f"100644 blob {blob}\tsecrets.yaml\n",
                           capture_output=True, text=True)
    if inner.returncode:
        pytest.skip("this git refuses the crafted tree")
    manifest = subprocess.run(["git", "-C", str(repo), "hash-object", "-w", "--stdin"], capture_output=True,
                              text=True, check=True, input=json.dumps({"domain": DOMAIN})).stdout.strip()
    domain = subprocess.run(["git", "-C", str(repo), "mktree"], capture_output=True, text=True,
                            input=f"040000 tree {inner.stdout.strip()}\t..\n100644 blob {manifest}\tmanifest.json\n")
    if domain.returncode:
        pytest.skip("this git refuses a '..' entry")
    components = subprocess.run(["git", "-C", str(repo), "mktree"], capture_output=True, text=True, check=True,
                                input=f"040000 tree {domain.stdout.strip()}\t{DOMAIN}\n").stdout.strip()
    top = subprocess.run(["git", "-C", str(repo), "mktree"], capture_output=True, text=True, check=True,
                         input=f"040000 tree {components}\tcustom_components\n").stdout.strip()
    evil = git(repo, "commit-tree", top, "-p", "HEAD", "-m", "evil")
    git(repo, "update-ref", "refs/heads/main", evil)
    inst = make()
    with pytest.raises(Refused, match="unsafe path"):
        inst.install()
    assert not inst.live.exists() and not list(inst.config.rglob("secrets.yaml"))


def test_size_and_count_caps(make, repo, monkeypatch):
    commit(repo, {**component("1"), f"custom_components/{DOMAIN}/big.bin": "x" * 5000})
    monkeypatch.setattr(installer, "MAX_BYTES", 4000)
    with pytest.raises(Refused, match="over the cap"):
        make().install()
    monkeypatch.setattr(installer, "MAX_BYTES", 10**6)
    monkeypatch.setattr(installer, "MAX_FILES", 2)
    with pytest.raises(Refused, match="over the cap"):
        make().install()


def test_manifest_of_another_domain_is_refused(make, repo):
    commit(repo, {f"custom_components/{DOMAIN}/manifest.json": json.dumps({"domain": "other"})})
    with pytest.raises(Refused, match="manifest domain"):
        make().install()


# --- swap, .prev and restore ---------------------------------------------------------------------------------

def test_swap_keeps_prev_and_restores_on_failed_load(make, repo):
    core = Core()
    inst = make(core)
    first = commit(repo, component("1"))
    install(inst)
    second = commit(repo, component("2"))
    install(inst)
    assert live_commit(inst) == second
    assert (inst.work / f"{DOMAIN}.prev/.installed_commit").read_text().strip() == first
    third = commit(repo, component("3"))
    core.broken.add(third)
    install(inst)
    assert live_commit(inst) == second  # restored
    assert (inst.work / f"{DOMAIN}.failed/.installed_commit").read_text().strip() == third
    result = inst.status()["last_result"]
    assert result["result"] == "restored" and result["commit"] == third and result["previous"] == second
    assert "did not load" in result["detail"]
    assert core.restarts == 4  # one per install, plus one after the restore
    assert not list((inst.config / "custom_components").glob(f"{DOMAIN}.*"))  # nothing beside the live tree


def test_restore_on_load_timeout(make, repo, monkeypatch):
    monkeypatch.setattr(installer, "LOAD_TIMEOUT", 0.3)
    core = Core()
    inst = make(core)
    first = commit(repo, component("1"))
    install(inst)
    commit(repo, component("2"))
    core.silent = True
    install(inst)
    assert live_commit(inst) == first
    result = inst.status()["last_result"]
    assert result["result"] == "restored" and "no load report" in result["detail"]


OLD_CORE = time.time() - 3600  # when the Core running before the restart imported the companion


def test_reports_of_the_old_core_never_count(make, repo, monkeypatch):
    """Astra 84 B1: an old-Core failure during the restart, then the new Core's success, verifies the install."""
    core = Core()
    inst = make(core)
    commit(repo, component("1"))
    install(inst)
    second = commit(repo, component("2"))

    def restart():
        inst.receive({"domain": DOMAIN, "started": OLD_CORE, "ok": False, "commit": None})  # a reload, failing
        inst.receive({"domain": DOMAIN, "ok": True, "commit": second})  # no start time: ignored
        threading.Timer(0.2, lambda: inst.receive({"domain": DOMAIN, "started": time.time(), "ok": True,
                                                   "commit": second})).start()

    inst.restart = restart
    install(inst)
    assert live_commit(inst) == second and inst.status()["last_result"]["result"] == "installed"


def test_old_process_first_importing_the_companion_after_the_restart_request(make, repo, monkeypatch):
    """Astra 85: the old Core loads the companion only after `since`; its report carries its process start,
    which is before `since`, so it is ignored and the new process's report decides."""
    core = Core()
    inst = make(core)
    commit(repo, component("1"))
    install(inst)
    second = commit(repo, component("2"))

    def restart():
        assert inst.since > OLD_CORE
        inst.receive({"domain": DOMAIN, "started": OLD_CORE, "ok": False, "commit": None})  # late first import
        threading.Timer(0.2, lambda: inst.receive({"domain": DOMAIN, "started": time.time(), "ok": True,
                                                   "commit": second})).start()

    inst.restart = restart
    install(inst)
    assert inst.status()["last_result"]["result"] == "installed"


def test_same_commit_reinstall_needs_the_new_core(make, repo, monkeypatch):
    monkeypatch.setattr(installer, "LOAD_TIMEOUT", 0.3)
    core = Core()
    inst = make(core)
    head = commit(repo, component("1"))
    install(inst)
    inst.restart = lambda: inst.receive({"domain": DOMAIN, "started": OLD_CORE, "ok": True, "commit": head})
    install(inst, head)
    assert inst.status()["last_result"]["result"] == "restored"
    assert "no load report from the restarted Core" in inst.status()["last_result"]["detail"]


def test_the_first_report_of_the_new_core_is_kept(make, repo):
    core = Core()
    inst = make(core)
    first = commit(repo, component("1"))
    install(inst)
    second = commit(repo, component("2"))

    def restart():
        inst.receive({"domain": DOMAIN, "started": time.time(), "ok": False, "commit": None, "detail": "boom"})
        inst.receive({"domain": DOMAIN, "started": time.time(), "ok": True, "commit": second})

    inst.restart = restart
    install(inst)
    assert live_commit(inst) == first and "boom" in inst.status()["last_result"]["detail"]


def test_restart_refused_restores(make, repo):
    core = Core()
    inst = make(core)
    first = commit(repo, component("1"))
    install(inst)
    commit(repo, component("2"))
    core.fail = True
    install(inst)
    assert live_commit(inst) == first
    assert "Core restart failed" in inst.status()["last_result"]["detail"]


def test_failed_first_install_removes_the_tree(make, repo):
    core = Core()
    inst = make(core)
    head = commit(repo, component("1"))
    core.broken.add(head)
    install(inst)
    assert not inst.live.exists() and inst.status()["last_result"]["result"] == "removed"
    assert inst.status()["installed"] is None


def test_one_install_at_a_time(make, repo):
    commit(repo, component("1"))
    inst = make()
    inst.lock.acquire()
    with pytest.raises(Refused, match="running"):
        inst.install()


# --- dev vs main ----------------------------------------------------------------------------------------------

def test_dev_install_of_a_commit_off_the_branch(make, repo):
    inst = make()
    old = commit(repo, component("1"))
    head = commit(repo, component("2"))
    git(repo, "checkout", "-q", "-b", "feature", old)
    feature = commit(repo, component("3f"))
    git(repo, "checkout", "-q", "main")
    assert install(inst, feature) == (feature, True)
    status = inst.status()
    assert status["installed"] == feature and status["dev"] is True and status["latest"] == head
    assert install(inst, old[:10]) == (old, False)  # an older branch commit is a rollback, not a dev install
    assert inst.status()["dev"] is False
    assert install(inst, "latest") == (head, False)
    with pytest.raises(Refused, match="version must be"):
        inst.install("main~1")
    with pytest.raises(Refused, match="unknown commit"):
        inst.install("abcdef1")


def test_dev_flag_survives_a_failed_install(make, repo):
    core = Core()
    inst = make(core)
    commit(repo, component("1"))
    git(repo, "checkout", "-q", "-b", "feature")
    feature = commit(repo, component("2f"))
    git(repo, "checkout", "-q", "main")
    install(inst, feature)
    bad = commit(repo, component("3"))
    core.broken.add(bad)
    install(inst)
    assert inst.status()["installed"] == feature and inst.status()["dev"] is True


# --- first start ---------------------------------------------------------------------------------------------

def test_first_start_installs_the_head_once(make, repo):
    head = commit(repo, component("1"))
    inst = make()
    assert inst.first_install()
    inst.thread.join(10)
    assert live_commit(inst) == head
    commit(repo, component("2"))
    assert not inst.first_install()  # later heads install only on request


def test_first_start_leaves_an_existing_tree_alone(make, repo):
    commit(repo, component("1"))
    inst = make()
    inst.live.mkdir(parents=True)
    assert not inst.first_install()
    assert inst.status()["installed"] == "unmanaged"


def test_first_start_waits_for_a_readable_repository(make, tmp_path):
    inst = make(repository=str(tmp_path / "missing"))
    assert not inst.first_install()  # e.g. the deploy key is not registered yet
    assert inst.status()["check_error"].startswith("git fetch")
    assert inst.status()["public_key"].startswith("ssh-ed25519 ")


# --- setup, companion ----------------------------------------------------------------------------------------

def test_setup_creates_key_token_and_pins_the_host_key(make, tmp_path):
    inst = make()
    assert (tmp_path / "data/deploy_key").stat().st_mode & 0o077 == 0
    assert (tmp_path / "data/token").stat().st_mode & 0o077 == 0 and len(inst.token) >= 40
    assert (tmp_path / "data/known_hosts").read_text() == "h k\n"
    assert make().token == inst.token  # stable across restarts


@pytest.mark.parametrize("options", [{"domain": "Bad"}, {"domain": "component_installer"}, {"branch": "-x"},
                                     {"branch": "a/../b"}, {"repository": "--upload-pack=x"}])
def test_bad_options_are_refused(make, options):
    with pytest.raises(Refused):
        make(**options)


def test_companion_is_installed_and_refreshed(make, tmp_path):
    inst = make()
    live = inst.config / "custom_components/component_installer"
    assert inst.ensure_companion() and (live / "manifest.json").exists()
    assert inst.ensure_companion()  # unchanged, but Core has not restarted since: still needs a restart (1.0.0 bug)
    inst.companion_restarted()
    assert not inst.ensure_companion()  # unchanged and restarted
    (tmp_path / "companion/update.py").write_text("# new\n")
    assert inst.ensure_companion() and (live / "update.py").exists()
    inst.companion_restarted()
    assert not inst.ensure_companion()


# --- HTTP API ------------------------------------------------------------------------------------------------

def test_http_api_requires_the_token(make, repo, socket_enabled):
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    head = commit(repo, component("1"))
    inst = make()
    inst.state["first_install_done"] = True  # keep /check from installing
    server = ThreadingHTTPServer(("127.0.0.1", 0), installer.handler(inst))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def call(path, body=None, token=inst.token):
        request = urllib.request.Request(base + path, method="POST" if body is not None else "GET",
                                         data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as err:
            return err.code, json.load(err)

    try:
        assert call("/status", token="wrong")[0] == 401
        assert call("/install", {}, token="wrong")[0] == 401 and not inst.live.exists()
        import http.client
        raw = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        raw.putrequest("POST", "/install")
        raw.putheader("Authorization", f"Bearer {inst.token}")
        raw.putheader("Content-Length", "-1")
        raw.endheaders()
        assert raw.getresponse().status == 400 and not inst.lock.locked()
        code, body = call("/check", {})
        assert code == 200 and body["latest"] == head and body["installed"] is None
        code, body = call("/install", {"version": "nope"})
        assert code == 409 and "version must be" in body["error"]
        code, body = call("/install", {})
        assert code == 202 and body == {"commit": head, "dev": False}
        inst.thread.join(10)
        assert call("/status")[1]["installed"] == head
    finally:
        server.shutdown()


def test_check_now_reports_a_failed_fetch_in_the_status(make, tmp_path):
    inst = make(repository=str(tmp_path / "missing"))
    status = inst.check_now()  # never raises: the key must show before it is registered
    assert status["check_error"].startswith("git fetch") and status["public_key"].startswith("ssh-ed25519 ")
    assert status["installed"] is None and status["dev"] is False and not inst.lock.locked()


def test_check_now_runs_the_first_install_once_the_repository_is_readable(make, repo):
    core = Core()
    inst = make(core)
    head = commit(repo, component("1"))
    core.broken.add(head)
    inst.check_now()
    inst.thread.join(10)
    assert inst.status()["last_result"]["result"] == "removed"
    restarts = core.restarts
    inst.check_now()  # a broken first head is not retried by itself: no hourly restart loop
    assert core.restarts == restarts and not inst.lock.locked()


def test_a_load_report_without_a_commit_is_a_failure(make, repo):
    """An integration that does not expose INSTALLED_COMMIT can never prove the load: restored."""
    core = Core()
    inst = make(core)
    first = commit(repo, component("1"))
    install(inst)
    commit(repo, component("2"))
    inst.restart = lambda: inst.receive({"domain": DOMAIN, "started": time.time(), "ok": True, "commit": None})
    install(inst)
    assert live_commit(inst) == first and inst.status()["last_result"]["result"] == "restored"


def test_git_timeouts_are_refusals(make, repo, monkeypatch):
    commit(repo, component("1"))
    inst = make()

    def hang(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 300)

    monkeypatch.setattr(installer.subprocess, "run", hang)
    assert not inst.first_install()
    assert "timed out" in inst.check_now()["check_error"] and not inst.lock.locked()


def test_a_failed_state_save_still_releases_the_lock(make, repo, monkeypatch):
    commit(repo, component("1"))
    inst = make()
    real = inst.save

    def save():
        if "last_result" in inst.state:
            raise OSError("disk full")
        real()

    monkeypatch.setattr(inst, "save", save)
    install(inst)
    assert not inst.lock.locked()


def test_version_must_be_a_string(make, repo):
    commit(repo, component("1"))
    inst = make()
    with pytest.raises(Refused, match="string"):
        inst.install(["x"])
    assert not inst.lock.locked()
