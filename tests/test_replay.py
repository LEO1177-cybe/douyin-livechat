"""单元、接口与 286 帧离线回放回归测试（严格只读 cache\\frames，绝不修改）。

运行方式：
  # 1) 快速单测 + HTTP/SSE + MCP + ROI 样本测试（几秒内完成）
  .venv\\Scripts\\python.exe -m unittest tests.test_replay -v

  # 2) 含 286 帧全量回放验收（建议在 GPU 可用环境运行）
  .venv\\Scripts\\python.exe tests\\test_replay.py --full
"""
from __future__ import annotations

import csv
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from livechat.alias import UserAliasMerger, consolidate_events, same_user_name  # noqa: E402
from livechat.config import LiveChatConfig, load_gifts  # noqa: E402
from livechat.dedupe import TailDiffer  # noqa: E402
from livechat.hermes_plugin import register as hermes_register  # noqa: E402
from livechat.http_api import LiveChatHTTPServer  # noqa: E402
from livechat.mcp_server import LiveChatMCPServer  # noqa: E402
from livechat.parse import CIRCLED, canon_gift, clean_name, parse_row  # noqa: E402
from livechat.preprocess import crop_roi, detect_roi_with_meta, mask_badges, read_image_bgr  # noqa: E402
from livechat.rebuild import build_lines, build_rows, filter_rows  # noqa: E402
from livechat.service import LiveChatService, process_offline  # noqa: E402
from livechat.writer import SessionWriter, export_session, render_rankings  # noqa: E402

FRAMES_DIR = ROOT / "cache" / "frames"
SAMPLES_DIR = ROOT / "cache" / "samples"
BADGE_DIGIT_CJK_RE = re.compile(r"^\d{1,2}[\u4e00-\u9fff]")


