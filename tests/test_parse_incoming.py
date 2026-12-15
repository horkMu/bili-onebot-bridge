"""parse_incoming 离线单测：分享卡片（msg_type 7/14）与文本/图片的归一化。

不联网；运行方式：
    python -m unittest discover -s tests -v
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bili_onebot_bridge.bili_client import parse_incoming  # noqa: E402
from bili_onebot_bridge.config import BridgeConfig  # noqa: E402


def _msg(msg_type: int, content, **override) -> dict:
    raw = {
        "msg_type": msg_type,
        "content": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
        "timestamp": 1765000000,
        "sender_uid": 435216816,
        "msg_seqno": 7,
        "msg_key": 123,
    }
    raw.update(override)
    return raw


class ShareCardTest(unittest.TestCase):
    def test_video_with_bvid(self):
        item = parse_incoming(_msg(7, {
            "author": "社会易姐QwQ", "headline": "", "id": 246551172,
            "source": 5, "thumb": "http://i0.hdslb.com/x.jpg",
            "title": "合 成 大 東 瓜", "bvid": "BV16v411e7CW",
        }))
        self.assertEqual(item["kind"], "text")
        self.assertIn("[B站视频] 合 成 大 東 瓜 — 社会易姐QwQ", item["text"])
        self.assertIn("https://www.bilibili.com/video/BV16v411e7CW", item["text"])
        self.assertNotIn("/video/av", item["text"])

    def test_video_without_bvid_falls_back_to_av(self):
        item = parse_incoming(_msg(7, {
            "author": "UP", "title": "老视频", "source": 5, "id": 170001,
        }))
        self.assertEqual(item["kind"], "text")
        self.assertIn("https://www.bilibili.com/video/av170001", item["text"])

    def test_article(self):
        item = parse_incoming(_msg(7, {
            "author": "作者", "title": "文章标题", "source": 6, "id": 12345,
        }))
        self.assertIn("https://www.bilibili.com/read/cv12345", item["text"])
        self.assertIn("[B站专栏]", item["text"])

    def test_bangumi_ep(self):
        item = parse_incoming(_msg(7, {
            "title": "某番", "source": 16, "id": 9988, "source_desc": "番剧",
        }))
        self.assertIn("https://www.bilibili.com/bangumi/play/ep9988", item["text"])
        self.assertIn("[B站番剧]", item["text"])

    def test_explicit_url_wins_and_relative_scheme_completed(self):
        item = parse_incoming(_msg(7, {
            "title": "动态", "source": 11, "id": 1,
            "url": "//t.bilibili.com/98765",
        }))
        self.assertIn("https://t.bilibili.com/98765", item["text"])
        self.assertNotIn("t.bilibili.com/1\n", item["text"])

    def test_empty_card_is_other(self):
        item = parse_incoming(_msg(7, {}))
        self.assertEqual(item["kind"], "other")

    def test_share_other_live(self):
        item = parse_incoming(_msg(14, {
            "author": "主播", "source": "直播", "title": "直播标题",
            "desc": "直播简介", "url": "https://live.bilibili.com/123",
        }))
        self.assertEqual(item["kind"], "text")
        self.assertIn("[B站直播] 直播标题 — 主播", item["text"])
        self.assertIn("直播简介", item["text"])
        self.assertIn("https://live.bilibili.com/123", item["text"])

    def test_plain_text_unchanged(self):
        item = parse_incoming(_msg(1, {"content": "看这个 https://b23.tv/xxx"}))
        self.assertEqual(item, {
            "msg_type": 1, "sender": 435216816, "ts": 1765000000,
            "seqno": 7, "msg_key": 123, "kind": "text",
            "text": "看这个 https://b23.tv/xxx",
        })

    def test_image_unchanged(self):
        item = parse_incoming(_msg(2, {"url": "https://i0.hdslb.com/a.png"}))
        self.assertEqual(item["kind"], "image")
        self.assertEqual(item["url"], "https://i0.hdslb.com/a.png")

    def test_invalid_json_content_is_other(self):
        item = parse_incoming(_msg(7, "not-json"))
        self.assertEqual(item["kind"], "other")


class ConfigDefaultTest(unittest.TestCase):
    def test_default_ignore_does_not_drop_share(self):
        defaults = BridgeConfig().ignore_msg_types
        self.assertNotIn(7, defaults)
        self.assertNotIn(14, defaults)
        self.assertIn(5, defaults)  # 撤回


if __name__ == "__main__":
    unittest.main(verbosity=2)
