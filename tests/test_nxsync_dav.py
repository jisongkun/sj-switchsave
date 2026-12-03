import concurrent.futures
import hashlib
import http.client
import ipaddress
import socket
import ssl
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
from pathlib import Path

from sj_switchsave.nxsync_dav import DAV_PREFIX, NXSyncDAV


class NXSyncDAVTest(unittest.TestCase):
    def setUp(self):
        import bcrypt

        temp = self.enterContext(tempfile.TemporaryDirectory())
        directory = Path(temp)
        self.root = directory / "work"
        self.root.mkdir()
        self.credentials = directory / "credentials"
        self.credentials.mkdir()
        cert = self.credentials / "tls.crt"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
             "-out", str(cert), "-keyout", str(self.credentials / "tls.key")],
            check=True, capture_output=True,
        )
        password_hash = bcrypt.hashpw(b"test", bcrypt.gensalt(rounds=4))
        (self.credentials / "webdav-users").write_bytes(b"switch-oled:$2y$" + password_hash[4:] + b"\n")
        self.tls = ssl.create_default_context(cafile=cert)
        self.server = self.enterContext(NXSyncDAV(
            self.root, self.credentials, "switch-oled", "127.0.0.0/8", ("127.0.0.1", 0)
        ))

    def request(self, method, path, body=None, headers=None, authenticated=True):
        request_headers = dict(headers or {})
        if authenticated:
            request_headers["Authorization"] = "Basic c3dpdGNoLW9sZWQ6dGVzdA=="
        connection = http.client.HTTPSConnection(
            "localhost", self.server.port, context=self.tls, timeout=10
        )
        try:
            connection.request(method, path, body=body, headers=request_headers)
            result = connection.getresponse()
            return result.status, result.headers, result.read()
        finally:
            connection.close()

    def upload(self, path, body, **headers):
        digest = hashlib.sha256(body).hexdigest()
        request_headers = {
            "X-Hash": "sha256",
            "OC-Checksum": f"SHA256:{digest}",
            "OC-Total-Length": str(len(body)),
            "Content-Type": "application/json" if path.endswith(".json") else "application/zip",
            **headers,
        }
        return self.request("PUT", path, body, request_headers)

    def test_environment_requires_credentials_and_tls(self):
        with patch.dict('os.environ', {'SJ_SWITCHSAVE_NXSYNC_DAV_PORT': ''}, clear=True):
            self.assertIsNone(NXSyncDAV.from_environment(self.root))
        with patch.dict('os.environ', {'SJ_SWITCHSAVE_NXSYNC_DAV_PORT': '9443'}, clear=True):
            with self.assertRaises(ValueError):
                NXSyncDAV.from_environment(self.root)
        with patch.dict('os.environ', {
            'SJ_SWITCHSAVE_NXSYNC_DAV_PORT': '9443',
            'SJ_SWITCHSAVE_NXSYNC_DAV_CREDENTIALS': str(self.credentials),
            'SJ_SWITCHSAVE_NXSYNC_DAV_ALLOWED_CIDR': '127.0.0.0/8',
            'SJ_SWITCHSAVE_NXSYNC_DAV_PREFIX': '/custom/dav',
        }, clear=True):
            configured = NXSyncDAV.from_environment(self.root)
            self.assertEqual(configured.prefix, '/custom/dav')
            with patch.dict('os.environ', {'SJ_SWITCHSAVE_NXSYNC_DAV_USER': 'switch-oled', 'SJ_SWITCHSAVE_NXSYNC_DAV_PREFIX': ''}):
                self.assertEqual(NXSyncDAV.from_environment(self.root).prefix, DAV_PREFIX)
            (self.credentials / 'tls.key').unlink()
            with self.assertRaises(OSError):
                NXSyncDAV.from_environment(self.root)

    def test_client_contract(self):
        propfind = b'<d:propfind xmlns:d="DAV:"><d:prop><d:displayname/><d:resourcetype/><d:getcontentlength/><d:getlastmodified/></d:prop></d:propfind>'
        self.assertEqual(self.request("PROPFIND", DAV_PREFIX, propfind, {"Depth": "0"}, False)[0], 401)
        wrong_auth = {"Authorization": "Basic invalid"}
        self.assertEqual(self.request("PROPFIND", DAV_PREFIX, propfind, wrong_auth, False)[0], 401)
        self.assertEqual(self.request("PROPFIND", DAV_PREFIX.upper(), propfind, {"Depth": "0"})[0], 404)
        self.assertEqual(self.request("GET", "/healthz")[0], 404)
        folder = DAV_PREFIX + "/NXSync"
        status, _, body = self.request("PROPFIND", DAV_PREFIX, propfind, {"Depth": "0"})
        self.assertEqual(status, 207)
        self.assertEqual(ET.fromstring(body).findtext(".//{DAV:}href"), DAV_PREFIX + "/")
        for subfolder in [folder, folder + "/SWITCH-OLED", folder + "/_index"]:
            self.assertEqual(self.request("MKCOL", subfolder)[0], 201)
            self.assertEqual(self.request("MKCOL", subfolder)[0], 405)
        for suffix, payload in [("/SWITCH-OLED/test.zip", b"PK\x03\x04archive"), ("/_index/head.json", b'{"head":1}')]:
            path = folder + suffix
            status, headers, _ = self.upload(path, payload, **{"If-None-Match": "*"})
            self.assertEqual(status, 201)
            self.assertEqual(headers["X-Hash-SHA256"], hashlib.sha256(payload).hexdigest())
            status, download_headers, download = self.request(
                "GET", path + "?nxsync_ts=42", headers={"X-Hash": "sha256"}
            )
            self.assertEqual((status, download), (200, payload))
            self.assertEqual(download_headers["X-Hash-SHA256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual((self.root / "NXSync" / suffix.lstrip("/")).read_bytes(), payload)
            self.assertEqual(self.upload(path, b"new", **{"If-None-Match": "*"})[0], 412)
            self.assertEqual(self.upload(path, b"new", **{"OC-Checksum": "SHA256:" + "0" * 64})[0], 400)
            self.assertEqual(self.request("GET", path)[2], payload)
            self.assertEqual(self.upload(path, b"new", **{"If-Match": headers["ETag"]})[0], 204)
            self.assertEqual(self.request("DELETE", path)[0], 204)
            self.assertEqual(self.upload(path, payload, **{"If-Match": "*"})[0], 412)
        status, _, body = self.request("PROPFIND", folder, propfind, {"Depth": "1"})
        self.assertEqual(status, 207)
        self.assertIn(folder + "/_index/", [node.text for node in ET.fromstring(body).iter("{DAV:}href")])
        self.assertEqual(self.request("MKCOL", DAV_PREFIX + "/other")[0], 404)
        self.server.network = ipaddress.ip_network("192.0.2.0/24")
        self.assertEqual(self.request(
            "PROPFIND", DAV_PREFIX, propfind,
            {"Depth": "0", "X-Forwarded-For": "192.0.2.10"},
        )[0], 403)

    def test_concurrent_create_and_symlink(self):
        folder = DAV_PREFIX + "/NXSync"
        self.assertEqual(self.request("MKCOL", folder)[0], 201)
        path = folder + "/same.zip"
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            codes = list(workers.map(
                lambda payload: self.upload(path, payload, **{"If-None-Match": "*"})[0],
                [b"first", b"second"],
            ))
        self.assertEqual(sorted(codes), [201, 412])
        target = self.root / "target"
        target.write_bytes(b"original")
        link = self.root / "NXSync" / "link"
        link.symlink_to(target)
        self.assertEqual(self.upload(folder + "/link", b"different")[0], 403)
        self.assertEqual(target.read_bytes(), b"original")

    def test_disconnect_and_download_during_overwrite(self):
        folder = DAV_PREFIX + "/NXSync"
        self.assertEqual(self.request("MKCOL", folder)[0], 201)
        path = folder + "/snapshot.zip"
        original = b"x" * (4 * 1024 * 1024)
        self.assertEqual(self.upload(path, original)[0], 201)
        interrupted = http.client.HTTPSConnection(
            "localhost", self.server.port, context=self.tls, timeout=10
        )
        interrupted.putrequest("PUT", path)
        interrupted.putheader("Authorization", "Basic c3dpdGNoLW9sZWQ6dGVzdA==")
        interrupted.putheader("Content-Length", "100")
        interrupted.putheader("OC-Total-Length", "100")
        interrupted.putheader("OC-Checksum", "SHA256:" + "0" * 64)
        interrupted.putheader("X-Hash", "sha256")
        interrupted.endheaders(b"incomplete")
        try:
            end = time.monotonic() + 5
            while not list((self.root / "NXSync").glob(".nxsync-dav-*")):
                self.assertLess(time.monotonic(), end)
                time.sleep(0.01)
            interrupted.sock.shutdown(socket.SHUT_RDWR)
        finally:
            interrupted.close()
        self.assertEqual(self.upload(path, b"irrelevant", **{"If-None-Match": "*"})[0], 412)
        self.assertFalse(list((self.root / "NXSync").glob(".nxsync-dav-*")))
        self.assertEqual((self.root / "NXSync/snapshot.zip").read_bytes(), original)

        download = http.client.HTTPSConnection(
            "localhost", self.server.port, context=self.tls, timeout=10
        )
        try:
            download.request("GET", path, headers={
                "Authorization": "Basic c3dpdGNoLW9sZWQ6dGVzdA==", "X-Hash": "sha256",
            })
            response = download.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(self.upload(path, b"replacement")[0], 204)
            self.assertEqual(response.read(), original)
            self.assertEqual(response.getheader("X-Hash-SHA256"), hashlib.sha256(original).hexdigest())
        finally:
            download.close()
        self.assertEqual(self.request("GET", path)[2], b"replacement")
