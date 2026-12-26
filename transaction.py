"""Private state, immutable image identities and candidate preparation.

The new official Compose file is taken whole; only site-specific values are laid over
it, so mounts, settings and services added by a release arrive with that release.

The active single-stack controller is simple_update.py. Historical cold-filesystem
checkpoint and automatic restoration live in archive/transaction.py, never imported
or installed by this module.
"""

from __future__ import annotations

import copy
import json
import os
import re
import uuid
from pathlib import Path

import requests

from compose_runtime import Compose, Unsupported, UpdaterError, private_json, run
from risk_checks import version

# Services whose absence would mean an unsupported application or lost data.
REQUIRED = {"immich-server", "database"}
MEDIA_PATH = "/immich-updater-template/media"
DB_PATH = "/immich-updater-template/database"
TEMPLATE_USER = "immich_updater_template_user"
TEMPLATE_DB = "immich_updater_template_database"
TEMPLATE_PASSWORD = "immich-updater-template-placeholder"
# Site choices the official file cannot know. A value equal to the previous official
# one is not a site choice and follows the new release.
SITE_FIELDS = (
    "restart",
    "user",
    "mem_limit",
    "memswap_limit",
    "mem_swappiness",
    "oom_kill_disable",
    "oom_score_adj",
    "cgroup_parent",
    "cpus",
    "shm_size",
    "labels",
    "logging",
    "extra_hosts",
    "dns",
    "group_add",
    "ulimits",
    "hostname",
)


def sync_parent(path):
    fd = os.open(Path(path).parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_bytes(path, data, mode=0o600):
    path = Path(path)
    target = path.with_name("." + path.name + ".new-" + uuid.uuid4().hex)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(data)
        out.flush()
        os.fchmod(out.fileno(), mode)
        os.fsync(out.fileno())
    os.replace(target, path)
    sync_parent(path)


def state_save(path, state):
    atomic_bytes(path, json.dumps(state, sort_keys=True).encode())


def private_root(path):
    path = Path(path)
    if path.is_symlink() or path.absolute() != path.resolve():
        raise UpdaterError("State root and its parents must not be symbolic links.")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.stat().st_mode & 0o077:
        raise UpdaterError("State root must be mode 0700.")
    return path.resolve()


def pinned(config):
    result = copy.deepcopy(config)
    for name, service in result["services"].items():
        data = json.loads(run(["docker", "image", "inspect", service["image"]]))[0]
        # Content-addressed local image ID; never re-pull mutable tags during recovery.
        service["image"] = data["Id"]
        service["pull_policy"] = "never"
    return result


def running_pinned(stack, *, config=None):
    """Checkpoint the images actually used by old containers, never moved tags."""
    captured = config is not None
    config = stack.config() if config is None else config
    ids = stack.call("ps", "-aq").decode().split()
    if not ids:
        raise UpdaterError("No old runtime containers for checkpoint provenance.")
    items = json.loads(run(["docker", "inspect", *ids]))
    found = {}
    for item in items:
        labels = item.get("Config", {}).get("Labels") or {}
        if labels.get("com.docker.compose.project") != config["name"]:
            raise UpdaterError("Old container belongs to another project.")
        name = labels.get("com.docker.compose.service")
        if name not in config["services"] or name in found:
            raise UpdaterError("Old runtime has extra/duplicate services.")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", item.get("Image", "")):
            raise UpdaterError(
                "Old runtime has invalid content-addressed image identity."
            )
        if captured:
            from simple_update import verify_mounts

            verify_mounts(config, name, item)
        found[name] = item["Image"]
    if set(found) != set(config["services"]):
        raise UpdaterError("Every stock old service must have a concrete container.")
    result = copy.deepcopy(config)
    for name, image in found.items():
        result["services"][name]["image"] = image
        result["services"][name]["pull_policy"] = "never"
    return result


def official(tag, directory, name):
    """Fetch and resolve one official release file using neutral values only."""
    response = requests.get(
        "https://raw.githubusercontent.com/immich-app/immich/"
        + tag
        + "/docker/docker-compose.yml",
        timeout=30,
    )
    response.raise_for_status()
    if not response.content or len(response.content) > 262144:
        raise UpdaterError("Invalid official Compose template size.")
    work = directory / name
    work.mkdir(mode=0o700)
    template = work / "official.yml"
    atomic_bytes(template, response.content)
    # Real paths/passwords are never parsed as template input; they are laid over later.
    values = {
        "IMMICH_VERSION": tag,
        "UPLOAD_LOCATION": MEDIA_PATH,
        "DB_DATA_LOCATION": DB_PATH,
        "DB_PASSWORD": TEMPLATE_PASSWORD,
        "DB_USERNAME": TEMPLATE_USER,
        "DB_DATABASE_NAME": TEMPLATE_DB,
    }
    active = "\n".join(
        line
        for line in response.content.decode().splitlines()
        if not line.lstrip().startswith("#")
    )
    for key, modifier in re.findall(
        r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)([^}]*)\}", active
    ):
        if key not in values and not modifier.startswith((":-", "-")):
            raise Unsupported("new_required_setting")
    atomic_bytes(
        work / ".env",
        ("\n".join(k + "=" + v for k, v in values.items()) + "\n").encode(),
    )
    environment = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("COMPOSE_") and k not in values
    }
    environment.update(values)
    return Compose(template).config(environment=environment), work


