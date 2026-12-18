from __future__ import annotations

import io
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import threading
import unittest
import uuid
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from xml.etree import ElementTree

from lecture_poc import pipeline, tts
from lecture_poc.__main__ import build_parser, ensure_python_dependencies, main
from lecture_poc.srt_utils import extract_srt_entries, extract_text_lines_for_tts
from lecture_poc.tts_timing import plan_narration


def wav_bytes(duration: float = 0.1, frequency: float = 440.0, sample_rate: int = 24000) -> bytes:
    output = io.BytesIO()
    samples = [
        int(3000 * math.sin(2 * math.pi * frequency * i / sample_rate))
        for i in range(int(sample_rate * duration))
    ]
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return output.getvalue()


class ScratchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(__file__).parent / f".tts-test-{uuid.uuid4().hex}"
        self.directory.mkdir()
        self.addCleanup(shutil.rmtree, self.directory)


class SettingsTests(unittest.TestCase):
    def test_cli_passes_selected_tempo_to_pipeline(self) -> None:
        with patch("lecture_poc.__main__.ensure_python_dependencies"), \
                patch("lecture_poc.__main__.run_pipeline") as run:
            self.assertEqual(main(["--input", "i", "--outdir", "o", "--tts-max-tempo", "3.5"]), 0)
        self.assertEqual(run.call_args.args[0].tts_max_tempo, 3.5)
        self.assertEqual(run.call_args.args[0].tts_timing_mode, "smooth")
        self.assertEqual(run.call_args.args[0].subs_sync_mode, "tts-aligned")

    def test_deepl_api_and_cli_are_removed(self) -> None:
        parser = build_parser()
        self.assertNotIn("--deepl-api-key", parser.format_help())
        with self.assertRaises(SystemExit):
            parser.parse_args(["--input", "i", "--outdir", "o", "--translation-backend", "deepl"])
        self.assertFalse(hasattr(pipeline, "translate_with_deepl"))
        self.assertFalse(hasattr(pipeline.PipelineConfig(Path("i"), Path("o")), "deepl_api_key"))
        with self.assertRaises(pipeline.PipelineStepError):
            pipeline.run_pipeline(pipeline.PipelineConfig(
                Path("i"), Path("o"), translation_backend="deepl",
            ))

    def test_gemini_limit_falls_back_directly_to_argos(self) -> None:
        source = "1\n00:00:00,000 --> 00:00:01,000\nこんにちは\n"
        translated = source.replace("こんにちは", "Hello")
        exhausted = pipeline.GeminiRequestError("quota exceeded", status=429, retryable=True)
        with patch.object(pipeline, "get_gemini_api_key", return_value="test-key"), \
                patch.object(pipeline, "resolve_gemini_model_candidates", return_value=["test-model"]), \
                patch.object(pipeline, "translate_with_gemini", side_effect=exhausted), \
                patch.object(pipeline, "translate_with_argos", return_value=translated) as argos:
            self.assertEqual(
                pipeline.translate_plain_lines(["こんにちは"], "gemini", None, "test-model"),
                {"こんにちは": "Hello"},
            )
            argos.assert_called_once()
            argos.reset_mock()
            with patch.object(Path, "read_text", return_value=source), \
                    patch.object(Path, "write_text") as output:
                pipeline.translate_jp_srt(Path("jp"), Path("en"), True, "gemini", None, "test-model")
                output.assert_called_once_with(translated, encoding="utf-8")
                argos.assert_called_once_with(source)

    def test_gemini_nonlimit_failure_does_not_fall_back(self) -> None:
        with patch.object(pipeline, "get_gemini_api_key", return_value="test-key"), \
                patch.object(pipeline, "resolve_gemini_model_candidates", return_value=["test-model"]), \
                patch.object(pipeline, "translate_with_gemini", side_effect=RuntimeError("invalid key")), \
                patch.object(pipeline, "translate_with_argos") as argos:
            with self.assertRaisesRegex(RuntimeError, "invalid key"):
                pipeline.translate_plain_lines(["こんにちは"], "gemini", None, "test-model")
            argos.assert_not_called()

    def test_backend_defaults(self) -> None:
        config = pipeline.PipelineConfig(Path("input"), Path("output"))
        self.assertEqual(config.tts_max_tempo, 2.0)
        self.assertEqual(config.tts_backend, "piper")
        self.assertEqual(tts.resolve_voice("piper", config.voice), "en_US-ljspeech-medium")
        self.assertEqual(tts.resolve_voice("azure"), "en-US-AriaNeural")
        args = build_parser().parse_args(["--input", "i", "--outdir", "o"])
        self.assertEqual(args.tts_backend, "piper")
        self.assertEqual(args.tts_volume, "+100%")
        self.assertEqual(args.tts_max_tempo, 2.0)
        azure = build_parser().parse_args(
            ["--input", "i", "--outdir", "o", "--tts-backend", "azure"]
        )
        self.assertEqual(tts.resolve_voice(azure.tts_backend, azure.voice), "en-US-AriaNeural")

    def test_removed_backends_and_cross_backend_voices_are_rejected(self) -> None:
        for backend in ("edge-tts", "xtts-v2", "", "unknown"):
            with self.subTest(backend=backend), self.assertRaises(tts.TTSError):
                tts.resolve_voice(backend)
        for backend, voice in (
            ("piper", "en-US-AriaNeural"), ("azure", "en_US-ljspeech-medium"),
            ("azure", 'en-US-"><break/>Neural'),
        ):
            with self.subTest(backend=backend), self.assertRaises(tts.TTSError):
                tts.resolve_voice(backend, voice)

    def test_male_and_female_voice_selection_for_each_backend(self) -> None:
        parser = build_parser()
        voice_help = next(action.help for action in parser._actions if action.dest == "voice")
        self.assertIn("en_US-john-medium", voice_help)
        self.assertIn("en-US-AndrewNeural", voice_help)
        for backend, voices in (
            ("piper", ("en_US-ljspeech-medium", "en_US-john-medium")),
            ("azure", ("en-US-AriaNeural", "en-US-AndrewNeural")),
        ):
            for voice in voices:
                with self.subTest(backend=backend, voice=voice):
                    args = build_parser().parse_args(
                        ["--input", "i", "--outdir", "o", "--tts-backend", backend, "--voice", voice],
                    )
                    self.assertEqual(tts.resolve_voice(args.tts_backend, args.voice), voice)

    def test_region_and_volume_validation(self) -> None:
        self.assertEqual(tts.validate_azure_region(" EastUS "), "eastus")
        for value in ("", "a", "eastus.example", "eastus/path", "eastus:443", "a\nb", "a" * 51):
            with self.subTest(value=value), self.assertRaises(tts.TTSError):
                tts.validate_azure_region(value)
        for value, gain in (("+0%", 1), ("+100%", 2), ("+200%", 3), ("-100%", 0)):
            self.assertEqual(tts.volume_gain(value), gain)
        for value in ("1", "100%", "-101%", "NaN", "+2%;evil"):
            with self.subTest(value=value), self.assertRaises(tts.TTSError):
                tts.volume_gain(value)

    def test_selected_backend_dependencies_only(self) -> None:
        with patch("lecture_poc.__main__.importlib.util.find_spec", return_value=object()) as find:
            ensure_python_dependencies("argos", False, "piper")
            self.assertEqual(
                {call.args[0] for call in find.call_args_list},
                {"faster_whisper", "piper", "argostranslate"},
            )
            find.reset_mock()
            ensure_python_dependencies("argos", False, "azure")
            self.assertEqual(
                {call.args[0] for call in find.call_args_list},
                {"faster_whisper", "requests", "argostranslate"},
            )

    def test_invalid_settings_rejected_before_cached_output(self) -> None:
        for backend, voice in (("xtts-v2", None), ("edge-tts", None), ("piper", "wrong")):
            with self.subTest(backend=backend), patch.object(
                pipeline, "should_regenerate_en_mp3", return_value=False,
            ) as cache, self.assertRaises(pipeline.PipelineStepError):
                pipeline.generate_en_mp3(
                    Path("en.srt"), Path("jp.srt"), Path("input"), Path("en.mp3"),
                    voice, "+100%", False, 1, "no-overlap", backend, "tts-aligned", None,
                )
            cache.assert_not_called()

    def test_azure_missing_credentials_fail_before_pipeline_work(self) -> None:
        config = pipeline.PipelineConfig(Path("input"), Path("output"), tts_backend="azure")
        with patch.dict(os.environ, {"AZURE_SPEECH_KEY": "", "AZURE_SPEECH_REGION": ""}), patch.object(
            pipeline, "ensure_ffmpeg",
        ) as ffmpeg, self.assertRaises(pipeline.PipelineStepError):
            pipeline.run_pipeline(config)
        ffmpeg.assert_not_called()


