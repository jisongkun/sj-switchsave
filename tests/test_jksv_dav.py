import base64
import http.client
import socket
import ssl
import subprocess
import time
import tempfile
import unittest
from pathlib import Path

import bcrypt
from sj_switchsave.dav import JKSVDAV


class JKSVDAVTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp) / 'jksv'
        self.root.mkdir()
        self.credentials = Path(self.temp) / 'credentials'
        self.credentials.mkdir()
        hashed = bcrypt.hashpw(b'test', bcrypt.gensalt(rounds=4))
        (self.credentials / 'webdav-users').write_bytes(b'switch:' + hashed + b'\n')
        self.server = self.enterContext(JKSVDAV(self.root, self.credentials, 'switch', '127.0.0.0/8', ('127.0.0.1', 0), prefix='/jksv', allow_http=True))

    def request(self, method, path, body=None, headers=None, auth=True, chunked=False):
        c = http.client.HTTPConnection('127.0.0.1', self.server.port, timeout=5)
        h = dict(headers or {})
        if auth:
            h['Authorization'] = 'Basic ' + base64.b64encode(b'switch:test').decode()
        try:
            c.request(method, path, body, h, encode_chunked=chunked)
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    def test_jksv_client_protocol(self):
        self.assertEqual(self.request('PROPFIND', '/jksv/', headers={'Depth':'1'}, auth=False)[0], 401)
        self.assertEqual(self.request('MKCOL', '/jksv/Game')[0], 201)
        self.assertEqual(self.request('PUT', '/jksv/Game/save.zip', b'payload')[0], 201)
        self.assertEqual(self.request('GET', '/jksv/Game/save.zip'), (200, b'payload'))
        self.assertEqual(self.request('PROPFIND', '/jksv/Game', headers={'Depth':'1'})[0], 207)
        destination = f'http://127.0.0.1:{self.server.port}/jksv/Game/renamed.zip'
        self.assertEqual(self.request('MOVE', '/jksv/Game/save.zip', headers={'Destination':destination})[0], 201)
        self.assertEqual(self.request('MOVE', '/jksv/Game/renamed.zip', headers={'Destination':f'http://127.0.0.1:{self.server.port}/other/stolen'})[0], 403)
        self.assertEqual(self.request('GET', '/jksv/%2e%2e/outside')[0], 404)
        self.assertEqual(self.request('DELETE', '/jksv/Game/renamed.zip')[0], 204)

    def test_chunked_put_and_symlink(self):
        self.assertEqual(self.request('PUT', '/jksv/file', [b'first', b'second'], chunked=True)[0], 201)
        self.assertEqual((self.root / 'file').read_bytes(), b'firstsecond')
        outside = Path(self.temp) / 'outside'
        outside.write_text('outside')
        (self.root / 'link').symlink_to(outside)
        self.assertEqual(self.request('PUT', '/jksv/link', b'bad')[0], 403)
        self.assertEqual(outside.read_text(), 'outside')

    def test_incomplete_upload_keeps_existing_file(self):
        self.assertEqual(self.request('PUT', '/jksv/file', b'original')[0], 201)
        c = http.client.HTTPConnection('127.0.0.1', self.server.port, timeout=5)
        c.putrequest('PUT', '/jksv/file')
        c.putheader('Authorization', 'Basic ' + base64.b64encode(b'switch:test').decode())
        c.putheader('Content-Length', '100')
        c.endheaders(b'incomplete')
        deadline = time.monotonic() + 5
        while not list(self.root.glob('.nxsync-dav-*')):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        c.sock.shutdown(socket.SHUT_RDWR)
        c.close()
        self.assertEqual(self.request('PUT', '/jksv/other', b'x')[0], 201)
        self.assertEqual((self.root / 'file').read_bytes(), b'original')
        self.assertFalse(list(self.root.glob('.nxsync-dav-*')))

    def test_https_listener(self):
        cert = self.credentials / 'tls.crt'
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                        '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost',
                        '-out', str(cert), '-keyout', str(self.credentials / 'tls.key')],
                       check=True, capture_output=True)
        with JKSVDAV(self.root, self.credentials, 'switch', '127.0.0.0/8', ('127.0.0.1', 0)) as server:
            c = http.client.HTTPSConnection('localhost', server.port, context=ssl.create_default_context(cafile=cert), timeout=5)
            try:
                c.request('PROPFIND', '/jksv/', headers={'Depth': '1', 'Authorization': 'Basic ' + base64.b64encode(b'switch:test').decode()})
                response = c.getresponse()
                self.assertEqual(response.status, 207)
                response.read()
            finally:
                c.close()

    def test_tls_required_by_default(self):
        with self.assertRaises((OSError, ValueError)):
            JKSVDAV(self.root, self.credentials, 'switch', '127.0.0.0/8', ('127.0.0.1', 0))


if __name__ == '__main__':
    unittest.main()