class TestParseAndRebuild(unittest.TestCase):
    def setUp(self) -> None:
        self.gifts = load_gifts(ROOT / "gifts.txt")

    def test_clean_name_strips_badges_preserves_valid_digits(self) -> None:
        self.assertEqual(clean_name("①鸿禧"), "鸿禧")
        self.assertEqual(clean_name("5麒麟墨影"), "麒麟墨影")
        self.assertEqual(clean_name("25 无际"), "无际")
        self.assertEqual(clean_name("①5每次睡着成龙都喊我投降："), "每次睡着成龙都喊我投降")
        # 21:35 / 21:39 实采中的多徽章与边缘残留前缀
        self.assertEqual(clean_name("031 112 休斯炖小狗"), "休斯炖小狗")
        self.assertEqual(clean_name("Q33 竖白同异"), "竖白同异")
        self.assertEqual(clean_name("?8 晚睡早起"), "晚睡早起")
        self.assertEqual(clean_name("26 ）广志i"), "广志i")
        self.assertEqual(clean_name("15 Jay"), "Jay")
        self.assertEqual(clean_name("）沅"), "沅")
        self.assertEqual(clean_name("5"), "")
        # P0 #2：^\d{1,2}[A-Z] 与碎片清洗
        self.assertEqual(clean_name("15F陈泽 宽泛"), "陈泽 宽泛")
        self.assertEqual(clean_name("6F陈泽 ）又又子不爱冬天"), "陈泽又又子不爱冬天")
        self.assertEqual(clean_name("“”陈泽又又子不爱冬天"), "陈泽又又子不爱冬天")
        self.assertEqual(clean_name("级灯牌)"), "")
        self.assertEqual(clean_name("15级灯牌)"), "")
        # 英文或纯数字+字母用户名不应被误删
        self.assertEqual(clean_name("1vwdv"), "1vwdv")
        self.assertEqual(clean_name("2OnE张"), "2OnE张")

    def test_canon_gift(self) -> None:
        self.assertEqual(canon_gift("心心", self.gifts), "小心心")
        self.assertEqual(canon_gift("最好看", self.gifts), "你最好看")
        self.assertEqual(canon_gift("点亮粉丝团", self.gifts), "点亮粉丝团")
        self.assertEqual(canon_gift("气票", self.gifts), "人气票")
        # 21:35 / 21:39 / 22:13 实采礼物畸变校准 + 为你闪耀/星光闪耀严格区分
        self.assertEqual(canon_gift("粉丝国 粉丝团灯牌", self.gifts), "粉丝团灯牌")
        self.assertEqual(canon_gift("粉兰国 粉丝团灯牌", self.gifts), "粉丝团灯牌")
        self.assertEqual(canon_gift("粉丝团灯送出 牌", self.gifts), "粉丝团灯牌")
        self.assertEqual(canon_gift("粉丝国粉丝团", self.gifts), "粉丝团灯牌")
        self.assertEqual(canon_gift("粉丝国 粉丝团", self.gifts), "粉丝团灯牌")
        self.assertEqual(canon_gift("星光", self.gifts), "星光闪耀")
        self.assertEqual(canon_gift("星光闪耀", self.gifts), "星光闪耀")
        self.assertEqual(canon_gift("为你闪耀", self.gifts), "为你闪耀")
        self.assertNotEqual(canon_gift("为你闪耀", self.gifts), canon_gift("星光闪耀", self.gifts))
        self.assertEqual(canon_gift("为你打call", self.gifts), "为你打call")
        self.assertEqual(canon_gift("PK宝箱", self.gifts), "PK宝箱")
        self.assertEqual(canon_gift("鼓力全开", self.gifts), "鼓力全开")
        self.assertEqual(canon_gift("thuglife", self.gifts), "Thuglife")
        # 空礼物行应丢弃，不产出空白礼物
        self.assertIsNone(parse_row({"text": "15 112 放火火警给我两根和天下：送出了", "conf": 0.95, "x0": 90}, self.gifts))

    def test_parse_role_event_preserved(self) -> None:
        ev = parse_row({"text": "恭喜 冷笙炽 开通了月度会员", "conf": 0.96, "x0": 80}, self.gifts)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["kind"], "role")
        self.assertEqual(ev["user"], "冷笙炽")
        self.assertEqual(ev["role"], "会员")

    def test_alias_merge_and_2s_chat_merge(self) -> None:
        self.assertTrue(same_user_name("冷笙炽", "冷笙烂"))
        self.assertTrue(same_user_name("冷笙炽", "冷笙烬"))
        self.assertTrue(same_user_name("15F陈泽 宽泛", "陈泽宽泛"))
        self.assertFalse(same_user_name("张岸风", "李小胡"))
        self.assertFalse(same_user_name("神秘人", "神秘人608228"))

        sample_events = [
            {"kind": "chat", "user": "冷笙烂", "text": "我的派对", "conf": 0.854, "raw": "冷笙烂：我的派对", "t_epoch": 100.0},
            {"kind": "chat", "user": "冷笙炽", "text": "我的派对", "conf": 0.886, "raw": "冷笙炽：我的派对", "t_epoch": 100.6},
            {"kind": "chat", "user": "冷笙烬", "text": "我的派对", "conf": 0.860, "raw": "冷笙烬：我的派对", "t_epoch": 101.4},
            {"kind": "chat", "user": "冷笙炽", "text": "冲冲冲", "conf": 0.950, "raw": "冷笙炽：冲冲冲", "t_epoch": 105.0},
            {"kind": "role", "user": "冷笙烬", "role": "星守护", "conf": 0.94, "raw": "恭喜冷笙烬开通星守护", "t_epoch": 106.0},
            {"kind": "gift", "user": "15F陈泽 宽泛", "gift": "星光闪耀", "n": 1, "conf": 0.81, "raw": "r1", "t_epoch": 107.0},
            {"kind": "gift", "user": "陈泽宽泛", "gift": "星光闪耀", "n": 1, "conf": 0.95, "raw": "r2", "t_epoch": 107.5},
            {"kind": "chat", "user": "鑫年芮", "text": "．", "conf": 0.89, "raw": "鑫年芮：．", "t_epoch": 110.0},
            {"kind": "chat", "user": "鑫年芮", "text": ".", "conf": 0.973, "raw": "鑫年芮：.", "t_epoch": 110.4},
        ]
        merged, aliases = consolidate_events(sample_events)
        # 冷笙炽/冷笙烂/冷笙烬 必须归成 1 个人，且 2 秒内 3 条“我的派对”合为 1 条保留最高 conf=0.886
        leng_events = [e for e in merged if e["user"] == "冷笙炽"]
        self.assertEqual(len(leng_events), 3)  # 1条我的派对 + 1条冲冲冲 + 1条星守护
        self.assertEqual(leng_events[0]["conf"], 0.886)
        self.assertEqual(leng_events[2]["kind"], "role")
        self.assertEqual(leng_events[2]["alias"], "冷笙烬")
        self.assertIn("冷笙烂", aliases.get("冷笙炽", []))
        self.assertIn("冷笙烬", aliases.get("冷笙炽", []))

        # 15F陈泽 宽泛 与 陈泽宽泛 归为 1 人，alias 可追溯
        kuan_events = [e for e in merged if e["kind"] == "gift"]
        self.assertEqual({e["user"] for e in kuan_events}, {"陈泽宽泛"})
        self.assertEqual(kuan_events[0]["alias"], "15F陈泽 宽泛")

        # 鑫年芮 2 秒内 "．" 与 "." 合并保留 conf=0.973
        xin_events = [e for e in merged if e["user"] == "鑫年芮"]
        self.assertEqual(len(xin_events), 1)
        self.assertEqual(xin_events[0]["conf"], 0.973)
        self.assertEqual(xin_events[0]["text"], ".")

    def test_parse_row_cleans_enter_and_drops_empty(self) -> None:
        ev = parse_row({"text": "5麒麟墨影来了", "conf": 0.95, "x0": 68}, self.gifts)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["kind"], "enter")
        self.assertEqual(ev["user"], "麒麟墨影")

        # 孤立 "来了"（无用户名）应丢弃
        self.assertIsNone(parse_row({"text": "来了", "conf": 0.99, "x0": 43}, self.gifts))
        # 无冒号残片应丢弃
        self.assertIsNone(parse_row({"text": "随机碎片", "conf": 0.8, "x0": 90}, self.gifts))
        # 空内容弹幕记为（表情/图片）
        chat_ev = parse_row({"text": "5 每次睡着成龙都喊我投降：", "conf": 0.99, "x0": 93}, self.gifts)
        self.assertIsNotNone(chat_ev)
        self.assertEqual(chat_ev["kind"], "chat")
        self.assertEqual(chat_ev["user"], "每次睡着成龙都喊我投降")
        self.assertEqual(chat_ev["text"], "（表情/图片）")

    def test_build_rows_merges_wrap_but_keeps_next_message(self) -> None:
        lines = [
            {"y0": 362, "y1": 387, "x0": 111, "yc": 374.5, "text": "每次睡着成龙都喊我投降：送出了人气", "conf": 0.95},
            {"y0": 389, "y1": 410, "x0": 42, "yc": 399.5, "text": "票×1", "conf": 0.96},
            {"y0": 658, "y1": 678, "x0": 69, "yc": 668.0, "text": "兄弟你好香：送出了 小心心×1", "conf": 0.95},
            {"y0": 690, "y1": 714, "x0": 68, "yc": 702.0, "text": "席喜：美人", "conf": 0.94},
        ]
        rows = build_rows(lines)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["text"], "每次睡着成龙都喊我投降：送出了人气票×1")
        self.assertEqual(rows[1]["text"], "兄弟你好香：送出了 小心心×1")
        self.assertEqual(rows[2]["text"], "席喜：美人")

        # P0-2：密集刷屏 666 场景下，即使漏读冒号或 x0<80，短行/有徽章行/不同视觉行带绝不能跨行粘连
        spam_bands = [
            {"y0": 100, "y1": 122, "has_badge": True, "badge_count": 1},
            {"y0": 134, "y1": 156, "has_badge": True, "badge_count": 1},
            {"y0": 168, "y1": 190, "has_badge": False, "badge_count": 0},
            {"y0": 202, "y1": 224, "has_badge": False, "badge_count": 0},
        ]
        spam_boxes = [
            {"x0": 57, "x1": 150, "y0": 102, "y1": 121, "text": "******：666", "conf": 0.9},
            {"x0": 56, "x1": 165, "y0": 135, "y1": 155, "text": "杜******666", "conf": 0.88},
            {"x0": 15, "x1": 135, "y0": 169, "y1": 189, "text": "秀******666", "conf": 0.87},
            {"x0": 16, "x1": 180, "y0": 203, "y1": 223, "text": "*****为主播点赞了", "conf": 0.91},
        ]
        spam_lines = build_lines(spam_boxes, row_bands=spam_bands)
        self.assertEqual(len(spam_lines), 4)
        spam_rows = build_rows(spam_lines, roi_w=430)
        self.assertEqual(len(spam_rows), 4, f"密集刷屏发生了跨行粘连: {spam_rows}")
        self.assertEqual(spam_rows[0]["text"], "******：666")
        self.assertEqual(spam_rows[1]["text"], "杜******666")
        self.assertEqual(spam_rows[2]["text"], "秀******666")
        self.assertEqual(spam_rows[3]["text"], "*****为主播点赞了")

    def test_masked_name_alias_protection_and_fuzzy_sys(self) -> None:
        # 掩码名不能互相归并
        self.assertFalse(same_user_name("徐*****", "张*****"))
        self.assertFalse(same_user_name("毛***", "毛****"))
        # 31③手***** -> 手*****
        self.assertEqual(clean_name("31③手*****"), "手*****")
        # 系统公告模糊识别（欢迎 -> 欠迎）
        sys_ev = parse_row({"text": "徐*****：欠迎来到直播间，严禁未成年人理性消费", "conf": 0.9, "x0": 40}, self.gifts)
        self.assertIsNotNone(sys_ev)
        self.assertEqual(sys_ev["kind"], "sys")

    def test_historical_csv_gifts_100pct_in_vocab(self) -> None:
        from tools.audit_gifts import audit_historical_gifts
        res = audit_historical_gifts(ROOT)
        self.assertTrue(res["ok"], f"历史 CSV 存在未命中 gifts.txt 的礼物: {res['missed']}")
        self.assertEqual(res["hit_rate_pct"], 100.0)


