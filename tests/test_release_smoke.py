"""Self-contained offline unit tests for the open-source release (zero API cost, zero private media)."""
import json
import secrets
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
from docx import Document

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bilingual_asr as ba
import docx_exporter as de
import media_pipeline as mp
import screen_ocr as so
import speech_review as sr
import transcript_organizer as ai


def _resp(obj):
    return {"choices": [{"message": {"content": json.dumps(obj, ensure_ascii=False)}, "finish_reason": "stop"}]}


class ReleaseSmokeTests(unittest.TestCase):
    def test_default_unified_mode_and_link_parser(self):
        proc = mp.MediaProcessor()
        self.assertTrue(proc.general_mode)
        self.assertFalse(proc.exam_mode)
        self.assertEqual(mp.parse_link("https://www.bilibili.com/video/BV1xx411c7mD").kind, "bilibili")
        self.assertEqual(mp.parse_link("https://v.douyin.com/AbCd123/").kind, "douyin")
        with self.assertRaises(ValueError):
            mp.parse_link("https://example.com/not-supported")

    def test_speech_review_bounds_and_numbers(self):
        self.assertEqual(sr.qualifiers("340分及以上"), [("340分", "以上")])
        self.assertEqual(sr.qualifiers("三百四十分以上"), [("340分", "以上")])
        self.assertEqual(mp.review_numbers("一共两万五千元"), ("25000",))

    def test_screen_ocr_guards_and_recovery(self):
        segs = [
            mp.SpeechSegment(5.0, "我们用 欧拉马 和 Harness KG 来部署本地模型", end=10.0),
            mp.SpeechSegment(15.0, "it is not able to run the model in the cloud", end=20.0),
        ]
        frames = [
            so.ScreenFrame(6.0, "Ollama HarnessKG local LLM runner", ""),
            so.ScreenFrame(16.0, "NOTABLE MODEL CLAUDE", ""),
        ]
        so.review_with_screen(segs, frames)
        self.assertIn("Ollama", segs[0].text)
        self.assertIn("HarnessKG", segs[0].text)
        # ALL-CAPS NOTABLE, common word model, and unanchored pure-EN cloud must NOT be corrupted
        self.assertEqual(segs[1].text, "it is not able to run the model in the cloud")

    def test_bilingual_asr_acronyms_and_unified_exam_merge(self):
        self.assertEqual(ba.technical_terms("介绍 M C P 协议", "MCP 教程"), "介绍 MCP 协议")
        proc = mp.MediaProcessor()
        samples = np.zeros(32000, dtype=np.float32)
        spans = [dict(start=0, end=16000)]
        fake_stream = Mock()
        fake_stream.result.text = "高数强化课跟武忠祥老师一共十八讲"
        fake_mandarin = Mock()
        fake_mandarin.create_stream.return_value = fake_stream
        proc._mandarin_model = fake_mandarin
        with patch.object(ba, "Recognizer") as mock_rec, patch.object(proc, "load_mandarin"):
            eng = mock_rec.return_value.__enter__.return_value
            eng.decode.side_effect = [
                ("高数强化课跟吴忠祥老师一共十二讲", "Chinese"),
                ("高数强化课跟武忠祥老师一共十八讲", "Chinese"),
            ]
            segs = proc.transcribe_bilingual(samples, spans, lambda *_: None, "数学课程")
        self.assertIn("武忠祥", segs[0].text)
        self.assertIn("十八讲", segs[0].text)

    def test_organizer_numbers_verbatim_guardrails_and_docx_export(self):
        self.assertTrue(ai._value_numbers_supported("1,200元", "每人一千两百元"))
        self.assertTrue(ai._value_numbers_supported("3-4小时", "每天学习三四个小时"))
        self.assertTrue(ai._value_numbers_supported("0分或5分", "一分没有或者五分"))
        self.assertFalse(ai._value_numbers_supported("350分", "复试线二百六十六分"))

        block = "`0:01:05` 我们使用 Docker 来部署微服务架构，千万不要买盗版教程。"
        q = ai.verbatim(block, "我们使用docker来部署微服务架构")
        self.assertIn(q, block)
        self.assertEqual(ai.locate(block, q, 1, 1), "0:01:05")

        p_bad = {"claim": "推荐购买盗版教程", "detail": "非常推荐入手。", "quote": "千万不要买盗版教程"}
        ai._check_point_guardrails(p_bad, block)
        self.assertIn("否定", p_bad["detail"])

        cfg = ai.Settings(secrets.token_hex(16))
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "demo.md"
            src.write_text("# 转写正文\n\n" + block + "\n", encoding="utf-8")
            out_dir = tmp_path / "docs"

            def fake_post(_s, _payload):
                return _resp(dict(
                    title="Docker 微服务部署入门", kind="技术教程",
                    summary="介绍使用 Docker 部署微服务架构的核心要点。",
                    key=["使用 Docker 部署微服务架构。"],
                    topics=[dict(name="核心概念", points=[dict(
                        claim="使用 Docker 部署微服务", detail="适合快速交付与环境隔离。",
                        quote="我们使用 Docker 来部署微服务架构", time="0:01:05",
                    )])],
                    facts=[dict(item="工具", value="Docker", evidence="我们使用 Docker 来部署微服务架构")],
                    warnings=["不要购买盗版教程。"],
                    actions=["配置 Dockerfile 并构建镜像。"],
                    views=["容器化可以显著简化部署。"],
                    fixes=[],
                ))

            with patch.object(ai, "post", side_effect=fake_post):
                dest = ai.organize(src, out_dir, cfg, threading.Event(), lambda *_: None)
            self.assertTrue(dest.is_file())
            doc = Document(dest)
            xml = doc._element.xml
            self.assertIn("tblLayout", xml)
            self.assertIn("引文定位 1/1 条（100%）", xml)
            self.assertNotIn("`0:01:05`", xml)

    def test_docx_exporter_sanitizes_control_chars_and_deep_paths(self):
        self.assertEqual(de.clean_xml_text("ok\x00\x0btext"), "oktext")
        with tempfile.TemporaryDirectory() as tmp:
            deep = Path(tmp) / ("a" * 60) / ("b" * 60) / ("c" * 60)
            name = de._build_dest_name(deep, "超长标题" * 40, 1)
            self.assertLessEqual(len(str(deep.resolve() / name)) + 4, de.MAX_SAFE_PATH)

    def test_in_memory_wav_builder_and_winmm_preview(self):
        import os
        import media_app
        wav = media_app._build_wav_bytes(b"\x00\x00" * 3200)
        self.assertTrue(wav.startswith(b"RIFF"))
        self.assertEqual(int.from_bytes(wav[4:8], "little"), len(wav) - 8)
        if os.name == "nt":
            cbuf = media_app._winmm_play_wav(wav)
            self.assertIsNotNone(cbuf)
            media_app._winmm_stop_wav()


if __name__ == "__main__":
    unittest.main()
