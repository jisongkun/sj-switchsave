#!/usr/bin/env python3
"""Round-trip native save bytes through two disposable Syncthing containers."""

import json
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.request import Request, urlopen
import uuid
import xml.etree.ElementTree as ET

from sj_switchsave.app import Config
from sj_switchsave.sync import _head_revision, _import_payload_directory, run_sync
from sj_switchsave.store import select_head

suffix = "sj-st-" + uuid.uuid4().hex[:8]
network = suffix
nodes = [suffix + "-device", suffix + "-mount"]
title = "0100123412341234"
profile = "switch-default"


def docker(*args):
    return subprocess.check_output(["docker", *args], stderr=subprocess.STDOUT).decode()


def wait_for(check):
    for _ in range(160):
        try:
            result = check()
            if result:
                return result
        except (OSError, ET.ParseError):
            pass
        time.sleep(.25)
    raise RuntimeError("Syncthing test timed out")


docker("network", "create", network)
try:
    with tempfile.TemporaryDirectory(prefix=suffix) as directory:
        root = Path(directory)
        shares = {}
        endpoints = {}
        for node in nodes:
            (root / node).mkdir()
            shared = root / node / "share"
            shared.mkdir()
            root.joinpath(node).chmod(0o777)
            shared.chmod(0o777)
            shares[node] = shared
            docker("run", "-d", "--rm", "--name", node, "--network", network,
                   "-p", "127.0.0.1::8384", "-v", f"{root / node}:/var/syncthing",
                   "syncthing/syncthing:2.1.7")
            port = docker("port", node, "8384/tcp").strip().rsplit(":", 1)[1]
            def query_key():
                doc = ET.parse(root / node / "config/config.xml")
                return doc.findtext("./gui/apikey")
            endpoints[node] = (port, wait_for(query_key))

        def api(node, path, method="GET", body=None):
            port, key = endpoints[node]
            query = Request(f"http://127.0.0.1:{port}/rest{path}", method=method,
                            headers={"X-API-Key": key, "Content-Type": "application/json"},
                            data=json.dumps(body).encode() if body is not None else None)
            with urlopen(query, timeout=2) as response:
                return json.loads(response.read() or "{}")

        ids = {node: wait_for(lambda: api(node, "/system/status"))["myID"] for node in nodes}
        for node, peer in (nodes, nodes[::-1]):
            config = api(node, "/config")
            config["options"].update(
                globalAnnounceEnabled=False, localAnnounceEnabled=False, relaysEnabled=False, natEnabled=False,
            )
            api(node, "/config", "PUT", config)
            api(node, "/config/devices", "POST", {"deviceID": ids[peer], "name": "peer", "addresses": [f"tcp://{peer}:22000"]})
            api(node, "/config/folders", "POST", {
                "id": "switch-test", "label": "Switch test", "path": "/var/syncthing/share",
                "type": "sendreceive", "rescanIntervalS": 1,
                "devices": [{"deviceID": ids[node]}, {"deviceID": ids[peer]}],
            })
        wait_for(lambda: api(nodes[0], "/system/connections")["connections"].get(ids[nodes[1]], {}).get("connected"))
        remote = shares[nodes[0]] / title / profile / "system"
        server = shares[nodes[1]] / title / profile / "system"
        remote.parent.mkdir(parents=True)
        remote.write_bytes(b"from-device")
        wait_for(lambda: server.exists() and server.read_bytes() == b"from-device")
        mounts = {name: root / name for name in ("state", "common_switch", "jksv", "emulator")}
        for mount in mounts.values():
            mount.mkdir()
        mounts["switch_exports"] = shares[nodes[1]]
        cfg = Config(mounts, None, None, "missing", "test", None, "missing", min_free_bytes=0)
        run_sync(cfg)
        run_sync(cfg)
        head = _head_revision(cfg, title, profile)
        assert (mounts["common_switch"] / head["common_relative_path"] / "data/system").read_bytes() == b"from-device"
        source = mounts["state"] / "test-source"
        source.mkdir()
        (source / "system").write_bytes(b"back-to-device")
        result = _import_payload_directory(cfg, source, title, profile, source_kind="test",
                                           source_mount_id="state", source_time=None)
        select_head(cfg, title, profile, result["revision_id"])
        run_sync(cfg)
        run_sync(cfg)
        wait_for(lambda: remote.read_bytes() == b"back-to-device")
        print("Syncthing 2.1.7 real two-peer transfer passed: device to Common to device")
finally:
    for node in nodes:
        subprocess.run(["docker", "stop", node], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    docker("network", "rm", network)
