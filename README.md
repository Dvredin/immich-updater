# Immich Updater

A delayed automatic updater for a stock Immich Docker Compose stack. The current
`trial-rollback-v2` workflow does not try to predict what a release changes. It
**tries the complete release on a copy of the database** while the installed one
keeps running, switches only after that trial passes, and goes back by itself if the
switch fails before anyone could upload to the new release.

Internal architecture, installation/activation boundaries, read-only checks and
failure handling: [operations runbook](docs/OPERATIONS.md). Synthetic evidence and
real-host acceptance limits: [verification](docs/VERIFICATION.md).

## Automatic policy

| Gate | Behaviour |
|---|---|
| Patch | Three full days since that stable release's `published_at`. |
| Minor/major | Seven full days for the base release; both are automatic. A patch entering a new branch must also have a mature feature/major base. |
| Choice | Highest eligible stable semantic version. Each release ages independently; no RC/beta/downgrade or mutable target tag. |
| Security | Check installed and candidate against official published, non-withdrawn advisories. Applicable high/critical or unresolved serious applicability veto; retrieval fails closed. |
| Urgent fix | Only a confirmed high/critical installed vulnerability plus a shipped corresponding fix can bypass age, not other gates. |
| Release prose | No issue search, manual per-release approval or keyword veto on `Breaking Changes`. The trial decides whether the release works here. |
| Failed trial | Production is untouched. The release is retried after seven days, or a newer one is chosen earlier. |
| Failed switch | Before the new release is opened: previous database files, configuration and images return, and that release is not repeated. After it is opened: nothing is rolled back and the owner must inspect it. |

## Execution

1. **Check.** Bind the server to its local database, require the actual version to
   match the selection with a strictly newer target, verify real container mounts and
   free space. The photo library is never traversed or copied.
2. **Prepare.** Take the selected release's official Compose file whole and lay only
   this site's own values over it. New services, folders, volumes and settings arrive
   with the release; a site value identical to the previous official one follows the
   new release. Real passwords and paths are never parsed as template input. Pull and
   pin all images while the old stack keeps running.
3. **PostgreSQL major.** If the release needs a newer major, use Immich's own
   `-upgrade` image of exactly that tag, then the normal image. A downgrade or a
   missing upgrade image stops the update before any downtime.
4. **Trial.** Start the candidate on a `pg_basebackup` copy under a separate project:
   no published ports, an internal network, an empty media folder and memory limits
   that make the kernel sacrifice the trial first. Machine learning is not started.
   Require migrations, version, ping, a real login on the copy, albums, photo list and
   unchanged numbers of users, photos and albums. Remove everything afterwards.
   Too little free memory or disk postpones the trial without blaming the release.
5. **Back up.** Recheck security, stop the server, dump and verify the complete
   database, stop PostgreSQL and copy its files.
6. **Switch while closed.** Start the new release without published ports and outside
   shared networks, repeat the checks. Any failure or termination here restores the
   old files, configuration and exact old images.
7. **Open.** From this moment uploads are possible, so an old database is never put
   back. A failure keeps the actual state, both copies and a marker that blocks
   further updates until the owner inspects it.

A release is refused, not guessed, when it removes a data mount or a required service,
adds a mandatory setting without a default, or needs a locally built image.

Resolved Compose files escape literal `$` settings; files containing secrets are
private from the first open. Implicit volumes are accepted only for Redis `/data` and
for the unused PostgreSQL parent folder that newer images declare, after checking the
declaration of the image actually running. Other mount drift fails closed; no
production volume is deleted. Failures log a safe stage, operation and exit status,
never raw stderr, credentials or resolved configuration. Logs of a failed trial or
switch stay in private files on the server.

### What the checks cannot see

A release that starts and passes these checks but behaves differently, such as
dropping an old mobile client, is not detected. Machine learning, thumbnails and
original files are not part of the trial.

### Backup boundaries

The updater backs up the database, configuration and previous image identities.
**It does not back up photos/videos.** Keep a separate backup of original files: a
database dump alone cannot recover a deleted original. Admission requires
`4 × live database size + 1 GiB` free on the state filesystem. The verified dump is
kept; the file copy is removed after success or a completed rollback. Historical
dumps and old clusters left by PostgreSQL upgrades are not pruned.

