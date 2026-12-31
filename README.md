# vscode-exts

[![Tests](https://github.com/cgraf78/vscode-exts/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/cgraf78/vscode-exts/actions/workflows/test.yml?query=branch%3Amain)
[![License](https://img.shields.io/badge/license-MIT-67ac09)](LICENSE)
[![Python](https://img.shields.io/badge/python-%3E%3D3.11-blue)](#requirements)
[![Platform](https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20WSL%20%7C%20Termux-lightgrey)](#requirements)

Keep VS Code extensions consistent on every machine and every VS Code Server
you use. List them once in TOML and run `vscode-exts`: it installs whatever is
missing, corrects pinned versions, and leaves every other extension alone.

Unlike Settings Sync, it needs no account and lives as a plain file in your
dotfiles. Unlike Remote-SSH's `remote.SSH.defaultExtensions`, it runs on the
remote host itself, against the VS Code Server already installed there, so a
bootstrap script or configuration manager can keep that server current. It
covers local VS Code and VS Code Insiders, VS Code Server installs, and native
Windows VS Code reached from WSL, with exact version pins and per-machine
fragments.

## Quick start

Install it into `~/.local/bin`, which must be on `PATH`. Python 3.11 or newer
is required.

```bash
curl -fsSL https://raw.githubusercontent.com/cgraf78/vscode-exts/main/install.sh | bash
```

Write `~/.config/vscode-exts/extensions.toml`:

```toml
[bundle.common]
extensions = ["ms-python.python", "rust-lang.rust-analyzer"]

[profile.vscode-local]
editor = "vscode"
channel = "stable"
scope = "local"
include = ["common"]

[profile.vscode-remote]
editor = "vscode"
channel = "stable"
scope = "remote"
include = ["common"]
```

Then run it on your desktop and on each host you reach with VS Code Remote:

```bash
vscode-exts
```

It is silent when everything succeeds and prints only warnings. A profile
whose editor is not installed on the current machine is skipped without a
message: the local profile needs the `code` CLI, and the remote profile
needs a VS Code Server that a remote session has already installed. With
neither, the run prints nothing and exits 0.

## Installation

The quick start's `curl` command keeps a durable managed checkout under
`$XDG_DATA_HOME` when that path is absolute, or under `$HOME/.local/share`
otherwise, so the launcher, private Python library, and schema remain
version-coupled. Rerun the command to update. The command needs Python 3.11
or newer as `python3`; older versions fail at startup with a `tomllib` import
error. To manage the checkout path yourself:

```bash
git clone https://github.com/cgraf78/vscode-exts.git
cd vscode-exts
./install.sh
```

`PREFIX` defaults to `$HOME/.local`; `BIN_DIR` can override its `bin` child.
The symlink resolves back to the matching checkout, keeping the CLI, Python
library, and schema version-coupled. Dependency managers can expose
`bin/vscode-exts` directly; for example, a
[shdeps](https://github.com/cgraf78/shdeps) manifest entry is:

```text
cgraf78/vscode-exts  github
```

## Configuration

Without `--manifest`, `vscode-exts` reads the standard XDG configuration:

```text
$XDG_CONFIG_HOME/vscode-exts/extensions.toml
$XDG_CONFIG_HOME/vscode-exts/extensions.d/*.toml
```

When `XDG_CONFIG_HOME` is unset or relative, the root is
`$HOME/.config/vscode-exts`. The top-level file is loaded first when present;
files directly under `extensions.d` follow in lexical order. At least one file
must exist. Supplying one or more `--manifest` arguments uses exactly those
files in argument order and bypasses default discovery, which lets a
configuration manager retain its own fragment-selection policy:

```bash
vscode-exts --manifest base.toml --manifest laptop.toml
```

Each manifest contains reusable extension bundles and concrete install
profiles:

```toml
[bundle.common]
extensions = [
  "ms-python.python",
  "rust-lang.rust-analyzer",
]

[bundle.desktop]
extensions = ["ms-vscode-remote.remote-ssh"]

[profile.vscode-local]
editor = "vscode"
channel = "stable"
scope = "local"
include = ["common", "desktop"]

[profile.vscode-remote]
editor = "vscode"
channel = "stable"
scope = "remote"
include = ["common"]
```

Fragments compose by name. Repeated bundles append extensions, and repeated
profiles append `include` entries. A profile's `editor`, `channel`, and `scope`
may be stated in any one fragment, but conflicting values are rejected. An
unpinned declaration requires only that an extension be present; append
`@VERSION` to require an exact version. Conflicting pins are rejected before
any editor is changed.

See [`examples/extensions.toml`](examples/extensions.toml) for a complete
starting point. The JSON Schema lives at
[`share/vscode-exts/schemas/extensions.schema.json`](share/vscode-exts/schemas/extensions.schema.json).

## Target discovery

Supported profile fields are:

- `editor = "vscode"`;
- `channel = "stable"` or `"insiders"`; and
- `scope = "local"` or `"remote"`.

On Linux, `vscode-exts` resolves the normal `code` or `code-insiders` command.
On macOS it also checks the standard application bundle when the CLI is absent
from `PATH`. A VS Code Remote IPC shim is never mistaken for a local desktop
install.

Remote profiles use a runnable `code-server` from the modern or legacy VS Code
Server layout, preferring the newest usable product version. Under WSL, local
profiles target native Windows VS Code through a small Windows-side command
wrapper, while remote profiles continue to target the WSL-side server. Set
`VSCODE_EXTS_WINDOWS_HOME` to the WSL-visible Windows profile directory when
Windows environment discovery is unavailable.

Local extension directories and remote server layouts are found below
`$HOME`. `--home PATH` selects a different home whose `.vscode/extensions`,
`.vscode-insiders/extensions`, `.vscode-server`, and `.vscode-server-insiders`
trees are used instead. Manifest discovery, the lock root, local `code` and
`code-insiders` command lookup, and the WSL-side Windows profile still follow
the environment.

## Reconciliation and failures

For each resolved target, `vscode-exts`:

1. takes a non-blocking lock keyed by the extension directory;
2. asks the editor for its installed extension inventory;
3. installs missing declarations and mismatched pins; and
4. leaves undeclared and already-satisfied extensions unchanged.

A VS Code Server, and VS Code on Windows, is asked for its inventory once
before, to see whether it works. When nothing is missing, the run ends there,
without the lock. Extensions that fail for the same reason share one warning.

Locks live under `$XDG_CACHE_HOME/vscode-exts/locks`, falling back to
`$HOME/.cache/vscode-exts/locks`. `VSCODE_EXTS_TIMEOUT_SECONDS` changes the
default 300-second timeout for each editor CLI invocation. A command that
reaches it is ended together with the processes it started. When no install of
a profile has succeeded for 10 minutes, that profile stops with a warning; the
next run installs what is still missing.

Malformed manifests and a missing default configuration return status 2.
Unavailable editor targets are skipped silently because profiles are portable
across machines. Gallery/network errors, lock contention, and individual
install failures are advisory: they emit warnings but do not make a
configuration update fail. This distinction lets a configuration error stop
automation while an offline laptop or temporarily broken editor remains
recoverable on the next run.

## Requirements

`vscode-exts` requires Python 3.11 or newer. It uses only the Python standard
library. The relevant VS Code CLI is optional at invocation time; profiles for
editors not installed on the current machine are skipped.

## Development

Run the complete behavior, installation, compilation, and ShellCheck suite:

```bash
test/run
```

ShellCheck is skipped when `shellcheck` is not on `PATH` or when
`VSCODE_EXTS_SKIP_SHELLCHECK=1` is set.

The suite uses temporary fake editor installations and never changes the
machine's real extensions. See [`test/README.md`](test/README.md) and
[`docs/design.md`](docs/design.md) for the test and ownership boundaries.

## License

MIT. See [`LICENSE`](LICENSE).
