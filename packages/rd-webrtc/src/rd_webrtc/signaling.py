"""aiortc configuration using the shared authenticated signaling transport."""

from aiortc import RTCIceServer
from rd_core.auth import read_secret
from rd_core.media_signaling import (
    SignalingClient as SignalingClient,
    SignalingError as SignalingError,
    bearer_token as bearer_token,
    check_signaling_config,
    tls_context as tls_context,
)


def ice_servers(settings):
    return [
        RTCIceServer(
            urls=list(item.urls),
            username=read_secret(item.username_env) if item.username_env else None,
            credential=read_secret(item.credential_env)
            if item.credential_env
            else None,
        )
        for item in settings
    ]


def check_media_config(network, credentials):
    """Validate local dependencies/secrets without opening any network/device."""
    check_signaling_config(network, credentials)
    ice_servers(network.ice_servers)