def by_target(service):
    result = {}
    for mount in service.get("volumes") or []:
        if mount["target"] in result:
            raise UpdaterError("Ambiguous declared data mount.")
        result[mount["target"]] = mount
    return result


def data_mount(site_service, old_service, path):
    """Find what the owner supplied where the installed official file had `path`."""
    site = by_target(site_service)
    for target, mount in by_target(old_service).items():
        if mount.get("source") == path and target in site:
            return site[target]
    raise UpdaterError("Unsupported stock data layout.")


def merge(site, old, new, selected, *, app, work):
    """Three-way merge: the new official file plus what the site really changed."""
    if set(site["services"]) != set(old["services"]):
        raise UpdaterError("Unsupported production service layout.")
    if not REQUIRED <= set(new["services"]):
        raise Unsupported("required_service_removed")
    media = data_mount(
        site["services"]["immich-server"], old["services"]["immich-server"], MEDIA_PATH
    )
    database = data_mount(
        site["services"]["database"], old["services"]["database"], DB_PATH
    )
    db_env = site["services"]["database"].get("environment") or {}
    words = {
        MEDIA_PATH: media["source"],
        DB_PATH: database["source"],
        TEMPLATE_USER: db_env.get("POSTGRES_USER", "postgres"),
        TEMPLATE_DB: db_env.get("POSTGRES_DB", "immich"),
        TEMPLATE_PASSWORD: db_env.get("POSTGRES_PASSWORD", ""),
    }

    def translate(value):
        if isinstance(value, str):
            for placeholder, actual in words.items():
                value = value.replace(placeholder, str(actual))
            return value
        if isinstance(value, list):
            return [translate(v) for v in value]
        if isinstance(value, dict):
            return {k: translate(v) for k, v in value.items()}
        return value

    result = copy.deepcopy(new)
    result["name"] = site["name"]
    volumes = copy.deepcopy(site.get("volumes") or {})
    networks = copy.deepcopy(site.get("networks") or {})
    site_networks = site["services"]["immich-server"].get("networks")
    for name, service in result["services"].items():
        added = name not in site["services"]
        mine = site["services"].get(name, {})
        before = old["services"].get(name, {})
        site_mounts, old_mounts = by_target(mine), by_target(before)
        mounts = []
        carried = set()
        for target, mount in by_target(service).items():
            source = mount.get("source")
            if target in site_mounts:
                mounts.append(copy.deepcopy(site_mounts[target]))
                carried.add(site_mounts[target].get("source"))
                continue
            if source in (MEDIA_PATH, DB_PATH):  # the release moved a data directory
                moved = copy.deepcopy(media if source == MEDIA_PATH else database)
                moved["target"] = target
                if mount.get("read_only"):
                    moved["read_only"] = True
                mounts.append(moved)
                carried.add(moved["source"])
                continue
            mount = copy.deepcopy(mount)
            if mount.get("type") == "bind":
                path = Path(source)
                if path == work or work in path.parents:
                    mount["source"] = str(Path(app) / path.relative_to(work))
            elif mount.get("type") == "volume" and source:
                declared = copy.deepcopy((new.get("volumes") or {}).get(source) or {})
                if not declared.get("external"):
                    declared["name"] = site["name"] + "_" + source
                if volumes.setdefault(source, declared) != declared:
                    raise UpdaterError("New volume collides with an existing one.")
            mounts.append(mount)
        for target, mount in site_mounts.items():
            if target in by_target(service):
                continue
            stock = old_mounts.get(target)
            if stock is None:
                mounts.append(copy.deepcopy(mount))  # genuinely site-specific
            elif (
                stock.get("source") in (MEDIA_PATH, DB_PATH)
                and mount.get("source") not in carried
            ):
                raise Unsupported("data_mount_removed")
        if mounts:
            service["volumes"] = mounts
        else:
            service.pop("volumes", None)
        environment = translate(service.get("environment") or {})
        stock_env = translate(before.get("environment") or {})
        for key, value in (mine.get("environment") or {}).items():
            if key in stock_env and str(stock_env[key]) == str(value):
                continue  # untouched official value: follow the new release
            environment[key] = copy.deepcopy(value)
        if "IMMICH_VERSION" in environment:
            environment["IMMICH_VERSION"] = selected
        kept = {
            key: service[key] for key in ("volumes", "image", "build") if key in service
        }
        translated = translate({k: v for k, v in service.items() if k not in kept})
        service.clear()
        service.update(translated, **kept)
        service["environment"] = environment
        # The resolved file carries every setting; the site's .env is not re-read.
        service.pop("env_file", None)
        if "container_name" in mine:
            service["container_name"] = mine["container_name"]
        elif not added:
            service.pop("container_name", None)
        for field in SITE_FIELDS:
            if field in mine and mine[field] != before.get(field):
                service[field] = copy.deepcopy(mine[field])
        for field in ("ports", "networks"):
            if added:
                service.pop(field, None)
            elif field in mine:
                service[field] = copy.deepcopy(mine[field])
            else:
                service.pop(field, None)
        if added and site_networks:
            service["networks"] = {key: None for key in site_networks}
        if service.get("build"):
            raise Unsupported("service_needs_build")
        if name in ("immich-server", "immich-machine-learning"):
            wanted = "ghcr.io/immich-app/" + name + ":" + selected
            if service.get("image") != wanted:
                raise UpdaterError(
                    "Official template is not bound to the selected stable images."
                )
    if volumes:
        result["volumes"] = volumes
    else:
        result.pop("volumes", None)
    if networks:
        result["networks"] = networks
    else:
        result.pop("networks", None)
    if "immich-updater-template" in json.dumps(result) or (
        "immich_updater_template" in json.dumps(result)
    ):
        raise Unsupported("unresolved_template_value")
    return result