class AzureTests(ScratchTest):
    def setUp(self) -> None:
        super().setUp()
        self.environment = patch.dict(
            os.environ, {"AZURE_SPEECH_KEY": "sentinel-secret", "AZURE_SPEECH_REGION": "eastus"},
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.request_error = type("RequestException", (Exception,), {})
        self.timeout = type("Timeout", (self.request_error,), {})
        self.response = Mock(status_code=200, content=wav_bytes())
        self.post = Mock(return_value=self.response)
        fake_requests = SimpleNamespace(
            post=self.post, Timeout=self.timeout, RequestException=self.request_error,
        )
        self.modules = patch.dict(sys.modules, {"requests": fake_requests})
        self.modules.start()
        self.addCleanup(self.modules.stop)

    def test_official_rest_escaped_ssml_and_wav(self) -> None:
        target = self.directory / "speech.wav"
        text = '<voice name="evil"> & quotes "\' Japanese 日本語'
        tts.AzureBackend().synthesize(text, target)
        self.post.assert_called_once()
        args, kwargs = self.post.call_args
        self.assertEqual(args[0], "https://eastus.tts.speech.microsoft.com/cognitiveservices/v1")
        self.assertEqual(kwargs["headers"]["Ocp-Apim-Subscription-Key"], "sentinel-secret")
        self.assertEqual(kwargs["timeout"], (10, 60))
        self.assertFalse(kwargs["allow_redirects"])
        root = ElementTree.fromstring(kwargs["data"])
        voices = list(root)
        self.assertEqual(len(voices), 1)
        self.assertEqual(voices[0].attrib["name"], "en-US-AriaNeural")
        self.assertEqual(voices[0].text, text)
        self.assertNotIn(b"sentinel-secret", kwargs["data"])
        with wave.open(str(target), "rb") as wav_file:
            self.assertEqual(wav_file.getnframes(), 2400)
        self.response.close.assert_called_once()

    def test_http_failures_are_sanitized_and_never_retried(self) -> None:
        for status in (301, 400, 401, 403, 429, 500, 503):
            self.post.reset_mock()
            self.response.status_code = status
            self.response.content = b"sentinel-secret private subtitle"
            target = self.directory / f"speech-{status}.wav"
            with self.subTest(status=status), self.assertRaises(tts.TTSError) as caught:
                tts.AzureBackend().synthesize("private subtitle", target)
            self.assertIn(f"HTTP {status}", str(caught.exception))
            self.assertNotIn("sentinel-secret", str(caught.exception))
            self.assertNotIn("private subtitle", str(caught.exception))
            self.assertFalse(target.exists())
            self.post.assert_called_once()

    def test_selected_male_and_female_voice_sent_to_official_api(self) -> None:
        for voice in ("en-US-AriaNeural", "en-US-AndrewNeural"):
            with self.subTest(voice=voice):
                self.post.reset_mock()
                target = self.directory / f"{voice}.wav"
                tts.AzureBackend(voice).synthesize("Welcome.", target)
                self.post.assert_called_once()
                root = ElementTree.fromstring(self.post.call_args.kwargs["data"])
                self.assertEqual(list(root)[0].attrib["name"], voice)
                self.assertTrue(target.is_file())

    def test_network_failures_are_sanitized_and_never_retried(self) -> None:
        for error in (self.timeout, self.request_error):
            self.post.reset_mock()
            self.post.side_effect = error("sentinel-secret private subtitle")
            with self.subTest(error=error), self.assertRaises(tts.TTSError) as caught:
                tts.AzureBackend().synthesize("private subtitle", self.directory / "speech.wav")
            self.assertNotIn("sentinel-secret", str(caught.exception))
            self.assertNotIn("private subtitle", str(caught.exception))
            self.assertTrue(caught.exception.__suppress_context__)
            self.post.assert_called_once()

    def test_invalid_audio_and_credentials_fail_explicitly(self) -> None:
        self.response.content = b"not WAV"
        with self.assertRaises(tts.TTSError):
            tts.AzureBackend().synthesize("hello", self.directory / "speech.wav")
        self.assertFalse((self.directory / "speech.wav").exists())
        self.post.reset_mock()
        for environment in (
            {"AZURE_SPEECH_KEY": ""},
            {"AZURE_SPEECH_KEY": "sentinel\nsecret"},
            {"AZURE_SPEECH_REGION": "eastus.evil.test"},
        ):
            with self.subTest(environment=environment), patch.dict(os.environ, environment):
                with self.assertRaises(tts.TTSError):
                    tts.AzureBackend()
        self.post.assert_not_called()


class PiperTests(ScratchTest):
    def test_selected_voice_resolves_and_loads_its_own_model(self) -> None:
        chunk = SimpleNamespace(
            sample_channels=1, sample_width=2, sample_rate=24000,
            audio_int16_bytes=b"\x01\x00" * 2400,
        )
        for voice in tts.PIPER_VOICES:
            engine = Mock()
            engine.synthesize.return_value = [chunk]
            load = Mock(return_value=engine)
            fake_piper = SimpleNamespace(PiperVoice=SimpleNamespace(load=load))
            model, config = Path(f"{voice}.onnx"), Path(f"{voice}.onnx.json")
            with self.subTest(voice=voice), patch.dict(sys.modules, {"piper": fake_piper}), patch(
                "app_runtime.piper_model_paths", return_value=(model, config),
            ) as paths:
                tts.PiperBackend(voice).synthesize("Welcome.", self.directory / f"{voice}.wav")
                paths.assert_called_once_with(voice)
                load.assert_called_once_with(str(model), config_path=str(config), use_cuda=False)

    def test_missing_runtime_fails_without_network_fallback(self) -> None:
        with patch.dict(sys.modules, {"piper": None}), patch(
            "app_runtime.piper_model_paths",
        ) as paths, self.assertRaises(tts.TTSError):
            tts.PiperBackend().synthesize("hello", self.directory / "speech.wav")
        paths.assert_not_called()

    def test_multiple_sentence_chunks_and_thread_local_sessions(self) -> None:
        barrier = threading.Barrier(2)
        engines = []
        chunk = SimpleNamespace(
            sample_channels=1, sample_width=2, sample_rate=24000,
            audio_int16_bytes=b"\x01\x00" * 2400,
        )

        def load(*args, **kwargs):
            engine = Mock()
            engine.synthesize.return_value = [chunk, chunk]
            engines.append(engine)
            return engine

        load_mock = Mock(side_effect=load)
        fake_piper = SimpleNamespace(PiperVoice=SimpleNamespace(load=load_mock))
        backend = tts.PiperBackend()

        def worker(index):
            barrier.wait()
            for invocation in range(2):
                backend.synthesize("Sentence one. Sentence two.", self.directory / f"{index}-{invocation}.wav")

        with patch.dict(sys.modules, {"piper": fake_piper}), patch(
            "app_runtime.piper_model_paths", return_value=(Path("voice.onnx"), Path("voice.onnx.json")),
        ) as paths, ThreadPoolExecutor(max_workers=2) as executor:
            list(executor.map(worker, (1, 2)))
        self.assertEqual(load_mock.call_count, 2)
        paths.assert_called_once_with("en_US-ljspeech-medium")
        load_mock.assert_called_with("voice.onnx", config_path="voice.onnx.json", use_cuda=False)
        self.assertEqual([engine.synthesize.call_count for engine in engines], [2, 2])
        for path in self.directory.glob("*.wav"):
            with wave.open(str(path), "rb") as wav_file:
                self.assertEqual(wav_file.getnframes(), 4800)

    def test_model_failure_has_no_fallback(self) -> None:
        fake_piper = SimpleNamespace(PiperVoice=SimpleNamespace(load=Mock()))
        with patch.dict(sys.modules, {"piper": fake_piper}), patch(
            "app_runtime.piper_model_paths", side_effect=RuntimeError("asset SHA mismatch"),
        ), self.assertRaises(tts.TTSError) as caught:
            tts.PiperBackend().synthesize("hello", self.directory / "speech.wav")
        self.assertIn("asset SHA mismatch", str(caught.exception))
        self.assertIn("RuntimeError", str(caught.exception))
        fake_piper.PiperVoice.load.assert_not_called()
        self.assertFalse((self.directory / "speech.wav").exists())

    def test_expected_onnx_errors_are_reported_by_type_without_private_text(self) -> None:
        inference_error = type("InvalidGraph", (Exception,), {})
        engine = Mock()
        engine.synthesize.side_effect = inference_error("private subtitle sentinel-secret")
        fake_piper = SimpleNamespace(PiperVoice=SimpleNamespace(load=Mock(return_value=engine)))
        with patch.dict(sys.modules, {"piper": fake_piper}), patch(
            "app_runtime.piper_model_paths", return_value=(Path("voice.onnx"), Path("voice.onnx.json")),
        ), patch.object(tts, "_onnx_runtime_errors", return_value=(inference_error,)):
            with self.assertRaises(tts.TTSError) as caught:
                tts.PiperBackend().synthesize("private subtitle", self.directory / "speech.wav")
        self.assertIn("InvalidGraph", str(caught.exception))
        self.assertIn("inference failed", str(caught.exception))
        self.assertNotIn("sentinel-secret", str(caught.exception))
        self.assertNotIn("private subtitle", str(caught.exception))

    def test_programming_errors_are_not_hidden(self) -> None:
        engine = Mock()
        engine.synthesize.side_effect = AttributeError("unexpected implementation defect")
        fake_piper = SimpleNamespace(PiperVoice=SimpleNamespace(load=Mock(return_value=engine)))
        with patch.dict(sys.modules, {"piper": fake_piper}), patch(
            "app_runtime.piper_model_paths", return_value=(Path("voice.onnx"), Path("voice.onnx.json")),
        ), self.assertRaises(AttributeError):
            tts.PiperBackend().synthesize("hello", self.directory / "speech.wav")

    def test_audio_write_error_is_explicit_and_sanitized(self) -> None:
        chunk = SimpleNamespace(
            sample_channels=1, sample_width=2, sample_rate=24000,
            audio_int16_bytes=b"\x01\x00" * 2400,
        )
        engine = Mock()
        engine.synthesize.return_value = [chunk]
        fake_piper = SimpleNamespace(PiperVoice=SimpleNamespace(load=Mock(return_value=engine)))
        with patch.dict(sys.modules, {"piper": fake_piper}), patch(
            "app_runtime.piper_model_paths", return_value=(Path("voice.onnx"), Path("voice.onnx.json")),
        ), patch.object(Path, "write_bytes", side_effect=PermissionError(13, "sentinel-secret")):
            with self.assertRaises(tts.TTSError) as caught:
                tts.PiperBackend().synthesize("hello", self.directory / "speech.wav")
        self.assertIn("audio write failed (PermissionError, errno=13)", str(caught.exception))
        self.assertNotIn("sentinel-secret", str(caught.exception))


SOURCE_SRT = (
    "1\n00:00:00,000 --> 00:00:00,200\nAlpha\n\n"
    "2\n00:00:00,800 --> 00:00:00,900\nBeta\n\n"
    "3\n00:00:01,400 --> 00:00:01,500\nAlpha\n"
)


class TimingTests(unittest.TestCase):
    def test_short_successive_subtitles_limit_adjacent_tempo_changes(self) -> None:
        starts = [28000, 28130, 28260]
        ends = [28100, 28230, 28360]
        plan = plan_narration(starts, ends, [1.16, 1.47, 1.16], 29000, 1.5)
        for previous, current, interval_ms in zip(
            plan.tempos, plan.tempos[1:], [starts[i] - starts[i - 1] for i in range(1, len(starts))],
        ):
            allowed = 0.05 * interval_ms / 1000
            self.assertLessEqual(abs(current - previous), allowed + 1e-9)

    def test_shared_time_and_ramps_reduce_peaks_without_accumulating_delay(self) -> None:
        starts = list(range(0, 40000, 4000))
        raw = [3.2, 3.2, 5.2, 3.2, 8.0, 3.2, 3.2, 3.2, 3.2, 6.0]
        plan = plan_narration(starts, [s + 4000 for s in starts], raw, 40000, 2.0)
        self.assertAlmostEqual(max(plan.tempos), 8 / 6)
        self.assertTrue(all(1 <= t <= 2 for t in plan.tempos))
        for a, b in zip(plan.tempos, plan.tempos[1:]):
            self.assertLessEqual(abs(b - a), 0.2 + 1e-9)
        lengths = [d / t for d, t in zip(raw, plan.tempos)]
        actual = plan.place(starts, lengths)
        self.assertEqual(actual[0], 0)
        self.assertEqual(actual[4:6], [15500, 21500])
        for i, (s, a) in enumerate(zip(starts, actual)):
            self.assertTrue(-500 <= a - s <= 1500)
            self.assertLessEqual(a + math.ceil(lengths[i] * 1000), (actual + [40000])[i + 1])

    def test_pause_stops_ramp_and_prevents_early_start_but_not_required_shift(self) -> None:
        starts = [0, 3000, 4000]
        plan = plan_narration(starts, [1000, 4000, 5000], [1.0, 4.0, 1.0], 5000, 2.0)
        self.assertEqual(plan.tempos, [1.0, 2.0, 2.0])
        self.assertEqual(plan.place(starts, [1.0, 2.0, 0.5]), [0, 3000, 5000])
        self.assertEqual(plan.place(starts, [3.0001, 2.0, 0.5]), [0, 3001, 5001])

    def test_smooth_placement_reserves_exact_milliseconds_and_uses_released_time(self) -> None:
        starts = [0, 4030, 5030]
        plan = plan_narration(starts, [2000, 5030, 6030], [4.03, 3.6, 3.6], 6030, 2.0)
        self.assertEqual(plan.place(starts, [4.03, 0.2, 1.5]), [0, 4030, 4530])
        self.assertEqual(plan.available_seconds([4.03, 1.8, 1.8])[-1], 1.0)
        self.assertEqual(plan.available_seconds([4.03, 0.2, 1.8])[-1], 1.5)

    def test_ffmpeg_known_warnings_are_summarized_and_unknown_errors_preserved(self) -> None:
        command = ["ffmpeg", "-y", "-i", "input.wav", "output.wav"]
        stderr = (
            "Guessed Channel Layout for Input Stream #0.0 : mono\n"
            "[in#0/wav @ 0x123] Guessed Channel Layout: mono\n"
            "[aist#0:0/pcm_s16le @ 0xABC123] Guessed Channel Layout: mono\n"
            "[flac @ 0x123] encoding as 24 bits-per-sample\n"
            "[flac @ 0xabc123] encoding as 24 bits-per-sample, more is considered experimental. "
            "Add -strict experimental if you want to encode more than 24 bits-per-sample\n"
            "[aist#0:0/pcm_s16le @ 0x123] Guessed Channel Layout: stereo\n"
            "[aist#0:0/pcm_s16le @ 0x123] Guessed Channel Layout: mono (unexpected)\n"
            "[flac @ 0x123] encoding as 24 bits-per-sample, unexpected warning\n"
            "Unknown warning\n"
            "Conversion failed!\n"
        )
        with patch.object(pipeline.subprocess, "Popen") as popen, \
                patch("sys.stderr", new_callable=io.StringIO) as error_output, \
                patch.object(pipeline, "log_pipeline") as log:
            process = popen.return_value.__enter__.return_value
            process.stderr = io.StringIO(stderr)
            process.wait.return_value = 7
            with self.assertRaisesRegex(pipeline.PipelineStepError, "exit code 7"):
                pipeline.run_command(command, "generate_en_mp3")
        self.assertEqual(popen.call_args.args[0], [
            "ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostats",
            "-y", "-i", "input.wav", "output.wav",
        ])
        self.assertEqual(error_output.getvalue(), (
            "[aist#0:0/pcm_s16le @ 0x123] Guessed Channel Layout: stereo\n"
            "[aist#0:0/pcm_s16le @ 0x123] Guessed Channel Layout: mono (unexpected)\n"
            "[flac @ 0x123] encoding as 24 bits-per-sample, unexpected warning\n"
            "Unknown warning\nConversion failed!\n"
        ))
        log.assert_called_once_with(
            "WARN  ffmpeg_warning_summary step=generate_en_mp3, flac_24bit=2, guessed_mono_layout=3"
        )
        self.assertEqual(command[1], "-y")

    def test_ffmpeg_warnings_are_aggregated_across_stage_even_on_failure(self) -> None:
        with patch.object(pipeline.subprocess, "Popen") as popen, \
                patch.object(pipeline, "log_pipeline") as log:
            process = popen.return_value.__enter__.return_value
            process.wait.return_value = 0

            def run_twice():
                for _ in range(2):
                    process.stderr = io.StringIO("Guessed Channel Layout for Input Stream #0:0 : mono\n")
                    pipeline.run_command(["ffmpeg"], "generate_en_mp3")
                raise ValueError("failure")

            with self.assertRaises(ValueError):
                pipeline.run_pipeline_stage("generate_en_mp3", run_twice)
        messages = [item.args[0] for item in log.call_args_list]
        self.assertIn("WARN  ffmpeg_warning_summary step=generate_en_mp3, guessed_mono_layout=2", messages)

    def test_failed_probe_logs_stderr_and_exit_code(self) -> None:
        failure = subprocess.CalledProcessError(3, ["ffprobe"], stderr="invalid media data")
        with patch.object(pipeline.subprocess, "run", side_effect=failure), \
                patch.object(pipeline, "log_pipeline") as log, \
                self.assertRaisesRegex(pipeline.PipelineStepError, "exit code 3"):
            pipeline.run_command_with_output(["ffprobe"], "probe_duration")
        log.assert_called_once_with("ERROR probe_duration: invalid media data")

    def test_selectable_caps_and_cli_reject_invalid_values(self) -> None:
        parser = build_parser()
        for value in (1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0):
            with self.subTest(value=value):
                self.assertEqual(parser.parse_args(
                    ["--input", "i", "--outdir", "o", "--tts-max-tempo", str(value)]
                ).tts_max_tempo, value)
        for value in ("0.5", "1.1", "5.5", "nan", "inf"):
            with self.subTest(value=value), self.assertRaises(SystemExit), patch("sys.stderr", new_callable=io.StringIO):
                parser.parse_args(["--input", "i", "--outdir", "o", "--tts-max-tempo", value])
        for value in (0.5, 1.1, 5.5, float("nan"), True):
            with self.subTest(value=value), self.assertRaises(tts.TTSError):
                tts.validate_max_tempo(value)

    def test_selected_cap_limits_ffmpeg_filter_including_five(self) -> None:
        for cap in (1.5, 2.0, 3.5, 5.0):
            with self.subTest(cap=cap), patch.object(pipeline, "run_command") as run, patch.object(
                pipeline, "get_media_duration_seconds", return_value=2.0,
            ):
                duration, tempo = pipeline.fit_tts_segment(
                    Path("original.wav"), Path("fitted.wav"), 10.0, 1.0, 1, cap,
                )
                self.assertEqual((duration, tempo), (2.0, cap))
                command = run.call_args.args[0]
                factors = [float(item.split("=")[1]) for item in command[command.index("-af") + 1].split(",")]
                self.assertAlmostEqual(math.prod(factors), cap)
                self.assertTrue(all(factor <= 2.0 for factor in factors))

    def test_no_overlap_keeps_original_starts_and_uses_per_occurrence_lengths(self) -> None:
        entries = extract_srt_entries(SOURCE_SRT)
        starts = pipeline.build_tts_start_times(entries, "no-overlap")
        self.assertEqual(starts, [0, 800, 1400])
        self.assertEqual(pipeline.build_tts_time_slots(entries, starts, 2.4), [0.8, 0.6, 1.0])
        text = pipeline.build_aligned_srt_text(SOURCE_SRT, entries, starts, [0.79, 0.59, 1.0])
        aligned = extract_srt_entries(text)
        self.assertEqual([entry.start_seconds for entry in aligned], [0, 0.8, 1.4])
        for entry, end in zip(aligned, [0.79, 1.39, 2.4]):
            self.assertAlmostEqual(entry.end_seconds, end)
        self.assertEqual([entry.text for entry in aligned], ["Alpha", "Beta", "Alpha"])

    def test_dense_timeline_does_not_accumulate_delay(self) -> None:
        entries = [SimpleNamespace(index=i + 1, text="A", start_seconds=i * 0.333) for i in range(20)]
        starts = pipeline.build_tts_start_times(entries, "no-overlap")
        self.assertEqual(starts, [333 * i for i in range(20)])
        self.assertEqual(pipeline.build_tts_time_slots(entries, starts, 6.66), [0.333] * 20)

    def test_strict_mode_preserves_original_starts(self) -> None:
        starts = pipeline.build_tts_start_times(
            extract_srt_entries(SOURCE_SRT), "strict",
        )
        self.assertEqual(starts, [0, 800, 1400])

    def test_invalid_time_slots_are_rejected(self) -> None:
        entries = extract_srt_entries(SOURCE_SRT)
        for starts in ([0, 0, 1400], [800, 0, 1400], [0, 800, 2400], [0, 800, 2500]):
            with self.subTest(starts=starts), self.assertRaisesRegex(
                pipeline.PipelineStepError, "字幕 #.*時間枠",
            ):
                pipeline.build_tts_time_slots(entries, list(starts), 2.4)

    def test_mux_extends_last_video_frame_for_trailing_narration(self) -> None:
        video, audio, output = Path("input.mp4"), Path("audio.mp3"), Path("final.mp4")
        with patch.object(pipeline, "get_media_duration_seconds", side_effect=[2.0, 2.5]), \
                patch.object(pipeline, "build_burn_subtitles_video_encode_args",
                             return_value=["-c:v", "libx264"]), \
                patch.object(pipeline, "run_command") as run:
            pipeline.mux_final_video(video, audio, output, True)
        command = run.call_args.args[0]
        self.assertIn("tpad=stop_mode=clone:stop_duration=0.500000", command)
        self.assertIn("libx264", command)
        self.assertNotIn("copy", command)
        self.assertIn("-shortest", command)

    def test_mux_stream_copies_video_when_audio_does_not_overrun(self) -> None:
        with patch.object(pipeline, "get_media_duration_seconds", side_effect=[2.0, 2.04]), \
                patch.object(pipeline, "run_command") as run:
            pipeline.mux_final_video(Path("input.mp4"), Path("audio.mp3"), Path("final.mp4"), True)
        command = run.call_args.args[0]
        self.assertIn("copy", command)
        self.assertNotIn("tpad=stop_mode=clone", command)

    def test_short_final_subtitle_is_not_extended_past_video_end(self) -> None:
        text = "1\n00:00:00,950 --> 00:00:01,000\nEnd\n"
        result = pipeline.build_aligned_srt_text(text, extract_srt_entries(text), [950], [0.05])
        self.assertEqual(extract_srt_entries(result)[0].end_seconds, 1.0)

    def test_required_tempo_above_cap_is_capped_and_reported_for_shift(self) -> None:
        with patch.object(pipeline, "run_command") as run, patch.object(
            pipeline, "get_media_duration_seconds", return_value=1.6,
        ):
            result = pipeline.fit_tts_segment(Path("original.wav"), Path("fitted.wav"), 4.0, 1.0, 7, 2.5)
        self.assertEqual(result, (1.6, 2.5))
        self.assertIn("atempo=2.000000000000,atempo=1.250000000000", run.call_args.args[0])

    def test_atempo_filter_chains_factors_above_two(self) -> None:
        self.assertEqual(
            pipeline.build_atempo_filter(3.2),
            "atempo=2.000000000000,atempo=1.600000000000",
        )

    def test_exact_limit_is_allowed_and_measured_length_is_checked(self) -> None:
        with patch.object(pipeline, "run_command") as run, patch.object(
            pipeline, "get_media_duration_seconds", return_value=1.0,
        ):
            result = pipeline.fit_tts_segment(Path("original.wav"), Path("fitted.wav"), 2.5, 1.0, 1, 2.5)
        self.assertEqual(result, (1.0, 2.5))
        self.assertIn("atempo=2.000000000000,atempo=1.250000000000", run.call_args.args[0])

    def test_atempo_duration_correction_is_bounded_and_never_trims(self) -> None:
        source, target = Path("original.wav"), Path("fitted.wav")
        with patch.object(pipeline, "run_command") as run, patch.object(
            pipeline, "get_media_duration_seconds", side_effect=[1.01, 0.999],
        ):
            duration, tempo = pipeline.fit_tts_segment(source, target, 1.25, 1.0, 1, 2.5)
        self.assertEqual(duration, 0.999)
        self.assertGreater(tempo, 1.25)
        self.assertLessEqual(tempo, 2.5)
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            command = call.args[0]
            self.assertEqual(command[command.index("-i") + 1], str(source))
            self.assertNotIn("-t", command)

        with patch.object(pipeline, "run_command") as run, patch.object(
            pipeline, "get_media_duration_seconds", return_value=1.1,
        ):
            duration, tempo = pipeline.fit_tts_segment(source, target, 1.25, 1.0, 1, 2.5)
        self.assertGreater(run.call_count, 3)
        self.assertLessEqual(run.call_count, 15)
        self.assertEqual((duration, tempo), (1.1, 2.5))
        self.assertIn("atempo=2.000000000000,atempo=1.250000000000", run.call_args.args[0])
        for call in run.call_args_list:
            filters = call.args[0][call.args[0].index("-af") + 1].split(",")
            self.assertTrue(all(float(item.split("=")[1]) <= 2.0 for item in filters))

    def test_atempo_plateau_can_continue_past_three_attempts(self) -> None:
        with patch.object(pipeline, "run_command") as run, patch.object(
            pipeline, "get_media_duration_seconds",
            side_effect=[11.003375, 11.000958, 11.001208, 10.999],
        ):
            duration, tempo = pipeline.fit_tts_segment(
                Path("original.wav"), Path("fitted.wav"), 12.782585, 11.0, 1,
            )
        self.assertEqual(duration, 10.999)
        self.assertEqual(run.call_count, 4)
        self.assertLess(tempo, 1.18)
        self.assertTrue(all(
            call.args[0][call.args[0].index("-i") + 1] == "original.wav"
            and "-t" not in call.args[0] for call in run.call_args_list
        ))

    def test_persistent_tiny_overrun_reaches_cap_and_returns_for_shift(self) -> None:
        with patch.object(pipeline, "run_command") as run, patch.object(
            pipeline, "get_media_duration_seconds", return_value=1.000001,
        ):
            duration, tempo = pipeline.fit_tts_segment(
                Path("original.wav"), Path("fitted.wav"), 1.000001, 1.0, 1, 2.5,
            )
        self.assertLessEqual(run.call_count, 15)
        self.assertEqual((duration, tempo), (1.000001, 2.5))
        self.assertIn("atempo=2.000000000000,atempo=1.250000000000", run.call_args.args[0])

    def test_invalid_compressed_duration_is_rejected(self) -> None:
        for duration in (0, float("nan"), float("inf")):
            with self.subTest(duration=duration), patch.object(pipeline, "run_command"), patch.object(
                pipeline, "get_media_duration_seconds", return_value=duration,
            ), self.assertRaisesRegex(pipeline.PipelineStepError, "圧縮後の音声長が不正"):
                pipeline.fit_tts_segment(Path("original.wav"), Path("fitted.wav"), 1.25, 1.0, 1)

    def test_compression_command_failure_reports_subtitle(self) -> None:
        with patch.object(
            pipeline, "run_command", side_effect=pipeline.PipelineStepError("generate_en_mp3", "ffmpeg failed"),
        ), self.assertRaisesRegex(pipeline.PipelineStepError, "字幕 #9:.*局所圧縮"):
            pipeline.fit_tts_segment(Path("original.wav"), Path("fitted.wav"), 1.25, 1.0, 9)


class PipelineTimingTests(ScratchTest):
    def test_reused_display_srt_speaks_only_short_text_and_preserves_originals(self) -> None:
        source = self.directory / "en.srt"
        text = (
            "1\n00:00:00,000 --> 00:00:01,000\nUse it.\n(Use the formula (x + y) here.)\n\n"
            "2\n00:00:01,000 --> 00:00:02,000\nUse it.\n（Use the other method here.）\n\n"
            "3\n00:00:02,000 --> 00:00:03,000\nCompute (x + y).\nThen divide by two.\n\n"
            "4\n00:00:03,000 --> 00:00:04,000\n(For example.)\n"
        )
        source.write_text(text, encoding="utf-8")
        expected = ["Use it.", "Use it.", "Compute (x + y). Then divide by two.", "(For example.)"]
        self.assertEqual(extract_text_lines_for_tts(text), expected)
        video, output, aligned = (self.directory / name for name in ("input.mp4", "en.mp3", "aligned.srt"))
        for mode in ("smooth", "no-overlap", "strict"):
            spoken = []
            def synthesize(value, path, text_file):
                spoken.append(value)
                self.assertEqual(text_file.read_text(encoding="utf-8").strip(), value)
                path.touch()
            def mix(paths, target, duration, **kwargs):
                target.touch()
            with self.subTest(mode=mode), patch.object(pipeline, "sleep"), \
                    patch.object(pipeline, "get_media_duration_seconds", side_effect=lambda p: 4.0 if p == video else 1.0), \
                    patch.object(pipeline, "_run_tts_mix_layer", side_effect=mix):
                pipeline.generate_tts_mp3_from_segments(
                    source, video, output, 1, mode, "tts-aligned", aligned, synthesize,
                )
                self.assertEqual(spoken, list(dict.fromkeys(expected)))
                if mode != "strict":
                    self.assertEqual(aligned.read_text(encoding="utf-8"), text)

    def test_shortening_reused_caption_does_not_nest_or_speak_the_display_note(self) -> None:
        source = self.directory / "en.srt"
        source.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nUse this method.\n(Use this calculation method.)\n",
            encoding="utf-8",
        )
        japanese = self.directory / "jp.srt"
        japanese.write_text("1\n00:00:00,000 --> 00:00:01,000\nこの方法です。\n", encoding="utf-8")
        video, output, aligned = (self.directory / name for name in ("input.mp4", "en.mp3", "aligned.srt"))
        spoken, lengths = [], {video: 1.0}
        def synthesize(value, path, text_file):
            spoken.append(value)
            lengths[path] = 0.8 if value == "Use it." else 2.0
        def mix(paths, target, duration, **kwargs):
            target.touch()
        shortener = Mock(return_value="Use it.")
        with patch.object(pipeline, "get_media_duration_seconds", side_effect=lengths.__getitem__), \
                patch.object(pipeline, "_run_tts_mix_layer", side_effect=mix):
            pipeline.generate_tts_mp3_from_segments(
                source, video, output, 1, "smooth", "tts-aligned", aligned, synthesize,
                jp_reference_srt=japanese, shorten_narration=shortener, tts_max_tempo=1.0,
            )
        shortener.assert_called_once_with("この方法です。", "Use this method.", 1)
        self.assertEqual(spoken, ["Use this method.", "Use it."])
        self.assertIn("\nUse it.\n(Use this calculation method.)\n", aligned.read_text(encoding="utf-8"))

    def test_smooth_small_overrun_keeps_speech_and_recovers_even_at_one_x(self) -> None:
        source = self.directory / "en.srt"
        source.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nFirst.\n\n"
            "2\n00:00:01,000 --> 00:00:03,000\nSecond.\n\n"
            "3\n00:00:03,000 --> 00:00:04,000\nThird.\n", encoding="utf-8",
        )
        video, output, aligned = (self.directory / name for name in ("input.mp4", "audio.mp3", "aligned.srt"))
        lengths = {video: 4.0}
        def synthesize(text, path, text_file):
            lengths[path] = 2.503 if text == "First." else 0.2
        def mix(paths, target, duration, **kwargs):
            target.touch()
        shortener, prefetch = Mock(), Mock()
        with patch.object(pipeline, "get_media_duration_seconds", side_effect=lengths.__getitem__), \
                patch.object(pipeline, "_run_tts_mix_layer", side_effect=mix) as mixer, \
                patch.object(pipeline, "fit_tts_segment") as fit, patch.object(pipeline, "sleep"):
            pipeline.generate_tts_mp3_from_segments(
                source, video, output, 1, "smooth", "original", aligned, synthesize, tts_max_tempo=1.0,
                jp_reference_srt=source, shorten_narration=shortener, prefetch_narration=prefetch,
            )
        shortener.assert_not_called()
        prefetch.assert_not_called()
        fit.assert_not_called()
        self.assertEqual(mixer.call_args_list[0].kwargs["start_times_ms"], [0, 2503, 3000])
        entries = extract_srt_entries(aligned.read_text(encoding="utf-8"))
        self.assertEqual([e.end_seconds for e in entries], [2.503, 2.703, 3.2])

    def test_smooth_batches_measured_overruns_and_replans_after_shortening(self) -> None:
        source = self.directory / "en.srt"
        source.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nFirst original sentence.\n\n"
            "2\n00:00:01,000 --> 00:00:02,000\nSecond original sentence.\n", encoding="utf-8",
        )
        video, output, aligned = (self.directory / name for name in ("input.mp4", "audio.mp3", "aligned.srt"))
        lengths = {video: 2.0}
        def synthesize(text, path, text_file):
            lengths[path] = 3.6 if "original" in text else 0.8
        def mix(paths, target, duration, **kwargs):
            target.touch()
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"content": {"parts": [{"text": json.dumps({
            "narrations": [{"id": 2, "narration": "Second."}, {"id": 1, "narration": "First."}]
        })}]}}]}
        shortener = pipeline.GeminiNarrationShortener("test", "model")
        with patch.object(pipeline, "request_short_narrations", return_value=response) as request, \
                patch.object(pipeline, "get_media_duration_seconds", side_effect=lengths.__getitem__), \
                patch.object(pipeline, "fit_tts_segment", return_value=(1.8, 2.0)) as fit, \
                patch.object(pipeline, "_run_tts_mix_layer", side_effect=mix) as mixer, \
                patch.object(pipeline, "sleep"):
            pipeline.generate_tts_mp3_from_segments(
                source, video, output, 1, "smooth", "original", aligned, synthesize,
                jp_reference_srt=source, shorten_narration=shortener, prefetch_narration=shortener.prefetch,
            )
        request.assert_called_once()
        self.assertEqual([row["id"] for row in request.call_args.args[0]], [1, 2])
        self.assertEqual(fit.call_count, 2)
        self.assertEqual(mixer.call_args_list[0].kwargs["start_times_ms"], [0, 1000])
        self.assertTrue(all("segment_short_" in p.name for p in mixer.call_args_list[0].args[0]))
        entries = extract_srt_entries(aligned.read_text(encoding="utf-8"))
        self.assertEqual([e.text for e in entries], [
            "First. (First original sentence.)", "Second. (Second original sentence.)",
        ])
        self.assertEqual([e.end_seconds for e in entries], [0.8, 1.8])

    def test_shortening_threshold_uses_both_absolute_and_relative_overrun(self) -> None:
        for duration, available, expected in (
            (1.003, 1.0, False),
            (1.3, 1.0, False),
            (1.301, 1.0, True),
            (50.5, 50.0, False),
            (50.501, 50.0, True),
        ):
            with self.subTest(duration=duration, available=available):
                self.assertEqual(pipeline.needs_narration_shortening(duration, available), expected)

    def test_small_overrun_shifts_original_without_shortening_or_prefetch(self) -> None:
        source = self.directory / "en.srt"
        source.write_text(
            "1\n00:00:00,000 --> 00:00:00,500\nOriginal sentence.\n\n"
            "2\n00:00:01,000 --> 00:00:01,500\nNext.\n", encoding="utf-8"
        )
        video, output, aligned = (self.directory / name for name in ("input.mp4", "audio.mp3", "aligned.srt"))
        video.touch()
        mixed = []
        def duration(path):
            return 3.0 if path == video else (2.0 if "00001" in path.name else 0.2)
        def synthesize(text, path, text_file):
            path.write_bytes(b"wav")
        def mix(paths, path, length, **kwargs):
            mixed.append((list(paths), kwargs.get("start_times_ms")))
            path.write_bytes(b"audio")
        shortener, prefetch = Mock(return_value="Short."), Mock()
        with patch.object(pipeline, "get_media_duration_seconds", side_effect=duration), \
                patch.object(pipeline, "fit_tts_segment", return_value=(1.003, 2.0)), \
                patch.object(pipeline, "_run_tts_mix_layer", side_effect=mix), \
                patch.object(pipeline, "sleep"):
            pipeline.generate_tts_mp3_from_segments(
                source, video, output, 1, "no-overlap", "tts-aligned", aligned, synthesize,
                jp_reference_srt=source, shorten_narration=shortener, prefetch_narration=prefetch,
            )
        shortener.assert_not_called()
        prefetch.assert_not_called()
        self.assertIn("segment_fitted_00001.wav", str(mixed[0][0][0]))
        self.assertEqual(mixed[0][1], [0, 1003])
        entries = extract_srt_entries(aligned.read_text(encoding="utf-8"))
        self.assertEqual(entries[0].text, "Original sentence.")
        self.assertEqual(entries[1].start_seconds, 1.003)

    def test_delay_is_partially_then_fully_absorbed_by_later_gaps(self) -> None:
        source = self.directory / "en.srt"
        source.write_text(
            "1\n00:00:00,000 --> 00:00:00,800\nOne.\n\n"
            "2\n00:00:01,000 --> 00:00:02,800\nTwo.\n\n"
            "3\n00:00:03,000 --> 00:00:04,800\nThree.\n\n"
            "4\n00:00:05,000 --> 00:00:05,800\nFour.\n",
            encoding="utf-8",
        )
        video, output, aligned = (self.directory / name for name in ("input.mp4", "audio.mp3", "aligned.srt"))
        video.touch()
        lengths = {"segment_unique_00001.wav": 2.0, "segment_unique_00002.wav": 1.5,
                   "segment_unique_00003.wav": 0.2, "segment_unique_00004.wav": 0.2}
        mixed = []
        def duration(path):
            return 7.0 if path == video else lengths[path.name]
        def synthesize(text, path, text_file):
            path.write_bytes(b"wav")
        def mix(paths, path, length, **kwargs):
            mixed.append((kwargs.get("start_times_ms"), length))
            path.write_bytes(b"audio")
        with patch.object(pipeline, "get_media_duration_seconds", side_effect=duration), \
                patch.object(pipeline, "_run_tts_mix_layer", side_effect=mix), \
                patch.object(pipeline, "log_pipeline") as log, patch.object(pipeline, "sleep"):
            pipeline.generate_tts_mp3_from_segments(
                source, video, output, 1, "no-overlap", "tts-aligned", aligned, synthesize,
                tts_max_tempo=1.0,
            )
        self.assertEqual(mixed[0], ([0, 2000, 3500, 5000], 7.0))
        entries = extract_srt_entries(aligned.read_text(encoding="utf-8"))
        self.assertEqual([entry.start_seconds for entry in entries], [0.0, 2.0, 3.5, 5.0])
        self.assertEqual([entry.end_seconds for entry in entries], [2.0, 3.5, 3.7, 5.2])
        messages = [call.args[0] for call in log.call_args_list]
        self.assertTrue(any("tts_shift_recovered subtitle=4" in message for message in messages))
        self.assertTrue(any("shift_recoveries=1" in message for message in messages))

    def test_batch_shortening_drives_audio_and_display_for_multiple_subtitles(self) -> None:
        source = self.directory / "en.srt"
        source.write_text(
            "1\n00:00:00,000 --> 00:00:00,500\nFirst original sentence.\n\n"
            "2\n00:00:01,000 --> 00:00:01,500\nSecond original sentence.\n",
            encoding="utf-8",
        )
        japanese = self.directory / "jp.srt"
        japanese.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        video, output, aligned = (self.directory / name for name in ("input.mp4", "audio.mp3", "aligned.srt"))
        video.touch()
        def duration(path):
            if path == video:
                return 2.0
            return 0.8 if "segment_short_" in path.name else 3.0
        def synthesize(text, path, text_file):
            path.write_bytes(b"wav")
        def mix(paths, path, length, **kwargs):
            path.write_bytes(b"audio")
        response = Mock(status_code=200)
        response.json.return_value = {"candidates": [{"content": {"parts": [{"text": json.dumps({
            "narrations": [{"id": 2, "narration": "Second."}, {"id": 1, "narration": "First."}]
        })}]}}]}
        shortener = pipeline.GeminiNarrationShortener("secret", "model")
        with patch.object(pipeline, "request_short_narrations", return_value=response) as request, \
                patch.object(pipeline, "get_media_duration_seconds", side_effect=duration), \
                patch.object(pipeline, "fit_tts_segment", return_value=(1.5, 2.0)), \
                patch.object(pipeline, "_run_tts_mix_layer", side_effect=mix), \
                patch.object(pipeline, "sleep"):
            pipeline.generate_tts_mp3_from_segments(
                source, video, output, 1, "no-overlap", "tts-aligned", aligned, synthesize,
                jp_reference_srt=japanese, shorten_narration=shortener,
                prefetch_narration=shortener.prefetch,
            )
        request.assert_called_once()
        self.assertEqual([item["id"] for item in request.call_args.args[0]], [1, 2])
        self.assertEqual(
            [entry.text for entry in extract_srt_entries(aligned.read_text(encoding="utf-8"))],
            ["First. (First original sentence.)", "Second. (Second original sentence.)"],
        )

    def test_prefetch_groups_later_likely_overruns_before_fitting(self) -> None:
        source = self.directory / "en.srt"
        source.write_text(
            "1\n00:00:00,000 --> 00:00:00,500\nFirst original sentence.\n\n"
            "2\n00:00:01,000 --> 00:00:01,500\nSecond original sentence.\n\n"
            "3\n00:00:02,000 --> 00:00:02,500\nShort original.\n", encoding="utf-8"
        )
        japanese = self.directory / "jp.srt"
        japanese.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        video, output, aligned = (self.directory / name for name in ("input.mp4", "audio.mp3", "aligned.srt"))
        video.touch()
        def duration(path):
            if path == video:
                return 4.0
            return 3.0 if path.name in ("segment_unique_00001.wav", "segment_unique_00002.wav") else 4.25
        def synthesize(text, path, text_file):
            path.write_bytes(b"wav")
        def mix(paths, path, length, **kwargs):
            path.write_bytes(b"audio")
        prefetch = Mock()
        with patch.object(pipeline, "get_media_duration_seconds", side_effect=duration), \
                patch.object(pipeline, "fit_tts_segment", return_value=(1.5, 2.0)), \
                patch.object(pipeline, "_run_tts_mix_layer", side_effect=mix), \
                patch.object(pipeline, "sleep"):
            pipeline.generate_tts_mp3_from_segments(
                source, video, output, 1, "no-overlap", "tts-aligned", aligned, synthesize,
                jp_reference_srt=japanese, shorten_narration=Mock(return_value=None),
                prefetch_narration=prefetch,
            )
        self.assertEqual([item[0] for item in prefetch.call_args_list[0].args[0]], [1, 2])

    def test_prefetch_handles_new_overrun_caused_by_prior_shift(self) -> None:
        source = self.directory / "en.srt"
        source.write_text(
            "1\n00:00:00,000 --> 00:00:00,500\nFirst sentence.\n\n"
            "2\n00:00:01,000 --> 00:00:01,500\nSecond sentence.\n", encoding="utf-8",
        )
        video, output, aligned = (self.directory / name for name in ("input.mp4", "audio.mp3", "aligned.srt"))
        video.touch()
        def duration(path):
            if path == video:
                return 2.0
            return 3.0 if path.name == "segment_unique_00001.wav" else 1.5
        def synthesize(text, path, text_file):
            path.write_bytes(b"wav")
        def mix(paths, path, length, **kwargs):
            path.write_bytes(b"audio")
        prefetch = Mock()
        with patch.object(pipeline, "get_media_duration_seconds", side_effect=duration), \
                patch.object(pipeline, "fit_tts_segment", side_effect=[(1.5, 2.0), (0.85, 2.0)]), \
                patch.object(pipeline, "_run_tts_mix_layer", side_effect=mix), \
                patch.object(pipeline, "sleep"):
            pipeline.generate_tts_mp3_from_segments(
                source, video, output, 1, "no-overlap", "tts-aligned", aligned, synthesize,
                jp_reference_srt=source, shorten_narration=Mock(return_value=None),
                prefetch_narration=prefetch,
            )
        self.assertEqual([[item[0] for item in call.args[0]] for call in prefetch.call_args_list], [[1], [2]])

    def test_one_x_copies_original_audio_without_ffmpeg(self) -> None:
        source, target = self.directory / "source.wav", self.directory / "fitted.wav"
        source.write_bytes(b"unchanged audio")
        with patch.object(pipeline, "run_command") as ffmpeg:
            self.assertEqual(pipeline.fit_tts_segment(source, target, 4.0, 1.0, 1, 1.0), (4.0, 1.0))
        ffmpeg.assert_not_called()
        self.assertEqual(target.read_bytes(), source.read_bytes())

    def test_max_tempo_change_invalidates_audio_cache(self) -> None:
        english, japanese, video, audio, metadata = (
            self.directory / name for name in ("en.srt", "jp.srt", "input.mp4", "en.mp3", "meta.json")
        )
        english.write_text(SOURCE_SRT, encoding="utf-8")
        japanese.write_text(SOURCE_SRT, encoding="utf-8")
        video.touch()
        audio.touch()
        def metadata_for(cap):
            return pipeline.build_en_mp3_metadata(
                english, japanese, video, "piper", "voice", "+0%", "no-overlap", "tts-aligned",
                tts_max_tempo=cap,
            )
        pipeline.write_en_mp3_metadata(metadata, metadata_for(2.0))
        with patch.object(pipeline, "get_media_duration_seconds", return_value=4.0):
            self.assertFalse(pipeline.should_regenerate_en_mp3(audio, metadata, metadata_for(2.0), video, False))
            self.assertTrue(pipeline.should_regenerate_en_mp3(audio, metadata, metadata_for(5.0), video, False))
            old_metadata = metadata_for(2.0)
            old_metadata["tts_pipeline_version"] = "8"
            pipeline.write_en_mp3_metadata(metadata, old_metadata)
            self.assertTrue(pipeline.should_regenerate_en_mp3(audio, metadata, metadata_for(2.0), video, False))

    def test_shortening_model_change_invalidates_audio_cache(self) -> None:
        english, japanese, video, audio, metadata = (
            self.directory / name for name in ("en.srt", "jp.srt", "input.mp4", "en.mp3", "meta.json")
        )
        english.write_text(SOURCE_SRT, encoding="utf-8")
        japanese.write_text(SOURCE_SRT, encoding="utf-8")
        video.touch()
        audio.touch()
        def metadata_for(model):
            return pipeline.build_en_mp3_metadata(
                english, japanese, video, "piper", "voice", "+0%", "no-overlap", "tts-aligned",
                "gemini", model, True,
            )
        pipeline.write_en_mp3_metadata(metadata, metadata_for("model-a"))
        with patch.object(pipeline, "get_media_duration_seconds", return_value=4.0):
            self.assertFalse(pipeline.should_regenerate_en_mp3(audio, metadata, metadata_for("model-a"), video, False))
            self.assertTrue(pipeline.should_regenerate_en_mp3(audio, metadata, metadata_for("model-b"), video, False))

    def test_shortening_uses_only_spoken_text_and_preserves_original_subtitle(self) -> None:
        source = self.directory / "en.srt"
        original = (
            "1\n00:00:00,000 --> 00:00:00,700\nThis is a longer original sentence.\n\n"
            "2\n00:00:01,000 --> 00:00:01,500\nNext.\n"
        )
        source.write_text(original, encoding="utf-8")
        japanese = self.directory / "jp.srt"
        japanese.write_text(original.replace("This is a longer original sentence.", "長い文です。").replace(
            "Next.", "次です。"
        ), encoding="utf-8")
        video, output, aligned = (self.directory / name for name in ("input.mp4", "audio.mp3", "aligned.srt"))
        video.touch()
        synthesized, mixes = [], []

        def synthesize(text, target, _text_file):
            synthesized.append(text)
            target.write_bytes(b"wav")

        def duration(path):
            if path == video:
                return 3.0
            if "short_" in path.name:
                return 2.0
            return 4.0 if path.name == "segment_unique_00001.wav" else 0.2

        def mix(paths, target, length, **kwargs):
            mixes.append((list(paths), kwargs.get("start_times_ms")))
            target.write_bytes(b"audio")

        shortener = Mock(return_value="A short sentence.")
        def fit(source_path, target_path, duration, available, index, max_tempo):
            self.assertEqual(max_tempo, 5.0)
            return (0.8, 2.5) if "short_" in source_path.name else (1.6, 2.5)

        with patch.object(pipeline, "get_media_duration_seconds", side_effect=duration), \
                patch.object(pipeline, "fit_tts_segment", side_effect=fit) as fit_mock, \
                patch.object(pipeline, "_run_tts_mix_layer", side_effect=mix), \
                patch.object(pipeline, "sleep"):
            pipeline.generate_tts_mp3_from_segments(
                source, video, output, 1, "no-overlap", "original", aligned, synthesize,
                jp_reference_srt=japanese, shorten_narration=shortener, tts_max_tempo=5.0,
            )
        shortener.assert_called_once_with("長い文です。", "This is a longer original sentence.", 1)
        self.assertIn("A short sentence.", synthesized)
        self.assertNotIn("(This is a longer original sentence.)", " ".join(synthesized))
        self.assertEqual(fit_mock.call_count, 2)
        self.assertIn("segment_short_fitted_00001.wav", str(mixes[0][0][0]))
        self.assertEqual(mixes[0][1], [0, 1000])
        self.assertEqual(source.read_text(encoding="utf-8"), original)
        result = aligned.read_text(encoding="utf-8")
        self.assertIn("00:00:00,000 --> 00:00:00,700\nA short sentence.\n(This is a longer original sentence.)", result)

    def test_failed_or_overlong_shortening_keeps_original_and_shifts(self) -> None:
        for scenario in ("overlong", "synthesis_failure", "reference_mismatch"):
            with self.subTest(scenario=scenario):
                source = self.directory / "en.srt"
                source.write_text("1\n00:00:00,000 --> 00:00:00,500\nOriginal sentence.\n\n"
                                  "2\n00:00:01,000 --> 00:00:01,500\nNext.\n", encoding="utf-8")
                japanese = self.directory / "jp.srt"
                japanese.write_text(source.read_text().replace(
                    "00:00:00,500", "00:00:00,600" if scenario == "reference_mismatch" else "00:00:00,500"
                ), encoding="utf-8")
                video, output, aligned = (self.directory / name for name in ("input.mp4", "audio.mp3", "aligned.srt"))
                video.touch()
                mixes = []

                def synthesize(text, target, _text_file):
                    if text == "Short." and scenario == "synthesis_failure":
                        raise tts.TTSError("failed")
                    target.write_bytes(b"wav")

                def duration(path):
                    if path == video:
                        return 3.0
                    return 4.0 if "00001" in path.name else 0.2

                def mix(paths, target, length, **kwargs):
                    mixes.append((list(paths), kwargs.get("start_times_ms")))
                    target.write_bytes(b"audio")

                shortener = Mock(return_value="Short.")
                with patch.object(pipeline, "get_media_duration_seconds", side_effect=duration), \
                        patch.object(pipeline, "fit_tts_segment", return_value=(1.6, 2.5)), \
                        patch.object(pipeline, "_run_tts_mix_layer", side_effect=mix), \
                        patch.object(pipeline, "sleep"):
                    pipeline.generate_tts_mp3_from_segments(
                        source, video, output, 1, "no-overlap", "tts-aligned", aligned, synthesize,
                        jp_reference_srt=japanese, shorten_narration=shortener,
                    )
                self.assertEqual(shortener.call_count, 0 if scenario == "reference_mismatch" else 1)
                self.assertIn("segment_fitted_00001.wav", str(mixes[0][0][0]))
                self.assertEqual(mixes[0][1], [0, 1600])
                self.assertEqual(extract_srt_entries(aligned.read_text())[0].text, "Original sentence.")

    def test_shortening_synthesis_error_logs_reason_without_secret(self) -> None:
        source = self.directory / "en.srt"
        source.write_text("1\n00:00:00,000 --> 00:00:01,000\nOriginal sentence.\n", encoding="utf-8")
        video, output, aligned = (self.directory / name for name in ("input.mp4", "audio.mp3", "aligned.srt"))
        video.touch()
        def synthesize(text, path, text_file):
            if text == "Short.":
                raise tts.TTSError("Azure HTTP 429; key=test-secret")
            path.write_bytes(b"wav")
        def mix(paths, path, length, **kwargs):
            path.write_bytes(b"audio")
        with patch.dict(os.environ, {"AZURE_SPEECH_KEY": "test-secret"}), \
                patch.object(pipeline, "PIPELINE_LOG_PATH", None), \
                patch("sys.stdout", new_callable=io.StringIO) as stdout, \
                patch.object(pipeline, "get_media_duration_seconds",
                             side_effect=lambda path: 1.0 if path == video else 3.0), \
                patch.object(pipeline, "fit_tts_segment", return_value=(1.5, 2.0)), \
                patch.object(pipeline, "_run_tts_mix_layer", side_effect=mix):
            pipeline.generate_tts_mp3_from_segments(
                source, video, output, 1, "no-overlap", "tts-aligned", aligned, synthesize,
                jp_reference_srt=source, shorten_narration=Mock(return_value="Short."),
            )
        self.assertIn("Azure HTTP 429", stdout.getvalue())
        self.assertNotIn("test-secret", stdout.getvalue())

    def test_over_limit_audio_shifts_following_segments_without_ffmpeg(self) -> None:
        source = self.directory / "en.srt"
        source.write_text(
            SOURCE_SRT.replace("00:00:00,800", "00:00:00,200"), encoding="utf-8",
        )
        video = self.directory / "input.mp4"
        video.touch()
        output = self.directory / "audio.mp3"
        aligned = self.directory / "aligned.srt"
        mixes = []

        def capture_mix(paths, target, duration, **kwargs):
            mixes.append((kwargs.get("start_times_ms"), duration))
            target.write_bytes(b"audio")

        backend = Mock()
        backend.synthesize.side_effect = lambda text, target: target.write_bytes(b"wav")
        with patch.object(pipeline, "create_backend", return_value=backend), patch.object(
            pipeline, "get_media_duration_seconds",
            side_effect=lambda path: 4.0 if path == video else 1.0,
        ), patch.object(
            pipeline, "fit_tts_segment", return_value=(0.4, 2.5),
        ) as fit, patch.object(pipeline, "_run_tts_mix_layer", side_effect=capture_mix):
            pipeline.generate_tts_mp3_from_segments(
                source, video, output, 1, "no-overlap", "original", aligned,
                lambda text, target, text_file: backend.synthesize(text, target),
            )
        self.assertEqual(fit.call_count, 1)
        self.assertEqual(mixes[0], ([0, 400, 1400], 4.0))
        self.assertEqual(
            [entry.start_seconds for entry in extract_srt_entries(aligned.read_text(encoding="utf-8"))],
            [0.0, 0.4, 1.4],
        )
        self.assertTrue(output.exists())

    def test_pipeline_uses_shifted_subtitles_even_in_original_sync_mode(self) -> None:
        video = self.directory / "input.mp4"
        video.touch()
        aligned = self.directory / "en_aligned.srt"
        names = (
            "extract_audio", "transcribe_audio", "clean_jp_srt", "translate_jp_srt",
            "write_en_txt", "generate_en_mp3", "mux_final_video", "burn_subtitles", "embed_subtitles",
        )
        stages = {name: Mock() for name in names}

        def generate_audio(*args):
            aligned.write_text("shifted timings", encoding="utf-8")
            return True

        stages["generate_en_mp3"].side_effect = generate_audio
        config = pipeline.PipelineConfig(
            video, self.directory, burn_subs=True, tts_timing_mode="no-overlap",
            subs_sync_mode="original", tts_max_tempo=3.5,
        )
        with patch.multiple(pipeline, **stages), patch.object(
            pipeline, "ensure_ffmpeg",
        ), patch.object(pipeline, "PIPELINE_LOG_PATH", None):
            pipeline.run_pipeline(config)
        self.assertEqual(stages["burn_subtitles"].call_args.args[1], aligned)
        self.assertEqual(stages["generate_en_mp3"].call_args.args[-1], 3.5)

    def test_trailing_audio_extends_mixer_duration_and_aligned_subtitle(self) -> None:
        source = self.directory / "last.srt"
        source.write_text("1\n00:00:01,800 --> 00:00:02,000\nEnd\n", encoding="utf-8")
        video = self.directory / "input.mp4"
        video.touch()
        output = self.directory / "audio.mp3"
        aligned = self.directory / "aligned.srt"
        mix_durations = []

        def capture_mix(paths, target, duration, **kwargs):
            mix_durations.append(duration)
            target.write_bytes(b"audio")

        backend = Mock()
        backend.synthesize.side_effect = lambda text, target: target.write_bytes(b"wav")
        with patch.object(pipeline, "get_media_duration_seconds",
                          side_effect=lambda path: 2.0 if path == video else 1.0), \
                patch.object(pipeline, "fit_tts_segment", return_value=(0.4, 2.5)), \
                patch.object(pipeline, "_run_tts_mix_layer", side_effect=capture_mix):
            pipeline.generate_tts_mp3_from_segments(
                source, video, output, 1, "no-overlap", "original", aligned,
                lambda text, target, text_file: backend.synthesize(text, target),
            )
        self.assertEqual(mix_durations, [2.2, 2.2])
        entry = extract_srt_entries(aligned.read_text(encoding="utf-8"))[0]
        self.assertEqual(entry.end_seconds, 2.2)

    def test_regenerated_audio_refreshes_existing_videos(self) -> None:
        video = self.directory / "input.mp4"
        video.touch()
        names = (
            "extract_audio", "transcribe_audio", "clean_jp_srt", "translate_jp_srt",
            "write_en_txt", "generate_en_mp3", "mux_final_video", "burn_subtitles", "embed_subtitles",
        )
        for regenerated in (False, True):
            for subtitles in ("burn", "embed"):
                with self.subTest(regenerated=regenerated, subtitles=subtitles):
                    stages = {name: Mock() for name in names}
                    stages["generate_en_mp3"].return_value = regenerated
                    config = pipeline.PipelineConfig(
                        video, self.directory, burn_subs=subtitles == "burn",
                        embed_subs=subtitles == "embed",
                    )
                    with patch.multiple(pipeline, **stages), patch.object(
                        pipeline, "ensure_ffmpeg",
                    ), patch.object(pipeline, "PIPELINE_LOG_PATH", None):
                        pipeline.run_pipeline(config)
                    self.assertIs(stages["mux_final_video"].call_args.args[-1], regenerated)
                    subtitle_stage = "burn_subtitles" if subtitles == "burn" else "embed_subtitles"
                    self.assertIs(stages[subtitle_stage].call_args.args[-1], regenerated)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
