"""Real, explicitly synthetic Immich upgrade, failed trial and failed switch.

Root required. Never reads or modifies an existing owner deployment.
"""

import argparse
import copy
import hashlib
import json
import os
import secrets
import socket
import sys
import urllib.request
import uuid
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from compose_runtime import Compose, UpdaterError, private_json, run
from lab_helpers import invariants, wait_fixture_workers
from seed_live_fixture import seed
from simple_update import NeedsAttention, RolledBack, apply, preflight, runtime_config
from transaction import atomic_bytes, candidate_config
from trial import TrialFailed, run_trial, wait_server

LOCAL = "localhost"


def require(condition, message):
    if not condition:
        raise UpdaterError(message)


def free_port():
    with socket.socket() as probe:
        probe.bind((LOCAL, 0))
        return probe.getsockname()[1]


def public_version(port):
    with urllib.request.urlopen(
        f"http://{LOCAL}:{port}/api/server/version", timeout=10
    ) as response:
        data = json.load(response)
    return "v" + ".".join(str(data[k]) for k in ("major", "minor", "patch"))


def install(source, installed, port, user):
    """A stock installation: the official file plus the site's own .env."""
    template = requests.get(
        "https://raw.githubusercontent.com/immich-app/immich/"
        + installed
        + "/docker/docker-compose.yml",
        timeout=30,
    )
    template.raise_for_status()
    project = "immich-synthetic-" + uuid.uuid4().hex[:8]
    text = template.text.replace("name: immich", "name: " + project, 1)
    text = text.replace("container_name: ", "container_name: " + project + "-")
    loopback = socket.gethostbyname(LOCAL)
    text = text.replace("'2283:2283'", f"'{loopback}:{port}:2283'")
    if user:
        name = "    container_name: " + project + "-immich_server\n"
        require(name in text, "Unexpected official server definition.")
        text = text.replace(name, name + f'    user: "{user}:{user}"\n')
        os.chown(source / "library", user, user)
    path = source / "docker-compose.yml"
    atomic_bytes(path, text.encode(), 0o644)
    settings = {
        "UPLOAD_LOCATION": source / "library",
        "DB_DATA_LOCATION": source / "database",
        "IMMICH_VERSION": installed,
        "DB_PASSWORD": secrets.token_hex(16),
        "DB_USERNAME": "postgres",
        "DB_DATABASE_NAME": "immich",
        "TZ": "Europe/Berlin",
    }
    atomic_bytes(
        source / ".env", "".join(f"{k}={v}\n" for k, v in settings.items()).encode()
    )
    return path


