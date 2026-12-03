"""A separate, confined WebDAV endpoint for the JKSV client."""
import ipaddress
import os
import re
import ssl
import tempfile
import threading
from pathlib import Path
from urllib.parse import unquote, urlsplit

from cheroot.ssl.builtin import BuiltinSSLAdapter
from cheroot.wsgi import Server
from wsgidav import util
from wsgidav.dav_error import DAVError
from wsgidav.error_printer import ErrorPrinter
from wsgidav.fs_dav_provider import FilesystemProvider, FolderResource
from wsgidav.mw.base_mw import BaseMiddleware
from wsgidav.request_resolver import RequestResolver
from wsgidav.wsgidav_app import WsgiDAVApp

from .nxsync_dav import _BasicAuthenticator, _BcryptAccount, _Workspace, _SnapshotFile


class _JKSVFolder(FolderResource):
    def get_member_names(self):
        return [name for name in super().get_member_names() if not name.startswith('.nxsync-')]


class _JKSVWorkspace(_Workspace):
    def target(self, path):
        target = Path(self.root_folder_path)
        for part in path.strip('/').split('/') if path.strip('/') else []:
            if part in {'', '.', '..'} or part.startswith('.nxsync-'):
                raise DAVError(404)
            target = target / part
            if target.is_symlink():
                raise DAVError(403)
        return target

    def get_resource_inst(self, path, environ):
        result = super().get_resource_inst(path, environ)
        if result is not None and result.is_collection:
            return _JKSVFolder(path, environ, str(self.target(path)))
        return result


class _AtomicUpload(BaseMiddleware):
    def __init__(self, app, next_app, config):
        super().__init__(app, next_app, config)
        self.lock = threading.Lock()

    def __call__(self, environ, start_response):
        method = environ['REQUEST_METHOD']
        if method not in {'PUT', 'DELETE', 'MKCOL', 'MOVE'}:
            return self.next_app(environ, start_response)
        with self.lock:
            provider = environ['wsgidav.provider']
            path = environ['PATH_INFO']
            target = provider.target(path)
            if path.strip('/') == '':
                raise DAVError(403)
            if method == 'MOVE':
                dest = urlsplit(environ.get('HTTP_DESTINATION', ''))
                prefix = provider.share_path
                dest_path = unquote(dest.path)
                if not dest_path.startswith(prefix + '/') or dest.query or dest.fragment:
                    raise DAVError(403)
                provider.target(dest_path[len(prefix):])
            if method in {'MOVE', 'DELETE'} and target.is_dir():
                if any(item.is_symlink() for item in target.rglob('*')):
                    raise DAVError(403)
            if method == 'PUT':
                return self.put(environ, start_response, provider, path, target)
            result = self.next_app(environ, start_response)
            try:
                return list(result)
            finally:
                if hasattr(result, 'close'):
                    result.close()

    def put(self, environ, start_response, provider, path, target):
        length = environ.get('CONTENT_LENGTH', '')
        terminated = environ.get('wsgi.input_terminated', False)
        if 'HTTP_CONTENT_RANGE' in environ or 'HTTP_CONTENT_ENCODING' in environ:
            raise DAVError(400)
        if length and not re.fullmatch(r'[0-9]{1,19}', length):
            raise DAVError(400)
        if not length and not terminated:
            raise DAVError(411)
        resource = provider.get_resource_inst(path, environ)
        if resource and resource.is_collection:
            raise DAVError(405)
        if not target.parent.is_dir():
            raise DAVError(409)
        if resource:
            util.evaluate_http_conditionals(resource, int(resource.get_last_modified()), resource.get_etag(), environ)
        elif 'HTTP_IF_MATCH' in environ:
            raise DAVError(412)
        remaining = int(length) if length else None
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix='.nxsync-dav-', delete=False) as output:
                temp = Path(output.name)
                while remaining is None or remaining:
                    try:
                        chunk = environ['wsgi.input'].read(1024 * 1024 if remaining is None else min(remaining, 1024 * 1024))
                    except (OSError, ValueError) as exc:
                        raise DAVError(400, 'Interrupted upload') from exc
                    if not chunk:
                        if remaining is not None and remaining:
                            raise DAVError(400, 'Incomplete upload')
                        break
                    output.write(chunk)
                    if remaining is not None:
                        remaining -= len(chunk)
                environ['wsgidav.some_input_read'] = 1
                environ['wsgidav.all_input_read'] = 1
                output.flush()
                os.fsync(output.fileno())
            os.replace(temp, target)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
        return util.send_status_response(environ, start_response, 204 if resource else 201,
                                         add_headers=[('ETag', '"' + util.get_file_etag(str(target)) + '"')])


