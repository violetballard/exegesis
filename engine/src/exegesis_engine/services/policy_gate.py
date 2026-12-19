from __future__ import annotations

import contextlib
import inspect
import types
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlparse

from exegesis_engine.services.confidentiality_profile import (
    enforces_confidentiality,
    parse_confidentiality_profile,
)

_UNDECLARED: Any = object()

# The OpenAI-compatible loopback endpoint the engine assumes when no adapter or
# index client names one.  Every default endpoint in the engine refers to this.
DEFAULT_LOCAL_LLM_BASE_URL = "http://127.0.0.1:11434/v1"
LOOPBACK_IP_ADDRESSES = frozenset({"127.0.0.1", "::1"})

# Adapter attributes that can hold the endpoint an adapter dials.
ADAPTER_URL_ATTRS: tuple[str, ...] = ("base_url", "llm_base_url", "url", "endpoint")
_ENDPOINT_SIGNAL_PREFIXES = tuple(f"{attr}=" for attr in ADAPTER_URL_ATTRS)
# Attributes that can hold a client object an adapter dials through.  The
# endpoint attributes of such a client, and of clients it holds in turn, are
# read like the adapter's own; a chain of clients longer than the gate will
# follow is refused rather than partly examined.
_ADAPTER_CLIENT_ATTRS: tuple[str, ...] = ("client", "_client", "http_client", "_http_client")
_MAX_CLIENT_DEPTH = 4
# Values under a client attribute that are not client objects (a provider
# name, a pool size); they hold no endpoint attributes to read.
_NON_CLIENT_TYPES = (str, bytes, bytearray, int, float, complex)

# Action payload keys that carry a model adapter object.
_PAYLOAD_ADAPTER_KEYS = ("model_adapter", "adapter")
# Nesting beyond this depth is refused in a confidential action payload.
_MAX_PAYLOAD_DEPTH = 32

# Maps (attribute name, resolved value) to (is_local, label), or None when unset.
_SignalClassifier = Callable[[str, Any], "tuple[bool, str] | None"]


def is_loopback_http_url(raw: str) -> bool:
    """Whether an HTTP(S) URL names a permitted loopback host.

    The engine gate, client and provenance share this URL check. The sender
    also checks the actual connection before disclosing local-only content.
    """
    if not isinstance(raw, str):
        return False
    # HTTP stacks disagree about where the authority ends once a URL carries
    # a backslash, and urllib.parse silently drops tab, CR and LF (and
    # leading spaces and C0 controls) before it parses.  A URL
    # that parsers can route to different hosts is never loopback.
    if "\\" in raw or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in raw):
        return False
    if raw != raw.strip():
        return False
    try:
        parsed = urlparse(raw)
        if parsed.scheme not in {"http", "https"}:
            return False
        if "@" in parsed.netloc or parsed.params or parsed.query or parsed.fragment:
            return False
        port = parsed.port
        if port is not None and port < 1:
            return False
        host = parsed.hostname
        if host != "localhost" and host not in LOOPBACK_IP_ADDRESSES:
            return False
        # urllib can return a bracketed hostname from a malformed authority.
        expected = "[::1]" if host == "::1" else host
        authority = parsed.netloc.lower()
        return authority == expected or authority.startswith(f"{expected}:")
    except ValueError:
        return False


def enforce_local_text_extraction(pdf_text_extraction: str, *, confidentiality_profile: str) -> None:
    """Refuse any OCR/text extraction other than ``"local"``, whatever the profile.

    Source pages and the text extracted from them never leave the device, in
    any profile or edition.  The profile only chooses the refusal's wording;
    a profile that is not exactly the standard one gets the confidential
    wording.  This is the one extraction rule: the gate's OCR check and every
    caller that validates extraction options outside a gate use it.
    """
    if pdf_text_extraction != "local":
        if enforces_confidentiality(confidentiality_profile):
            raise PermissionError("Confidential profile requires local OCR/text extraction")
        raise PermissionError("Every profile requires local OCR/text extraction")


