import importlib
import sys
from types import SimpleNamespace

from rd_core.settings import Ros2Settings


def test_ros_remote_control_adapter_uses_generation_bound_services_and_lease(monkeypatch):
    published = []

    class RemoteControlLease:
        pass

    class BeginRemoteControl:
        class Request:
            pass

    class EndRemoteControl:
        class Request:
            pass

    class GetRemoteControlState:
        class Request:
            pass

    messages = SimpleNamespace(RemoteControlLease=RemoteControlLease)
    services = SimpleNamespace(
        BeginRemoteControl=BeginRemoteControl,
        EndRemoteControl=EndRemoteControl,
        GetRemoteControlState=GetRemoteControlState,
    )
    monkeypatch.setitem(sys.modules, "multi_map_navigation_msgs", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "multi_map_navigation_msgs.msg", messages)
    monkeypatch.setitem(sys.modules, "multi_map_navigation_msgs.srv", services)

    responses = {
        "/process_manager/begin_remote_control": SimpleNamespace(
            accepted=True, local_generation=7, state=2, reason=""),
        "/process_manager/end_remote_control": SimpleNamespace(
            accepted=True, state=0, reason=""),
        "/process_manager/get_remote_control_state": SimpleNamespace(
            request_id="request", local_generation=7, state=6,
            phase="remote_ready", reason=""),
    }
    requests = []

    class Future:
        def __init__(self, response):
            self.response = response

        def add_done_callback(self, callback):
            callback(self)

        def result(self):
            return self.response

    class Client:
        def __init__(self, name):
            self.name = name

        def wait_for_service(self, timeout_sec):
            assert timeout_sec == 3
            return True

        def call_async(self, request):
            requests.append((self.name, request))
            return Future(responses[self.name])

    class Publisher:
        def publish(self, message):
            published.append(message)

    class Node:
        def create_client(self, model, name):
            return Client(name)

        def create_publisher(self, model, topic, depth):
            assert topic == "/process_manager/remote_control_lease"
            assert depth == 10
            return Publisher()

    name = "rd_vehicle.infrastructure.controller.ros2_remote_control"
    sys.modules.pop(name, None)
    module = importlib.import_module(name)
    try:
        adapter = module.RosRemoteControlClient(Node(), Ros2Settings())
        assert adapter.begin("request", "driving") == {
            "request_id": "",
            "local_generation": 7,
            "state": "stopping_navigation",
            "reason": "",
            "accepted": True,
        }
        assert adapter.state()["state"] == "remote_ready"
        assert adapter.end("request", 7, "done") == {
            "accepted": True, "state": "idle", "reason": "",
        }
        adapter.lease("request", 7, True)
    finally:
        sys.modules.pop(name, None)

    begin = requests[0][1]
    assert (begin.request_id, begin.initiator) == ("request", "driving")
    end = requests[2][1]
    assert (end.request_id, end.local_generation, end.reason) == (
        "request", 7, "done")
    assert len(published) == 1
    assert (
        published[0].request_id,
        published[0].local_generation,
        published[0].active,
    ) == ("request", 7, True)
