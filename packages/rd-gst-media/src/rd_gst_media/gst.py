"""GStreamer runtime loading and ICE configuration shared by both endpoints."""

import os
import sys
from contextlib import contextmanager
from functools import lru_cache
from importlib import import_module
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

from rd_core.auth import read_secret
from rd_core.configuration import ConfigError


@lru_cache
def load_gst():
    namespaces = ("Gst", "GstWebRTC", "GstSdp", "GstRtp", "GstVideo", "GstApp")
    try:
        # The desktop media process uses direct LAN ICE or configured TURN.
        # Avoid the optional libproxy backend, which can conflict with native
        # libraries loaded by PyQt6 and PyAV on Jammy.
        if sys.platform.startswith("linux"):
            os.environ.setdefault("GIO_USE_PROXY_RESOLVER", "dummy")
        import gi

        for name in namespaces:
            gi.require_version(name, "1.0")
        gst = SimpleNamespace(
            **{
                name: import_module(f"gi.repository.{name}")
                for name in (*namespaces, "GLib")
            }
        )
        gst.Gst.init(None)
    except (ImportError, ValueError, OSError) as error:
        raise ConfigError(
            "GStreamer 1.20+ and its PyGObject introspection bindings are required in this Python runtime"
        ) from error
    if gst.Gst.version()[:2] < (1, 20):
        raise ConfigError("GStreamer 1.20 or newer is required")
    return gst


def require_elements(gst, *names):
    missing = [name for name in names if gst.Gst.ElementFactory.find(name) is None]
    if missing:
        raise ConfigError("missing GStreamer elements: " + ", ".join(missing))


def ice_urls(settings):
    """Translate existing RFC-style ICE URIs to webrtcbin's URI form."""
    stun = None
    turn = []
    for server in settings:
        for address in server.urls:
            scheme, _, tail = address.partition(":")
            endpoint = urlsplit("//" + tail.removeprefix("//"))
            try:
                valid_port = endpoint.port
            except ValueError:
                raise ConfigError("invalid ICE server port") from None
            if (
                not endpoint.hostname
                or endpoint.username is not None
                or endpoint.password is not None
                or endpoint.path
                or endpoint.fragment
                or valid_port == 0
            ):
                raise ConfigError("invalid ICE server address")
            if scheme == "stun" and stun is None and not endpoint.query:
                stun = f"stun://{endpoint.netloc}"
            elif scheme in {"turn", "turns"} and endpoint.query in {
                "",
                "transport=udp",
                "transport=tcp",
            }:
                user = quote(read_secret(server.username_env), safe="")
                credential = quote(read_secret(server.credential_env), safe="")
                query = f"?{endpoint.query}" if endpoint.query else ""
                turn.append(f"{scheme}://{user}:{credential}@{endpoint.netloc}{query}")
            else:
                raise ConfigError(
                    "GStreamer media supports one STUN server and UDP/TCP TURN URLs"
                )
    return stun, turn


@contextmanager
def thread_context(context):
    context.push_thread_default()
    try:
        yield
    finally:
        context.pop_thread_default()