def _read_adapter_signal(adapter: Any, attr: str, *, name: str | None = None) -> Any:
    """Read one locality attribute, or return ``_UNDECLARED`` when the adapter has none.

    ``hasattr`` reports an attribute as missing whenever reading it raises
    ``AttributeError``, which would let a declared endpoint or flag whose value
    is not available yet pass as if the adapter had never declared it.  An
    attribute the adapter declares but that cannot be read is unverifiable.
    ``name`` is how a refusal names the attribute (its path from the adapter);
    it defaults to ``attr``.
    """
    try:
        return getattr(adapter, attr)
    except AttributeError as exc:
        try:
            declared = inspect.getattr_static(adapter, attr, _UNDECLARED)
        except Exception:
            declared = None
        # A slot that was never assigned holds no value; it is unset, not unreadable.
        if declared is _UNDECLARED or isinstance(declared, types.MemberDescriptorType):
            return _UNDECLARED
        failure: BaseException = exc
    except Exception as exc:
        failure = exc
    raise PermissionError(
        f"Confidential profile rejects unverifiable adapter.{name or attr} "
        f"(reading the attribute raised {type(failure).__name__})"
    ) from failure


def _probe_adapter_signal(
    adapter: Any, attr: str, classify: _SignalClassifier, *, name: str | None = None
) -> tuple[bool, str] | None:
    """Read one adapter signal, resolve a probe method, and classify the value.

    Returns ``(is_local, label)``, or ``None`` when the adapter leaves the
    signal unset.  A probe that raises or returns an awaitable is
    unverifiable and is refused, as is a value its classifier cannot read.
    ``name`` is how labels and refusals name the attribute; it defaults to
    ``attr``.
    """
    name = name or attr
    val = _read_adapter_signal(adapter, attr, name=name)
    if val is _UNDECLARED:
        return None
    if callable(val):
        try:
            val = val()
        except Exception as e:
            raise PermissionError(
                f"Confidential profile failed to evaluate adapter.{name} "
                f"(the probe raised {type(e).__name__})"
            ) from e
    if inspect.isawaitable(val):
        # Close a coroutine so it is not reported as never awaited; the
        # adapter is refused whether or not closing succeeds.
        if hasattr(val, "close") and callable(val.close):
            with contextlib.suppress(Exception):
                val.close()
        raise PermissionError(
            f"Confidential profile rejects unresolvable async adapter.{name} "
            "(awaitable probe cannot be verified synchronously)"
        )
    return classify(name, val)


def _classify_endpoint(attr: str, val: Any) -> tuple[bool, str] | None:
    """Classify an endpoint attribute.  ``None`` and a blank string are unset."""
    if isinstance(val, str):
        text = val.strip()
        if not text:
            return None
        # The endpoint text itself never enters a refusal message:
        # it can carry userinfo, a query token or a private host.
        if PolicyGate._is_localhost(text):
            return True, f"{attr}=loopback endpoint"
        return False, f"{attr}=non-loopback endpoint"
    if val is None:
        return None
    raise PermissionError(
        f"Confidential profile rejects unverifiable adapter.{attr} "
        f"(expected a URL string, got {type(val).__name__})"
    )


def _classify_locality(attr: str, val: Any) -> tuple[bool, str] | None:
    """Classify the locality word.  ``None`` and a blank string are unset."""
    if isinstance(val, str):
        word = val.strip().casefold()
        if not word:
            return None
        if word == "local":
            return True, f"{attr}=local"
        if word == "remote":
            return False, f"{attr}=remote"
        raise PermissionError(
            f"Confidential profile rejects invalid adapter.{attr} "
            "(expected 'local' or 'remote')"
        )
    if val is None:
        return None
    raise PermissionError(
        f"Confidential profile rejects unverifiable adapter.{attr} "
        f"(expected 'local' or 'remote', got {type(val).__name__})"
    )


