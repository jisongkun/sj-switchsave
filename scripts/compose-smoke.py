#!/usr/bin/env python3
"""Build and exercise the Docker image using only disposable data and accounts."""

import base64
import hashlib
import http.client
import io
import json
import os
import re
import socket
import ssl
import struct
import subprocess
import tempfile
import time
import urllib.parse
import uuid
import zipfile
from pathlib import Path

import bcrypt


REPO = Path(__file__).resolve().parents[1]
TITLE = "0100123412341234"
AUTH = "Basic " + base64.b64encode(b"test:compose-smoke").decode()


def free_ports():
    with socket.socket() as web, socket.socket() as jksv, socket.socket() as nxsync:
        for listener in (web, jksv, nxsync):
            listener.bind(("127.0.0.1", 0))
        return [listener.getsockname()[1] for listener in (web, jksv, nxsync)]


def request(port, path, method="GET", data=None, headers=None, context=None, authenticated=True):
    connection = (
        http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=4)
        if context else http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    )
    try:
        supplied = {"Authorization": AUTH} if authenticated else {}
        connection.request(method, path, data, {**supplied, **(headers or {})})
        response = connection.getresponse()
        return response.status, response.headers, response.read()
    finally:
        connection.close()


def wait_for(probe):
    for _ in range(100):
        try:
            if result := probe():
                return result
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(0.2)
    raise AssertionError("Timed out waiting for the service")


def offline(port):
    try:
        request(port, "/")
    except (OSError, http.client.HTTPException):
        return
    raise AssertionError(f"Unexpected listener on port {port}")


def jksv_archive():
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        metadata = struct.pack(
            "<IBQ16sQBBHQQIqqQB", 0x56534B4A, 1, int(TITLE, 16),
            bytes.fromhex("0123456789abcdef0123456789abcdef"), 0, 1, 0, 0,
            1, 1700000000, 0, 1024, 1024, 1, 1,
        )
        archive.writestr(".nx_save_meta.bin", metadata)
        archive.writestr("save.dat", b"JKSV fixture")
    return payload.getvalue()


