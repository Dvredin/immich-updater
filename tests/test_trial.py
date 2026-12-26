"""Configuration merge, PostgreSQL plan and trial isolation; never starts containers."""

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import transaction
import trial
from compose_runtime import Unsupported, UpdaterError

SERVER = "ghcr.io/immich-app/immich-server:"
LEARNING = "ghcr.io/immich-app/immich-machine-learning:"
DATA = "/var/lib/postgresql/data"


def bind(source, target, **extra):
    return {"type": "bind", "source": str(source), "target": target, **extra}


def official(tag, postgres="14"):
    return {
        "name": "immich",
        "services": {
            "immich-server": {
                "image": SERVER + tag,
                "volumes": [bind(transaction.MEDIA_PATH, "/data")],
                "environment": {
                    "DB_PASSWORD": transaction.TEMPLATE_PASSWORD,
                    "DB_USERNAME": transaction.TEMPLATE_USER,
                    "IMMICH_VERSION": tag,
                },
                "ports": [{"target": 2283, "published": "2283"}],
            },
            "immich-machine-learning": {
                "image": LEARNING + tag,
                "volumes": [
                    {"type": "volume", "source": "model-cache", "target": "/cache"}
                ],
            },
            "database": {
                "image": "ghcr.io/immich-app/postgres:" + postgres,
                "volumes": [bind(transaction.DB_PATH, DATA)],
                "environment": {
                    "POSTGRES_PASSWORD": transaction.TEMPLATE_PASSWORD,
                    "POSTGRES_USER": transaction.TEMPLATE_USER,
                    "POSTGRES_DB": transaction.TEMPLATE_DB,
                },
            },
            "redis": {"image": "valkey/valkey:9"},
        },
        "volumes": {"model-cache": {"name": "immich_model-cache"}},
        "networks": {"default": {"name": "immich_default"}},
    }


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.old = official("v3.4.3")
        self.new = official("v4.0.1", "19")
        self.site = official("v3.4.3")
        services = self.site["services"]
        self.site["name"] = "photos"
        self.site["volumes"] = {"model-cache": {"name": "photos_model-cache"}}
        self.site["networks"] = {"default": {"name": "photos_default"}}
        services["immich-server"].update(
            volumes=[bind("/mnt/photos", "/data")],
            environment={
                "DB_PASSWORD": "synthetic-$secret",
                "DB_USERNAME": "owner",
                "IMMICH_VERSION": "v3.4.3",
                "TZ": "Europe/Berlin",
            },
        )
        services["database"].update(
            volumes=[bind("/srv/db", DATA)],
            environment={
                "POSTGRES_PASSWORD": "synthetic-$secret",
                "POSTGRES_USER": "owner",
                "POSTGRES_DB": "pictures",
            },
        )

    def merge(self):
        result = transaction.merge(
            self.site,
            self.old,
            self.new,
            "v4.0.1",
            app=Path("/home/owner/immich"),
            work=Path("/state/candidate/selected"),
        )
        transaction.require_data_preserved(self.site, result)
        return result

    def test_new_official_mount_setting_and_volume_arrive_with_the_release(self):
        server = self.new["services"]["immich-server"]
        server["volumes"] += [
            bind("/state/candidate/selected/cache", "/cache"),
            {"type": "volume", "source": "extra", "target": "/extra"},
        ]
        server["environment"]["NEW_SETTING"] = "on"
        self.new["volumes"]["extra"] = {"name": "immich_extra"}
        result = self.merge()
        merged = result["services"]["immich-server"]
        mounts = {m["target"]: m["source"] for m in merged["volumes"]}
        self.assertEqual(mounts["/cache"], "/home/owner/immich/cache")
        self.assertEqual(mounts["/data"], "/mnt/photos")
        self.assertEqual(result["volumes"]["extra"], {"name": "photos_extra"})
        self.assertEqual(merged["environment"]["NEW_SETTING"], "on")

    def test_official_values_follow_the_release_but_site_values_stay(self):
        for config, value in ((self.old, "v2"), (self.site, "v2")):
            config["services"]["immich-machine-learning"]["environment"] = {
                "MODEL_REVISION": value
            }
        self.site["services"]["immich-machine-learning"]["environment"]["MINE"] = "1"
        result = self.merge()["services"]
        self.assertEqual(
            result["immich-machine-learning"]["environment"], {"MINE": "1"}
        )
        server = result["immich-server"]["environment"]
        self.assertEqual(server["TZ"], "Europe/Berlin")
        self.assertEqual(server["DB_PASSWORD"], "synthetic-$secret")
        self.assertEqual(server["IMMICH_VERSION"], "v4.0.1")

    def test_moved_data_directory_keeps_the_owner_source(self):
        self.new["services"]["database"]["volumes"] = [
            bind(transaction.DB_PATH, "/var/lib/postgresql")
        ]
        result = self.merge()["services"]["database"]["volumes"]
        self.assertEqual(result, [bind("/srv/db", "/var/lib/postgresql")])

    def test_release_without_the_data_mount_is_refused(self):
        self.new["services"]["database"]["volumes"] = []
        with self.assertRaises(Unsupported):
            self.merge()

    def test_new_service_gets_real_values_and_no_published_port(self):
        self.new["services"]["worker"] = {
            "image": SERVER + "v4.0.1",
            "volumes": [bind(transaction.MEDIA_PATH, "/data")],
            "environment": {"DB_PASSWORD": transaction.TEMPLATE_PASSWORD},
            "ports": [{"target": 1, "published": "1"}],
        }
        worker = self.merge()["services"]["worker"]
        self.assertEqual(worker["volumes"][0]["source"], "/mnt/photos")
        self.assertEqual(worker["environment"]["DB_PASSWORD"], "synthetic-$secret")
        self.assertNotIn("ports", worker)

    def test_removed_helper_service_disappears_but_required_one_is_refused(self):
        self.new["services"].pop("redis")
        self.assertNotIn("redis", self.merge()["services"])
        self.new["services"].pop("database")
        with self.assertRaises(Unsupported):
            self.merge()

    def test_site_mount_and_limits_survive(self):
        server = self.site["services"]["immich-server"]
        server["volumes"].append(bind("/mnt/old", "/library", read_only=True))
        server["mem_limit"] = "2147483648"
        result = self.merge()["services"]["immich-server"]
        self.assertIn(bind("/mnt/old", "/library", read_only=True), result["volumes"])
        self.assertEqual(result["mem_limit"], "2147483648")

    def test_merging_the_same_release_again_changes_nothing(self):
        self.new["services"]["immich-server"]["volumes"].append(
            bind("/state/candidate/selected/cache", "/cache")
        )
        first = self.merge()
        self.site, self.old = copy.deepcopy(first), copy.deepcopy(self.new)
        self.assertEqual(self.merge(), first)

    def test_unknown_extra_site_service_is_refused(self):
        self.site["services"]["owner-tool"] = {"image": "example"}
        with self.assertRaises(UpdaterError):
            self.merge()

    def test_new_setting_without_default_is_refused_before_docker(self):
        text = b"services:\n  a:\n    image: b\n    command: ${NEW_SECRET}\n"
        with (
            tempfile.TemporaryDirectory(dir=os.getenv("TMPDIR")) as folder,
            patch("transaction.requests.get", return_value=Mock(content=text)),
            patch("transaction.Compose", side_effect=AssertionError("No Docker")),
            self.assertRaises(Unsupported) as caught,
        ):
            transaction.official("v4.0.1", Path(folder), "selected")
        self.assertEqual(caught.exception.reason, "new_required_setting")


