"""Start the prepared release on a copy of the database before touching production.

The installed application keeps running. The trial has no published ports, no route
outside its own network and no access to photos: it gets an empty media directory.
Machine learning is not started. Everything is removed afterwards.
"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import time
import uuid
from pathlib import Path

from compose_runtime import Compose, UpdaterError, compose_bytes, run
from risk_checks import log

MIB = 1024 * 1024
MEMORY_REQUIRED = 1792 * MIB
MEMORY_LIMITS = {"immich-server": "1536m", "database": "1024m", "redis": "128m"}
# Rows the owner would miss. Derived data (faces, jobs, caches) may legitimately change.
TABLES = ("user", "asset", "album", "album_asset")


class TrialFailed(UpdaterError):
    """The release did not work on a copy of the data; production was not touched."""

    def __init__(self, reason):
        super().__init__("Trial failed: " + reason)
        self.reason = reason


class Deferred(UpdaterError):
    """Not enough room for a safe trial now; the release itself is not blamed."""

    def __init__(self, reason):
        super().__init__("Trial deferred: " + reason)
        self.reason = reason


def database_mount(config):
    """The mount that holds PostgreSQL data, whatever path the release uses."""
    found = [
        m
        for m in config["services"]["database"].get("volumes") or []
        if str(m.get("target", "")).startswith("/var/lib/postgresql")
    ]
    if len(found) != 1:
        raise UpdaterError("Exactly one PostgreSQL data mount is required.")
    return found[0]


def host_path(config, mount):
    if mount.get("type") == "bind":
        return Path(mount["source"]).resolve()
    if mount.get("type") == "volume":
        name = config["volumes"][mount["source"]]["name"]
        item = json.loads(run(["docker", "volume", "inspect", name], timeout=30))[0]
        return Path(item["Mountpoint"]).resolve()
    raise UpdaterError("Unsupported data mount type.")


def row_counts(stack, user, database):
    names = stack.sql(
        "SELECT table_name FROM information_schema.tables WHERE table_schema='public';",
        database,
        user,
    ).splitlines()
    return {
        name: int(stack.sql(f'SELECT count(*) FROM public."{name}";', database, user))
        for name in TABLES
        if name in names
    }


def containers(stack):
    ids = stack.call("ps", "-aq").decode().split()
    if not ids:
        return {}
    items = json.loads(run(["docker", "inspect", *ids], timeout=30))
    return {
        (i.get("Config", {}).get("Labels") or {}).get("com.docker.compose.service"): i
        for i in items
    }


def crashed(stack, names):
    """A container that exited or keeps restarting will not become ready by waiting."""
    found = containers(stack)
    for name in names:
        item = found.get(name)
        if item is None:
            return True
        status = item.get("State", {}).get("Status")
        if status in {"exited", "dead"} or item.get("RestartCount", 0) >= 3:
            return True
    return False


def wait_database(stack, user, database, major, *, timeout=1800):
    """Ready means the final server of the expected major answers, not a helper one."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            number = stack.sql("SHOW server_version_num;", database, user)
            if int(number) // 10000 == major:
                return
        except (UpdaterError, ValueError, subprocess.TimeoutExpired):
            pass
        if crashed(stack, ["database"]):
            break
        time.sleep(2)
    raise TrialFailed("database_did_not_start")


def wait_server(stack, selected, *, timeout=1800):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            ping = stack.api("/api/server/ping")
            data = stack.api("/api/server/version").get("data") or {}
            found = "v" + ".".join(
                str(data.get(k)) for k in ("major", "minor", "patch")
            )
            if (ping.get("data") or {}).get("res") == "pong" and found == selected:
                return
        except (UpdaterError, ValueError, subprocess.TimeoutExpired):
            pass
        if crashed(stack, ["database", "immich-server"]):
            break
        time.sleep(2)
    raise TrialFailed("server_did_not_start")


def upgrade_database(directory, config, plan, user, database):
    """Move the cluster with the official upgrade image, then leave the normal one."""
    step = copy.deepcopy(config)
    step["services"]["database"]["image"] = plan["upgrade_image"]
    step["services"]["database"]["restart"] = "no"
    path = directory / "database-upgrade.json"
    write_private(path, compose_bytes(step))
    stack = Compose(path, config["name"])
    stack.call("up", "-d", "--no-deps", "database", timeout=300)
    wait_database(stack, user, database, plan["to"])
    stack.call("stop", "--timeout", "120", "database", timeout=180)
    log(
        "stage", stage="database_major_upgraded", **{k: plan[k] for k in ("from", "to")}
    )


