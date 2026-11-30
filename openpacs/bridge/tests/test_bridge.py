from uuid import uuid4

from fastapi.testclient import TestClient

from openpacs.bridge.app import VALIDATOR, create_app


def request(command="openStudy", **params):
    return {
        "protocol": "openpacs.viewer/1", "contract_version": "1.1.0", "id": str(uuid4()),
        "command": command, "params": params,
    }


def expect_failure(socket, code):
    frame = socket.receive_json()
    VALIDATOR.validate(frame)
    assert frame["ok"] is False and frame["error"]["code"] == code


def test_health_and_bidirectional_viewer_messages():
    with TestClient(create_app()) as client:
        assert client.get("/healthz").json() == {
            "ok": True, "service": "viewer-bridge", "contract_version": "1.1.0",
            "protocol": "openpacs.viewer/1", "connections": 0,
        }
        with client.websocket_connect("/bridge?role=viewer&session=study") as viewer:
            with client.websocket_connect("/ws") as controller:
                # First-frame registration works without a query string.
                controller.send_json({"type": "hello", "role": "controller", "session": "study"})
                msg = request(study_instance_uid="2.25.123")
                controller.send_json(msg)
                assert viewer.receive_json() == msg
                assert client.get("/healthz").json()["connections"] == 2
                reply = {"ok": True, "command": "openStudy", "result": {"loaded": True}, "elapsed_ms": 8}
                viewer.send_json(reply)
                assert controller.receive_json() == reply
                msg = request("getViewportState")
                viewer.send_json(msg)
                assert controller.receive_json() == msg
                reply = {
                    "ok": False, "command": "getViewportState",
                    "error": {"code": "INVALID_PARAMS", "message": "No active viewport", "retryable": False},
                }
                controller.send_json(reply)
                assert viewer.receive_json() == reply
        assert client.get("/healthz").json()["connections"] == 0


def test_invalid_frames_are_not_forwarded_and_responses_are_correlated():
    with TestClient(create_app()) as client, client.websocket_connect("/ws?role=viewer&session=a") as viewer:
        with client.websocket_connect("/ws?role=controller&session=a") as controller:
            msg = request(study_instance_uid="2.25.123")
            for frame in (
                {**msg, "signed": True}, {**msg, "contract_version": "1.1.1"}, {**msg, "id": "bad-uuid"},
                {**msg, "params": {"study_instance_uid": "2.25.123", "unexpected": True}},
            ):
                controller.send_json(frame)
                expect_failure(controller, "INVALID_PARAMS")
            controller.send_json({**msg, "command": "unsupported"})
            expect_failure(controller, "UNSUPPORTED_COMMAND")
            controller.send_json(msg)
            assert viewer.receive_json() == msg
            controller.send_json(msg)
            expect_failure(controller, "COMMAND_IN_PROGRESS")
            viewer.send_json({"command": "getViewportState", "ok": True, "result": {}, "elapsed_ms": 0})
            expect_failure(viewer, "INVALID_PARAMS")


def test_isolated_session_and_disconnect_with_inflight_request():
    with TestClient(create_app()) as client, client.websocket_connect("/ws?role=controller&session=a") as controller:
        msg = request(study_instance_uid="2.25.123")
        with client.websocket_connect("/ws?role=viewer&session=b"):
            controller.send_json(msg)
            expect_failure(controller, "VIEWER_DISCONNECTED")
        with client.websocket_connect("/ws?role=viewer&session=a") as viewer:
            controller.send_json(msg)
            assert viewer.receive_json() == msg
        expect_failure(controller, "VIEWER_DISCONNECTED")