def require_data_preserved(old, new):
    """Independent guard: every existing data source stays in the same service."""

    def sources(config, name):
        found = set()
        for mount in config["services"][name].get("volumes") or []:
            source = mount.get("source")
            if mount.get("type") == "volume":
                source = (config.get("volumes") or {}).get(source, {}).get("name")
            found.add((mount.get("type"), source))
        return found

    for name in REQUIRED:
        if name not in new["services"]:
            raise UpdaterError("Candidate project/service identity changed.")
        if not sources(old, name) - {("bind", "/etc/localtime")} <= sources(new, name):
            raise UpdaterError("Candidate data mounts changed.")
    for name, declared in (old.get("volumes") or {}).items():
        if (new.get("volumes") or {}).get(name) != declared:
            raise UpdaterError("Candidate volume identities changed.")


def image_major(image):
    data = json.loads(run(["docker", "image", "inspect", image]))[0]
    for item in data.get("Config", {}).get("Env") or []:
        if re.fullmatch(r"PG_MAJOR=[0-9]+", item):
            return int(item.split("=", 1)[1])
    raise Unsupported("unknown_postgresql_image")


def database_plan(stack, image):
    """A new PostgreSQL major is moved only by Immich's own `-upgrade` image."""
    current = int(stack.sql("SHOW server_version_num;")) // 10000
    target = image_major(image)
    plan = {"from": current, "to": target, "upgrade_image": None}
    if target < current:
        raise Unsupported("postgresql_downgrade")
    if target > current:
        tag = image.split("@", 1)[0]
        if not tag.startswith("ghcr.io/immich-app/postgres:"):
            raise Unsupported("no_postgresql_upgrade_image")
        tag += "-upgrade"
        run(["docker", "pull", tag], timeout=1800)
        if image_major(tag) != target:
            raise Unsupported("no_postgresql_upgrade_image")
        data = json.loads(run(["docker", "image", "inspect", tag]))[0]
        plan["upgrade_image"] = data["Id"]
    return plan


