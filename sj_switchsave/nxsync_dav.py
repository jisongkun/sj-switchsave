"""HTTPS WebDAV listener for the existing NXSync workspace."""

import hashlib
import hmac
import ipaddress
import os
import re
import stat
import ssl
import tempfile
import threading
from pathlib import Path

import bcrypt
from cheroot.ssl.builtin import BuiltinSSLAdapter
from cheroot.wsgi import Server
from wsgidav import util
from wsgidav.dav_error import DAVError
from wsgidav.dav_provider import DAVNonCollection
from wsgidav.dc.base_dc import BaseDomainController
from wsgidav.error_printer import ErrorPrinter
from wsgidav.fs_dav_provider import FileResource, FilesystemProvider, FolderResource
from wsgidav.http_authenticator import HTTPAuthenticator
from wsgidav.mw.base_mw import BaseMiddleware
from wsgidav.request_resolver import RequestResolver
from wsgidav.wsgidav_app import WsgiDAVApp

DAV_PREFIX = "/remote.php/dav/files/switch-oled"
METHODS = frozenset({"OPTIONS", "PROPFIND", "MKCOL", "GET", "HEAD", "PUT", "DELETE"})
MUTATIONS = frozenset({"MKCOL", "PUT", "DELETE"})
HASH_PATTERN = re.compile(r"SHA256:([0-9a-f]{64})", re.IGNORECASE)
BCRYPT_PATTERN = re.compile(rb"\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}")


def _hidden(name):
    return name.startswith(".nxsync-")


class _SnapshotFile(FileResource):
    """Keep GET metadata, checksum, and body on one file descriptor."""

    def __init__(self, path, environ, target):
        DAVNonCollection.__init__(self, path, environ)
        self.name = target.name
        descriptor = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        self.content = os.fdopen(descriptor, "rb")
        environ["nxsync.download"] = self.content
        self.file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(self.file_stat.st_mode):
            raise DAVError(403)

    def get_etag(self):
        info = self.file_stat
        return f"{info.st_ino}-{info.st_mtime}-{info.st_size}"

    def get_content(self):
        return self.content

    def finalize_headers(self, environ, response_headers):
        if environ.get("HTTP_X_HASH", "").lower() == "sha256" and "HTTP_RANGE" not in environ:
            digest = hashlib.file_digest(self.content, "sha256").hexdigest()
            self.content.seek(0)
            response_headers.append(("X-Hash-SHA256", digest))


class _WorkspaceFolder(FolderResource):
    def get_member_names(self):
        names = super().get_member_names()
        if self.path in ("", "/"):
            return [name for name in names if name == "NXSync"]
        return [name for name in names if not _hidden(name)]


class _Workspace(FilesystemProvider):
    def get_resource_inst(self, path, environ):
        target = self.target(path)
        try:
            mode = target.lstat().st_mode
            if stat.S_ISDIR(mode):
                return _WorkspaceFolder(path, environ, str(target))
            if stat.S_ISREG(mode):
                if environ["REQUEST_METHOD"] in {"GET", "HEAD"}:
                    return _SnapshotFile(path, environ, target)
                return FileResource(path, environ, str(target))
        except FileNotFoundError:
            return None
        raise DAVError(403)

    def target(self, path):
        parts = path.strip("/").split("/") if path.strip("/") else []
        if parts and parts[0] != "NXSync":
            raise DAVError(404)
        target = Path(self.root_folder_path)
        for part in parts:
            if part in {"", ".", ".."} or _hidden(part):
                raise DAVError(404)
            target = target / part
            if target.is_symlink():
                raise DAVError(403)
        return target


def _load_hash(file, user):
    account = user.encode() + b":"
    matches = [line[len(account):] for line in file.read_bytes().splitlines()
               if line.startswith(account)]
    if len(matches) != 1 or not BCRYPT_PATTERN.fullmatch(matches[0]):
        raise ValueError("NXSync DAV requires one bcrypt htpasswd entry for its configured account")
    try:
        bcrypt.checkpw(b"", matches[0])
    except ValueError as exc:
        raise ValueError("NXSync DAV bcrypt credential is invalid") from exc
    return matches[0]


