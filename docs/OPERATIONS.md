# Immich updater: architecture and operations

The active implementation is `trial-rollback-v2`. This is the internal maintenance
runbook, not a claim that any particular future upgrade has succeeded. Deployment
receipts and the exact installed revision belong in the private
`DEPLOYMENT_HANDOFF.md`; public test evidence belongs in
[VERIFICATION.md](VERIFICATION.md).

## Components and boundaries

| Component | Responsibility |
|---|---|
| `immich_updater.py` | Read the installed version, select the highest eligible stable release, enforce release-age and official security gates, and coordinate one update. |
| `risk_checks.py` | Retrieve and interpret official release/security evidence. Serious unresolved applicability and failed retrieval block updating. |
| `compose_runtime.py` | Docker/Compose transport, literal-setting serialization and `UpdaterError` diagnostics; no clone or recovery dependencies. |
| `transaction.py` | Private state/config writes, three-way merge of the installed official file, the site and the new official file, PostgreSQL major plan, image pinning before downtime. |
| `trial.py` | Run the complete candidate on a database copy, isolated from photos, ports and outside networks; compare row counts and sign in. |
| `archive/` | Explicitly retired rehearsal, resource/sample policy and full-state recovery. Never imported or installed by the active updater. |
| `simple_update.py` | Validate the running stack and data identities, back up, switch while closed, restore the previous release on failure, open, and stop for the owner after that. |
| `tools/install.py` | Authenticate the exact source/package, stage dependencies and tests, validate the real host read-only, and separately activate the timer. |
| `immich-updater.timer` / `.service` | Run once daily at 09:35 in the server timezone. `Persistent=true` can catch up after downtime; `Restart=no` prevents a service restart loop. |
| `availability_monitor.py` | Independently observe the public ping endpoint and send an actionable sustained-outage notice. It neither updates nor repairs the application. |

The trial project is named `<project>-trial` and exists only during a trial; leftovers
of an interrupted one are removed before the next. The whole photo library is never
copied. The installer retains the historical `50-rehearsal-state.conf` drop-in filename
to overwrite that existing file safely; inspect effective `ExecStart` rather than
inferring behavior from its name.

## Release policy

- Patches wait three full days from their own stable release publication.
- Minor/major bases wait seven full days. Entering a new branch through a patch
  also requires the feature/major bases to have matured.
- The highest eligible stable semantic version is selected on each run. It is not
  a permanent target pin; drafts, prereleases, older and equal versions are excluded.
- Official applicable high/critical advisories, unresolved serious applicability,
  or inability to retrieve required evidence block the operation.
- Only a confirmed serious installed vulnerability and its corresponding shipped
  fix can bypass the age delay. Other gates still apply.
- Issues, release-text keywords and per-release manual approval lists are not gates.

## Installation is not an application upgrade

1. Check out the exact reviewed published commit.
2. Run `tools/install.py --app-dir <existing-app> --expected-revision <commit>` as
   root. It disables the old timer, stages a private package, runs tests and performs
   read-only runtime/DB-backup-space validation. It does not stop Immich or pull a
   target application's images.
3. Require `PREPARED_TIMER_DISABLED`. `STOP` is not readiness; preserve staging and
   its private diagnostics. Do not enable the old timer to bypass a refusal.
4. Invoke the installed `/opt/immich-updater/tools/install.py` with the same
   application path and commit plus `--activate`. It rechecks the installed private
   manifest and live preflight, then enables the existing daily timer.
5. `TIMER_ENABLED` proves enabled/active scheduling, not a successful migration.
   `Persistent=true` can start a missed update immediately, so activation can cause
   the short downtime already accepted for this deployment.

The private installed manifest is outside the source checkout. A matching revision
marker alone is insufficient: packaged bytes, source identity and application path
must also match. Documentation edits in a development checkout do not update the
installed package or authorize redeployment. The README and operations/verification
documents are also authenticated payload files: install from a clean checkout of the
exact published revision, not an edited development tree.

