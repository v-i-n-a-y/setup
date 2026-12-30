# setup

A one-command bootstrap for fresh Linux and macOS boxes.

I move computers (or crash them) often enough that I'd rather not redo the
same dotfiles, package installs, and shell configuration by hand each time.
`setup.sh` installs the tools I use, copies my dotfiles into `$HOME`, and
wires up pre-commit hooks if the repo is a git checkout.

## Quick start

```sh
bash <(curl -fsSL https://raw.githubusercontent.com/v-i-n-a-y/setup/main/install.sh)
```

That one command does everything: it installs git if needed, clones this repo
to `~/setup` (or updates it), and runs `setup.sh`, which installs the tools,
copies the dotfiles and then offers the extras (fish as login shell, an SSH
key, monthly OS updates, a wallpaper). From an existing checkout, `./setup.sh`
does the same.

At the start, `setup.sh` asks whether to install every dependency
automatically or confirm each one individually — pick "ask" to skip tools
you already manage some other way.

Dotfiles are *copied* into `$HOME`, not symlinked, so once it's finished
`~/setup` isn't referenced by anything on the machine and can be deleted.

Re-running is safe: package installs are idempotent (`brew bundle` and
`apt-get install` skip already-installed packages), and the from-source steps
(Neovim, uv, Rust, gh) short-circuit when the tool is already present.
Dotfile copying is idempotent too — pre-existing files that differ from the
repo's copy are moved aside to `<path>.pre-setup.<timestamp>` before being
overwritten, so nothing on disk is destroyed silently.

The extras run at the end of `setup.sh`. In "install everything" mode they
all run; in "ask" mode each is offered. They can also be run on their own:

```sh
chsh -s "$(command -v fish)"      # make fish the login shell
./scripts/ssh-bootstrap.sh        # generate an ed25519 key, copy it to clipboard
./cron/install.sh                 # schedule monthly OS-package updates
./scripts/wallpapers.sh           # clone the wallpapers repo, pick + set one
```

## What gets installed

**macOS** — Homebrew bootstraps itself, then `brew bundle install` reads
`Brewfile`:

| Tool | Purpose |
|------|---------|
| `fish` | shell |
| `neovim`, `tmux` | editor, multiplexer |
| `direnv` | per-directory env vars |
| `uv` | Python package and tool manager |
| `gh`, `pre-commit` | GitHub CLI, git hook framework |
| `rclone` | cloud storage sync |
| `gcc`, `mas` | C toolchain (mac builds), Mac App Store CLI |

Rust is installed separately via `rustup` so it's toolchain-managed rather
than pinned to a Homebrew formula version.

**Linux** (Debian / Ubuntu) — `apt-get install` for the same tools where
they exist in the standard repos. `gh` is installed from the official
GitHub apt source. Neovim is pulled from GitHub releases (apt's version is
too old). `uv` and `rust` come from their respective install scripts.
`xclip` and `wl-clipboard` are added so `ssh-bootstrap.sh` can copy
the generated public key on both X11 and Wayland sessions.

`mas` is macOS-only and has no Linux equivalent; the Brewfile is untouched on
Linux. `pre-commit`, `uv`, and `gh` are installed on both platforms (via apt /
official sources on Linux).

## Layout

```
install.sh                        # one-command install: clone + setup.sh
setup.sh                          # entry point
Brewfile                          # macOS package list
.pre-commit-config.yaml           # hooks (formatting, linting, secrets)
dotfiles/                         # dotfile groups — one dir per logical group
  nvim/.config/nvim/init.vim
  fish/.config/fish/{config.fish,conf.d/*,functions/*}
  git/.config/git/{config,ignore}
  tmux/.config/tmux/tmux.conf
scripts/
  ssh-bootstrap.sh                # ed25519 keygen + clipboard + GitHub URL
  wallpapers.sh                   # clone wallpapers repo, pick + set background
cron/                             # opt-in monthly package updates
  install.sh                      # generate update.sh, schedule it
  generate.py                     # render update.sh from template + commands.json
  update.sh.tmpl                  # script template
  commands.json                   # per-OS list of update commands
  README.md                       # setup details
report/                           # opt-in reporting of setup and update runs
  install.sh                      # install the reporter, enrol with a licence key
  vwreport.py                     # the reporter (Python standard library only)
update/                           # the monthly updater keeping itself current
  vwupdate.py                     # installs signed releases (needs a licence key)
  pack.py                         # packs a release for signing (owner only)
tests/test_auto_update.py         # python3 tests/test_auto_update.py
```

## Editing dotfiles

