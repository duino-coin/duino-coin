"""TLS/mTLS SSL context builders for gateway listeners and pool HTTP clients."""

from __future__ import annotations

import ssl


def create_server_ssl_context(
    *,
    certfile: str,
    keyfile: str,
    client_ca: str | None = None,
    require_client_cert: bool = False,
) -> ssl.SSLContext:
    """Build a TLS server context, optionally requiring client certificates."""
    if require_client_cert and not client_ca:
        raise ValueError("require_client_cert needs a client CA file")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certfile=certfile, keyfile=keyfile)
    if client_ca:
        context.load_verify_locations(cafile=client_ca)
        context.verify_mode = ssl.CERT_REQUIRED if require_client_cert else ssl.CERT_OPTIONAL
    return context


def create_client_ssl_context(
    *,
    certfile: str | None = None,
    keyfile: str | None = None,
    cafile: str | None = None,
) -> ssl.SSLContext:
    """Build a TLS client context, optionally with a client certificate (mTLS)."""
    if bool(certfile) != bool(keyfile):
        raise ValueError("certfile and keyfile must be set together")
    context = ssl.create_default_context(cafile=cafile)
    if certfile and keyfile:
        context.load_cert_chain(certfile=certfile, keyfile=keyfile)
    return context
