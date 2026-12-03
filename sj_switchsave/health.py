"""Check the application listener from inside its container."""

import os
import ssl
import urllib.request


def check() -> None:
    tls = bool(os.environ.get("SJ_SWITCHSAVE_WEB_TLS_CERT_FILE"))
    scheme = "https" if tls else "http"
    # This private loopback probe uses the configured listener regardless of
    # the public certificate's hostname. Clients still validate TLS normally.
    context = ssl._create_unverified_context() if tls else None
    with urllib.request.urlopen(f"{scheme}://127.0.0.1:8765/healthz", timeout=3, context=context) as response:
        response.read()
