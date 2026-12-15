import asyncio
import base64
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import make_mocked_request

from bili_onebot_bridge.bili_client import read_limited_image
from bili_onebot_bridge.bridge import Bridge
from bili_onebot_bridge.config import Config, load_config
from bili_onebot_bridge.webui import WebUI


class BridgeRegressions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cfg = Config(path=self.root / "config.toml")
        self.cfg.bridge.state_file = str(self.root / "state.json")
        self.cfg.bili.sessdata = "test-fixture"

    async def test_failed_delivery_is_retried_without_resending_successes(self):
        self.cfg.bili.catchup_on_start = True
        bridge = Bridge(self.cfg)
        items = [
            dict(msg_key=key, ts=key, seqno=key, sender=42, kind="text", msg_type=1)
            for key in (1, 2, 3)
        ]
        bridge.bili.fetch_messages = AsyncMock(return_value=items)
        bridge._relay_to_onebot = AsyncMock(side_effect=[True, False, True, True])
        with patch("bili_onebot_bridge.bridge.parse_incoming", side_effect=lambda item: item):
            await bridge._pull_talker(42)
            bridge.state.save()
            bridge.state.load()
            await bridge._pull_talker(42)
            await bridge._pull_talker(42)
        relayed = [call.args[1]["msg_key"] for call in bridge._relay_to_onebot.await_args_list]
        self.assertEqual(relayed, [1, 2, 2, 3])

    async def test_supported_images_obey_size_limits(self):
        self.cfg.bili.max_image_bytes = 3
        bridge = Bridge(self.cfg)
        encoded = base64.b64encode(b"abc").decode()
        self.assertEqual(await bridge._load_image({"file": "base64://" + encoded}), b"abc")
        self.assertIsNone(await bridge._load_image({"file": "base64://YWJjZA=="}))
        directory = self.root / "images"
        directory.mkdir()
        (directory / "small.png").write_bytes(b"abc")
        (directory / "large.png").write_bytes(b"abcd")
        self.assertIsNone(await bridge._load_image({"file": str(directory / "small.png")}))
        self.cfg.bili.local_image_root = "images"
        self.assertEqual(await bridge._load_image({"file": "small.png"}), b"abc")
        self.assertIsNone(await bridge._load_image({"file": "large.png"}))

    async def test_ignored_share_types_warn_once_and_stay_deduplicated(self):
        self.cfg.bili.catchup_on_start = True
        self.cfg.bridge.ignore_msg_types = [7, 14]
        bridge = Bridge(self.cfg)
        items = [
            dict(msg_key=kind, ts=kind, seqno=kind, sender=42, kind="text", msg_type=kind)
            for kind in (7, 14)
        ]
        bridge.bili.fetch_messages = AsyncMock(return_value=items)
        bridge._relay_to_onebot = AsyncMock()
        with patch("bili_onebot_bridge.bridge.parse_incoming", side_effect=lambda item: item):
            with self.assertLogs("bili-bridge", level="WARNING") as logs:
                await bridge._pull_talker(42)
                await bridge._pull_talker(42)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(len(bridge.state.get(42)["seen"]), 2)
        bridge._relay_to_onebot.assert_not_awaited()

    async def test_image_stream_stops_when_budget_is_exhausted(self):
        async def chunks(_size):
            yield b"ab"
            yield b"cd"
            self.fail("image reader consumed more chunks after hitting its limit")

        response = SimpleNamespace(content=SimpleNamespace(iter_chunked=chunks))
        self.assertIsNone(await read_limited_image(response, 3))

    async def test_config_save_reloads_a_distinct_snapshot(self):
        previous = self.cfg
        snapshots = []

        async def reload(updated):
            self.assertEqual(previous.onebot.self_id, 10000)
            self.assertEqual(load_config(previous.path).onebot.self_id, updated.onebot.self_id)
            await asyncio.sleep(0)
            snapshots.append(updated)
            return []

        ui = WebUI(previous, reload_cb=reload)
        request = make_mocked_request("POST", "/api/config", headers={"Host": "localhost:6200"})
        request.json = AsyncMock(return_value={"onebot": {"self_id": 42}})
        response = await ui._post_config(request)
        self.assertEqual(response.status, 200)
        self.assertIs(ui.cfg, snapshots[0])
        self.assertEqual(ui.cfg.onebot.self_id, 42)

    async def test_remote_webui_requires_a_token(self):
        self.cfg.webui.host = "0.0.0.0"
        ui = WebUI(self.cfg)
        with self.assertRaises(ValueError):
            await ui.start()

    async def test_failed_disk_write_preserves_active_config(self):
        ui = WebUI(self.cfg, reload_cb=AsyncMock())
        request = make_mocked_request("POST", "/api/config", headers={"Host": "localhost:6200"})
        request.json = AsyncMock(return_value={"onebot": {"self_id": 42}})
        with patch("bili_onebot_bridge.webui.save_config", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                await ui._post_config(request)
        self.assertIs(ui.cfg, self.cfg)
        self.assertEqual(ui.cfg.onebot.self_id, 10000)
        ui._reload_cb.assert_not_awaited()
