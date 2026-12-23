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

## sudo and cron

On Linux the update commands need `sudo`, and cron has no tty, so they must
work without a password prompt — set that up via `/etc/sudoers.d/`.

## Files

- `install.sh` — runs the generator, installs to `~/.local/bin`, schedules it.
- `generate.py` — renders `update.sh` from the template + commands.json.
- `update.sh.tmpl` — the script template (`__COMMANDS__` and `__STEPS__` are the substitution points).
- `commands.json` — candidate update commands per OS.