class TestDedupeAndPreprocess(unittest.TestCase):
    def test_tail_differ_suppresses_badge_flicker_and_resume_burst(self) -> None:
        d = TailDiffer(sim_thr=0.9, mem_ttl=20.0, tail_frac=0.5)
        # 首帧当历史，不发射
        self.assertEqual(d.update(["A：1", "B：2", "C：3", "D：4"], 100.0), [])
        # 尾部新增一条
        self.assertEqual(d.update(["B：2", "C：3", "D：4", "①鸿禧：哇"], 101.0), [3])
        # 徽章闪现变化（①鸿禧:哇 -> 鸿禧:哇），应被去重压制
        self.assertEqual(d.update(["B：2", "C：3", "D：4", "鸿禧：哇"], 102.0), [])
        # 暂停恢复后 reset_view，不重复写已有消息
        d.reset_view()
        self.assertEqual(d.update(["B：2", "C：3", "D：4", "鸿禧：哇"], 105.0), [])
        self.assertEqual(d.update(["C：3", "D：4", "鸿禧：哇", "新用户：你好"], 106.0), [3])
        # 上半部旧礼物滚动超 20s 后，下半部同一用户再次送出同名礼物应正常记录
        d2 = TailDiffer(sim_thr=0.9, mem_ttl=20.0, tail_frac=0.5)
        self.assertEqual(d2.update(["甲：送出了人气票×1", "乙：1", "丙：2", "丁：3"], 0.0), [])
        self.assertEqual(d2.update(["甲：送出了人气票×1", "乙：1", "丙：2", "丁：3"], 15.0), [])
        self.assertEqual(d2.update(["甲：送出了人气票×1", "丙：2", "丁：3", "甲：送出了人气票×1"], 22.0), [3])

        # 前缀剥离再去重：徽章残片不同（Q33 / 33 90 / ））时应判定为同一条消息
        d3 = TailDiffer(sim_thr=0.9, mem_ttl=20.0, tail_frac=0.5)
        self.assertEqual(d3.update(["A：1", "B：2", "C：3", "33 90 竖白同异：送出了 粉丝团灯牌×1"], 10.0), [])
        self.assertEqual(d3.update(["A：1", "B：2", "C：3", "Q33 竖白同异：送出了 粉丝团灯X 牌×1"], 12.0), [])
        self.assertEqual(d3.update(["B：2", "C：3", "Q33 竖白同异：送出了 粉丝团灯X 牌×1", "）沅：遇见甲亢哥"], 13.0), [3])
        self.assertEqual(d3.update(["B：2", "C：3", "Q33 竖白同异：送出了 粉丝团灯X 牌×1", "沅：遇见甲亢哥"], 15.0), [])

    def test_auto_roi_detection_on_sample_frame(self) -> None:
        wgc = SAMPLES_DIR / "wgc_frame.png"
        if wgc.is_file():
            bgr = read_image_bgr(wgc)
            roi, src, sk = detect_roi_with_meta(bgr, LiveChatConfig(), use_cache=False)
            self.assertEqual(src, "auto_divider")
            self.assertEqual(sk, 0)
            self.assertGreaterEqual(roi[0], 1510)
            self.assertGreaterEqual(roi[3], 700)

        # 高屏 1845x1528 绝不能把 ROI 高度夹死在 910
        live_now = SAMPLES_DIR / "live_now.png"
        if live_now.is_file():
            bgr_hi = read_image_bgr(live_now)
            roi_hi, src_hi, sk_hi = detect_roi_with_meta(bgr_hi, LiveChatConfig(), use_cache=False)
            self.assertEqual(src_hi, "auto_divider")
            self.assertEqual(sk_hi, 0)
            self.assertGreater(roi_hi[1] + roi_hi[3], 1400, f"底部最新弹幕被截断: {roi_hi}")
            self.assertGreater(roi_hi[3], 1000, f"高屏 ROI 高度不应被夹死在 910: {roi_hi}")
            # 动态徽章掩膜应覆盖 1845 宽 HiDPI 的全部多徽章簇
            crop_hi = crop_roi(bgr_hi, roi_hi)
            _, nb = mask_badges(crop_hi)
            self.assertGreaterEqual(nb, 20, f"HiDPI 徽章漏遮: {nb}")

    def test_mask_badges_runs_on_sample(self) -> None:
        f0 = FRAMES_DIR / "f_00000.png"
        if not f0.is_file():
            self.skipTest("缺少样本 f_00000.png")
        bgr = read_image_bgr(f0)
        masked, n = mask_badges(bgr)
        self.assertEqual(masked.shape, bgr.shape)
        self.assertGreaterEqual(n, 5)


