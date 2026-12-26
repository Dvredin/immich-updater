"""Explicit synthetic Immich fixture. Refuses unmarked/externally-networked stacks."""

import argparse
import hashlib
import json
import socket
import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from compose_runtime import Compose, UpdaterError


def seed(source):
    source = Path(source).resolve()
    if not (source.parent / ".synthetic-fixture").is_file():
        raise UpdaterError(
            "Synthetic fixture marker required; never seed owner production."
        )
    stack = Compose(source)
    config = stack.config()
    for port in config["services"]["immich-server"].get("ports") or []:
        if port.get("host_ip") != socket.gethostbyname("localhost"):
            raise UpdaterError("Fixture must be reachable from this machine only.")
    credentials = json.loads((source.parent / "fixture-credentials.json").read_text())
    login = stack.api(
        "/api/auth/login",
        method="POST",
        body={"email": credentials["email"], "password": credentials["password"]},
    )
    if login["status"] != 201:
        raise UpdaterError("Synthetic fixture login failed.")
    headers = {"Authorization": "Bearer " + login["data"]["accessToken"]}
    image = source.parent / "library" / "rehearsal-fixture.jpg"
    Image.new("RGB", (96, 64), color=(30, 110, 190)).save(image, "JPEG")
    image.chmod(0o644)  # the server may run as another user
    uploaded = stack.api(
        "/api/assets",
        method="POST",
        headers=headers,
        file="/data/rehearsal-fixture.jpg",
        fields={
            "deviceAssetId": "synthetic-rehearsal-asset",
            "deviceId": "synthetic-rehearsal",
            "fileCreatedAt": "2026-01-01T12:00:00Z",
            "fileModifiedAt": "2026-01-01T12:00:00Z",
        },
    )
    if uploaded["status"] not in (200, 201) or not (uploaded.get("data") or {}).get(
        "id"
    ):
        raise UpdaterError("Actual multipart photo upload failed.")
    asset = uploaded["data"]["id"]
    album = stack.api(
        "/api/albums",
        method="POST",
        headers=headers,
        body={"albumName": "Synthetic retained album", "assetIds": [asset]},
    )
    if album["status"] != 201:
        raise UpdaterError("Actual synthetic album creation failed.")
    person = stack.api(
        "/api/people",
        method="POST",
        headers=headers,
        body={"name": "Synthetic retained person", "birthDate": "1990-01-01"},
    )
    if person["status"] != 201:
        raise UpdaterError("Actual synthetic person creation failed.")
    face = stack.api(
        "/api/faces",
        method="POST",
        headers=headers,
        body={
            "assetId": asset,
            "personId": person["data"]["id"],
            "imageWidth": 96,
            "imageHeight": 64,
            "x": 1,
            "y": 1,
            "width": 19,
            "height": 19,
        },
    )
    if face["status"] not in (200, 201):
        raise UpdaterError("Actual synthetic face creation failed.")
    original = stack.api("/api/assets/" + asset + "/original", headers=headers)
    expected = hashlib.sha256(image.read_bytes()).hexdigest()
    if original["status"] != 200 or original["sha256"] != expected:
        raise UpdaterError("Actual uploaded-original read did not preserve JPEG bytes.")
    print(
        json.dumps(
            {
                "synthetic_fixture": True,
                "actual_photo_upload": True,
                "actual_original_read": True,
                "actual_album_created": True,
                "actual_face_created": True,
                "image_sha256": expected,
            }
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-compose", required=True)
    args = parser.parse_args()
    seed(args.source_compose)