def write_private(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(data)


def available_memory():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    return 0


def copy_database(source, site, user, directory):
    """Consistent physical copy of the running cluster, in the same relative place."""
    mount = database_mount(site)
    real = host_path(site, mount)
    if shutil.disk_usage(directory).free < 3 * cluster_size(real) + 1024 * MIB:
        raise Deferred("disk_space")
    location = source.sql("SHOW data_directory;")
    relative = os.path.relpath(location, mount["target"])
    if relative.startswith(".."):
        raise UpdaterError("PostgreSQL data directory is outside its mount.")
    archive = directory / "database.tar"
    fd = os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as out:
        source.call(
            *("exec", "-T", "database", "pg_basebackup", "-U", user),
            *("-D", "-", "-Ft", "-X", "fetch", "-c", "fast"),
            stdout=out,
            timeout=1800,
        )
    target = directory / "database"
    cluster = target / relative
    cluster.mkdir(mode=0o700, parents=True)
    owner = (real / relative).stat()
    for path in {target, cluster, *[p for p in cluster.parents if target in p.parents]}:
        os.chown(path, owner.st_uid, owner.st_gid)
        path.chmod(0o700)
    run(
        ["tar", "--numeric-owner", "-xpf", str(archive), "-C", str(cluster)],
        timeout=1800,
    )
    archive.unlink()
    return target


def cluster_size(path):
    """PostgreSQL files only; backups left inside by earlier major upgrades excluded."""
    total = 0
    for base, folders, files in os.walk(path):
        if Path(base) == path:
            folders[:] = [f for f in folders if not re.fullmatch(r"\d+\.bak", f)]
        for name in files:
            try:
                total += os.lstat(os.path.join(base, name)).st_size
            except FileNotFoundError:
                pass  # PostgreSQL removes files while running
    return total


def service_owner(service):
    """Numeric `user:` of a service. Folders made for it must be writable by it."""
    user, _, group = str(service.get("user") or "0").partition(":")
    if not user.isdigit() or not (group or "0").isdigit():
        return (0, 0)
    return (int(user), int(group or 0))


def make_directory(path, owner, mode=0o755):
    """Explicit owner and mode: the service runs with a restrictive umask."""
    path.mkdir()
    os.chown(path, *owner)
    path.chmod(mode)


def trial_config(candidate, site, directory, database):
    """The same release and settings, cut off from production, network and photos."""
    result = copy.deepcopy(candidate)
    result["name"] = site["name"] + "-trial"
    result["networks"] = {"default": {"internal": True}}
    result["volumes"] = {}
    result["services"].pop("immich-machine-learning", None)
    database_source = database_mount(candidate).get("source")
    media = directory / "media"
    for name, service in result["services"].items():
        for field in ("container_name", "ports", "labels", "extra_hosts", "logging"):
            service.pop(field, None)
        service["networks"] = {"default": None}
        service["restart"] = "no"
        service["oom_score_adj"] = (
            800  # the kernel must prefer the trial, never production
        )
        service["mem_limit"] = MEMORY_LIMITS.get(name, "512m")
        service.pop("memswap_limit", None)
        depends = service.get("depends_on")
        if isinstance(depends, dict):
            depends.pop("immich-machine-learning", None)
        elif depends:
            service["depends_on"] = [
                d for d in depends if d != "immich-machine-learning"
            ]
        mounts = []
        for number, mount in enumerate(service.get("volumes") or []):
            mount = copy.deepcopy(mount)
            if mount.get("target") == "/etc/localtime":
                mounts.append(mount)
                continue
            if name == "database" and mount.get("source") == database_source:
                source = database
            elif name == "immich-server" and has_markers(candidate, mount):
                source = media
                if not media.exists():
                    copy_markers(host_path(candidate, mount), media)
            else:
                source = directory / f"empty-{name}-{number}"
                make_directory(source, service_owner(service))
            mounts.append(
                {"type": "bind", "source": str(source), "target": mount["target"]}
            )
        if mounts:
            service["volumes"] = mounts
    return result


def has_markers(config, mount):
    if mount.get("type") == "bind" and not Path(mount["source"]).is_dir():
        return False
    try:
        path = host_path(config, mount)
    except UpdaterError:
        return False  # a volume the release adds; it does not exist yet
    return any((p / ".immich").is_file() for p in path.iterdir() if p.is_dir())


def copy_markers(source, target):
    """Immich refuses to start without its own marker files; no photo is copied.

    Owners and modes are kept, so the trial also notices a permission problem.
    """

    def like(original, path):
        meta = original.stat()
        os.chown(path, meta.st_uid, meta.st_gid)
        path.chmod(stat.S_IMODE(meta.st_mode))

    target.mkdir()
    like(source, target)
    for folder in source.iterdir():
        marker = folder / ".immich"
        if folder.is_dir() and marker.is_file():
            copied = target / folder.name
            copied.mkdir()
            shutil.copyfile(marker, copied / ".immich")
            like(marker, copied / ".immich")
            like(folder, copied)


def temporary_login(stack, user, database):
    """Give the copy's administrator a random password so a real login can be tried."""
    email = stack.sql(
        'SELECT email FROM public."user" WHERE "isAdmin" AND "deletedAt" IS NULL'
        ' ORDER BY "createdAt" LIMIT 1;',
        database,
        user,
    )
    if not email:
        return None
    password = secrets.token_hex(24)
    quoted = "'" + email.replace("'", "''") + "'"
    stack.sql(
        "CREATE SCHEMA immich_updater_trial;"
        "CREATE EXTENSION pgcrypto SCHEMA immich_updater_trial;"
        'UPDATE public."user" SET password=immich_updater_trial.crypt('
        f"'{password}',immich_updater_trial.gen_salt('bf',10)) WHERE email={quoted};"
        "DROP EXTENSION pgcrypto; DROP SCHEMA immich_updater_trial;"
        "UPDATE public.system_metadata SET value=jsonb_set(value,"
        "'{passwordLogin}','{\"enabled\":true}') WHERE key='system-config'"
        " AND value ? 'passwordLogin';",
        database,
        user,
    )
    return {"email": email, "password": password}


def exercise(stack, login):
    """What the owner does first: sign in, open albums, look at the photo list."""
    if login is None:
        return
    answer = stack.api("/api/auth/login", method="POST", body=login)
    token = (answer.get("data") or {}).get("accessToken")
    if answer.get("status") != 201 or not token:
        raise TrialFailed("login")
    headers = {"Authorization": "Bearer " + token}
    albums = stack.api("/api/albums", headers=headers)
    if albums.get("status") != 200:
        raise TrialFailed("albums")
    photos = stack.api(
        "/api/search/metadata", method="POST", body={"size": 1}, headers=headers
    )
    if photos.get("status") != 200:
        raise TrialFailed("photo_list")


def run_trial(source_path, site, candidate_path, plan, selected, state_dir):
    from simple_update import db_identity
    from transaction import private_root

    if available_memory() < MEMORY_REQUIRED:
        raise Deferred("memory")
    root = private_root(state_dir)
    # Leftovers of an interrupted trial carry only this private project name.
    remove(site["name"] + "-trial")
    for stale in root.glob("trial-*"):
        shutil.rmtree(stale)
    directory = root / ("trial-" + uuid.uuid4().hex)
    directory.mkdir(mode=0o700)
    source = Compose(source_path)
    candidate = json.loads(Path(candidate_path).read_text())
    user, database = db_identity(site)
    stack = None
    try:
        before = row_counts(source, user, database)
        data = copy_database(source, site, user, directory)
        after = row_counts(source, user, database)
        config = trial_config(candidate, site, directory, data)
        path = directory / "trial.json"
        write_private(path, compose_bytes(config))
        stack = Compose(path, config["name"])
        try:
            if plan["upgrade_image"]:
                upgrade_database(directory, config, plan, user, database)
            stack.call("up", "-d", "--no-deps", "database", timeout=300)
            wait_database(stack, user, database, plan["to"])
            login = temporary_login(stack, user, database)
            stack.call("up", "-d", timeout=600)
            wait_server(stack, selected)
            exercise(stack, login)
            found = row_counts(stack, user, database)
        except TrialFailed:
            raise
        except (UpdaterError, subprocess.TimeoutExpired) as exc:
            failure = TrialFailed("command")
            failure.diagnostic = getattr(exc, "diagnostic", {})
            raise failure from exc
        for name in before:
            low, high = sorted((before[name], after[name]))
            if not low <= found.get(name, -1) <= high:
                raise TrialFailed("row_count_" + name)
        log("trial", target=selected, result="passed", rows=found, database=plan)
        return found
    except TrialFailed:
        if stack is not None:
            save_logs(stack, root / "last-failed-trial.log")
        raise
    finally:
        remove(site["name"] + "-trial")
        shutil.rmtree(directory)


def remove(project):
    """Only ever called with the trial's own project name, never the application's."""
    run(
        ["docker", "compose", "-p", project, "down"]
        + ["--volumes", "--remove-orphans", "--timeout", "20"],
        timeout=180,
    )


def save_logs(stack, path):
    """Private file on the server; application logs are never printed."""
    try:
        text = stack.call("logs", "--no-color", "--tail", "300", timeout=60)
        write_private(path, text)
    except (UpdaterError, subprocess.TimeoutExpired, OSError):
        pass