class JKSVDAV:
    def __init__(self, root, credentials, user, allowed_cidr, bind, prefix='/jksv', allow_http=False):
        if not root.is_dir() or root.is_symlink():
            raise ValueError('JKSV DAV requires an existing workspace directory')
        if not prefix.startswith('/') or prefix.endswith('/') or any(p in {'', '.', '..'} for p in prefix[1:].split('/')):
            raise ValueError('Invalid DAV prefix')
        self.prefix = prefix
        self.network = ipaddress.IPv4Network(allowed_cidr)
        if not allow_http:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(str(credentials / 'tls.crt'), str(credentials / 'tls.key'))
        self.app = WsgiDAVApp({
            'provider_mapping': {prefix: _JKSVWorkspace(str(root.resolve()))},
            'middleware_stack': [ErrorPrinter, _BasicAuthenticator, _AtomicUpload, RequestResolver],
            'http_authenticator': {'domain_controller': _BcryptAccount, 'accept_basic': True, 'accept_digest': False, 'default_to_digest': False},
            'nxsync_account': (credentials / 'webdav-users', user),
            'lock_storage': False, 'property_manager': None,
            'dir_browser': {'enable': False}, 'verbose': 1, 'suppress_version_info': True,
        })
        self.server = Server(bind, self._serve, numthreads=4, timeout=15)
        if not allow_http:
            self.server.ssl_adapter = BuiltinSSLAdapter(str(credentials / 'tls.crt'), str(credentials / 'tls.key'))
        self.thread = threading.Thread(name='sj-switchsave-jksv-dav', target=self.server.serve, daemon=True)

    @classmethod
    def from_environment(cls, root):
        port_value = os.getenv('SJ_SWITCHSAVE_JKSV_DAV_PORT')
        if not port_value:
            return None
        credentials = os.getenv('SJ_SWITCHSAVE_JKSV_DAV_CREDENTIALS')
        cidr = os.getenv('SJ_SWITCHSAVE_JKSV_DAV_ALLOWED_CIDR')
        user = os.getenv('SJ_SWITCHSAVE_JKSV_DAV_USER', 'switch')
        if not root or not credentials or not cidr or not re.fullmatch(r'[A-Za-z0-9_-]+', user):
            raise ValueError('JKSV DAV requires a workspace, credentials, account and CIDR')
        port = int(port_value)
        if not 1 <= port <= 65535:
            raise ValueError('JKSV DAV port is out of range')
        http = os.getenv('SJ_SWITCHSAVE_JKSV_DAV_ALLOW_HTTP', 'false').lower()
        if http not in {'true', 'false'}:
            raise ValueError('JKSV DAV ALLOW_HTTP must be true or false')
        return cls(root, Path(credentials), user, cidr, ('0.0.0.0', port),
                   prefix=os.getenv('SJ_SWITCHSAVE_JKSV_DAV_PREFIX') or '/jksv', allow_http=http == 'true')

    def _serve(self, environ, start_response):
        path, method = environ['PATH_INFO'], environ['REQUEST_METHOD']
        if ipaddress.ip_address(environ['REMOTE_ADDR']) not in self.network:
            status = '403 Forbidden'
        elif not (path == self.prefix or path.startswith(self.prefix + '/')) or '//' in path or any(p in {'.', '..'} for p in path.split('/')):
            status = '404 Not Found'
        elif method not in {'OPTIONS', 'PROPFIND', 'MKCOL', 'GET', 'HEAD', 'PUT', 'DELETE', 'MOVE'}:
            status = '405 Method Not Allowed'
        else:
            result = self.app(environ, start_response)
            try:
                yield from result
            finally:
                result.close()
                if content := environ.pop('nxsync.download', None):
                    content.close()
            return
        start_response(status, [('Content-Length', '0'), ('Connection', 'close')])
        yield b''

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
