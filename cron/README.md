# cron / update scheduler

Generates a small `update.sh` that runs OS-package updates and schedules it
monthly. Shows a desktop notification when it is done and, if the machine
was enrolled with a licence key, reports the run (see below).

Originally lived at <https://github.com/v-i-n-a-y/crontab-updater>.

## Install

```sh
./install.sh
```

You'll be prompted y/N for each candidate update command. The selections are
rendered into `~/.local/bin/update.sh`. Output goes to `~/update.log`. If a
step fails, the rest still run and the run counts as failed.

## Schedule

On macOS a launchd agent (`com.vinay.monthly-update`) checks daily at 02:00
and at login, and runs the updates once per calendar month. A Mac that was
asleep, off or offline on the 1st catches up at the next check. Installing does
not start a run: the first is next month. To run the updates at any time:

```sh
~/.local/bin/update.sh
```

On Linux it is a cron entry, `0 2 1 * * <HOME>/.local/bin/update.sh` (an
absolute path, since cron does not expand `~`). Installing on a Mac removes the
cron entry that earlier versions added.

## macOS and App Store updates

These need an administrator, and on Apple silicon an owner's password, so an
unattended script cannot install them. Leave them to Apple's automatic updates;
`install.sh` says so if they are off.

## Reporting (optional)

`install.sh` asks for a licence key. Leave it empty and the updater sends
nothing. With a key, each update run is reported step by step, with the
command output, to the licence server of the person who issued the key. The
main `README.md` lists exactly what is sent and how to stop it.

The key is never written into `update.sh` or the crontab. Enrolment stores a
machine key and an installation id in `~/.config/vw-setup` (mode 0600); the
licence key itself is not kept.

To enrol later, or on a machine where the updater is already installed:

```sh
../report/install.sh
```

## Self-update

`install.sh` installs through `../update/vwupdate.py` (Python 3.8 or newer;
with an older Python `update.sh` is a plain file that never changes itself).
The main `README.md` says when an update happens and how to stop it.

```
~/.local/share/vw-setup/releases/<version>-<id>/   one complete installed set
~/.local/share/vw-setup/current                    link to the one in use
~/.local/bin/update.sh                             link to current/update.sh
~/.local/share/vw-setup/{vwreport,vwupdate}.py     links into current
```

Switching release replaces the `current` link in one rename, so an
interruption leaves either the old set or the new one. The chosen steps are
stored in each release as `steps.json`.

### Where releases come from

The licence server, and nowhere else. A signed `POST /v1/checkin` confirms the
licence and names the newest release of product `setup` above the installed
version. A signed `GET /v1/updates/<version>/download?target=any` returns a
link on the same server, valid for ten minutes. The server does not sign its
answers: the connection is protected by HTTPS, the release by its signature.

### Publishing a release (owner)

Once:

1. `vwsign keygen setup` (`vwsign` is built by `make install` in
   `vinaysecureserver/licence-server`). It prints the public key. Keep a copy
   of `~/.vwsign/setup/release.key` offline.
2. Put the public key in `PUBLIC_KEYS` in `update/vwupdate.py`, as
   `PUBLIC_KEYS: tuple = ("<public key>",)`, and commit.
3. On <https://admin.vinaywilliams.com/licences/>, open Products, then `setup`,
   add the same public key under release keys and save.

Do 1 and 2 before installing on any machine: a copy installed without the key
never updates itself.

Each release:

1. Raise `VERSION` in `update/vwupdate.py` (three numbers, such as `1.2.0`; the
   first release must be above `1.1.0`) and commit.
2. `python3 update/pack.py --out ~/Desktop/setup-release`
3. `vwsign sign --product setup --version <version> --channel stable
   --target any ~/Desktop/setup-release/setup-update-<version>.bundle`
4. On the admin pages, open Releases, then "Upload a release file": product
   `setup`, the same version, channel `stable`, target `any`, the signature
   line from step 3, the bundle file. Press "Verify and publish".

The channel and target must be exactly `stable` and `any`. Machines ignore
anything else.

To withdraw a release, tick Confirm and press Delete beside it on the Releases
page. This stops further downloads. It does not undo it on machines that
already have it, and it does not revoke the signature: to replace a bad
release, publish a higher version.

A release holds exactly `vwupdate.py`, `vwreport.py` and `update.sh.tmpl`.
Installed copies refuse any other set, so adding a file means a manual
`vwupdate.py install` on each machine.

## sudo and cron

On Linux the update commands need `sudo`, and cron has no tty, so they must
work without a password prompt — set that up via `/etc/sudoers.d/`.

## Files

- `install.sh`: runs the generator, installs to `~/.local/bin`, schedules it.
- `generate.py`: renders `update.sh` from the template + commands.json, and writes `steps.json`.
- `update.sh.tmpl`: the script template (`__COMMANDS__` and `__STEPS__` are the substitution points).
- `commands.json`: candidate update commands per OS.