## Data identity and update transaction

Configured binds, named volumes and write modes must match actual container
mounts. The supported implicit-volume exception is narrow: Redis `/data`, writable
Docker volume, declared by the immutable image actually running. Capture its
existing name and materialize it as an external volume in both the candidate and
old-image checkpoint. Preserve it even if the new Redis/Valkey image does not
provide a `VOLUME` declaration. Other undeclared mounts and explicit identity drift
remain errors; backup-state storage must not overlap any captured data mount.

The implicit PostgreSQL parent volume declared by newer images is accepted only when the
real data mount is separately configured; it holds no data.

## Failure contract

| Phase in the journal | What happened | State afterwards |
|---|---|---|
| trial | Release refused, trial failed or postponed | Old release never stopped. Failed releases wait seven days in `quarantine.json`; postponed ones are retried the next day. |
| `stopping_writer`, `backing_up` | Failure before the database could change | Old containers start again. |
| `upgrading` | New release runs with every entrance closed | Database files, both configuration files and old images are restored; row counts must not be lower. The release is quarantined permanently. |
| `opening` | Uploads may already exist | No restoration. `needs_attention`, both database copies kept, further updates blocked. |
| `rolling_back` failed | Restoration itself failed | `needs_attention`, copies kept, further updates blocked. |

SIGTERM is handled as a failure and restores the old release; the service allows 45
minutes for that. Power loss leaves the journal and marker for the owner. While closed,
the application does not answer on its port, so an unfinished switch is visible to the
external observer.

`last-failed-trial.log` and `last-failed-update.log` in the state directory contain
application logs. They are private: do not send them, resolved Compose, `.env`, or DB
dumps to chat. Do not clear markers merely to get another run. To retry a quarantined
release deliberately, remove its entry from `quarantine.json`.

Free-space admission is `4 × live database size + 1 GiB`; image pulls also need space.
Dumps and `<major>.bak` clusters are not pruned. Photos/videos require a separate backup.

## Read-only checks

On the application VM:

```bash
sudo systemctl is-enabled immich-updater.timer
sudo systemctl is-active immich-updater.timer
sudo systemctl list-timers immich-updater.timer --no-pager
sudo systemctl show immich-updater.service --property=ActiveState,SubState,Result,ExecMainStatus
sudo journalctl -u immich-updater.service -n 60 --no-pager
```

Use the installed private venv with the actual application's directory:

```bash
sudo /opt/immich-updater/.venv/bin/python /opt/immich-updater/immich_updater.py --immich-dir /opt/immich --state-dir /var/lib/immich-updater/state --preflight-only
sudo /opt/immich-updater/.venv/bin/python /opt/immich-updater/immich_updater.py --immich-dir /opt/immich --server-url http://localhost:2283 --dry-run
```

`/opt/immich` is the generic example, not an assertion about the deployment's path.
Use `DEPLOYMENT_HANDOFF.md` for the real path. `--as-of` is allowed only with
`--dry-run`: a forecast uses currently published evidence and does not prove future
network availability, backup success or completion. `--prepare-only` is a deprecated
alias of read-only preflight, not a trial.

To establish the first scheduled upgrade's outcome, inspect the new run rather
than an older timer `LAST` or service result. Require a fresh completed execution /
private update receipt and the intended live version plus ping. A working public
endpoint does not prove the update ran; a failed updater does not prove an outage.

## External observer and verification evidence

The observer checks public ping once per minute. Three consecutive failures trigger
one notice; healthy and repeated-unhealthy checks are silent. Recovery silently
rearms. Failed delivery retries after a ten-minute cooldown; remote delivery is
at-least-once, not exactly-once. Sleeping/offline observer hosts or failed Telegram
transport delay notification. Deployment-specific observer service/recipient belong
in the workspace availability runbook, not public source.

A skipped release is reported once by the same observer, from the updater's own dry run
after 12:30 in the configured timezone. No synthetic fixture certifies the owner's
scheduled migration. See [verification](VERIFICATION.md).