class _BcryptAccount(BaseDomainController):
    def __init__(self, wsgidav_app, config):
        super().__init__(wsgidav_app, config)
        credential_file, self.user = config["nxsync_account"]
        self.password_hash = _load_hash(credential_file, self.user)

    def get_domain_realm(self, path_info, environ):
        return DAV_PREFIX

    def require_authentication(self, realm, environ):
        return True

    def supports_http_digest_auth(self):
        return False

    def basic_auth_user(self, realm, user_name, password, environ):
        password_bytes = password.encode()
        return (hmac.compare_digest(self.user.encode(), user_name.encode())
                and len(password_bytes) <= 72
                and bcrypt.checkpw(password_bytes, self.password_hash))


class _BasicAuthenticator(HTTPAuthenticator):
    def handle_basic_auth_request(self, environ, start_response):
        try:
            return super().handle_basic_auth_request(environ, start_response)
        except ValueError:
            return self.send_basic_auth_response(environ, start_response)


class _VerifiedUpload(BaseMiddleware):
    def __init__(self, wsgidav_app, next_app, config):
        super().__init__(wsgidav_app, next_app, config)
        self.mutations = threading.Lock()

    def __call__(self, environ, start_response):
        method = environ["REQUEST_METHOD"]
        path = environ["PATH_INFO"]
        provider = environ["wsgidav.provider"]
        if method not in MUTATIONS:
            return self.next_app(environ, start_response)
        with self.mutations:
            target = provider.target(path)
            if path.rstrip("/") in ("", "/NXSync") and (method != "MKCOL" or target.name != "NXSync"):
                raise DAVError(403)
            if method == "DELETE" and target.is_dir():
                raise DAVError(403)
            if method == "PUT":
                return self._put(environ, start_response, provider, path, target)
            # Resolver dispatches while iterating. Keep collection and deletion
            # changes serialized with publication of verified uploads.
            app_iter = self.next_app(environ, start_response)
            try:
                return list(app_iter)
            finally:
                if hasattr(app_iter, "close"):
                    app_iter.close()

    def _put(self, environ, start_response, provider, path, target):
        if "HTTP_CONTENT_RANGE" in environ or "HTTP_CONTENT_ENCODING" in environ:
            raise DAVError(400)
        checksum = HASH_PATTERN.fullmatch(environ.get("HTTP_OC_CHECKSUM", ""))
        length = environ.get("CONTENT_LENGTH", "")
        if (not checksum or environ.get("HTTP_X_HASH", "").lower() != "sha256"
                or not re.fullmatch(r"[0-9]{1,19}", length)
                or environ.get("HTTP_OC_TOTAL_LENGTH") != length):
            raise DAVError(400, "NXSync checksum and upload lengths are required")
        size = int(length)
        expected = checksum[1].lower()
        resource = provider.get_resource_inst(path, environ)
        if resource and resource.is_collection:
            raise DAVError(405)
        if not target.parent.is_dir():
            raise DAVError(409)
        if resource:
            util.evaluate_http_conditionals(
                resource, int(resource.get_last_modified()), resource.get_etag(), environ
            )
        elif "HTTP_IF_MATCH" in environ:
            raise DAVError(412)

        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".nxsync-dav-", delete=False) as output:
                temp = Path(output.name)
                remaining = size
                while remaining:
                    try:
                        data = environ["wsgi.input"].read(min(remaining, 1024 * 1024))
                    except OSError as exc:
                        raise DAVError(400, "Interrupted upload") from exc
                    if not data:
                        raise DAVError(400, "Incomplete upload")
                    output.write(data)
                    remaining -= len(data)
                environ["wsgidav.some_input_read"] = 1
                environ["wsgidav.all_input_read"] = 1
                output.flush()
                os.fsync(output.fileno())
            with temp.open("rb") as stored:
                actual = hashlib.file_digest(stored, "sha256").hexdigest()
                if os.fstat(stored.fileno()).st_size != size or not hmac.compare_digest(actual, expected):
                    raise DAVError(400, "Uploaded bytes do not match the NXSync checksum")
            os.replace(temp, target)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

        etag = util.get_file_etag(str(target))
        return util.send_status_response(
            environ, start_response, 204 if resource else 201,
            add_headers=[("ETag", f'"{etag}"'), ("X-Hash-SHA256", actual)],
        )


