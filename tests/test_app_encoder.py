import json
import unittest
from types import SimpleNamespace
from unittest import mock

from backend import app


def fake_ws(host):
    ws = mock.Mock()
    ws.client = SimpleNamespace(host=host, port=1234)
    ws.send_text = mock.AsyncMock()
    return ws


def encoder_messages(ws):
    msgs = [json.loads(c.args[0]) for c in ws.send_text.await_args_list]
    return [m for m in msgs if m.get("type") == "encoder"]


class EncoderBroadcastTests(unittest.IsolatedAsyncioTestCase):
    """Every UI mirrors every encoder event, but only one of them acts on
    it (sends play / pause / volume), so two UIs whose cursors disagree
    can't race each other's plays."""

    async def asyncSetUp(self):
        self.kiosk = fake_ws("127.0.0.1")
        self.laptop = fake_ws("192.168.20.50")
        self.phone = fake_ws("192.168.20.51")
        conns = {self.kiosk, self.laptop, self.phone}
        patches = [
            mock.patch.object(app, "connections", conns),
            mock.patch.object(app, "dimmer", mock.Mock()),
            mock.patch.object(app.receiver_state, "source", None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    async def test_browser_input_acts_only_in_the_sending_ui(self):
        await app.on_encoder_event({"event": "click"}, origin=self.laptop)
        self.assertEqual(encoder_messages(self.laptop), [{"type": "encoder", "event": "click", "act": True}])
        self.assertEqual(encoder_messages(self.kiosk), [{"type": "encoder", "event": "click", "act": False}])
        self.assertEqual(encoder_messages(self.phone), [{"type": "encoder", "event": "click", "act": False}])

    async def test_knob_input_acts_in_the_pis_own_ui(self):
        await app.on_encoder_event({"event": "click"})
        self.assertTrue(encoder_messages(self.kiosk)[0]["act"])
        self.assertFalse(encoder_messages(self.laptop)[0]["act"])
        self.assertFalse(encoder_messages(self.phone)[0]["act"])

    async def test_knob_input_acts_everywhere_without_a_local_ui(self):
        app.connections.discard(self.kiosk)
        await app.on_encoder_event({"event": "click"})
        self.assertTrue(encoder_messages(self.laptop)[0]["act"])
        self.assertTrue(encoder_messages(self.phone)[0]["act"])

    async def test_ipv6_loopback_counts_as_local(self):
        app.connections.discard(self.kiosk)
        v6 = fake_ws("::1")
        app.connections.add(v6)
        await app.on_encoder_event({"event": "click"})
        self.assertTrue(encoder_messages(v6)[0]["act"])
        self.assertFalse(encoder_messages(self.laptop)[0]["act"])

    async def test_dead_connection_is_dropped(self):
        self.phone.send_text.side_effect = RuntimeError("closed")
        await app.on_encoder_event({"event": "click"}, origin=self.laptop)
        self.assertNotIn(self.phone, app.connections)
        self.assertEqual(len(encoder_messages(self.kiosk)), 1)


if __name__ == "__main__":
    unittest.main()