class DatabasePlanTests(unittest.TestCase):
    IMAGE = "ghcr.io/immich-app/postgres:19-vectorchord1.5.0"

    def plan(self, current, target, image=IMAGE, upgrade_major=None):
        self.pulls = []

        def run(command, **kwargs):
            if command[1] == "pull":
                self.pulls.append(command[2])
                return b""
            major = target
            if command[-1].endswith("-upgrade"):
                major = upgrade_major or target
            row = {"Id": "sha256:upgrade", "Config": {"Env": [f"PG_MAJOR={major}"]}}
            return json.dumps([row]).encode()

        stack = Mock()
        stack.sql.return_value = str(current * 10000 + 3)
        with patch("transaction.run", side_effect=run):
            return transaction.database_plan(stack, image)

    def test_same_major_needs_no_special_image(self):
        self.assertIsNone(self.plan(19, 19)["upgrade_image"])
        self.assertEqual(self.pulls, [])

    def test_new_major_uses_the_official_upgrade_image(self):
        for current, target in ((14, 19), (19, 20)):
            plan = self.plan(current, target, self.IMAGE + "@sha256:" + "a" * 64)
            self.assertEqual(plan["upgrade_image"], "sha256:upgrade")
            self.assertEqual(self.pulls, [self.IMAGE + "-upgrade"])

    def test_downgrade_unknown_vendor_and_wrong_image_are_refused(self):
        for arguments in (
            (19, 14),
            (14, 19, "postgres:19"),
            (14, 19, self.IMAGE, 18),
        ):
            with self.subTest(arguments), self.assertRaises(Unsupported):
                self.plan(*arguments)


class TrialIsolationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.getenv("TMPDIR"))
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.photos = self.root / "photos"
        for folder in ("upload", "thumbs"):
            (self.photos / folder).mkdir(parents=True)
            (self.photos / folder / ".immich").write_text("marker")
        (self.photos / "upload" / "photo.jpg").write_text("private photo")
        self.work = self.root / "trial"
        self.work.mkdir()
        self.candidate = {
            "name": "photos",
            "networks": {"proxy": {"external": True}},
            "volumes": {"queue": {"name": "photos-queue", "external": True}},
            "services": {
                "immich-server": {
                    "container_name": "immich_server",
                    "ports": [{"target": 2283, "published": "2283"}],
                    "networks": {"proxy": None},
                    "restart": "always",
                    "depends_on": {"database": {}, "immich-machine-learning": {}},
                    "volumes": [
                        bind(self.photos, "/data"),
                        bind("/mnt/external", "/library"),
                        bind(self.root / "cache", "/cache"),
                        bind("/etc/localtime", "/etc/localtime", read_only=True),
                    ],
                },
                "immich-machine-learning": {"image": "learning"},
                "database": {"volumes": [bind("/srv/db", DATA)]},
                "redis": {
                    "volumes": [
                        {"type": "volume", "source": "queue", "target": "/data"}
                    ]
                },
            },
        }

    def test_trial_reaches_no_photo_database_queue_port_or_network(self):
        self.candidate["services"]["immich-server"]["user"] = "1000:1000"
        before = copy.deepcopy(self.candidate)
        with patch("trial.os.chown") as chown:
            result = trial.trial_config(
                self.candidate, {"name": "photos"}, self.work, self.work / "database"
            )
        chown.assert_any_call(self.work / "empty-immich-server-2", 1000, 1000)
        self.assertEqual(self.candidate, before)
        self.assertEqual(result["name"], "photos-trial")
        self.assertEqual(result["networks"], {"default": {"internal": True}})
        self.assertEqual(result["volumes"], {})
        self.assertNotIn("immich-machine-learning", result["services"])
        for service in result["services"].values():
            self.assertNotIn("ports", service)
            self.assertNotIn("container_name", service)
            self.assertEqual(service["networks"], {"default": None})
            self.assertEqual(service["restart"], "no")
            self.assertGreater(service["oom_score_adj"], 0)
            for mount in service["volumes"]:
                if mount["target"] == "/etc/localtime":
                    self.assertTrue(mount["read_only"])
                    continue
                self.assertIn(self.work, Path(mount["source"]).parents)
        copied = [p.name for p in (self.work / "media").rglob("*") if p.is_file()]
        self.assertEqual(copied, [".immich", ".immich"])
        self.assertEqual(
            result["services"]["immich-server"]["depends_on"], {"database": {}}
        )

    def test_copied_markers_keep_modes_under_a_private_umask(self):
        (self.photos / "upload").chmod(0o755)
        (self.photos / "upload" / ".immich").chmod(0o644)
        self.photos.chmod(0o775)
        previous = os.umask(0o077)
        try:
            trial.copy_markers(self.photos, self.work / "media")
            trial.make_directory(self.work / "new", (os.getuid(), os.getgid()))
        finally:
            os.umask(previous)
        for path, mode in (
            (self.work / "media", 0o775),
            (self.work / "media" / "upload", 0o755),
            (self.work / "media" / "upload" / ".immich", 0o644),
            (self.work / "new", 0o755),
        ):
            self.assertEqual(path.stat().st_mode & 0o777, mode)

    def test_service_owner(self):
        for user, owner in (
            ("1000:1001", (1000, 1001)),
            ("1000", (1000, 0)),
            (None, (0, 0)),
            ("node", (0, 0)),
        ):
            self.assertEqual(trial.service_owner({"user": user}), owner)

    def test_only_new_release_folders_inside_the_application_are_created(self):
        from simple_update import create_new_folders

        me = f"{os.getuid()}:{os.getgid()}"
        old = {"services": {"immich-server": {"volumes": [bind(self.photos, "/data")]}}}
        new = copy.deepcopy(old)
        new["services"]["immich-server"]["user"] = me
        new["services"]["immich-server"]["volumes"] += [
            bind(self.root / "cache", "/cache"),
            bind(self.root / "elsewhere" / "deep", "/deep"),
            bind(self.work, "/existing"),
        ]
        self.work.chmod(0o700)
        create_new_folders(old, new, self.root)
        self.assertEqual((self.root / "cache").stat().st_mode & 0o777, 0o755)
        self.assertFalse((self.root / "elsewhere").exists())
        self.assertEqual(self.work.stat().st_mode & 0o777, 0o700)

    def test_little_memory_defers_before_any_docker_command(self):
        with (
            patch("trial.available_memory", return_value=1),
            patch("trial.run", side_effect=AssertionError("No Docker")),
            self.assertRaises(trial.Deferred),
        ):
            trial.run_trial("unused", {}, "unused", {}, "v4.0.1", self.root / "state")

    def test_cluster_size_ignores_backups_of_earlier_majors(self):
        cluster = self.root / "cluster"
        (cluster / "19").mkdir(parents=True)
        (cluster / "14.bak").mkdir()
        (cluster / "19" / "data").write_text("1234")
        (cluster / "14.bak" / "data").write_text("123456789")
        self.assertEqual(trial.cluster_size(cluster), 4)