class AudioIntegrationTests(ScratchTest):
    def setUp(self) -> None:
        super().setUp()
        original = pipeline.run_command

        def quiet_command(command, step):
            original([command[0], "-v", "error", *command[1:]], step)

        quiet = patch.object(pipeline, "run_command", side_effect=quiet_command)
        quiet.start()
        self.addCleanup(quiet.stop)

    def test_smooth_borrows_before_shortening_and_aligns_to_measured_audio(self) -> None:
        source = self.directory / "en.srt"
        source.write_text(
            "1\n00:00:00,000 --> 00:00:02,000\nShort.\n\n"
            "2\n00:00:02,000 --> 00:00:04,000\nLong.\n\n"
            "3\n00:00:04,000 --> 00:00:06,000\nShort.\n", encoding="utf-8",
        )
        video, output, aligned = (self.directory / name for name in ("input.wav", "audio.mp3", "aligned.srt"))
        video.write_bytes(wav_bytes(6, 0))
        def synthesize(text, path, text_file):
            path.write_bytes(wav_bytes(5.0 if text == "Long." else 1.0))
        shortener, prefetch = Mock(), Mock()
        original_mixer = pipeline._run_tts_mix_layer
        clips = []
        def mix(paths, target, duration, **kwargs):
            if kwargs.get("include_silence"):
                clips.extend(zip(kwargs["start_times_ms"], map(pipeline.get_media_duration_seconds, paths)))
            original_mixer(paths, target, duration, **kwargs)
        with patch.object(pipeline, "_run_tts_mix_layer", side_effect=mix):
            pipeline.generate_tts_mp3_from_segments(
                source, video, output, 1, "smooth", "original", aligned, synthesize,
                jp_reference_srt=source, shorten_narration=shortener, prefetch_narration=prefetch,
            )
        shortener.assert_not_called()
        prefetch.assert_not_called()
        entries = extract_srt_entries(aligned.read_text(encoding="utf-8"))
        self.assertTrue(1.5 <= entries[1].start_seconds < 2.0)
        self.assertTrue(4.0 < entries[2].start_seconds <= 5.5)
        self.assertGreater(clips[1][1], 3.5)
        self.assertLessEqual(entries[-1].end_seconds, 6.0)
        for i, (start_ms, duration) in enumerate(clips):
            self.assertEqual(entries[i].start_seconds, start_ms / 1000)
            self.assertAlmostEqual(entries[i].end_seconds, start_ms / 1000 + duration, delta=0.00051)
            if i:
                self.assertGreaterEqual(start_ms, clips[i - 1][0] + math.ceil(clips[i - 1][1] * 1000))

    def test_piper_rate_waveform_fits_after_atempo_length_plateau(self) -> None:
        source = self.directory / "piper-rate.wav"
        target = self.directory / "fitted.wav"
        source.write_bytes(wav_bytes(281856 / 22050, 57, sample_rate=22050))
        duration = pipeline.get_media_duration_seconds(source)
        self.assertAlmostEqual(duration / 11.0, 1.162053, places=6)
        fitted_duration, tempo = pipeline.fit_tts_segment(source, target, duration, 11.0, 1)
        self.assertLessEqual(fitted_duration, 11.0)
        self.assertEqual(pipeline.get_media_duration_seconds(target), fitted_duration)
        self.assertGreaterEqual(tempo, duration / 11.0)
        self.assertLessEqual(tempo, 2.5)

    def test_shared_mixer_alignment_volume_workers_and_cache(self) -> None:
        source = self.directory / "en.srt"
        source.write_text(SOURCE_SRT, encoding="utf-8")
        reference = self.directory / "jp.srt"
        reference.write_text(SOURCE_SRT, encoding="utf-8")
        video = self.directory / "input.wav"
        video.write_bytes(wav_bytes(4.0, 0))
        aligned = self.directory / "aligned.srt"
        backend = Mock()

        def synthesize(text, target):
            target.write_bytes(wav_bytes(1.0 if text == "Alpha" else 0.75))

        backend.synthesize.side_effect = synthesize
        decoded = []
        mixed = []
        original_mixer = pipeline._run_tts_mix_layer

        def capture_mix(paths, output, duration, **kwargs):
            if kwargs.get("include_silence"):
                mixed.append((kwargs["start_times_ms"], list(paths), [
                    pipeline.get_media_duration_seconds(path) for path in paths
                ]))
            original_mixer(paths, output, duration, **kwargs)

        for volume in ("+0%", "+100%"):
            output = self.directory / f"audio-{volume}.mp3"
            with patch.object(pipeline, "create_backend", return_value=backend), patch.object(
                pipeline, "_run_tts_mix_layer", side_effect=capture_mix,
            ):
                regenerated = pipeline.generate_en_mp3(
                    source, reference, video, output, None, volume, False, 2,
                    "no-overlap", "piper", "tts-aligned", aligned,
                )
            self.assertTrue(regenerated)
            self.assertGreaterEqual(pipeline.get_media_duration_seconds(output), 4.0)
            audio = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(output), "-f", "s16le",
                 "-ar", "24000", "-ac", "1", "pipe:1"],
                check=True, capture_output=True,
            ).stdout
            samples = struct.unpack(f"<{len(audio)//2}h", audio)
            decoded.append(samples)
            self.assertFalse((self.directory / ".tts_segments").exists())
        self.assertEqual(backend.synthesize.call_count, 4)  # Two unique texts per render.
        subtitles = extract_srt_entries(aligned.read_text(encoding="utf-8"))
        self.assertEqual([entry.start_seconds for entry in subtitles], [0.0, 0.8, 1.4])
        for starts, paths, durations in mixed:
            self.assertEqual(starts, [0, 800, 1400])
            self.assertNotEqual(paths[0], paths[2])  # Same text, different slots.
            self.assertGreater(durations[0], 0.75)
            self.assertLessEqual(durations[0], 0.8)
            self.assertGreater(durations[1], 0.55)
            self.assertLessEqual(durations[1], 0.6)
            self.assertEqual(durations[2], 1.0)
            self.assertEqual(
                [entry.end_seconds for entry in subtitles],
                [round(start / 1000 + length, 3) for start, length in zip(starts, durations)],
            )
        rms = lambda values: math.sqrt(sum(v*v for v in values) / len(values))
        self.assertAlmostEqual(rms(decoded[1][2400:12000]) / rms(decoded[0][2400:12000]), 2, delta=0.05)
        self.assertLess(rms(decoded[1][72000:84000]), 5)  # Silence after last segment.
        with patch.object(pipeline, "create_backend") as factory:
            regenerated = pipeline.generate_en_mp3(
                source, reference, video, self.directory / "audio-+100%.mp3", None,
                "+100%", False, 2, "no-overlap", "piper", "tts-aligned", aligned,
            )
        self.assertFalse(regenerated)
        factory.assert_not_called()
        backend.reset_mock()
        with patch.object(pipeline, "create_backend", return_value=backend) as factory:
            pipeline.generate_en_mp3(
                source, reference, video, self.directory / "audio-+100%.mp3", "en_US-john-medium",
                "+100%", False, 2, "no-overlap", "piper", "tts-aligned", aligned,
            )
        factory.assert_called_once_with("piper", "en_US-john-medium")
        self.assertEqual(backend.synthesize.call_count, 2)
        metadata = (self.directory / "audio-+100%.mp3.meta.json").read_text()
        self.assertIn('"voice": "en_US-john-medium"', metadata)

        old_metadata = json.loads(metadata)
        old_metadata["tts_pipeline_version"] = "3"
        (self.directory / "audio-+100%.mp3.meta.json").write_text(json.dumps(old_metadata))
        backend.reset_mock()
        with patch.object(pipeline, "create_backend", return_value=backend):
            pipeline.generate_en_mp3(
                source, reference, video, self.directory / "audio-+100%.mp3", "en_US-john-medium",
                "+100%", False, 2, "no-overlap", "piper", "tts-aligned", aligned,
            )
        self.assertEqual(backend.synthesize.call_count, 2)

    def test_last_segment_extends_audio_past_video_end_when_needed(self) -> None:
        source = self.directory / "last.srt"
        source.write_text("1\n00:00:01,800 --> 00:00:02,000\nEnd\n", encoding="utf-8")
        video = self.directory / "video.wav"
        video.write_bytes(wav_bytes(2.0, 0))
        output = self.directory / "last.mp3"
        aligned = self.directory / "last-aligned.srt"
        backend = Mock()
        backend.synthesize.side_effect = lambda text, target: target.write_bytes(wav_bytes(1.0))
        with patch.object(pipeline, "create_backend", return_value=backend):
            pipeline.generate_en_mp3(
                source, source, video, output, None, "+0%", False, 1,
                "no-overlap", "piper", "tts-aligned", aligned,
            )
        entry = extract_srt_entries(aligned.read_text(encoding="utf-8"))[0]
        self.assertEqual(entry.start_seconds, 1.8)
        self.assertGreater(entry.end_seconds, 2.0)
        self.assertGreaterEqual(pipeline.get_media_duration_seconds(output), entry.end_seconds)
        backend.synthesize.assert_called_once()

    def test_over_limit_segment_shifts_following_audio_and_subtitles(self) -> None:
        source = self.directory / "en.srt"
        source.write_text(
            SOURCE_SRT.replace("00:00:00,800", "00:00:00,200"), encoding="utf-8",
        )
        video = self.directory / "input.wav"
        video.write_bytes(wav_bytes(4.0, 0))
        output = self.directory / "audio.mp3"
        aligned = self.directory / "aligned.srt"
        backend = Mock()
        backend.synthesize.side_effect = lambda text, target: target.write_bytes(wav_bytes(1.0))
        with patch.object(pipeline, "create_backend", return_value=backend):
            pipeline.generate_en_mp3(
                source, source, video, output, None, "+0%", False, 2,
                "no-overlap", "piper", "tts-aligned", aligned,
            )
        aligned_entries = extract_srt_entries(aligned.read_text(encoding="utf-8"))
        first, second, third = aligned_entries
        self.assertEqual((first.start_seconds, third.start_seconds), (0.0, 1.4))
        self.assertAlmostEqual(first.end_seconds, 0.5, delta=0.03)  # 1 s at the default 2x cap
        self.assertAlmostEqual(second.start_seconds, first.end_seconds, delta=0.0011)
        self.assertGreaterEqual(second.start_seconds, first.end_seconds)
        self.assertTrue(output.exists())
        self.assertFalse((self.directory / ".tts_segments").exists())

    def test_fitting_failure_preserves_previous_outputs_and_cleans_scratch(self) -> None:
        source = self.directory / "en.srt"
        source.write_text(SOURCE_SRT, encoding="utf-8")
        video = self.directory / "input.wav"
        video.write_bytes(wav_bytes(4.0, 0))
        output = self.directory / "audio.mp3"
        aligned = self.directory / "aligned.srt"
        output.write_bytes(b"previous audio")
        aligned.write_text("previous subtitles", encoding="utf-8")
        backend = Mock()
        backend.synthesize.side_effect = lambda text, target: target.write_bytes(wav_bytes(1.0))
        with patch.object(pipeline, "create_backend", return_value=backend), patch.object(
            pipeline, "fit_tts_segment", side_effect=pipeline.PipelineStepError(
                "generate_en_mp3", "compression failed",
            ),
        ), self.assertRaisesRegex(pipeline.PipelineStepError, "compression failed"):
            pipeline.generate_en_mp3(
                source, source, video, output, None, "+0%", False, 2,
                "no-overlap", "piper", "tts-aligned", aligned,
            )
        self.assertEqual(output.read_bytes(), b"previous audio")
        self.assertEqual(aligned.read_text(encoding="utf-8"), "previous subtitles")
        self.assertFalse((self.directory / ".tts_segments").exists())
        self.assertFalse((self.directory / "audio.mp3.meta.json").exists())

    def test_invalid_slots_fail_before_synthesis(self) -> None:
        source = self.directory / "invalid.srt"
        source.write_text(SOURCE_SRT.replace("00:00:00,800", "00:00:00,000"), encoding="utf-8")
        video = self.directory / "input.wav"
        video.write_bytes(wav_bytes(4.0, 0))
        synthesis = Mock()
        with self.assertRaisesRegex(pipeline.PipelineStepError, "時間枠を確保できません"):
            pipeline.generate_tts_mp3_from_segments(
                source, video, self.directory / "invalid.mp3", 1, "no-overlap", "original", None, synthesis,
            )
        synthesis.assert_not_called()

    def test_mixer_batches_many_subtitle_inputs(self) -> None:
        entries = [
            f"{index}\n00:00:00,000 --> 00:00:00,100\nLine {index}"
            for index in range(1, 66)
        ]
        source = self.directory / "many-lines.srt"
        source.write_text("\n\n".join(entries), encoding="utf-8")
        video = self.directory / "input.wav"
        video.write_bytes(wav_bytes(1.0, 0))
        output = self.directory / "many-lines.mp3"
        backend = Mock()
        backend.synthesize.side_effect = lambda text, target: target.write_bytes(wav_bytes(0.05))
        commands = []
        runner = pipeline.run_command

        def record_command(command, step):
            commands.append(command)
            runner(command, step)

        with patch.object(pipeline, "create_backend", return_value=backend), patch.object(
            pipeline, "run_command", side_effect=record_command,
        ):
            pipeline.generate_en_mp3(
                source, source, video, output, None, "+100%", False, 1,
                "strict", "piper", "tts-aligned", None,
            )

        self.assertEqual(backend.synthesize.call_count, 65)
        self.assertEqual(len(commands), 4)
        self.assertTrue(all(command.count("-i") <= pipeline.TTS_MIX_BATCH_SIZE + 1 for command in commands))
        self.assertGreaterEqual(pipeline.get_media_duration_seconds(output), 1.0)
        self.assertFalse((self.directory / ".tts_segments").exists())

    def test_synthesis_failure_cleans_segments_and_does_not_write_metadata(self) -> None:
        source = self.directory / "en.srt"
        source.write_text(SOURCE_SRT, encoding="utf-8")
        video = self.directory / "input.wav"
        video.write_bytes(wav_bytes(4.0, 0))
        backend = Mock()
        backend.synthesize.side_effect = tts.TTSError("Local model unavailable")
        output = self.directory / "audio.mp3"
        with patch.object(pipeline, "create_backend", return_value=backend) as factory:
            with self.assertRaises(pipeline.PipelineStepError):
                pipeline.generate_en_mp3(
                    source, source, video, output, None, "+100%", False, 2,
                    "no-overlap", "piper", "tts-aligned", self.directory / "aligned.srt",
                )
        factory.assert_called_once()
        self.assertFalse((self.directory / ".tts_segments").exists())
        self.assertFalse((self.directory / "audio.mp3.meta.json").exists())

    def test_empty_subtitles_produce_silence_and_aligned_file_without_synthesis(self) -> None:
        source = self.directory / "empty.srt"
        source.write_text("", encoding="utf-8")
        video = self.directory / "input.wav"
        video.write_bytes(wav_bytes(1.0, 0))
        output = self.directory / "silence.mp3"
        aligned = self.directory / "aligned.srt"
        synthesis = Mock()
        pipeline.generate_tts_mp3_from_segments(
            source, video, output, 2, "no-overlap", "tts-aligned", aligned, synthesis, "+100%",
        )
        synthesis.assert_not_called()
        self.assertEqual(aligned.read_text(encoding="utf-8"), "")
        self.assertGreaterEqual(pipeline.get_media_duration_seconds(output), 1.0)


if __name__ == "__main__":
    unittest.main()