def originals(source):
    library = source / "library"
    return {
        str(p.relative_to(library)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in library.rglob("*.jpg")
        if "thumbs" not in p.parts
    }


def acceptance(root, installed, selected, final_fault, user):
    require(os.geteuid() == 0, "Root required.")
    os.umask(0o077)  # as in the installed service
    root = Path(root).resolve()
    require(not root.exists(), "Use a fresh nonexistent lab root.")
    source = root / "source"
    for folder in (root, source, source / "library", source / "database"):
        folder.mkdir()
        folder.chmod(0o755)
    atomic_bytes(source / ".synthetic-fixture", b"Purpose-built test data only.\n")
    port = free_port()
    path = install(source, installed, port, user)
    stack = Compose(path)
    result = {"synthetic_fixture": True, "source": installed, "target": selected}
    state = root / "state"
    try:
        stack.call("pull", timeout=1800)
        stack.call("up", "-d", "--wait", "database", timeout=300)
        stack.call("up", "-d", timeout=300)
        wait_server(stack, installed)
        wait_fixture_workers(stack)
        login = {
            "email": "synthetic-acceptance@example.invalid",
            "password": secrets.token_urlsafe(24),
            "name": "Synthetic acceptance",
        }
        signup = stack.api("/api/auth/admin-sign-up", method="POST", body=login)
        require(signup["status"] == 201, "Fixture registration failed.")
        private_json(
            source / "fixture-credentials.json",
            {**login, "userId": signup["data"]["id"]},
        )
        seed(path)
        before = invariants(stack, "postgres", "immich")
        photos = originals(source)
        require(photos, "Fixture has no original photo.")
        configuration = path.read_bytes()

        def unchanged(expected):
            require(public_version(port) == expected, "Unexpected public version.")
            active = Compose(path)
            require(
                invariants(active, "postgres", "immich") == before, "Metadata changed."
            )
            require(originals(source) == photos, "Synthetic original changed.")
            answer = active.api(
                "/api/auth/login",
                method="POST",
                body={k: login[k] for k in ("email", "password")},
            )
            require(answer["status"] == 201, "Existing password login failed.")

        candidate, plan = candidate_config(
            path, selected, root / "candidates", installed
        )
        prepared = json.loads(Path(candidate).read_text())
        result["database_plan"] = {k: plan[k] for k in ("from", "to")}
        result["server_mounts"] = sorted(
            m["target"] for m in prepared["services"]["immich-server"]["volumes"]
        )
        site = runtime_config(stack)
        trials = root / "trials"

        # 1. The real incident: the plain new image over an old cluster.
        if plan["upgrade_image"]:
            broken = {**copy.deepcopy(plan), "upgrade_image": None}
            try:
                run_trial(path, site, candidate, broken, selected, trials)
            except TrialFailed as exc:
                result["broken_trial"] = exc.reason
            else:
                raise UpdaterError("Broken release passed its trial.")
            unchanged(installed)
            require(path.read_bytes() == configuration, "Trial changed configuration.")

        # 2. The real trial leaves nothing behind and production keeps serving.
        result["trial_rows"] = run_trial(path, site, candidate, plan, selected, trials)
        unchanged(installed)
        label = "label=com.docker.compose.project=" + site["name"] + "-trial"
        leftovers = run(["docker", "ps", "-aq", "--filter", label])
        require(not leftovers.strip(), "Trial containers were left behind.")
        require(not list(trials.glob("trial-*")), "Trial data was left behind.")

        # 3. The switch fails after the database was already converted and migrated.
        def fault(stage, active):
            if stage == "checking":
                raise UpdaterError("Test-only failure after migration.")

        try:
            apply(path, candidate, plan, selected, installed, state, failure_hook=fault)
        except RolledBack:
            result["rolled_back"] = True
        else:
            raise UpdaterError("Fault did not execute.")
        unchanged(installed)
        require(path.read_bytes() == configuration, "Rollback lost the owner's file.")
        number = Compose(path).sql("SHOW server_version_num;", "immich", "postgres")
        require(int(number) // 10000 == plan["from"], "Rollback kept new PostgreSQL.")

        # 4. The same release can then be installed for real.
        def after_open(stage, active):
            if final_fault and stage == "opened":
                raise UpdaterError("Test-only failure after opening.")

        try:
            apply(
                path,
                candidate,
                plan,
                selected,
                installed,
                state,
                failure_hook=after_open,
            )
        except UpdaterError as exc:
            if not final_fault or isinstance(exc, RolledBack):
                raise
            result["opened_release_was_not_rolled_back"] = True
            try:
                preflight(path, state)
            except NeedsAttention:
                pass
            else:
                raise UpdaterError("Interrupted update could be repeated.")
        else:
            require(not final_fault, "Final fault did not execute.")
            require(
                f"IMMICH_VERSION={selected}\n" in (source / ".env").read_text(),
                "Version pin was not persisted.",
            )
            # The next daily run must accept what this one produced.
            result["next_preflight"] = preflight(path, state)["runtime"]["version"]
            again, next_plan = candidate_config(
                path, selected, root / "candidates", selected
            )
            require(next_plan["from"] == next_plan["to"], "Major was not settled.")
            require(
                json.loads(Path(again).read_text()) == prepared,
                "A repeated merge is not stable.",
            )
        unchanged(selected)
        for mount in prepared["services"]["immich-server"]["volumes"]:
            if mount["target"] != "/etc/localtime":
                Compose(path).call(
                    *("exec", "-T", "immich-server", "test", "-w", mount["target"])
                )
        result["server_user"] = user
        result["stage"] = "passed"
        private_json(root / "receipt.json", result)
        print(json.dumps(result, sort_keys=True))
        return result
    finally:
        Compose(path).call(
            "down", "--volumes", "--remove-orphans", "--timeout", "30", timeout=180
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lab-root", required=True)
    parser.add_argument("--installed", default="v3.4.3")
    parser.add_argument("--target", default="v4.0.1")
    parser.add_argument("--final-fault", action="store_true")
    parser.add_argument("--user", type=int, default=0)
    args = parser.parse_args()
    acceptance(args.lab_root, args.installed, args.target, args.final_fault, args.user)
