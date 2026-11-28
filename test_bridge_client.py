"""Exercise bridge capability negotiation and one-shot input against an in-memory transport."""
import io
import json
import unittest
from unittest.mock import Mock, patch

from bridge_client import BridgeError, Client, OutcomeUnknown, TARGET


def socket_with(*replies, start=1):
    messages = []
    for index, reply in enumerate(replies, start=start):
        if reply is None:
            break
        messages.append(json.dumps({"id": index, **reply}).encode() + b"\n")
    sock = Mock()
    sock.makefile.return_value = io.BytesIO(b"".join(messages))
    return sock


def sent(sock):
    return [json.loads(call.args[0]) for call in sock.sendall.call_args_list]


def ping(**capabilities):
    return {"result": {"target": TARGET, "protocol": 1, "display_selection": True, **capabilities}}


def snapshot(key, display=7, **fields):
    list_node = {"class": "android.widget.ListView", "enabled": True, "scrollable": True, **fields}
    return {"result": {"snapshot_id": key, "package": TARGET, "display_id": display, "window": 9, "revision": 4,
                       "captured_elapsed_ms": 1000, "truncated": False, "nodes": {"0.0": list_node,
                           "0.1": {"text": "下一页", "enabled": True, "clickable": True}}}}


class ScrollBridgeTests(unittest.TestCase):
    def setUp(self):
        self.client = Client(18788, display_id=7)
        self.addCleanup(self.client.close)

    def test_v8_scroll_uses_selected_display_and_consumes_snapshot(self):
        sock = socket_with(ping(scroll_forward=True), snapshot("v8"), {"result": {"dispatched": True, "verified": False}})
        with patch("bridge_client.socket.create_connection", return_value=sock) as connect:
            view = self.client.observe(full=True)
            result = self.client.scroll_forward(view["snapshot_id"], "0.0")
            self.assertEqual(result, {"dispatched": True, "verified": False})
            with self.assertRaisesRegex(BridgeError, "Fresh complete"):
                self.client.scroll_forward(view["snapshot_id"], "0.0")
        connect.assert_called_once()
        self.assertEqual(sent(sock), [{"id": 1, "method": "ping"},
                                     {"id": 2, "method": "snapshot", "display_id": 7},
                                     {"id": 3, "method": "scroll_forward", "snapshot_id": "v8", "ref": "0.0", "display_id": 7}])

    def test_legacy_bridge_keeps_explicit_next_button_and_never_receives_scroll(self):
        sock = socket_with(ping(), snapshot("old"), snapshot("old-2"), {"result": {"dispatched": True}})
        with patch("bridge_client.socket.create_connection", return_value=sock):
            self.client.observe(full=True)
            with self.assertRaisesRegex(BridgeError, "scroll_forward_unavailable"):
                self.client.scroll_forward("old", "0.0")
            view = self.client.observe(full=True)
            self.assertTrue(self.client.click(view["snapshot_id"], "0.1")["dispatched"])
        self.assertEqual([m["method"] for m in sent(sock)], ["ping", "snapshot", "snapshot", "click"])

    def test_lost_scroll_reply_requires_observation_and_never_replays(self):
        sock = socket_with(ping(scroll_forward=True), snapshot("before"), None)
        with patch("bridge_client.socket.create_connection", return_value=sock) as connect:
            self.client.observe(full=True)
            with self.assertRaisesRegex(OutcomeUnknown, "scroll_forward outcome unknown"):
                self.client.scroll_forward("before", "0.0")
            with self.assertRaisesRegex(BridgeError, "Fresh complete"):
                self.client.scroll_forward("before", "0.0")
        self.assertEqual([m["method"] for m in sent(sock)], ["ping", "snapshot", "scroll_forward"])
        self.assertFalse(self.client.can_scroll_forward)
        connect.assert_called_once()

    def test_wrong_screen_or_ineligible_nodes_never_receive_input(self):
        sock = socket_with(ping(scroll_forward=True), snapshot("disabled", enabled=False),
                           snapshot("private", password=True), snapshot("wrong", display=0))
        with patch("bridge_client.socket.create_connection", return_value=sock):
            for key in ("disabled", "private"):
                self.client.observe(full=True)
                with self.assertRaisesRegex(BridgeError, "not_scrollable"):
                    self.client.scroll_forward(key, "0.0")
            with self.assertRaisesRegex(BridgeError, "different display"):
                self.client.observe(full=True)
            with self.assertRaisesRegex(BridgeError, "Fresh complete"):
                self.client.scroll_forward("private", "0.0")
        self.assertEqual([m["method"] for m in sent(sock)], ["ping", "snapshot", "snapshot", "snapshot"])

    def test_bad_handshake_is_closed_and_next_connection_negotiates_again(self):
        bad = socket_with({"error": "not_ready"})
        good = socket_with(ping(scroll_forward=True), snapshot("new"), start=2)
        with patch("bridge_client.socket.create_connection", side_effect=[bad, good]):
            with self.assertRaisesRegex(BridgeError, "not_ready"):
                self.client.rpc("snapshot")
            self.assertEqual(self.client.observe(full=True)["snapshot_id"], "new")
        self.assertEqual([m["method"] for m in sent(bad)], ["ping"])
        self.assertEqual([m["method"] for m in sent(good)], ["ping", "snapshot"])


if __name__ == "__main__":
    unittest.main()
