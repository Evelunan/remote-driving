import asyncio
import json
import ssl
import time
from contextlib import AsyncExitStack
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from aioquic.asyncio import connect
from aioquic.quic.configuration import QuicConfiguration
from rd_core.async_compat import async_timeout
from rd_core.settings import ClientNetworkSettings, ControlSettings, CredentialSettings
from rd_core.wire import (
    ALPN,
    CONTROL_REVISION,
    Control,
    Execution,
    ExecutionStatus,
    Packet,
    Window,
)
from rd_quic.client import registered_connection
from rd_quic.framing import RpcError
from rd_quic.protocol import RpcProtocol
from websockets.asyncio.client import connect as ws_connect


def client_config(cert, alpn=ALPN):
    return QuicConfiguration(
        is_client=True,
        alpn_protocols=[alpn],
        server_name="localhost",
        cafile=str(cert),
        max_datagram_frame_size=1200,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("services", [("relay",), ("signaling", "relay")])
async def test_real_authenticated_registration_direct_control_and_recovery(
    runtime_factory, local_tls, services
):
    build, tokens = runtime_factory
    runtime = build(services)
    relay = runtime.services["relay"]
    async with async_timeout(10), AsyncExitStack() as clients:
        await runtime.start()
        try:
            port = relay.listener._transport.get_extra_info("sockname")[1]

            async def client(name=None, role=None, events=None):
                peer = await clients.enter_async_context(
                    connect(
                        "127.0.0.1",
                        port,
                        configuration=client_config(local_tls[0]),
                        create_protocol=RpcProtocol,
                    )
                )
                if events is not None:
                    peer.event_handler = lambda method, params: events.put_nowait((method, params))
                if name is not None:
                    role = role or ("driving" if name in ("driver", "other") else name)
                    result = await peer.request(
                        "register",
                        {
                            "revision": CONTROL_REVISION,
                            "token": tokens[name],
                            "role": role,
                            "session": 42,
                        },
                    )
                    assert result["principal"] == name
                    assert UUID(result["status_stream"]).int != 0
                    assert result["idle_timeout_s"] == relay.settings.idle_timeout_s
                return peer

            unauthorized = await client()
            with pytest.raises(RpcError, match="registration_required"):
                await unauthorized.request("stop_control", {"epoch": "unbound"})
            with pytest.raises(RpcError, match="access_denied"):
                await unauthorized.request(
                    "register",
                    {
                        "revision": CONTROL_REVISION,
                        "token": "x" * 40,
                        "role": "driving",
                        "session": 42,
                    },
                )
            # A valid old token must not make an unmodified old client compatible.
            with pytest.raises(RpcError, match="protocol_upgrade_required"):
                await unauthorized.request(
                    "register",
                    {"token": tokens["driver"], "role": "driving", "session": 42},
                )
            for revision in ("video-bound/1", "vehicle-status/2", "vehicle-status/3"):
                with pytest.raises(RpcError, match="protocol_upgrade_required"):
                    await unauthorized.request(
                        "register",
                        {
                            "token": tokens["driver"],
                            "role": "driving",
                            "session": 42,
                            "revision": revision,
                        },
                    )
            viewer = await client()
            with pytest.raises(RpcError, match="role_denied"):
                await viewer.request(
                    "register",
                    {
                        "revision": CONTROL_REVISION,
                        "token": tokens["viewer"],
                        "role": "viewer",
                        "session": 42,
                    },
                )
            if "signaling" in services:
                signaling = runtime.services["signaling"]
                ws_port = signaling._server.sockets[0].getsockname()[1]
                ws = await clients.enter_async_context(
                    ws_connect(
                        f"wss://127.0.0.1:{ws_port}",
                        ssl=ssl.create_default_context(cafile=str(local_tls[0])),
                        additional_headers={
                            "Authorization": "Bearer " + tokens["viewer"]
                        },
                    )
                )
                await ws.send('{"type":"join","room":"video"}')
                assert json.loads(await ws.recv())["type"] == "joined"
            vehicle_events, driver_events = asyncio.Queue(), asyncio.Queue()

            async def next_event(events, wanted):
                while True:
                    method, params = await asyncio.wait_for(events.get(), 1)
                    if method == wanted:
                        return params

            vehicle = await client("vehicle", events=vehicle_events)
            method, offline = await asyncio.wait_for(vehicle_events.get(), 1)
            assert method == "control_route" and offline["epoch"] is None
            driver = await client("driver", events=driver_events)
            method, route = await asyncio.wait_for(driver_events.get(), 1)
            assert method == "control_route" and route["vehicle_principal"] == "vehicle"
            assert route["revision"] > offline["revision"]
            assert await asyncio.wait_for(vehicle_events.get(), 1) == (method, route)
            with pytest.raises(RpcError, match="driver_already_connected"):
                await client("other")
            with pytest.raises(RpcError, match="unsupported_method"):
                await driver.request("acquire", {})

            request_id = uuid4()
            requested = await driver.request(
                "request_takeover", {"request_id": str(request_id)})
            assert requested["state"] == "takeover_requested"
            request = await next_event(vehicle_events, "takeover_requested")
            assert request == {
                "request_id": str(request_id), "initiator": "driving",
            }
            assert route["epoch"] is None and 42 not in relay.registry.routes
            ready = await vehicle.request("report_takeover_state", {
                "request_id": str(request_id),
                "local_generation": 1,
                "state": "remote_ready",
                "reason": "",
            })
            assert ready == {"accepted": True, "route_issued": True}
            route = await next_event(driver_events, "control_route")
            vehicle_route = await next_event(vehicle_events, "control_route")
            assert vehicle_route == route
            assert route["request_id"] == str(request_id)

            vehicle_data, driver_data = asyncio.Queue(), asyncio.Queue()
            vehicle.datagram_handler = vehicle_data.put_nowait
            driver.datagram_handler = driver_data.put_nowait
            token = bytes(range(16))
            window = Packet(42, UUID(route["epoch"]), 0, 0, Window(token))
            vehicle.send_datagram(window.encode())
            assert Packet.decode(await asyncio.wait_for(driver_data.get(), 1)) == window
            brake = Packet(42, window.epoch, 0, int(time.time() * 1000), Control(0, 1, 0, token))
            driver.send_datagram(brake.encode())
            assert Packet.decode(await asyncio.wait_for(vehicle_data.get(), 1)) == brake
            motion = replace(brake, seq=1, payload=Control(0.5, 0, 0, token))
            driver.send_datagram(motion.encode())
            assert Packet.decode(await asyncio.wait_for(vehicle_data.get(), 1)) == motion
            result = replace(brake, payload=Execution(ExecutionStatus.EXECUTED, int(time.time() * 1000)))
            vehicle.send_datagram(result.encode())
            assert Packet.decode(await asyncio.wait_for(driver_data.get(), 1)) == result

            driver.notify("stop_control", {
                "request_id": str(request_id), "epoch": route["epoch"],
            })
            current = await next_event(vehicle_events, "control_route")
            assert current["revision"] > route["revision"] and current["epoch"] is None
            assert await next_event(driver_events, "control_route") == current
            driver.close()
            offline = await next_event(vehicle_events, "control_route")
            assert offline["epoch"] is None and offline["revision"] > current["revision"]
            other = await client("other", events=driver_events)
            standby = await next_event(driver_events, "control_route")
            assert standby["epoch"] is None and standby["revision"] > offline["revision"]
            replacement_id = uuid4()
            await other.request(
                "request_takeover", {"request_id": str(replacement_id)})
            await next_event(vehicle_events, "takeover_requested")
            assert await vehicle.request("report_takeover_state", {
                "request_id": str(replacement_id),
                "local_generation": 2,
                "state": "remote_ready",
                "reason": "",
            }) == {"accepted": True, "route_issued": True}
            replacement = await next_event(driver_events, "control_route")
            await next_event(vehicle_events, "control_route")
            assert replacement["epoch"] is not None
            assert replacement["revision"] > standby["revision"]
            assert await other.request("stop_control", {
                "request_id": str(request_id), "epoch": route["epoch"],
            }) == {"stopped": False}
            assert relay.registry.routes[42].epoch == UUID(replacement["epoch"])
        finally:
            await runtime.stop()
        assert not runtime.ready and not relay.protocols
        assert not relay.registry.routes and not relay.registry.bindings
        assert not relay.registration_deadlines
    assert not [
        task
        for task in asyncio.all_tasks()
        if task.get_name() in {"rd-rpc-handler", "relay-maintenance"}
    ]


@pytest.mark.asyncio
async def test_registration_deadline_and_incompatible_alpn(runtime_factory, local_tls):
    build, _ = runtime_factory
    runtime = build(register_timeout_s=0.15)
    relay = runtime.services["relay"]
    await runtime.start()
    try:
        port = relay.listener._transport.get_extra_info("sockname")[1]
        async with connect(
            "127.0.0.1",
            port,
            configuration=client_config(local_tls[0]),
            create_protocol=RpcProtocol,
        ) as client:
            # Diagnostic RPC isn't authentication and cannot renew the deadline.
            assert "server_time_ms" in await client.request("clock", {})
            await asyncio.wait_for(client.wait_closed(), 1)
        with pytest.raises(ConnectionError):
            async with connect(
                "127.0.0.1",
                port,
                configuration=client_config(local_tls[0], "rd-control/1"),
                create_protocol=RpcProtocol,
            ):
                pytest.fail("incompatible protocol must not connect")
    finally:
        await runtime.stop()
    assert not relay.registry.bindings and not relay.registration_deadlines


@pytest.mark.asyncio
async def test_registered_quic_stays_connected_without_status_or_control(
    runtime_factory, local_tls, monkeypatch
):
    build, _ = runtime_factory
    runtime = build(idle_timeout_s=0.5)
    relay = runtime.services["relay"]
    clock_peers = set()
    handle_request = relay._request

    async def observe_requests(protocol, method, params):
        if method == "clock":
            clock_peers.add(protocol)
        return await handle_request(protocol, method, params)

    monkeypatch.setattr(relay, "_request", observe_requests)
    await runtime.start()
    try:
        network = ClientNetworkSettings(
            quic_host="127.0.0.1",
            quic_port=relay.listener._transport.get_extra_info("sockname")[1],
            quic_server_name="localhost",
            quic_ca_file=local_tls[0],
            idle_timeout_s=2,
        )
        async with AsyncExitStack() as connections:
            async def register(role, token_env):
                return await connections.enter_async_context(
                    registered_connection(
                        network,
                        CredentialSettings(token_env),
                        ControlSettings(),
                        session=42,
                        role=role,
                        revision=CONTROL_REVISION,
                    )
                )

            vehicle = await register("vehicle", "TEST_VEHICLE")
            driver = await register("driving", "TEST_DRIVER")
            assert vehicle.status_stream != driver.status_stream
            bindings = set(relay.registry.bindings)
            await asyncio.sleep(1.25)
            assert vehicle.protocol.rpc_ready and driver.protocol.rpc_ready
            assert set(relay.registry.bindings) == bindings
            assert clock_peers == bindings
            assert 42 not in relay.registry.routes
    finally:
        await runtime.stop()
    assert not [
        task for task in asyncio.all_tasks() if task.get_name() == "rd-quic-keepalive"
    ]


@pytest.mark.asyncio
async def test_relay_maintenance_failure_preserves_signaling_peer(runtime_factory, local_tls, monkeypatch):
    build, tokens = runtime_factory
    runtime = build(("signaling", "relay"))
    relay, signaling = runtime.services["relay"], runtime.services["signaling"]
    stop = asyncio.Event()
    host = asyncio.create_task(runtime.run(stop))
    try:
        async with async_timeout(6):
            while not runtime.ready:
                await asyncio.sleep(0.01)
            first = relay.listener
            port = signaling._server.sockets[0].getsockname()[1]
            async with ws_connect(
                f"wss://127.0.0.1:{port}",
                ssl=ssl.create_default_context(cafile=str(local_tls[0])),
                additional_headers={"Authorization": "Bearer " + tokens["viewer"]},
            ) as ws:
                await ws.send('{"type":"join","room":"video"}')
                joined = json.loads(await ws.recv())
                assert joined["type"] == "joined"
                sweep = relay.registry.sweep

                def fail_once():
                    monkeypatch.setattr(relay.registry, "sweep", sweep)
                    raise RuntimeError("simulated registry failure")

                monkeypatch.setattr(relay.registry, "sweep", fail_once)
                while relay.listener in (None, first) or not runtime.ready:
                    await asyncio.sleep(0.01)
                await (await ws.ping())
                assert joined["id"] in signaling.manager.peers
                assert not relay.registry.routes and not relay.registry.bindings
    finally:
        stop.set()
        await asyncio.wait_for(host, 3)


@pytest.mark.asyncio
async def test_signaling_restart_preserves_authenticated_control_route(runtime_factory, local_tls):
    build, _ = runtime_factory
    runtime = build(("signaling", "relay"))
    relay, signaling = runtime.services["relay"], runtime.services["signaling"]
    stop = asyncio.Event()
    host = asyncio.create_task(runtime.run(stop))

    try:
        async with async_timeout(8), AsyncExitStack() as clients:
            while not runtime.ready:
                await asyncio.sleep(0.01)
            network = ClientNetworkSettings(
                quic_host="127.0.0.1",
                quic_port=relay.listener._transport.get_extra_info("sockname")[1],
                quic_server_name="localhost", quic_ca_file=local_tls[0],
            )
            for role, token in (("vehicle", "TEST_VEHICLE"), ("driving", "TEST_DRIVER")):
                client = await clients.enter_async_context(registered_connection(
                    network, CredentialSettings(token), ControlSettings(),
                    session=42, role=role, revision=CONTROL_REVISION,
                ))
                if role == "vehicle":
                    vehicle = client.protocol
                else:
                    driver = client.protocol
            request_id = uuid4()
            await driver.request(
                "request_takeover", {"request_id": str(request_id)})
            assert await vehicle.request("report_takeover_state", {
                "request_id": str(request_id),
                "local_generation": 1,
                "state": "remote_ready",
                "reason": "",
            }) == {"accepted": True, "route_issued": True}
            epoch = relay.registry.routes[42].epoch
            first = signaling._server
            first.close()
            while signaling._server is first or not runtime.ready:
                await asyncio.sleep(0.01)
            assert driver.rpc_ready and relay.registry.routes[42].epoch == epoch
            assert await driver.request("stop_control", {
                "request_id": str(request_id), "epoch": str(epoch),
            }) == {"stopped": True}
    finally:
        stop.set()
        await asyncio.wait_for(host, 3)


@pytest.mark.asyncio
async def test_actual_relay_bind_failure_rolls_back_started_signaling(runtime_factory):
    build, _ = runtime_factory
    occupied, _ = await asyncio.get_running_loop().create_datagram_endpoint(
        asyncio.DatagramProtocol, local_addr=("127.0.0.1", 0)
    )
    try:
        port = occupied.get_extra_info("sockname")[1]
        runtime = build(("signaling", "relay"), port=port)
        with pytest.raises(OSError):
            await runtime.start()
        assert not runtime.ready
        assert not runtime.services["signaling"]._server.sockets
        assert runtime.services["relay"].listener is None
        await runtime.stop()
    finally:
        occupied.close()
        await asyncio.sleep(0)
