"""Switch one stack to a release that already passed its trial, or put the old one back.

The new release first runs with its ports closed. Until they open nobody can have
uploaded anything, so a failure restores the previous database files and images.
After they open the old database is never restored over possible new uploads.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import signal
import stat
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Any

from compose_runtime import Compose, UpdaterError, run, compose_bytes
from transaction import (
    atomic_bytes,
    private_root,
    require_data_preserved,
    running_pinned,
    state_save,
)
from risk_checks import log, version
import trial

PROFILE = "trial-rollback-v2"
JOURNAL = "simple-update.json"
APPLICATION_MARKER = ".immich-updater-interrupted.json"
MIB = 1024 * 1024


class NeedsAttention(UpdaterError):
    pass


class RolledBack(UpdaterError):
    """The switch failed and the previous release is running again."""


def failure_details(error, stage="unknown"):
    """Stable safe fields only: no exception bodies, resolved config, argv or stderr."""
    result: dict[str, Any] = {
        "stage": stage,
        "error_code": "validation_failed"
        if isinstance(error, UpdaterError)
        else "unexpected_error",
    }
    data = getattr(error, "diagnostic", {})
    if isinstance(data, dict) and data.get("error_code") == "command_failed":
        result["error_code"] = "command_failed"
        allowed = {
            "image_pull",
            "image_inspect",
            "volume_inspect",
            "container_inspect",
            "other",
            "compose_config",
            "compose_ps",
            "compose_stop",
            "compose_up",
            "compose_exec",
            "compose_create",
            "compose_down",
            "database_dump",
            "database_archive_check",
            "database_copy",
            "compose_rm",
        }
        if data.get("operation") in allowed:
            result["operation"] = data["operation"]
        if type(data.get("exit_status")) is int:
            result["exit_status"] = data["exit_status"]
        allowed_hints = {
            "invalid_interpolation",
            "undefined_volume",
            "disk_full",
            "registry_denied",
            "connection",
            "permission",
            "manifest",
        }
        result["hints"] = [v for v in data.get("hints", []) if v in allowed_hints]
    for frame in reversed(traceback.extract_tb(error.__traceback__)):
        if Path(frame.filename).name in {
            "immich_updater.py",
            "simple_update.py",
            "transaction.py",
            "trial.py",
        }:
            result["source"] = {
                "module": Path(frame.filename).name,
                "line": frame.lineno,
                "function": frame.name,
            }
            break
    reason = getattr(error, "reason", None)
    if isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,60}", reason):
        result["reason_code"] = reason
    boundary = getattr(error, "mutation_started", None)
    if type(boundary) is bool:
        result["mutation_started"] = boundary
    return result


def verify_mounts(config, name, item):
    expected = {}
    for mount in config["services"][name].get("volumes", []):
        kind = mount.get("type")
        target = mount.get("target")
        if kind == "bind":
            identity = str(Path(mount["source"]).resolve())
        elif kind == "volume":
            identity = config.get("volumes", {}).get(mount["source"], {}).get("name")
            if not identity:
                raise UpdaterError("Declared named volume identity is unresolved.")
        else:
            raise UpdaterError("Unsupported runtime data mount type.")
        if not target or target in expected:
            raise UpdaterError("Ambiguous declared data mount.")
        expected[target] = (kind, identity, not mount.get("read_only", False))
    actual = {}
    for mount in item.get("Mounts", []):
        kind = mount.get("Type")
        target = mount.get("Destination")
        if kind == "bind":
            identity = str(Path(mount["Source"]).resolve())
        elif kind == "volume":
            identity = mount.get("Name")
        else:
            raise UpdaterError("Unsupported actual data mount type.")
        if not target or target in actual:
            raise UpdaterError("Ambiguous actual data mount.")
        actual[target] = (kind, identity, mount.get("RW"))
    if any(actual.get(target) != value for target, value in expected.items()):
        raise UpdaterError(
            "Actual runtime data mounts differ from configuration; source unchanged."
        )
    extra = sorted(set(actual) - set(expected))
    if not extra:
        return config
    # Images may declare VOLUMEs Compose does not mention. Docker creates them
    # anonymously; prove that origin, then pin the existing one by name.
    image = item.get("Image", "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise UpdaterError("Implicit volume lacks supported runtime provenance.")
    metadata = json.loads(run(["docker", "image", "inspect", image], timeout=30))
    volumes = (
        (metadata[0].get("Config", {}).get("Volumes") or {})
        if len(metadata) == 1
        else {}
    )
    result = copy.deepcopy(config)
    for target in extra:
        kind, identity, writable = actual[target]
        if (
            kind != "volume"
            or writable is not True
            or not isinstance(identity, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", identity)
            or not isinstance(volumes, dict)
            or target not in volumes
        ):
            raise UpdaterError("Undeclared mount is not declared by its running image.")
        if name == "database" and any(
            Path(target) in Path(known).parents for known in expected
        ):
            # PostgreSQL 18+ images declare the parent of the mounted data folder.
            # It holds no cluster: the data folder itself is mounted inside it.
            continue
        if name in ("database", "immich-server"):
            raise UpdaterError("Application data is in an unnamed volume.")
        logical = "immich-updater-" + name + target.replace("/", "-")
        if logical in config.get("volumes", {}):
            raise UpdaterError(
                "Reserved volume declaration conflicts with existing configuration."
            )
        result.setdefault("volumes", {})[logical] = {"name": identity, "external": True}
        result["services"][name].setdefault("volumes", []).append(
            {"type": "volume", "source": logical, "target": target}
        )
    return result


def runtime_config(stack):
    """Read-only mount capture; never expose or replace a running data volume."""
    config = stack.config()
    ids = stack.call("ps", "-aq").decode().split()
    if not ids:
        raise UpdaterError("No application containers for mount capture.")
    found = set()
    for item in json.loads(run(["docker", "inspect", *ids], timeout=30)):
        labels = item.get("Config", {}).get("Labels") or {}
        name = labels.get("com.docker.compose.service")
        if (
            labels.get("com.docker.compose.project") != config.get("name")
            or name not in config["services"]
            or name in found
        ):
            raise UpdaterError("Application mount capture identity is ambiguous.")
        config = verify_mounts(config, name, item)
        found.add(name)
    if found != set(config["services"]):
        raise UpdaterError("Incomplete application mount capture.")
    return config


def location(config, state_dir):
    """Contain only our private metadata, never a source/external data directory."""
    state = Path(state_dir).absolute()
    if state != state.resolve():
        raise UpdaterError("Private state path must not traverse symlinks.")
    for service in config["services"].values():
        for mount in service.get("volumes", []):
            if mount.get("target") == "/etc/localtime":
                continue
            if mount.get("type") == "bind":
                source = Path(mount["source"]).resolve()
            elif mount.get("type") == "volume":
                actual = config.get("volumes", {}).get(mount["source"], {}).get("name")
                if not actual:
                    raise UpdaterError("Named volume identity is unresolved.")
                item = json.loads(
                    run(["docker", "volume", "inspect", actual], timeout=30)
                )[0]
                source = Path(item["Mountpoint"]).resolve()
            else:
                continue
            if source == state or source in state.parents or state in source.parents:
                raise UpdaterError(
                    "Backup state overlaps application data; source unchanged."
                )
    return state


def db_identity(config):
    env = config["services"]["database"].get("environment", {})
    server = config["services"]["immich-server"].get("environment", {})
    # Stock defaults are documented upstream; URLs/file-based settings override
    # them and are unsupported here rather than silently backing up another DB.
    if (
        any(k.startswith("DB_") and k.endswith("_FILE") for k in server)
        or "DB_URL" in server
    ):
        raise UpdaterError(
            "URL/file-based database settings require an unsupported backup adapter."
        )
    if any(k.startswith("POSTGRES_") and k.endswith("_FILE") for k in env):
        raise UpdaterError("File-based PostgreSQL settings are unsupported.")
    user, database = env.get("POSTGRES_USER"), env.get("POSTGRES_DB")
    if not all(
        isinstance(value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value)
        for value in (user, database)
    ):
        raise UpdaterError("Unsupported database identifier.")
    if (
        server.get("DB_HOSTNAME", "database") != "database"
        or str(server.get("DB_PORT", "5432")) != "5432"
        or server.get("DB_USERNAME", "postgres") != user
        or server.get("DB_DATABASE_NAME", "immich") != database
        or server.get("DB_PASSWORD") != env.get("POSTGRES_PASSWORD")
    ):
        raise UpdaterError(
            "Server database settings do not match the stock database being backed up."
        )
    return user, database


def pending_paths(source_path, state_dir):
    app = Path(source_path).parent
    return (
        app / APPLICATION_MARKER,
        Path(state_dir) / JOURNAL,
        app / ".immich-updater-state" / JOURNAL,
        Path(state_dir) / "transaction.json",
        app / ".immich-updater-state" / "transaction.json",
        app / "UPDATE_FAILED",
    )


def check_pending(source_path, state_dir):
    if any(os.path.lexists(path) for path in pending_paths(source_path, state_dir)):
        raise NeedsAttention(
            "Interrupted update requires owner inspection; changing state directory cannot bypass it."
        )


def require_upgrade(observed, installed, selected):
    if observed != installed or version(selected) <= version(observed):
        raise UpdaterError(
            "Source-bound installed version changed or target is not newer; no downgrade allowed."
        )


def backup_capacity(stack, state_dir):
    config = stack.config()
    location(config, state_dir)
    user, database = db_identity(config)
    size = stack.sql("SELECT pg_database_size(current_database());", database, user)
    if not re.fullmatch(r"[1-9][0-9]*", size):
        raise UpdaterError("Cannot establish DB backup capacity.")
    # Database copies only; the photo and ML-cache trees are never walked or copied.
    required = 4 * int(size) + 1024 * MIB
    path = Path(state_dir)
    while not path.exists():
        path = path.parent
    available = shutil.disk_usage(path).free
    if available < required:
        raise UpdaterError(
            "Insufficient space for fresh database/config backup; source unchanged."
        )
    return {
        "profile": PROFILE,
        "database_size_bytes": int(size),
        "required_backup_free_bytes": required,
        "available_bytes": available,
        "photo_copy_required": False,
        "trial_before_switch": True,
        "automatic_rollback": "until_ports_open",
    }


def healthy(
    stack, selected=None, expected_images=None, *, expected_config=None, state_dir=None
):
    config = stack.config() if expected_config is None else expected_config
    ids = stack.call("ps", "-aq").decode().split()
    if not ids:
        raise UpdaterError("No application containers.")
    found = {}
    for item in json.loads(run(["docker", "inspect", *ids], timeout=30)):
        labels = item.get("Config", {}).get("Labels") or {}
        name = labels.get("com.docker.compose.service")
        if (
            labels.get("com.docker.compose.project") != config["name"]
            or name in found
            or name not in config["services"]
        ):
            raise UpdaterError("Application runtime identity is ambiguous.")
        state = item.get("State", {})
        if (
            not state.get("Running")
            or state.get("OOMKilled")
            or (state.get("Health") or {}).get("Status") not in {None, "healthy"}
        ):
            raise UpdaterError("An application service is not running/healthy.")
        if expected_images and item.get("Image") != expected_images.get(name):
            raise UpdaterError("Started image differs from the selected pinned image.")
        config = verify_mounts(config, name, item)
        found[name] = item
    if set(found) != set(config["services"]):
        raise UpdaterError("Missing or extra application service.")
    if state_dir is not None:
        location(config, state_dir)
    expected_db = db_identity(config)
    runtime = copy.deepcopy(config)
    for name in ("immich-server", "database"):
        values = found[name].get("Config", {}).get("Env")
        if not isinstance(values, list) or any(
            not isinstance(v, str) or "=" not in v for v in values
        ):
            raise UpdaterError("Actual database runtime settings are unavailable.")
        runtime["services"][name]["environment"] = dict(v.split("=", 1) for v in values)
    if db_identity(runtime) != expected_db:
        raise UpdaterError(
            "Running database identity differs from resolved configuration."
        )
    answer = stack.api("/api/server/version")
    data = answer.get("data") or {}
    fields = tuple(data.get(k) for k in ("major", "minor", "patch"))
    if answer.get("status") != 200 or any(type(x) is not int or x < 0 for x in fields):
        raise UpdaterError("Application version API is unavailable.")
    current = "v" + ".".join(map(str, fields))
    if selected and current != selected:
        raise UpdaterError("Application version differs from the selected release.")
    ping = stack.api("/api/server/ping")
    if ping.get("status") != 200 or (ping.get("data") or {}).get("res") != "pong":
        raise UpdaterError("Application ping API failed.")
    return {"version": current, "services_running": True, "ping": True}


def preflight(source_path, state_dir):
    check_pending(source_path, state_dir)
    stack = Compose(source_path)
    receipt = backup_capacity(stack, state_dir)
    receipt["runtime"] = healthy(stack, state_dir=state_dir)
    receipt["source_mutations"] = False
    return receipt


def dump_database(stack, destination):
    user, database = db_identity(stack.config())
    fd = os.open(
        destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(fd, "wb") as out:
        stack.call(
            "exec",
            "-T",
            "database",
            "pg_dump",
            "-U",
            user,
            "-d",
            database,
            "--format=custom",
            "--no-owner",
            "--no-acl",
            stdout=out,
            timeout=1800,
        )
        out.flush()
        os.fsync(out.fileno())
    # This stream is also passed as a subprocess FD. Buffered prefix reads can leave
    # its OS offset ahead of logical tell()/seek() and corrupt pg_restore input.
    with Path(destination).open("rb", buffering=0) as archive:
        if archive.read(5) != b"PGDMP":
            raise UpdaterError("Fresh database backup is not a custom-format archive.")
        archive.seek(0)
        stack.call(
            "exec", "-T", "database", "pg_restore", "--list", stdin=archive, timeout=120
        )


def gated_config(candidate):
    """The final release with every way in closed: no ports, only its own network."""
    result = copy.deepcopy(candidate)
    if ((result.get("networks") or {}).get("default") or {}).get("external"):
        raise UpdaterError("An external default network cannot be closed for checks.")
    for name, service in result["services"].items():
        service.pop("ports", None)
        if name == "immich-server":
            service["networks"] = {"default": None}
        elif service.get("networks"):
            service["networks"] = {**service["networks"], "default": None}
    result.setdefault("networks", {}).setdefault("default", {})
    return result


def cluster_entries(path):
    """Everything except old clusters kept by earlier major upgrades."""
    return [p for p in Path(path).iterdir() if not re.fullmatch(r"\d+\.bak", p.name)]


def file_census(entries):
    result = {}
    for entry in entries:
        paths = [entry, *entry.rglob("*")] if entry.is_dir() else [entry]
        for path in paths:
            if path.is_file() and not path.is_symlink():
                key = str(path.relative_to(entry.parent))
                result[key] = path.stat().st_size
    return result


def copy_entries(entries, target):
    if entries:
        run(
            ["cp", "-a", "--reflink=auto", "--", *map(str, entries), str(target)],
            timeout=1800,
        )


def save_database_files(source, destination):
    destination.mkdir(mode=0o700)
    entries = cluster_entries(source)
    copy_entries(entries, destination)
    run(["sync", "-f", str(destination)], timeout=300)
    if not entries or file_census(entries) != file_census(cluster_entries(destination)):
        raise UpdaterError("Database file copy is incomplete.")


def old_clusters(path):
    return {p.name for p in Path(path).iterdir() if re.fullmatch(r"\d+\.bak", p.name)}


def restore_database_files(saved, target, keep):
    """Containers are gone and nobody could upload; put the exact old files back."""
    entries = cluster_entries(saved)
    if not entries:
        raise UpdaterError("Saved database files are missing.")
    for entry in cluster_entries(target):
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    # This upgrade's own <major>.bak would block the next attempt; older ones stay.
    for name in old_clusters(target) - set(keep):
        shutil.rmtree(Path(target) / name)
    copy_entries(entries, target)
    run(["sync", "-f", str(target)], timeout=300)
    if file_census(entries) != file_census(cluster_entries(target)):
        raise UpdaterError("Database files were not restored completely.")


def start(stack, major, selected, user, database, check, *, timeout=1200):
    """Database first, then the rest. Compose `--wait` gives up on a single early
    restart of the server, which is normal while PostgreSQL is still starting."""
    stack.call("up", "-d", "--no-deps", "database", timeout=300)
    trial.wait_database(stack, user, database, major)
    stack.call("up", "-d", "--remove-orphans", timeout=600)
    trial.wait_server(stack, selected)
    deadline = time.monotonic() + timeout
    while True:
        try:
            return check()
        except UpdaterError:
            # Health checks of the slower services may still be in progress.
            names = list(trial.containers(stack))
            if time.monotonic() > deadline or trial.crashed(stack, names):
                raise
        time.sleep(3)


def create_new_folders(old_config, candidate, app):
    """Docker would create a folder added by a release as root; a server running as
    another user could not write to it. Existing paths are never touched."""
    known = {
        mount.get("source")
        for service in old_config["services"].values()
        for mount in service.get("volumes") or []
    }
    for service in candidate["services"].values():
        for mount in service.get("volumes") or []:
            path = Path(str(mount.get("source")))
            if (
                mount.get("type") == "bind"
                and mount["source"] not in known
                and path.parent == Path(app)
                and not os.path.lexists(path)
            ):
                trial.make_directory(path, trial.service_owner(service))


def restore_configuration(saved):
    for item in saved:
        path = Path(item["path"])
        atomic_bytes(path, Path(item["saved"]).read_bytes(), item["mode"])
        os.chown(path, item["uid"], item["gid"])


def apply(
    source_path,
    candidate_path,
    plan,
    selected,
    installed,
    state_dir,
    *,
    failure_hook=None,
):
    """One production stack. Caller owns its operation lock."""
    version(selected)
    version(installed)
    source_path, candidate_path = Path(source_path), Path(candidate_path)
    source = Compose(source_path)
    old_config = runtime_config(source)
    root = private_root(location(old_config, state_dir))
    checked = preflight(source_path, root)
    require_upgrade(checked["runtime"]["version"], installed, selected)
    candidate = json.loads(candidate_path.read_text())
    if db_identity(candidate) != db_identity(old_config):
        raise UpdaterError("Candidate changed the database being backed up.")
    if candidate.get("name") != old_config.get("name"):
        raise UpdaterError("Candidate project/service identity changed.")
    require_data_preserved(old_config, candidate)
    for name, service in candidate["services"].items():
        if service.get("ports", []) != old_config["services"].get(name, {}).get(
            "ports", []
        ):
            raise UpdaterError("Candidate port publication changed.")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", service.get("image", "")):
            raise UpdaterError("Candidate images must be immutable local IDs.")
    gated = gated_config(candidate)
    user, database = db_identity(old_config)
    database_path = trial.host_path(old_config, trial.database_mount(old_config))
    if (
        trial.database_mount(candidate)["source"]
        != (trial.database_mount(old_config)["source"])
    ):
        raise UpdaterError("Candidate data mounts changed.")
    if plan["from"] != plan["to"] and not plan["upgrade_image"]:
        raise UpdaterError("PostgreSQL major change without its upgrade image.")
    old_pinned = running_pinned(source, config=old_config)
    backup = root / ("db-backup-" + uuid.uuid4().hex)
    backup.mkdir(mode=0o700)
    atomic_bytes(backup / "old-compose.json", compose_bytes(old_pinned))
    saved = []
    for path in (source_path, source_path.parent / ".env"):
        if path.is_symlink() or not path.is_file() or path.absolute() != path.resolve():
            raise UpdaterError("Regular nonsymlink configuration files required.")
        destination = backup / ("config-" + str(len(saved)))
        atomic_bytes(destination, path.read_bytes())
        meta = path.stat()
        saved.append(
            {
                "path": str(path),
                "saved": str(destination),
                "mode": stat.S_IMODE(meta.st_mode),
                "uid": meta.st_uid,
                "gid": meta.st_gid,
            }
        )
    state = {
        "profile": PROFILE,
        "phase": "stopping_writer",
        "source": str(source_path),
        "project": old_config["name"],
        "installed": installed,
        "target": selected,
        "backup": str(backup),
        "configurations": saved,
        "database_scope": "full",
        "database_plan": plan,
        "old_clusters": sorted(old_clusters(database_path)),
        "media_backup": False,
        "mutation_started": False,
    }
    journal = root / JOURNAL
    marker = source_path.parent / APPLICATION_MARKER
    files = backup / "database-files"
    gate_path = backup / "gated-compose.json"
    atomic_bytes(gate_path, compose_bytes(gated))
    # Recheck the actual source after pulls/config preparation, directly before stop.
    require_upgrade(
        healthy(source, expected_config=old_config)["version"], installed, selected
    )
    state_save(journal, state)
    state_save(
        marker, {"profile": PROFILE, "journal": str(journal), "state_dir": str(root)}
    )

    def enter(phase):
        state["phase"] = phase
        state_save(journal, state)

    def clear_pending():
        from transaction import sync_parent

        for path in (journal, marker):
            path.unlink()
            sync_parent(path)

    def hook(stage, stack):
        if failure_hook:
            failure_hook(stage, stack)

    def rollback():
        # A second termination request must not interrupt the recovery itself.
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        mutated = state["mutation_started"]
        enter("rolling_back")
        if mutated:
            Compose(gate_path, old_config["name"]).call(
                "down", "--remove-orphans", "--timeout", "60", timeout=300
            )
            restore_database_files(files, database_path, state["old_clusters"])
            restore_configuration(saved)
        old = Compose(backup / "old-compose.json", old_config["name"])
        start(
            *(old, plan["from"], installed, user, database),
            lambda: healthy(old, installed, expected_config=old_pinned),
        )
        counted = trial.row_counts(old, user, database)
        if any(counted.get(k, -1) < v for k, v in state.get("rows", {}).items()):
            raise UpdaterError("Restored database has fewer rows than before.")

    try:
        source.call("stop", "--timeout", "60", "immich-server", timeout=120)
        if source.call("ps", "--status", "running", "-q", "immich-server").strip():
            raise UpdaterError(
                "Application writer did not stop; no backup/upgrade allowed."
            )
        enter("backing_up")
        state["rows"] = trial.row_counts(source, user, database)
        dump_database(source, backup / "database.dump")
        source.call("stop", "--timeout", "120", "database", timeout=180)
        if source.call("ps", "--status", "running", "-q", "database").strip():
            raise UpdaterError("PostgreSQL did not stop; its files cannot be copied.")
        save_database_files(database_path, files)
        state["backup_verified"] = True
        hook("backed_up", source)
        # Durable boundary precedes anything that may change the database files.
        state["mutation_started"] = True
        enter("upgrading")
        create_new_folders(old_config, candidate, source_path.resolve().parent)
        if plan["upgrade_image"]:
            trial.upgrade_database(backup, gated, plan, user, database)
            hook("database_upgraded", source)
        closed = Compose(gate_path, old_config["name"])
        images = {name: s["image"] for name, s in candidate["services"].items()}
        start(
            *(closed, plan["to"], selected, user, database),
            lambda: healthy(closed, selected, images, expected_config=gated),
        )
        hook("checking", closed)
        found = trial.row_counts(closed, user, database)
        if any(found.get(k, -1) < v for k, v in state["rows"].items()):
            raise UpdaterError("New release shows fewer rows than before the update.")
        # From here uploads are possible: the old database must never come back.
        enter("opening")
        meta = source_path.stat()
        # Resolved environment may contain secrets. Never inherit the old public
        # YAML's mode, and never let Compose re-interpolate literal '$' settings.
        atomic_bytes(source_path, compose_bytes(candidate), 0o600)
        os.chown(source_path, meta.st_uid, meta.st_gid)
        active = Compose(source_path, old_config["name"])
        tests = start(
            *(active, plan["to"], selected, user, database),
            lambda: healthy(active, selected, images),
        )
        hook("opened", active)
        from immich_updater import persist_version

        persist_version(source_path.parent, selected)
        state["phase"] = "updated"
        state["checks"] = tests
        state_save(backup / "update-receipt.json", state)
        clear_pending()
        # The verified dump stays; the bulky file copy only served the rollback.
        shutil.rmtree(files, ignore_errors=True)
        log(
            "execution",
            stage="complete",
            profile=PROFILE,
            target=selected,
            database_backup_verified=True,
            database_plan=plan,
            media_backup=False,
        )
        return state
    except BaseException as exc:
        failed_phase = state["phase"]
        state["error_type"] = type(exc).__name__
        setattr(exc, "mutation_started", state["mutation_started"])
        state["diagnostic"] = failure_details(exc, failed_phase)
        if failed_phase in ("stopping_writer", "backing_up", "upgrading"):
            try:
                if failed_phase == "upgrading":
                    trial.save_logs(
                        Compose(gate_path, old_config["name"]),
                        root / "last-failed-update.log",
                    )
                rollback()
            except BaseException as failure:
                state["rollback_diagnostic"] = failure_details(failure, "rolling_back")
            else:
                state["phase"] = "rolled_back"
                state_save(backup / "update-receipt.json", state)
                clear_pending()
                shutil.rmtree(files, ignore_errors=True)
                log(
                    "execution",
                    stage="rolled_back",
                    target=selected,
                    running=installed,
                    failed_phase=failed_phase,
                )
                result = RolledBack("Previous release restored.")
                result.diagnostic = getattr(exc, "diagnostic", {})
                setattr(result, "mutation_started", state["mutation_started"])
                raise result from exc
        state["phase"] = "needs_attention"
        state_save(journal, state)
        log(
            "execution",
            stage="needs_attention",
            target=selected,
            backup=str(backup),
            failed_phase=failed_phase,
            automatic_retry=False,
        )
        raise
