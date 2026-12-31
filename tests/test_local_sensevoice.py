import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from douyin_favorites_knowledge import cli, local_sensevoice, local_whisper
from douyin_favorites_knowledge.config import load_config


class LocalSenseVoiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = self.root / "config.json"
        self.addCleanup(local_sensevoice._load_model.cache_clear)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["--config", str(self.cfg), *args])
        return rc, out.getvalue(), err.getvalue()

    def test_setup_and_missing_runtime(self):
        with patch.object(local_sensevoice, "_load_model") as load, patch.object(
            local_sensevoice, "check_environment", return_value={"ready": False, "missing": ["funasr"]}
        ):
            rc, out, _ = self.run_cli(
                "setup", "--knowledge-dir", str(self.root / "notes"),
                "--transcription", "sensevoice", "--skip-login",
            )
            self.assertEqual(rc, 0)
            self.assertIn("sensevoice", json.loads(out)["next_step"])
            config = load_config(self.cfg)
            self.assertEqual(config.transcription.provider, "local_sensevoice")
            self.assertEqual(config.transcription.model, "iic/SenseVoiceSmall")
            rc, out, _ = self.run_cli("check-config")
            self.assertEqual(rc, 1)
            summary = json.loads(out)
            self.assertEqual(summary["status"], "action_required")
            self.assertNotIn("cloud_transcription_pricing", summary)
            self.assertIn("local_sensevoice", summary["provider_discovery"])
            load.assert_not_called()

    def test_old_choices_and_new_interactive_choice(self):
        for number, option in [("3", "local"), ("4", "none"), ("5", "sensevoice")]:
            with patch("builtins.input", return_value=number):
                self.assertEqual(cli._choose_transcription(SimpleNamespace(transcription=None)), option)

    def test_skips_images_and_missing_media_without_loading(self):
        with patch.object(local_sensevoice, "_load_model") as load, patch.object(
            local_sensevoice, "check_environment", return_value={"ready": True}
        ), patch.object(local_whisper, "_download") as download:
            for item, status in [({"aweme_type": 68}, "skipped_image"), ({"audio_url": "bgm"}, "unavailable")]:
                result = local_sensevoice.transcribe(item, {})
                self.assertEqual(result["transcript_source"], "local_sensevoice")
                self.assertEqual(result["transcript_status"], status)
            load.assert_not_called()
            download.assert_not_called()

    def test_video_fallback_model_reuse_and_silence(self):
        payload = cli._config_payload(self.cfg, self.root / "notes", "sensevoice")
        self.cfg.write_text(json.dumps(payload), encoding="utf-8")
        config = load_config(self.cfg)
        item = {"play_url": "https://example.invalid/a", "video_url": "https://example.invalid/b"}
        model = Mock()
        model.generate.side_effect = [
            [{"text": "<|zh|><|NEUTRAL|><|Speech|><|withitn|>你好。"}, {"text": "<|en|>Hi."}],
            [{"text": "<|nospeech|><|BGM|>"}],
            [],
        ]
        factory = Mock(return_value=model)
        with patch.dict(sys.modules, {"funasr": SimpleNamespace(AutoModel=factory)}), patch.object(
            local_sensevoice, "check_environment", return_value={"ready": True}
        ), patch.object(local_whisper, "_download", side_effect=[
            ("failed", "expired"), (None, ""), (None, ""), (None, "")
        ]) as download, patch.object(local_whisper.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as ff:
            rows = cli._apply_configured_stages([item, item, item], config)
        self.assertEqual([c.args[0] for c in download.call_args_list[:2]], [item["play_url"], item["video_url"]])
        self.assertEqual(download.call_args.args[2], 512 * 1024 * 1024)
        self.assertIn("16000", ff.call_args.args[0])
        self.assertFalse(Path(model.generate.call_args.kwargs["input"]).exists())
        factory.assert_called_once()
        self.assertEqual(factory.call_args.kwargs["device"], "cpu")
        self.assertEqual(factory.call_args.kwargs["vad_model"], "fsmn-vad")
        self.assertFalse(factory.call_args.kwargs["trust_remote_code"])
        self.assertEqual(rows[0]["transcript"], "你好。\nHi.")
        self.assertEqual(rows[0]["transcript_source"], "local_sensevoice")
        self.assertEqual(rows[0]["transcript_status"], "success")
        for row in rows[1:]:
            self.assertEqual(row["transcript_status"], "unavailable")
            self.assertEqual(row["transcript_error"], "no_speech")

    def test_model_load_failure_stops_scan_without_leaking_details(self):
        self.cfg.write_text(json.dumps(cli._config_payload(self.cfg, self.root / "notes", "sensevoice")))
        media = self.root / "media.json"
        media.write_text(json.dumps({"items": [{"aweme_id": "7000000000000000001",
                                                "play_url": "https://example.invalid/video"}]}))
        review = self.root / "review.json"
        fake = SimpleNamespace(AutoModel=Mock(side_effect=OSError("sensitive download detail")))
        with patch.dict(sys.modules, {"funasr": fake}), patch.object(
            local_sensevoice, "check_environment", return_value={"ready": True}
        ), patch.object(local_whisper, "_download", return_value=(None, "")), patch.object(
            local_whisper.subprocess, "run", return_value=SimpleNamespace(returncode=0)
        ):
            rc, _, err = self.run_cli("scan", "--input", str(media), "--source-label", "fixture",
                                      "--review", str(review))
        self.assertEqual(rc, 1)
        self.assertIn("SenseVoice", err)
        self.assertNotIn("sensitive download detail", err)
        self.assertFalse(review.exists())


    def test_bad_audio_fails_one_item_without_switching_providers(self):
        self.cfg.write_text(json.dumps(cli._config_payload(self.cfg, self.root / "notes", "sensevoice")))
        config = load_config(self.cfg)
        item = {"play_url": "https://example.invalid/a"}
        model = Mock()
        model.generate.side_effect = [RuntimeError("internal detail"), [{"text": "下一条。"}]]
        with patch.object(local_sensevoice, "_load_model", return_value=model), patch.object(
            local_sensevoice, "check_environment", return_value={"ready": True}
        ), patch.object(local_whisper, "_download", return_value=(None, "")), patch.object(
            local_whisper.subprocess, "run", return_value=SimpleNamespace(returncode=0)
        ), patch.object(cli, "transcribe_with_siliconflow") as cloud:
            first, second = cli._apply_configured_stages([item, item], config)
        self.assertEqual(first["transcript_status"], "failed")
        self.assertEqual(first["transcript_error"], "SenseVoiceInferenceError")
        self.assertNotIn("internal detail", json.dumps(first))
        self.assertEqual(second["transcript"], "下一条。")
        cloud.assert_not_called()