def main():
    with tempfile.TemporaryDirectory(prefix="sj-compose-smoke-") as directory:
        root = Path(directory)
        for name in ("common", "jksv", "eden", "nxsync", "exports", "peanuts", "state", "secrets"):
            path = root / name
            path.mkdir()
            path.chmod(0o777)
        secret = root / "secrets"
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(secret / "tls.key"), "-out", str(secret / "tls.crt"),
            "-days", "1", "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
        ], check=True, capture_output=True)
        (secret / "tls.key").chmod(0o644)
        (secret / "webdav-users").write_bytes(b"test:" + bcrypt.hashpw(b"compose-smoke", bcrypt.gensalt()) + b"\n")
        (secret / "dashboard").write_text("compose-smoke")
        tls = ssl.create_default_context(cafile=str(secret / "tls.crt"))
        web, jksv, nxsync = free_ports()
        project = "sj-saves-smoke-" + uuid.uuid4().hex[:8]
        env = {
            "SJ_SWITCHSAVE_IMAGE": project,
            "SJ_SWITCHSAVE_COMMON_SWITCH_HOST_PATH": root / "common",
            "SJ_SWITCHSAVE_JKSV_HOST_PATH": root / "jksv",
            "SJ_SWITCHSAVE_EMULATOR_HOST_PATH": root / "eden",
            "SJ_SWITCHSAVE_NXSYNC_HOST_PATH": root / "nxsync",
            "SJ_SWITCHSAVE_SWITCH_EXPORTS_HOST_PATH": root / "exports",
            "SJ_SWITCHSAVE_PEANUTS_NATIVE_HOST_PATH": root / "peanuts",
            "SJ_SWITCHSAVE_STATE_HOST_PATH": root / "state",
            "SJ_SWITCHSAVE_SECRETS_HOST_PATH": secret,
            "SJ_SWITCHSAVE_PORT": web,
            "SJ_SWITCHSAVE_JKSV_DAV_HOST_PORT": jksv,
            "SJ_SWITCHSAVE_NXSYNC_DAV_HOST_PORT": nxsync,
            "SJ_SWITCHSAVE_WEB_USERNAME": "test",
            "SJ_SWITCHSAVE_WEB_PASSWORD_FILE": "/run/secrets/dashboard",
            "SJ_SWITCHSAVE_SYNC_ENABLED": "false",
            "SJ_SWITCHSAVE_MIN_FREE_BYTES": 0,
            "SJ_SWITCHSAVE_WEB_UPLOAD_MAX_BYTES": 4096,
        }
        env_file = root / "compose.env"
        compose = ["docker", "compose", "--project-directory", str(REPO), "--env-file", str(env_file), "-p", project]
        cli_env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("SJ_SWITCHSAVE_", "ROMM_", "AEROFOIL_", "COMPOSE_")) and key not in ("PUID", "PGID")
        }

        def update(**options):
            env.update(options)
            env_file.write_text("".join(f"{key}={value}\n" for key, value in env.items()))

        def command(*arguments):
            subprocess.run([*compose, *arguments], cwd=REPO, env=cli_env, check=True)

        def web_ready():
            return request(web, "/healthz", authenticated=False)[0] == 200

        update()
        try:
            command("up", "-d", "--build", "--wait")
            assert web_ready()
            offline(jksv)
            offline(nxsync)
            status, _, page = request(web, "/saves/upload")
            assert status == 200 and b'data-max-bytes="4096"' in page
            token = re.search(rb'name="csrf_token" value="([^"]+)"', page)[1].decode()
            upload_headers = {"Content-Type": "application/zip", "X-CSRF-Token": token}
            assert request(web, "/api/save-upload", "POST", b"0" * 4097, upload_headers)[0] == 413
            upload_archive = io.BytesIO()
            with zipfile.ZipFile(upload_archive, "w") as archive:
                archive.writestr("0100999988887777/save.dat", b"Browser fixture")
            status, _, response = request(
                web, "/api/save-upload",
                "POST", upload_archive.getvalue(), upload_headers,
            )
            assert status == 201
            uploaded, = json.loads(response)["items"]
            assert uploaded["current"]
            status, _, archive_data = request(web, uploaded["history_url"] + "/head.zip")
            assert status == 200
            with zipfile.ZipFile(io.BytesIO(archive_data)) as archive:
                assert archive.read("save.dat") == b"Browser fixture"
            # A non-default internal DAV port verifies the same value is used by Docker and the listener.
            update(
                SJ_SWITCHSAVE_JKSV_DAV_PORT=18766,
                SJ_SWITCHSAVE_JKSV_DAV_USER="test",
                SJ_SWITCHSAVE_JKSV_DAV_CREDENTIALS="/run/secrets",
                SJ_SWITCHSAVE_JKSV_DAV_ALLOWED_CIDR="0.0.0.0/0",
                SJ_SWITCHSAVE_JKSV_DAV_PUBLIC_URL=f"https://127.0.0.1:{jksv}/jksv",
            )
            command("up", "-d", "--wait")
            offline(nxsync)
            assert request(jksv, "/jksv/", "PROPFIND", context=tls, authenticated=False)[0] == 401
            assert request(jksv, "/jksv/", "PROPFIND", headers={"Depth": "0"}, context=tls)[0] == 207
            target = f"/jksv/{TITLE}"
            assert request(jksv, target, "MKCOL", context=tls)[0] == 201
            assert request(jksv, target + "/uploaded.zip", "PUT", jksv_archive(), context=tls)[0] == 201
            for _ in range(3):
                page = request(web, "/")[2].decode()
                csrf = re.search(r'name="csrf_token" value="([^"]+)"', page)[1]
                before = json.loads(request(web, "/api/status")[2])["worker"]["last_run"]
                form = urllib.parse.urlencode({"csrf_token": csrf})
                assert request(web, "/api/sync-now", "POST", form, {"Content-Type": "application/x-www-form-urlencoded"})[0] == 303

                def completed():
                    run = json.loads(request(web, "/api/status")[2])["worker"]["last_run"]
                    return run and run["completed_at"] and (before is None or run["id"] > before["id"])

                wait_for(completed)
            path = f"/saves/{TITLE}/switch-default"
            history = json.loads(request(web, "/api" + path)[2])
            assert len(history["revisions"]) == 1
            status, _, zip_bytes = request(web, path + "/head.zip")
            assert status == 200
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
                assert archive.read("save.dat") == b"JKSV fixture"
            assert request(web, path + "/head.zip", authenticated=False)[0] == 401
            update(
                SJ_SWITCHSAVE_JKSV_DAV_PORT="",
                SJ_SWITCHSAVE_NXSYNC_DAV_PORT=9443,
                SJ_SWITCHSAVE_NXSYNC_ROOT="/mnt/saves/nxsync",
                SJ_SWITCHSAVE_NXSYNC_DAV_USER="test",
                SJ_SWITCHSAVE_NXSYNC_DAV_CREDENTIALS="/run/secrets",
                SJ_SWITCHSAVE_NXSYNC_DAV_ALLOWED_CIDR="0.0.0.0/0",
            )
            command("up", "-d", "--wait")
            offline(jksv)
            dav = "/remote.php/dav/files/test/NXSync"
            assert request(nxsync, dav, "MKCOL", context=tls)[0] == 201
            payload = b"checksum canary"
            digest = hashlib.sha256(payload).hexdigest()
            headers = {"OC-Checksum": "SHA256:" + digest, "OC-Total-Length": str(len(payload)), "X-Hash": "sha256"}
            assert request(nxsync, dav + "/test.bin", "PUT", payload, headers, tls)[0] == 201
            status, received, data = request(nxsync, dav + "/test.bin", headers={"X-Hash": "sha256"}, context=tls)
            assert status == 200 and received["X-Hash-SHA256"] == digest and data == payload
            assert request(nxsync, dav + "/test.bin", "PUT", b"x" * len(payload), headers, tls)[0] == 400
            update(SJ_SWITCHSAVE_JKSV_DAV_PORT=18766, SJ_SWITCHSAVE_SYNC_PAUSED="true")
            command("up", "-d", "--wait")
            command("restart", "app")
            wait_for(web_ready)
            assert request(jksv, target + "/uploaded.zip", context=tls)[0] == 200
            assert request(nxsync, dav + "/test.bin", context=tls)[2] == payload
            assert json.loads(request(web, "/api" + path)[2])["head_revision_id"] == history["head_revision_id"]
            print("Compose smoke passed: default launch, independent DAV, TLS, auth, revision download, dedup, restart.")
        except Exception:
            command("logs", "--tail", "80")
            raise
        finally:
            command("down", "--volumes", "--rmi", "all")


if __name__ == "__main__":
    main()
