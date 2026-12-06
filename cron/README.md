# cron / update scheduler

Generates a small `update.sh` that runs OS-package updates and schedules it
via cron. Shows a desktop notification when it is done and, if the machine
was enrolled with a licence key, reports the run (see below).

Originally lived at <https://github.com/v-i-n-a-y/crontab-updater>.

## Install

```sh
./install.sh
```

You'll be prompted y/N for each candidate update command. The selections are
rendered into `~/.local/bin/update.sh` and a monthly cron entry is added
(`0 2 1 * * <HOME>/.local/bin/update.sh` — stored as an absolute path, since
cron does not expand `~`). Output goes to `~/update.log`.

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

cron has no tty, so any command that needs `sudo` must work without a
password prompt — set that up via `/etc/sudoers.d/`.

## Files

- `install.sh` — runs the generator, installs to `~/.local/bin`, schedules cron.
- `generate.py` — renders `update.sh` from the template + commands.json.
- `update.sh.tmpl` — the script template (`__COMMANDS__` and `__STEPS__` are the substitution points).
- `commands.json` — candidate update commands per OS.