def candidate_config(source_path, selected, state_dir, installed):
    """Prepare the exact release while the installed one keeps running.

    Returns (candidate path, database plan). Images are pulled before any downtime.
    """
    from simple_update import runtime_config

    version(selected)
    version(installed)
    source = Compose(source_path)
    original = runtime_config(source)
    if not REQUIRED <= set(original.get("services", {})):
        raise UpdaterError("Unsupported production service layout.")
    for name, item in original["services"].items():
        if any(
            item.get(key)
            for key in (
                "privileged",
                "devices",
                "network_mode",
                "pid",
                "ipc",
                "cap_add",
                "entrypoint",
            )
        ):
            raise UpdaterError(
                "Source hardware/host/custom-entrypoint features need a verified backend."
            )
        if name == "immich-machine-learning" and re.search(
            r"-(cuda|rocm|openvino|armnn|rknn)(?:@|$)", item.get("image", "")
        ):
            raise UpdaterError("Accelerated source cannot be silently changed to CPU.")
    requested_state = Path(state_dir).absolute()
    checked_roots = {
        Path(m["source"]).resolve()
        for service in original["services"].values()
        for m in service.get("volumes", [])
        if m.get("type") == "bind" and m.get("target") != "/etc/localtime"
    }
    for root in checked_roots:
        if (
            root == requested_state
            or root in requested_state.parents
            or requested_state in root.parents
        ):
            raise UpdaterError(
                "Candidate state storage overlaps source data; no captured settings may be written."
            )
    state_dir = private_root(state_dir)
    work = state_dir / ("candidate-" + uuid.uuid4().hex)
    work.mkdir(mode=0o700)
    old, _ = official(installed, work, "installed")
    new, template_dir = official(selected, work, "selected")
    resolved = merge(
        original,
        old,
        new,
        selected,
        app=Path(source_path).resolve().parent,
        work=template_dir,
    )
    require_data_preserved(original, resolved)
    path = work / "candidate.json"
    private_json(path, resolved)
    # Pull before stopping any source service. Only the explicit chosen images.
    images = {service["image"] for service in resolved["services"].values()}
    for image in sorted(images):
        run(["docker", "pull", image], timeout=1800)
    plan = database_plan(source, resolved["services"]["database"]["image"])
    private_json(path, pinned(resolved))
    return path, plan
