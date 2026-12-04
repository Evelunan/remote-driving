"""Generation-bound ROS adapter for Car_jetson's local takeover transaction."""

import threading

from multi_map_navigation_msgs.msg import RemoteControlLease  # type: ignore
from multi_map_navigation_msgs.srv import (  # type: ignore
    BeginRemoteControl,
    EndRemoteControl,
    GetRemoteControlState,
)

REMOTE_STATES = {
    0: "idle",
    1: "remote_requested",
    2: "stopping_navigation",
    3: "waiting_measured_stop",
    4: "releasing_ecu_owner",
    5: "starting_remote",
    6: "remote_ready",
    7: "remote_active",
    8: "releasing_remote",
    9: "safe_stop",
}


class RosRemoteControlClient:
    def __init__(self, node, settings):
        self.node = node
        self.timeout = settings.takeover_service_timeout_s
        self.begin_client = node.create_client(
            BeginRemoteControl, settings.begin_remote_control_service)
        self.end_client = node.create_client(
            EndRemoteControl, settings.end_remote_control_service)
        self.state_client = node.create_client(
            GetRemoteControlState,
            settings.get_remote_control_state_service,
        )
        self.lease_publisher = node.create_publisher(
            RemoteControlLease, settings.remote_control_lease_topic, 10)

    def _call(self, client, request):
        if not client.wait_for_service(timeout_sec=self.timeout):
            raise RuntimeError("remote control service unavailable")
        future = client.call_async(request)
        completed = threading.Event()
        future.add_done_callback(lambda _future: completed.set())
        if not completed.wait(self.timeout):
            raise TimeoutError("remote control service timed out")
        return future.result()

    @staticmethod
    def _snapshot(response):
        return {
            "request_id": getattr(response, "request_id", ""),
            "local_generation": response.local_generation,
            "state": getattr(
                response, "phase", REMOTE_STATES.get(response.state, "safe_stop")),
            "reason": response.reason,
        }

    def begin(self, request_id, initiator):
        request = BeginRemoteControl.Request()
        request.request_id = request_id
        request.initiator = initiator
        response = self._call(self.begin_client, request)
        result = self._snapshot(response)
        result["accepted"] = response.accepted
        return result

    def end(self, request_id, generation, reason):
        request = EndRemoteControl.Request()
        request.request_id = request_id
        request.local_generation = generation
        request.reason = reason
        response = self._call(self.end_client, request)
        return {
            "accepted": response.accepted,
            "state": REMOTE_STATES.get(response.state, "safe_stop"),
            "reason": response.reason,
        }

    def state(self):
        return self._snapshot(
            self._call(self.state_client, GetRemoteControlState.Request()))

    def lease(self, request_id, generation, active):
        message = RemoteControlLease()
        message.request_id = request_id
        message.local_generation = generation
        message.active = active
        self.lease_publisher.publish(message)
