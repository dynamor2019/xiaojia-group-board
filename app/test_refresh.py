import asyncio
import contextlib
import io
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import crawl_ws as qq
import wx_crawl
from history_store import combine_groups, merge, load_store, save_store


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    def test_merge(self):
        a = dict(time="2026-12-17 08:00", sender="a", text="x"*81)
        b = dict(a, text=a["text"]+"y")
        new = [dict(a, mid=1, ctx="正文"), dict(a, mid=2), b]
        result = combine_groups({"旧 (1)": [a]}, {"新 (1)": new}, 0)
        self.assertEqual(list(result), ["新 (1)"])
        rows = result["新 (1)"]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["ctx"], "正文")
        self.assertEqual(merge(rows, new, 0), rows)

    def test_corrupt(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)/"bad.json"
            p.write_text("{")
            with self.assertRaises(ValueError):
                load_store(p)
            self.assertEqual(p.read_text(), "{")

    def test_wechat(self):
        with tempfile.TemporaryDirectory() as d, patch.object(wx_crawl, "DATA", Path(d)):
            a = dict(time=time.strftime("%Y-%m-%d %H:%M"), sender="a", text="公告")
            p, _ = wx_crawl.write_outputs({"a (1)": [a]}, 30)
            wx_crawl.write_outputs({"b (2)": [a]}, 30)
            wx_crawl.write_outputs({}, 30)
            self.assertEqual(len(load_store(p)), 2)

    async def test_partial_page(self):
        page = {"data": {"messages": [
            dict(message_seq=i, time=1700000000, message="@所有人 公告") for i in (1, 2)]}}
        with patch.object(qq, "call", AsyncMock(side_effect=[page, {"status": "failed"}])):
            rows, issue = await qq.crawl_group(1, "g", 3, 0, 0)
            self.assertEqual(len(rows), 2)
            self.assertTrue(issue)

    async def test_parallel(self):
        active = peak = 0

        async def call(action, params=None):
            nonlocal active, peak
            if action == "get_login_info":
                return {"data": {}}
            if action == "get_group_list":
                return {"data": [{"group_id": i} for i in range(69)]}
            active += 1
            peak = max(active, peak)
            await asyncio.sleep(.02)
            active -= 1
            return {"data": {"messages": []}}

        server = Mock(wait_closed=AsyncMock())
        with tempfile.TemporaryDirectory() as d, patch.object(qq, "conn", True),                 patch.object(qq, "serve", AsyncMock(return_value=server)),                 patch.object(qq, "call", call), patch("board_state.load", return_value={"muted": []}):
            args = SimpleNamespace(groups="", full=False, days=30, pages=15, pace=0,
                                   store=Path(d)/"store.json", out=Path(d)/"out.md")
            for args.workers in (1, 4):
                peak = 0
                t = time.monotonic()
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(await qq.main_async(args), 0)
                print(args.workers, round(time.monotonic()-t, 3))
                self.assertEqual(peak, args.workers)
    def test_wx_compressed_reply(self):
        import zstandard
        compress = zstandard.ZstdCompressor().compress
        for title, expected in [("收到", "收到"), ("＠ 所有人 请查看", "@所有人 请查看")]:
            xml = f"wxid_a:\n<msg><appmsg><title>{title}</title><refermsg><content>@所有人 旧通知</content></refermsg></appmsg></msg>"
            self.assertEqual(wx_crawl.parse_group_content(compress(xml.encode()), 244813135921),
                             ("wxid_a", expected))
        self.assertEqual(wx_crawl.parse_group_content(compress("u:\n@所有人 通知".encode())),
                         ("u", "@所有人 通知"))
