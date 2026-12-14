# Component installer

Installs one custom integration (`custom_components/<domain>/` of a git repository) into Home Assistant and
keeps it updated on request. The repository can be private: the app reads it with its own read-only SSH
deploy key.

## Options

- `repository`: SSH URL, e.g. `git@github.com:owner/repo.git`.
- `domain`: the integration's domain; only `custom_components/<domain>/**` is ever written.
- `branch`: the branch whose head is "latest" (default `main`).
- `known_hosts`: the pinned SSH host key line(s) of the git server (default: github.com's ed25519 key).

## How it works

1. On first start the app creates an ed25519 key pair in its private `/data`. Only the public key leaves it:
   the `deploy_public_key` attribute of `update.<domain>`. Add that key to the repository as a read-only
   deploy key.
2. The app installs its companion integration `component_installer`, announces itself through Supervisor
   discovery (the companion sets itself up from that; no ports are published), and restarts Core once.
3. `update.<domain>` shows the installed and the latest commit. `homeassistant.update_entity` checks now;
   it also checks hourly. While nothing is installed, the first check that can read the repository installs
   the branch head.
4. Install (`update.install`, optionally with `version`: a commit id; a commit that is not on the branch is a
   development install, shown as `dev-<commit>`):
   - only regular files below `custom_components/<domain>/` are taken (no symlinks, no `..`, at most 2000 files
     and 20 MiB); the tree must carry a `manifest.json` of that domain;
   - the current tree is kept as `/config/.component_installer/<domain>.prev`, the new one is renamed in with
     a `.installed_commit` marker, and Core restarts;
   - the integration must report the marker's commit as the one it imported (it exposes `INSTALLED_COMMIT`,
     read from `.installed_commit` at import) and none of its config entries may fail to set up; otherwise
     the previous tree is renamed back (the failed one is kept as `<domain>.failed`) and Core restarts again.
   - The outcome is the `last_result` attribute.

The app needs the Supervisor `homeassistant` role (to restart Core) and `/config` read-write; it does not use
the Home Assistant API.