def _classify_flag(attr: str, val: Any, *, local_when: bool) -> tuple[bool, str] | None:
    """Classify a boolean flag.  Only ``None`` is unset; any non-boolean is refused."""
    if type(val) is bool:
        return val is local_when, f"{attr}={val}"
    if val is None:
        return None
    raise PermissionError(
        f"Confidential profile rejects unverifiable adapter.{attr} "
        f"(expected a boolean, got {type(val).__name__})"
    )


def _classify_is_local(attr: str, val: Any) -> tuple[bool, str] | None:
    return _classify_flag(attr, val, local_when=True)


def _classify_is_remote(attr: str, val: Any) -> tuple[bool, str] | None:
    return _classify_flag(attr, val, local_when=False)


# Every adapter signal the gate reads, in the order it reads them.  The order
# fixes which refusal an adapter with several bad signals gets and the order
# of labels in a conflict message.
_ADAPTER_SIGNALS: tuple[tuple[str, _SignalClassifier], ...] = (
    *((attr, _classify_endpoint) for attr in ADAPTER_URL_ATTRS),
    ("locality", _classify_locality),
    ("is_local", _classify_is_local),
    ("is_remote", _classify_is_remote),
)


def _client_endpoint_signals(adapter: Any) -> list[tuple[bool, str]]:
    """Classify the endpoints of the client objects an adapter holds.

    Clients are found under ``_ADAPTER_CLIENT_ATTRS`` on the adapter and,
    breadth first, on each client found, so an adapter that keeps its
    transport in a nested client cannot hide that client's endpoint behind a
    loopback attribute of its own.  Each endpoint is read and classified as
    the adapter's own endpoints are: an unreadable attribute, a probe that
    fails and a value that is not a URL string are refused.  Returns
    ``(is_local, label)`` pairs in the order they were read, labelled by the
    path from the adapter (``client.base_url=...``).
    """
    signals: list[tuple[bool, str]] = []
    # Holding every visited object keeps its id from being reused while the
    # walk runs, so a client a property builds afresh is never mistaken for
    # one already read.
    visited: list[Any] = [adapter]
    seen = {id(adapter)}
    queue: list[tuple[Any, str, int]] = [(adapter, "", 0)]
    index = 0
    while index < len(queue):
        holder, prefix, depth = queue[index]
        index += 1
        for holder_attr in _ADAPTER_CLIENT_ATTRS:
            path = f"{prefix}{holder_attr}"
            client = _read_adapter_signal(holder, holder_attr, name=path)
            if client is _UNDECLARED or client is None or isinstance(client, _NON_CLIENT_TYPES):
                continue
            if id(client) in seen:
                continue
            if depth + 1 > _MAX_CLIENT_DEPTH:
                raise PermissionError(
                    f"Confidential profile rejects unverifiable adapter.{path} "
                    f"(clients nested deeper than {_MAX_CLIENT_DEPTH} levels are not examined)"
                )
            visited.append(client)
            seen.add(id(client))
            for attr in ADAPTER_URL_ATTRS:
                verdict = _probe_adapter_signal(client, attr, _classify_endpoint, name=f"{path}.{attr}")
                if verdict is not None:
                    signals.append(verdict)
            queue.append((client, f"{path}.", depth + 1))
    return signals


def declared_adapter_url(adapter: Any) -> str | None:
    """Return the first non-blank endpoint string the adapter declares, if any.

    An attribute that is missing (reading it raises ``AttributeError``) or whose
    value is not a non-blank string is skipped; the gate's
    ``enforce_adapter_locality`` judges those.  A read that raises anything else
    leaves the endpoint unverifiable, so it is refused here rather than surfacing
    as the adapter's own exception before the gate can run.
    """
    if adapter is None:
        return None
    for attr in ADAPTER_URL_ATTRS:
        try:
            val = getattr(adapter, attr, None)
        except Exception as exc:
            raise PermissionError(
                f"Model policy rejects unverifiable adapter.{attr} "
                f"(reading the attribute raised {type(exc).__name__})"
            ) from exc
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


