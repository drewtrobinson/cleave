"""Certificate checking for HTTPS.

Python's own check uses only the issuers it can load up front. On Windows that is a
snapshot of the system store, and Windows fills that store lazily: it fetches a missing
root or intermediate the first time a browser needs it. A fresh PC, or one behind a
company proxy or antivirus that inspects HTTPS, then fails with
"CERTIFICATE_VERIFY_FAILED: unable to get issuer certificate" while browsers work.

So Cleave asks the operating system to check certificates (through truststore), the way
browsers do. If that isn't available it falls back to Python's check plus certifi's
bundle of public roots.
"""
from __future__ import annotations

import ssl
import threading

_lock = threading.Lock()
_ctx: ssl.SSLContext | None = None
_backend = ""


def _build() -> tuple[ssl.SSLContext, str]:
    try:
        import truststore
        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        return ctx, "system"
    except Exception:
        pass
    ctx = ssl.create_default_context()  # includes the system store where Python can read it
    try:
        import certifi
        ctx.load_verify_locations(certifi.where())
        return ctx, "python+certifi"
    except Exception:
        return ctx, "python"


def default_context() -> ssl.SSLContext:
    """One shared context for every HTTPS connection (contexts are safe to share)."""
    global _ctx, _backend
    with _lock:
        if _ctx is None:
            _ctx, _backend = _build()
        return _ctx


def backend() -> str:
    """Which checker is in use: "system", "python+certifi" or "python"."""
    default_context()
    return _backend
