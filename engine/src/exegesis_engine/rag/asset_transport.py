"""The TLS transport for the pinned local search model."""
from __future__ import annotations

import http.client
import logging
import os
import ssl
import sys
import urllib.error
import urllib.request
from typing import Protocol

from .manifest import default_model_manifest

logger = logging.getLogger(__name__)

MODEL_ASSET_TIMEOUT_SECONDS = 30.0


class ModelAssetTransport(Protocol):
    def __call__(
        self, request: urllib.request.Request, *, timeout: float
    ) -> http.client.HTTPResponse: ...


class ModelAssetRedirectError(ValueError):
    """The model asset host answered with a redirect, which is never followed."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Decline replacement requests using urllib's documented redirect hook."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def hermetic_transport_blocked() -> bool:
    """Return whether hermetic tests prohibit the default network transport."""
    env_hermetic = os.environ.get("EXEGESIS_HERMETIC_TESTS", "")
    if env_hermetic is not None and "\x00" in str(env_hermetic):
        logger.warning("EXEGESIS_HERMETIC_TESTS contains null bytes")
        env_hermetic = ""
    return str(env_hermetic).strip().lower() in ("1", "true", "yes", "on")


def _verified_tls_context() -> ssl.SSLContext:
    if sys.platform == "darwin" and os.environ.get("EXEGESIS_TEXTUAL_RELEASE_MODE") == "1":
        # Briefcase's embedded OpenSSL can have no default CA bundle.
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return ssl.create_default_context()


def open_model_asset(request: urllib.request.Request, *, timeout: float) -> http.client.HTTPResponse:
    """Open a pinned model asset location and nothing else.

    The asset host is the only destination a model download may contact.  A
    redirect would send the request and its headers to whatever location the
    answer names, including a plain-HTTP or loopback address, so it is refused
    before that location is opened.  The location the answer came from is
    checked as well, in case the opener in use followed a redirect regardless.
    """
    if request.full_url != default_model_manifest().r2_url:
        raise ValueError("Model asset request does not match the pinned HTTPS URL")
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_verified_tls_context()),
        _NoRedirectHandler(),
    )
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            try:
                exc.close()
            except Exception:
                pass
            raise ModelAssetRedirectError(
                f"Model asset host answered {request.full_url} with HTTP {exc.code}; redirects are not followed"
            ) from None
        raise
    answered_from = getattr(response, "url", None)
    if isinstance(answered_from, str) and answered_from != request.full_url:
        response.close()
        raise ModelAssetRedirectError(
            f"Model asset request for {request.full_url} was answered from another location; redirects are not followed"
        )
    return response