Immich [does not support downgrade](https://docs.immich.app/install/upgrading/).
Recovery after the new release was opened requires compatible DB restoration and intact
originals, and must account for newer uploads. See the
[official backup instructions](https://docs.immich.app/administration/backup-and-restore/).

## Requirements

- Linux, Python 3.10+, `python3-venv`, Git, Docker 24+ and Compose supporting `up --wait`.
- The services of the installed release's official Compose file, standard media and
  PostgreSQL mappings, a regular `.env` and one Compose file. Server DB
  host/user/database/password must match the local `database` service on port5432;
  external DB/URL/file overrides are rejected.
- Supported stock CPU deployment; GPU/custom entrypoint or changed topology is not
  silently translated into another deployment.
- Root for the owner-run installer/update; private state outside all data mounts.
- About 1.8 GiB of available memory for the trial, checked immediately before it.
- Enough disk for database copies and the selected images.

## Installation

Check out an exact published commit first; use the existing application directory:

```bash
sudo python3 tools/install.py --app-dir /opt/immich --expected-revision COMMIT_SHA
```

The installer disables the old daily timer, refuses an active updater or unfinished
legacy transaction, privately stages dependencies, runs package tests, and performs
**read-only** runtime/DB-space validation. It does not stop or update Immich,
pull target images or run a trial. It preserves the previous
updater and emits `PREPARED_TIMER_DISABLED` only for an unchanged complete package.
Package bytes must match every packaged file in the requested commit, not just
`HEAD`; installed activation is bound to that private verified manifest. Symlinked
unit destinations/ancestry are rejected and unit writes are atomic. Package failures
retain private step logs. Never publish logs/config/dumps wholesale.

Activate only after that receipt:

```bash
sudo python3 /opt/immich-updater/tools/install.py --app-dir /opt/immich --expected-revision COMMIT_SHA --activate
```

Activation rechecks the installed manifest and live preflight using the private venv.
The existing single daily 09:35 timer remains in the server timezone. `Persistent=true`
may trigger a missed update **immediately**. The update service does not restart on
failure. Do not enable an old timer manually after `STOP`.

### Read-only commands

```bash
.venv/bin/python immich_updater.py --immich-dir /opt/immich --server-url http://localhost:2283 --dry-run
.venv/bin/python immich_updater.py --immich-dir /opt/immich --state-dir /var/lib/immich-updater/state --preflight-only
```

`--prepare-only` is now a deprecated alias for read-only `--preflight-only`, not a
trial. `--as-of` is permitted only for `--dry-run`. Normal invocations own an
application lock; the application-bound `.immich-updater-interrupted.json`, default
and selected-state `simple-update.json`, and legacy transaction markers block updates.
Changing `--state-dir` does not bypass a failed/interrupted update.

## Outage notifications

`availability_monitor.py` is an optional, **separate external observer**, not an
updater repair loop. It uses a public `/api/server/ping` once per minute and emits
one actionable notice after three consecutive failures. Short outages are ignored;
healthy/repeated unhealthy checks are silent, and recovery silently rearms it.
Failed delivery remains pending with a ten-minute retry cooldown. Recovery discards
obsolete unsent outage notices. A remote send accepted just before a local crash can
repeat on retry; the delivery contract is at-least-once, not exactly-once.

The monitor reuses an existing `notification_outbox.send` module through an explicit
`--sender-directory` and explicit `--chat-id`/`--topic-id`; no credentials or recipient
are embedded in this repository. Run it on a different host if VM-wide failures must
be observed. A sleeping/offline monitor host or failed Telegram path delays alerts.
The monitor reports endpoint unavailability, not a proven server/migration cause.
With `--updater-python` it also asks the updater's own dry run once a day, after the
update hour, which release was due. If the server still runs an older one, it sends one
notice per skipped release. The exact reason stays in the private journal of the server.
It never restarts or edits the application. [Verification](docs/VERIFICATION.md)
separates updater tests, synthetic migrations, notification delivery and real-host deployment.

## Verification and history

```bash
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python tools/install.py --self-test
.venv/bin/python -m compileall -q immich_updater.py simple_update.py trial.py compose_runtime.py availability_monitor.py transaction.py risk_checks.py tests tools archive
```

`compose_runtime.py` is the Compose transport, `transaction.py` prepares the candidate,
`trial.py` runs it on a copy and `simple_update.py` switches or goes back. The retired
RAM/sample rehearsal and full-state recovery live in [`archive/`](archive/README.md);
their 106 regressions run with repository-wide discovery but are not installed. No
active module imports the archive.

Developer style checks (formatter tooling is not a runtime dependency):

```bash
uvx ruff check .
uvx ruff format --check .
```

Legacy source/test files are excluded through `pyproject.toml`; do not auto-format
or remove them as though they were current runtime code.
`tests/run_simple_live.py` exercises only explicitly synthetic data for developer
acceptance; never point it at an existing deployment. Private fixtures, resolved
configuration, credentials and DB dumps are never public repository artifacts.

## License

MIT, retaining the original [LICENSE](LICENSE).