class TestWriterHttpAndMCP(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="livechat_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_writer_csv_escaping_monotonic_ts_and_export(self) -> None:
        w = SessionWriter(self.tmp / "sess", "测试主播", 1765186933.0, session_id="test_sess")
        r1 = w.emit({"kind": "chat", "user": "用户,带逗号", "text": '他说"好看"', "conf": 0.99, "raw": "r1"}, 1765186940.0)
        # 传入更小时间戳时应被单调钳位
        r2 = w.emit({"kind": "enter", "user": "张三,李四", "conf": 0.98, "raw": "r2"}, 1765186935.0)
        r3 = w.emit({"kind": "gift", "user": "鸿禧", "gift": "小心心", "n": 2, "conf": 0.97, "raw": "r3"}, 1765186945.0)
        w.close()

        self.assertGreaterEqual(r2["t_epoch"], r1["t_epoch"])
        self.assertGreaterEqual(r3["t_epoch"], r2["t_epoch"])
        self.assertIn("+", r1["ts"])  # 带时区偏移（或本地 ISO offset）
        self.assertEqual(r1["session"], "test_sess")

        # CSV 每行严格 6 列
        with open(w.csv_path, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(len(rows), 4)
        for row in rows:
            self.assertEqual(len(row), 6)
        self.assertEqual(rows[1][2], "用户,带逗号")
        self.assertEqual(rows[1][3], '他说"好看"')

        # md 不应包含进场行，应包含礼物汇总与统计
        md = w.md_path.read_text(encoding="utf-8")
        self.assertNotIn("张三,李四", md)
        self.assertIn("## 礼物汇总", md)
        self.assertIn("| 鸿禧 | 小心心 | 2 |", md)

        # 结束时落 摘要.json + 排行 + role 分支
        self.assertTrue(w.summary_path.is_file())
        summary = json.loads(w.summary_path.read_text(encoding="utf-8"))
        self.assertIn("totals", summary)
        self.assertIn("ranking", summary)
        self.assertEqual(summary["totals"]["gift_items"], 2)

        # export_session 往返（含 摘要.json）
        exp_dir = self.tmp / "exported"
        written = export_session(w.jsonl_path, out_dir=exp_dir, formats=("md", "csv", "json"))
        self.assertTrue(Path(written["md"]).is_file())
        self.assertTrue(Path(written["csv"]).is_file())
        self.assertTrue(Path(written["summary"]).is_file())

    def test_writer_role_rankings_and_summary_json(self) -> None:
        w = SessionWriter(self.tmp / "role_sess", "实采测试", 1765186933.0, session_id="role_sess")
        w.emit({"kind": "chat", "user": "冷笙烂", "text": "我的派对", "conf": 0.85, "raw": "冷笙烂：我的派对"}, 1765186940.0)
        w.emit({"kind": "chat", "user": "冷笙炽", "text": "我的派对", "conf": 0.91, "raw": "冷笙炽：我的派对"}, 1765186940.8)
        w.emit({"kind": "chat", "user": "冷笙炽", "text": "再来一条", "conf": 0.94, "raw": "冷笙炽：再来一条"}, 1765186945.0)
        w.emit({"kind": "role", "user": "冷笙炽", "role": "会员", "conf": 0.95, "raw": "恭喜冷笙炽开通会员"}, 1765186946.0)
        w.emit({"kind": "gift", "user": "冷笙烬", "gift": "星光闪耀", "n": 2, "conf": 0.96, "raw": "r"}, 1765186947.0)
        res = w.close()

        md = w.md_path.read_text(encoding="utf-8")
        self.assertIn("## 发言排行（按弹幕次数）", md)
        self.assertIn("⭐ 会员", md)
        self.assertIn("🎁 星光闪耀×2", md)

        summary = json.loads(w.summary_path.read_text(encoding="utf-8"))
        self.assertEqual(summary["totals"]["unique_users"], 1)
        self.assertEqual(summary["totals"]["chat"], 2)
        self.assertEqual(summary["totals"]["role"], 1)
        self.assertEqual(summary["totals"]["gift_items"], 2)
        top = summary["ranking"][0]
        self.assertEqual(top["user"], "冷笙炽")
        self.assertEqual(top["chat"], 2)
        self.assertEqual(top["gifts"], {"星光闪耀": 2})
        self.assertEqual(top["roles"], ["会员"])
        self.assertTrue(Path(res["files"]["summary"]).is_file())

    def test_hermes_plugin_register_entrypoint(self) -> None:
        registered = {}

        class _FakeCtx:
            config = {"http_base": "http://127.0.0.1:18790"}

            def register_tool(self, *, name, toolset, schema, handler):
                registered[name] = (toolset, schema, handler)

        hermes_register(_FakeCtx())
        self.assertEqual(
            set(registered.keys()),
            {"livechat_start", "livechat_status", "livechat_events", "livechat_stats", "livechat_stop"},
        )
        for name, (toolset, schema, handler) in registered.items():
            self.assertEqual(toolset, "livechat")
            self.assertEqual(schema["name"], name)
            self.assertTrue(callable(handler))

        # 验证服务离线时 livechat_status 返回合法 JSON
        status_json = json.loads(registered["livechat_status"][2]({}))
        self.assertTrue(status_json["ok"])
        self.assertEqual(status_json["state"], "offline")

    def test_http_loopback_guard_and_endpoints(self) -> None:
        cfg = LiveChatConfig(out_dir=str(self.tmp / "out"))
        svc = LiveChatService(cfg)
        with self.assertRaises(ValueError):
            LiveChatHTTPServer(svc, host="0.0.0.0", port=0)

        srv = LiveChatHTTPServer(svc, host="127.0.0.1", port=0)
        srv.start_background()
        base = f"http://127.0.0.1:{srv.port}"
        try:
            # 1) /health
            with urllib.request.urlopen(f"{base}/health", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(health["ok"])
            self.assertEqual(health["state"], "idle")

            # 2) /ingest 写入弹幕与礼物
            for payload in [
                {"kind": "chat", "user": "观众甲", "text": "666", "room": "测试间"},
                {"kind": "gift", "user": "观众乙", "gift": "小心心", "n": 3, "room": "测试间"},
            ]:
                req = urllib.request.Request(
                    f"{base}/ingest",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(res["ok"])

            # 3) /events
            with urllib.request.urlopen(f"{base}/events?since_seq=0&kinds=chat,gift&limit=20", timeout=3) as resp:
                ev_res = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(ev_res["count"], 2)
            self.assertEqual(ev_res["next_seq"], 2)

            # 4) /stats
            with urllib.request.urlopen(f"{base}/stats?window=60", timeout=3) as resp:
                st_res = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(st_res["gift_total"], 3)
            self.assertEqual(st_res["counts"]["chat"], 1)

            # 5) /stream SSE 实时推送验证
            received = []

            def _read_sse():
                with urllib.request.urlopen(f"{base}/stream", timeout=5) as resp:
                    for _ in range(10):
                        line = resp.readline().decode("utf-8")
                        if line.startswith("data: "):
                            received.append(json.loads(line[6:]))
                            break

            t = threading.Thread(target=_read_sse, daemon=True)
            t.start()
            time.sleep(0.2)
            svc.ingest({"kind": "chat", "user": "SSE观众", "text": "实时收到"})
            t.join(timeout=3.0)
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["user"], "SSE观众")

            # 6) MCP Server 通过 HTTP 调通全部工具
            mcp = LiveChatMCPServer(http_base=base)
            init_resp = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "douyin-livechat")

            list_resp = mcp.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tool_names = [t["name"] for t in list_resp["result"]["tools"]]
            self.assertEqual(
                set(tool_names),
                {"livechat_status", "livechat_events", "livechat_stats", "livechat_start", "livechat_stop"},
            )

            stop_resp = mcp.handle_request(
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "livechat_stop", "arguments": {}}}
            )
            stop_payload = json.loads(stop_resp["result"]["content"][0]["text"])
            self.assertTrue(stop_payload["ok"])
            self.assertTrue(Path(stop_payload["files"]["md"]).is_file())
        finally:
            svc.stop()
            srv.close()

    def test_mcp_in_process_fallback(self) -> None:
        cfg = LiveChatConfig(out_dir=str(self.tmp / "mcp_out"))
        mcp = LiveChatMCPServer(http_base="http://127.0.0.1:1")
        mcp._local_service = LiveChatService(cfg)
        mcp._http_call = lambda *a, **kw: None  # type: ignore[method-assign]
        try:
            mcp._local_service.ingest({"kind": "chat", "user": "本地测试", "text": "你好", "room": "MCP间"})
            st = mcp.handle_request(
                {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "livechat_status", "arguments": {}}}
            )
            st_data = json.loads(st["result"]["content"][0]["text"])
            self.assertTrue(st_data["ok"])
            self.assertEqual(st_data["events"], 1)

            ev = mcp.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {"name": "livechat_events", "arguments": {"kinds": ["chat"], "limit": 10}},
                }
            )
            ev_data = json.loads(ev["result"]["content"][0]["text"])
            self.assertEqual(ev_data["count"], 1)
            self.assertEqual(ev_data["events"][0]["user"], "本地测试")
        finally:
            mcp._local_service.stop()