class ImplicitVolumeTests(unittest.TestCase):
    """PostgreSQL 18+ images declare the parent of the mounted data folder."""

    def check(self, name, target, declared, mounts):
        import simple_update

        config = {"name": "x", "services": {name: {"volumes": mounts}}}
        item = {
            "Image": "sha256:" + "a" * 64,
            "Mounts": [
                {
                    "Type": "bind",
                    "Source": m["source"],
                    "Destination": m["target"],
                    "RW": True,
                }
                for m in mounts
            ]
            + [{"Type": "volume", "Name": "n", "Destination": target, "RW": True}],
        }
        image = [{"Config": {"Volumes": {declared: {}}}}]
        with patch("simple_update.run", return_value=json.dumps(image).encode()):
            return simple_update.verify_mounts(config, name, item), config

    def test_postgresql_parent_volume_is_not_data(self):
        parent = "/var/lib/postgresql"
        result, config = self.check("database", parent, parent, [bind("/srv/db", DATA)])
        self.assertEqual(result, config)

    def test_unnamed_volume_with_application_data_is_refused(self):
        for name, target in (("database", DATA), ("immich-server", "/data")):
            with self.subTest(name), self.assertRaises(UpdaterError):
                self.check(name, target, target, [])


if __name__ == "__main__":
    unittest.main()