@dataclass(frozen=True)
class PolicyGate:
    confidentiality_profile: str
    llm_base_url: str

    def __post_init__(self) -> None:
        profile = parse_confidentiality_profile(self.confidentiality_profile)
        object.__setattr__(self, "confidentiality_profile", profile)
        if not isinstance(self.llm_base_url, str):
            raise TypeError("llm_base_url must be a string")
        if not self.llm_base_url.strip():
            raise ValueError("llm_base_url must be a non-empty string")
        try:
            parsed = urlparse(self.llm_base_url)
        except ValueError:
            # urllib can quote the whole authority, user info included, when
            # it refuses a URL; neither its message nor its exception is kept.
            raise ValueError("llm_base_url is not a parseable URL") from None
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("llm_base_url must start with http:// or https://")
        if not parsed.hostname:
            raise ValueError("llm_base_url must contain a valid hostname")
        try:
            _ = parsed.port
        except ValueError:
            # urllib's message quotes the text it read as the port, which can
            # be part of a credential; neither it nor its exception is kept.
            raise ValueError("llm_base_url has an invalid port") from None

    def enforce_localhost_llm(self) -> None:
        if not enforces_confidentiality(self.confidentiality_profile):
            return
        if not self._is_localhost(self.llm_base_url):
            raise PermissionError("Confidential profile requires localhost OpenAI-compatible endpoint")

    def enforce_local_only_ocr(self, *, mode: str, pdf_text_extraction: str) -> None:
        """Require local text extraction in every profile, and offline mode when confidential.

        Source pages and the text extracted from them never leave the device,
        whatever the profile or edition, so the extraction rule has no
        standard-profile exemption.  Only the offline-mode requirement belongs
        to the confidential profile.
        """
        if enforces_confidentiality(self.confidentiality_profile) and mode != "offline_only":
            raise PermissionError("Confidential profile requires offline_only mode")
        enforce_local_text_extraction(pdf_text_extraction, confidentiality_profile=self.confidentiality_profile)

    def enforce_adapter_locality(self, adapter: Any) -> None:
        """Enforce locality requirements for a model adapter under the active profile.

        Under 'confidential', rejects remote adapters and adapters whose locality cannot
        be verified before sending prompts, context, or document text.  Only a
        loopback endpoint attribute verifies an adapter; ``locality``,
        ``is_local`` and ``is_remote`` are the adapter's own declaration and can
        refuse it or contradict an endpoint, but never verify it alone.  The
        endpoints of client objects the adapter holds (``client``, ``_client``,
        ``http_client``, ``_http_client``, followed through nested clients) are
        read as well: a non-loopback one refuses the adapter or contradicts its
        own endpoint, but a loopback one does not verify it, because the gate
        cannot tell which of several clients the adapter dials.

        A locality attribute that is present but cannot be interpreted (an endpoint
        or locality that is not a string, a flag that is not a boolean) is itself
        unverifiable and is rejected rather than skipped.  So is an attribute the
        adapter declares but that raises when it is read.  An endpoint attribute
        or ``locality`` is unset when it is ``None`` or a blank string; ``is_local``
        and ``is_remote`` are unset only when they are ``None``, and a blank string
        there is refused as a non-boolean.
        """
        if not enforces_confidentiality(self.confidentiality_profile):
            return
        if adapter is None:
            return

        local_signals: list[str] = []
        remote_signals: list[str] = []
        for attr, classify in _ADAPTER_SIGNALS:
            verdict = _probe_adapter_signal(adapter, attr, classify)
            if verdict is not None:
                is_local, label = verdict
                (local_signals if is_local else remote_signals).append(label)
        client_signals = _client_endpoint_signals(adapter)
        for is_local, label in client_signals:
            (local_signals if is_local else remote_signals).append(label)
        client_remote_endpoint = any(not is_local for is_local, _ in client_signals)

        # Evaluate the combined signals.
        if remote_signals:
            if local_signals:
                raise PermissionError(
                    f"Confidential profile detected conflicting adapter locality signals: "
                    f"local=[{', '.join(local_signals)}], remote=[{', '.join(remote_signals)}]"
                )
            if client_remote_endpoint or any(s.startswith(_ENDPOINT_SIGNAL_PREFIXES) for s in remote_signals):
                raise PermissionError(
                    f"Confidential profile requires localhost LLM endpoint, but adapter uses remote endpoint: [{', '.join(remote_signals)}]"
                )
            raise PermissionError(
                f"Confidential profile rejects remote model adapter: [{', '.join(remote_signals)}]"
            )

        if not local_signals:
            raise PermissionError(
                "Confidential profile requires verified local model adapter (locality cannot be verified)"
            )
        # locality, is_local and is_remote are the adapter's own declaration;
        # nothing binds them to the transport it uses.  They can refuse an
        # adapter or contradict an endpoint, but only a loopback endpoint the
        # gate has read verifies one.
        if not any(s.startswith(_ENDPOINT_SIGNAL_PREFIXES) for s in local_signals):
            raise PermissionError(
                "Confidential profile requires verified local model adapter (locality cannot be verified: "
                "a locality flag without a loopback base_url, llm_base_url, url or endpoint is not proof)"
            )

    def allow_action(
        self,
        action_id: str,
        payload: dict[str, Any],
        *,
        policy_sensitive: bool,
    ) -> bool:
        if not isinstance(payload, dict):
            return False
        if not enforces_confidentiality(self.confidentiality_profile):
            # The standard profile exempts an action from the endpoint and
            # offline-mode checks, but not from local text extraction.
            if "pdf_text_extraction" in payload:
                try:
                    self.enforce_local_only_ocr(
                        mode=str(payload.get("mode", "online")),
                        pdf_text_extraction=str(payload["pdf_text_extraction"]),
                    )
                except PermissionError:
                    return False
        else:
            if policy_sensitive:
                try:
                    self.enforce_localhost_llm()
                except PermissionError:
                    return False
            if not self._payload_endpoints_and_adapters_are_local(payload):
                return False
            if "pdf_text_extraction" in payload or "mode" in payload:
                mode = str(payload.get("mode", "online"))
                pdf_text_extraction = str(payload.get("pdf_text_extraction", "cloud"))
                try:
                    self.enforce_local_only_ocr(mode=mode, pdf_text_extraction=pdf_text_extraction)
                except PermissionError:
                    return False
        return True

    def _payload_endpoints_and_adapters_are_local(self, payload: dict[str, Any]) -> bool:
        """Check every endpoint and adapter a confidential action payload carries.

        Endpoints are read under the same names the adapter probe reads, at
        any depth of nested mappings, lists and tuples, so an endpoint is not
        skipped for its key name or its nesting.  A payload nested deeper than
        the gate will walk is refused rather than partly examined.
        """
        stack: list[tuple[Any, int]] = [(payload, 0)]
        seen: set[int] = set()
        while stack:
            node, depth = stack.pop()
            if id(node) in seen:
                continue
            seen.add(id(node))
            if depth > _MAX_PAYLOAD_DEPTH:
                return False
            if isinstance(node, dict):
                for key, val in node.items():
                    if key in ADAPTER_URL_ATTRS:
                        if not isinstance(val, str):
                            return False
                        s_val = val.strip()
                        if not s_val or not self._is_localhost(s_val):
                            return False
                    elif key in _PAYLOAD_ADAPTER_KEYS:
                        try:
                            self.enforce_adapter_locality(val)
                        except PermissionError:
                            return False
                    elif isinstance(val, (dict, list, tuple)):
                        stack.append((val, depth + 1))
            elif isinstance(node, (list, tuple)):
                stack.extend((item, depth + 1) for item in node if isinstance(item, (dict, list, tuple)))
        return True

    @staticmethod
    def _is_localhost(raw: str) -> bool:
        return is_loopback_http_url(raw)