class TestOfflineReplayRegression(unittest.TestCase):
    def test_replay_286_frames_acceptance_criteria(self) -> None:
        if os.environ.get("LIVECHAT_RUN_FULL_REPLAY") != "1":
            self.skipTest("设置 LIVECHAT_RUN_FULL_REPLAY=1 或运行 python tests/test_replay.py --full 执行 286 帧全量回归")
        if not (FRAMES_DIR / "index.jsonl").is_file():
            self.skipTest("缺少 cache/frames 回放数据集")
        tmp_out = Path(tempfile.mkdtemp(prefix="livechat_replay_"))
        try:
            gifts = set(load_gifts(ROOT / "gifts.txt"))
            res = process_offline(
                frames_dir=FRAMES_DIR,
                out_root=tmp_out,
                title="回归验收",
                config=LiveChatConfig(),
            )
            print("\n[REPLAY RESULT]", json.dumps(res, ensure_ascii=False, indent=2))

            # 验收标准 A + 速度验收（>=1.5 fps，含 det/rec 分项计时与预热）
            self.assertEqual(res["frames"], 286)
            self.assertGreater(res["frames_skipped"], 100, "静止帧跳过优化未生效")
            self.assertGreater(res["warmup_ms"], 0.0, "未执行开跑前预热")
            self.assertGreaterEqual(res["ocr_fps"], 2.0, f"OCR 速度不达标（要求 >=1.5 fps）: {res['ocr_fps']}")
            self.assertGreater(res["det_ms_p50"], 0.0)
            self.assertGreater(res["rec_ms_p50"], 0.0)
            self.assertLess(res["det_ms_p50"], 200.0, f"det 仍过慢: {res['det_ms_p50']}ms")
            self.assertGreaterEqual(res["events"], 40, f"总事件数偏低: {res['events']}")
            self.assertLessEqual(res["events"], 55, f"总事件数偏高: {res['events']}")
            chats = res["counts"].get("chat", 0)
            gift_cnt = res["counts"].get("gift", 0)
            self.assertEqual(chats, 2, f"真实新增弹幕应为 2 条（无重复抖动），实测: {chats}")
            self.assertEqual(gift_cnt, 2, f"真实新增礼物应为 2 条（无旧消息误报），实测: {gift_cnt}")

            jsonl_path = Path(res["files"]["jsonl"])
            events = [json.loads(l) for l in jsonl_path.read_text(encoding="utf-8").splitlines() if l.strip()]
            prev_ts = ""
            for ev in events:
                ts = ev["ts"]
                if prev_ts:
                    self.assertGreaterEqual(ts, prev_ts, f"ts 非单调: {prev_ts} -> {ts}")
                prev_ts = ts

                user = ev.get("user", "")
                if user:
                    self.assertFalse(any(c in CIRCLED for c in user), f"用户名残留圈数字: {user}")
                    self.assertIsNone(BADGE_DIGIT_CJK_RE.match(user), f"用户名残留数字+汉字前缀: {user}")
                if ev["kind"] == "gift":
                    self.assertIn(ev["gift"], gifts, f"礼物未命中 gifts.txt: {ev['gift']}")

            # CSV 完整性检查
            with open(res["files"]["csv"], encoding="utf-8-sig", newline="") as f:
                csv_rows = list(csv.reader(f))
            self.assertEqual(len(csv_rows), len(events) + 1)
            for row in csv_rows:
                self.assertEqual(len(row), 6)

            # Markdown 检查（不含进场）
            md = Path(res["files"]["md"]).read_text(encoding="utf-8")
            self.assertIn("## 礼物汇总", md)
            self.assertIn("## 统计", md)
            self.assertNotIn("来了", md)
        finally:
            shutil.rmtree(tmp_out, ignore_errors=True)


if __name__ == "__main__":
    if "--full" in sys.argv:
        sys.argv.remove("--full")
        os.environ["LIVECHAT_RUN_FULL_REPLAY"] = "1"
    unittest.main(verbosity=2)
