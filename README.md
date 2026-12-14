# Component installer (Home Assistant app)

A Home Assistant app that installs one custom integration from a (possibly private) git repository over SSH
with a read-only deploy key, restarts Core, verifies that Core loaded exactly that commit, and rolls back to
the previous tree if it did not. See [component_installer/DOCS.md](component_installer/DOCS.md).

- `component_installer/`: the app (`installer.py`) and its companion integration.
- `tests/`: offline tests (`pytest`).
- The app shows its public deploy key as the `deploy_public_key` attribute of the update entity; register it as a
  read-only deploy key of the source repository.