Files under `dotfiles/` are *copied* into `$HOME` by `setup.sh`, not
symlinked, so editing `~/.config/fish/config.fish` only changes that
machine. To change a dotfile everywhere: edit the copy under `dotfiles/` in
this repo, commit and push, then re-run `./setup.sh` (or `git pull` +
`./setup.sh`) on each box to pick it up — pre-existing files that differ are
backed up automatically, so nothing is lost.

## Pre-commit hooks

`.pre-commit-config.yaml` pulls hooks from
[`v-i-n-a-y/pre-commits`](https://github.com/v-i-n-a-y/pre-commits) v0.5.0:

- `trailing-whitespace`, `end-of-file-fixer`, `mixed-line-endings` — file hygiene
- `detect-secrets` — block AWS keys, GitHub/Slack tokens, JWTs, private keys
- `ruff-check`, `ruff-format` — Python lint and format

`setup.sh` runs `pre-commit install` automatically when this repo is a git
checkout. Manual install:

```sh
pre-commit install
pre-commit run --all-files
```

## Monthly updates (optional)

`cron/install.sh` interactively builds an `update.sh` from a list of
candidate update commands (per OS, defined in `cron/commands.json`),
installs it to `~/.local/bin`, and schedules it monthly: with launchd on
macOS, with cron on Linux. macOS and App Store updates are left to Apple's
automatic updates. See `cron/README.md` for details.

## Automatic updates of the updater (needs a licence key)

On a machine enrolled with a licence key, the monthly updater also keeps
itself current: after its own steps it asks the licence server for a newer
version of the updater and reporter, and installs it. The steps you chose are
kept. It does not change the dotfiles, the installed packages or the schedule.
Updates are served only by the licence server. The commands for publishing one
are under "Publishing a release" in `cron/README.md`.

It happens only when all of these hold, and otherwise nothing changes and the
monthly package updates carry on:

- a release public key is built into the installed copy (none is yet, so this
  is currently off everywhere);
- the licence server, asked at that moment with a signed request, says the
  licence is active;
- the version it offers is signed with the matching private key, which is kept
  off both the server and GitHub, and is newer than the installed one.

A new release runs a self-check before and after it is installed, and the
previous one is kept and restored if it fails.

```sh
python3 ~/.local/share/vw-setup/vwupdate.py status   # version, on or off, last check
python3 ~/.local/share/vw-setup/vwupdate.py off      # stop updating the updater
python3 ~/.local/share/vw-setup/vwupdate.py on
python3 ~/.local/share/vw-setup/vwupdate.py run      # check now
```

`vwreport.py forget` (below) removes the enrolment, which stops these updates
too. If you edit `update.sh` by hand it is left as it is and no longer updated.

A machine set up before this feature needs one manual step, which keeps the
steps already chosen, asks nothing and leaves the schedule alone:

```sh
git clone https://github.com/v-i-n-a-y/setup /tmp/vw-setup
python3 /tmp/vw-setup/update/vwupdate.py install
```

## Reporting runs (optional)

`setup.sh` and the monthly updater work without any account or key, and then
send nothing anywhere.

If you give a licence key, the machine reports its setup and update runs to
the licence server of the person who issued the key, so they can see that
updates ran and help when one fails, and the updater can update itself (see
above). `setup.sh` and `cron/install.sh` ask for
the key (leave it empty to skip), or take it from the environment:

```sh
VW_LICENCE_KEY=... VW_MACHINE_LABEL="kitchen laptop" ./setup.sh
```

What is sent, and nothing else:

- the name of each step, whether it succeeded, its exit code and timing;
- the output of the update commands (up to 1 MiB per run); `setup.sh` sends
  no command output;
- operating system and version, CPU architecture, number of pending updates,
  whether a restart is needed, free and total disk space;
- the machine name you typed, if any. The hostname is only used when you
  accept it as the suggested name;
- for automatic updates, a monthly licence check giving the installed version,
  operating system and architecture.

The reporter only sends. With a licence key, the licence server also hands out
new versions of the updater (see above). They are accepted only with the
author's signature, and such a version can change what the updater does.
Without that signature the server cannot run anything on the machine or change
the updater: it can say whether the licence is active, and offer or withhold
versions the author has signed. Requests are signed with a key that is created
on the machine and never leaves it. If the server cannot be reached, the run
is kept in `~/.local/state/vw-setup` and sent the next time.

```sh
python3 ~/.local/share/vw-setup/vwreport.py status   # enrolled or not
python3 ~/.local/share/vw-setup/vwreport.py forget   # stop reporting
```

The issuer can also disable a key; the machine then stops sending, the updater
stops updating itself and the package updates carry on as before.

## License

[MIT](LICENSE).