class NXSyncDAV:
    def __init__(self, root, credentials, user, allowed_cidr, bind, prefix=DAV_PREFIX):
        if not root.is_dir() or root.is_symlink():
            raise ValueError("NXSync DAV requires the existing NXSync workspace directory")
        self.network = ipaddress.IPv4Network(allowed_cidr)
        if not prefix.startswith("/") or prefix.endswith("/") or any(p in {"", ".", ".."} for p in prefix[1:].split("/")):
            raise ValueError("Invalid DAV prefix")
        self.prefix = prefix
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(credentials / "tls.crt"), str(credentials / "tls.key"))
        self.app = WsgiDAVApp({
            "provider_mapping": {prefix: _Workspace(str(root.resolve()))},
            "middleware_stack": [ErrorPrinter, _BasicAuthenticator, _VerifiedUpload, RequestResolver],
            "http_authenticator": {
                "domain_controller": _BcryptAccount,
                "accept_basic": True,
                "accept_digest": False,
                "default_to_digest": False,
            },
            "nxsync_account": (credentials / "webdav-users", user),
            "lock_storage": False,
            "property_manager": None,
            "dir_browser": {"enable": False},
            "verbose": 1,
            "suppress_version_info": True,
        })
        self.server = Server(bind, self._serve, numthreads=4, timeout=15)
        self.server.ssl_adapter = BuiltinSSLAdapter(
            str(credentials / "tls.crt"), str(credentials / "tls.key")
        )
        self.thread = threading.Thread(name="gamevaultops-nxsync-dav", target=self.server.serve, daemon=True)

    @classmethod
    def from_environment(cls, root):
        port_value = os.getenv("SJ_SWITCHSAVE_NXSYNC_DAV_PORT")
        if not port_value:
            return None
        credentials = os.getenv("SJ_SWITCHSAVE_NXSYNC_DAV_CREDENTIALS")
        allowed_cidr = os.getenv("SJ_SWITCHSAVE_NXSYNC_DAV_ALLOWED_CIDR")
        user = os.getenv("SJ_SWITCHSAVE_NXSYNC_DAV_USER", "switch-oled")
        if not credentials or not allowed_cidr or root is None or not re.fullmatch(r"[A-Za-z0-9_-]+", user):
            raise ValueError("NXSync DAV requires a workspace, credentials directory, account and LAN CIDR")
        port = int(port_value)
        if not 1 <= port <= 65535:
            raise ValueError("NXSync DAV port is out of range")
        network = ipaddress.IPv4Network(allowed_cidr)
        prefix = os.getenv("SJ_SWITCHSAVE_NXSYNC_DAV_PREFIX") or f"/remote.php/dav/files/{user}"
        return cls(root, Path(credentials), user, network, ("0.0.0.0", port), prefix)

    def _serve(self, environ, start_response):
        path = environ["PATH_INFO"]
        method = environ["REQUEST_METHOD"]
        if ipaddress.ip_address(environ["REMOTE_ADDR"]) not in self.network:
            status = "403 Forbidden"
        elif not (path == self.prefix or path.startswith(self.prefix + "/")):
            status = "404 Not Found"
        elif "//" in path or any(part in {".", ".."} for part in path.split("/")):
            status = "404 Not Found"
        elif method not in METHODS:
            status = "405 Method Not Allowed"
        else:
            app_iter = self.app(environ, start_response)
            try:
                yield from app_iter
            finally:
                app_iter.close()
                if content := environ.pop("nxsync.download", None):
                    content.close()
            return
        start_response(status, [("Content-Length", "0"), ("Connection", "close")])
        yield b""

    @property
    def port(self):
        return self.server.bind_addr[1]

    def __enter__(self):
        self.server.prepare()
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.server.stop()
        self.thread.join()
