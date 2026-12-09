import io
import json
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import call, patch
from urllib.parse import quote

import requests

from lecture_poc import pipeline
from lecture_poc.security import redact_secrets


FIXTURE_KEY = "fixture credential/+?"


def response(status=200, *, payload=None, retry_after=None):
    result = requests.Response()
    result.status_code = status
    result.url = "https://example.test/generate"
    result._content = json.dumps(payload).encode()
    result._content_consumed = True
    if retry_after is not None:
        result.headers["Retry-After"] = retry_after
    return result


def translations(*items):
    text = json.dumps({"translations": [{"id": index, "text": text} for index, text in items]})
    return response(payload={"candidates": [{"content": {"parts": [{"text": text}]}}]})


def narrations(*items):
    text = json.dumps({"narrations": [{"id": index, "narration": value} for index, value in items]})
    return response(payload={"candidates": [{"content": {"parts": [{"text": text}]}}]})


class GeminiTests(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        self.enter_context = contexts.enter_context
        self.post = self.enter_context(patch("requests.post"))
        self.sleep = self.enter_context(patch.object(pipeline, "sleep"))
        self.output = self.enter_context(redirect_stdout(io.StringIO()))

    def input_batches(self):
        return [
            request.kwargs["json"]["contents"][0]["parts"][0]["text"].split("\nInput:\n")[1]
            for request in self.post.call_args_list
        ]

    def test_shortening_uses_header_auth_and_rejects_bad_numbers(self):
        self.post.return_value = narrations((1, "The result is 12."), (2, "The result is 99."))
        shortener = pipeline.GeminiNarrationShortener(FIXTURE_KEY, "model")
        shortener.prefetch([(1, "結果は１２です", "The final result is 12 units."),
                            (2, "結果は１２です", "The final result is 12 units.")])
        self.assertEqual(shortener("結果は１２です", "The final result is 12 units.", 1), "The result is 12.")
        self.assertIsNone(shortener("結果は１２です", "The final result is 12 units.", 2))
        self.assertEqual(self.post.call_count, 1)
        self.assertIn("reason=number_mismatch", self.output.getvalue())
        self.assertEqual(self.post.call_args.kwargs["headers"], {"x-goog-api-key": FIXTURE_KEY})
        self.assertFalse(self.post.call_args.kwargs["allow_redirects"])
        self.assertNotIn(FIXTURE_KEY, self.output.getvalue())

    def test_shortening_retries_429_using_retry_after_and_recovers(self):
        self.post.side_effect = [response(429, retry_after="75"), narrations((1, "Short."), (2, "Next."))]
        shortener = pipeline.GeminiNarrationShortener(FIXTURE_KEY, "model")
        shortener.prefetch([(1, "原文", "Original English sentence."), (2, "次", "Next English sentence.")])
        self.assertEqual(shortener("原文", "Original English sentence.", 1), "Short.")
        self.assertEqual(shortener("次", "Next English sentence.", 2), "Next.")
        self.assertEqual(self.post.call_count, 2)
        self.sleep.assert_called_once_with(75)
        self.assertIn("status=429", self.output.getvalue())

    def test_shortening_503_uses_busy_backoff_and_recovers(self):
        self.post.side_effect = [
            response(503),
            response(503),
            narrations((1, "Short."), (2, "Next.")),
        ]
        shortener = pipeline.GeminiNarrationShortener(FIXTURE_KEY, "model")
        shortener.prefetch([(1, "原文", "Original English sentence."), (2, "次", "Next English sentence.")])
        self.assertEqual(shortener("原文", "Original English sentence.", 1), "Short.")
        self.assertEqual(shortener("次", "Next English sentence.", 2), "Next.")
        self.assertEqual(self.sleep.call_args_list, [call(15.0), call(30.0)])

    def test_shortening_repeated_429_is_bounded_and_does_not_log_key(self):
        self.post.side_effect = [response(429), response(429), response(429)]
        shortener = pipeline.GeminiNarrationShortener(FIXTURE_KEY, "model")
        self.assertIsNone(shortener("原文", "Original English sentence.", 1))
        self.assertIsNone(shortener("原文", "Original English sentence.", 2))
        self.assertEqual(self.post.call_count, 3)
        self.assertEqual(self.sleep.call_args_list, [call(60.0), call(60.0)])
        self.assertIn("status=429", self.output.getvalue())
        self.assertIn("reason=api_disabled", self.output.getvalue())
        self.assertNotIn(FIXTURE_KEY, self.output.getvalue())

    def test_invalid_shortening_response_and_markup_are_rejected(self):
        self.post.side_effect = [
            response(payload={}),
            narrations((2, "Hi (added).")),
        ]
        shortener = pipeline.GeminiNarrationShortener(FIXTURE_KEY, "model")
        self.assertIsNone(shortener("原文", "Original English sentence.", 1))
        self.assertIsNone(shortener("原文", "Original English sentence.", 2))
        self.assertIn("reason=invalid_response", self.output.getvalue())
        self.assertIn("reason=invalid_text", self.output.getvalue())

    def test_batch_ids_must_match_and_do_not_mix_subtitles(self):
        for invalid in (narrations((1, "Short."), (1, "Wrong.")),
                        narrations((1, "Short.")), narrations((1, "Short."), (3, "Wrong."))):
            with self.subTest():
                self.post.return_value = invalid
                shortener = pipeline.GeminiNarrationShortener(FIXTURE_KEY, "model")
                shortener.prefetch([(1, "原文", "Original sentence."), (2, "次", "Another sentence.")])
                self.assertIsNone(shortener("原文", "Original sentence.", 1))
                self.assertIsNone(shortener("次", "Another sentence.", 2))
        self.assertIn("reason=invalid_response", self.output.getvalue())

    def test_batch_size_and_rate_spacing(self):
        items = [(index, "原文", "Original English sentence.") for index in range(1, 23)]
        self.post.side_effect = [
            narrations(*[(index, "Short.") for index in range(1, 21)]),
            narrations((21, "Short."), (22, "Short.")),
        ]
        shortener = pipeline.GeminiNarrationShortener(FIXTURE_KEY, "model")
        with patch.object(pipeline, "perf_counter", return_value=100.0):
            shortener.prefetch(items)
            shortener.prefetch(items[1:])
            self.assertEqual(self.post.call_count, 1)
            shortener.prefetch(items[20:])
        self.assertEqual(self.post.call_count, 2)
        self.sleep.assert_called_once_with(12.0)
        self.assertEqual(shortener("原文", "Original English sentence.", 22), "Short.")
        prompt = self.post.call_args_list[0].kwargs["json"]["contents"][0]["parts"][0]["text"]
        self.assertEqual(len(json.loads(prompt.split("\n")[-1])), 20)

    def test_oversized_input_is_not_sent(self):
        shortener = pipeline.GeminiNarrationShortener(FIXTURE_KEY, "model")
        self.assertIsNone(shortener("原文", "x" * 16001, 1))
        self.post.assert_not_called()
        self.assertIn("reason=input_too_long", self.output.getvalue())

    def test_excessive_retry_after_and_auth_error_stop_without_early_retry(self):
        for error in (
            response(429, retry_after="3600"), response(403),
            response(429, payload={"error": {"message": "Quota exceeded, limit: 0, model: fixture"}}),
        ):
            with self.subTest(status=error.status_code):
                self.post.reset_mock()
                self.sleep.reset_mock()
                self.post.return_value = error
                shortener = pipeline.GeminiNarrationShortener(FIXTURE_KEY, "model")
                self.assertIsNone(shortener("原文", "Original English sentence.", 1))
                self.assertIsNone(shortener("原文", "Original English sentence.", 2))
                self.assertEqual(self.post.call_count, 1)
                self.sleep.assert_not_called()

    def test_shortening_rejects_changed_signed_and_decimal_numbers(self):
        english = "The temperature was minus 12.5 degrees."
        self.assertEqual(pipeline.valid_short_narration("-12.6 degrees.", "−１２．５度", english), "number_mismatch")
        self.assertEqual(pipeline.valid_short_narration("-12.5 degrees.", "−１２．５度", english), None)
        self.assertEqual(pipeline.valid_short_narration("-12 degrees.", "１２度", "It is 12 degrees."), "number_mismatch")

    def test_transient_http_errors_retry_with_backoff_and_header_auth(self):
        self.post.side_effect = [
            response(503), response(429, retry_after="8"),
            translations((2, "Second\nstill second"), (1, "First")),
        ]
        result = pipeline.translate_lines_with_gemini(["first", "second"], FIXTURE_KEY, "model")
        self.assertEqual(result, {"first": "First", "second": "Second still second"})
        self.assertEqual(self.sleep.call_args_list, [call(15.0), call(60.0)])
        self.assertEqual(self.input_batches(), ["1\tfirst\n2\tsecond"] * 3)
        request = self.post.call_args
        self.assertNotIn("params", request.kwargs)
        self.assertEqual(request.kwargs["headers"], {"x-goog-api-key": FIXTURE_KEY})
        self.assertFalse(request.kwargs["allow_redirects"])

    def test_invalid_batch_splits_immediately_and_keeps_good_half_on_model_switch(self):
        self.enter_context(patch.object(pipeline, "resolve_gemini_model_candidates", return_value=["a", "b"]))
        self.post.side_effect = [
            translations((1, "incomplete")),
            translations((1, "First")),
            response(503, retry_after="121"),
            translations((1, "Second")),
        ]
        result = pipeline.translate_plain_lines(["first", "second", "first"], "gemini", FIXTURE_KEY, "a")
        self.assertEqual(result, {"first": "First", "second": "Second"})
        self.assertEqual(self.input_batches(), ["1\tfirst\n2\tsecond", "1\tfirst", "1\tsecond", "1\tsecond"])
        self.assertIn("/b:generateContent", self.post.call_args.args[0])
        self.sleep.assert_not_called()

    def test_batch_size_adapts_after_consecutive_splits_and_reports_metrics(self):
        sizes = []

        def fake_post(*args, **kwargs):
            prompt = kwargs["json"]["contents"][0]["parts"][0]["text"]
            lines = prompt.split("\nInput:\n")[1].splitlines()
            sizes.append(len(lines))
            if len(lines) == 4:
                return translations((1, "incomplete"))
            return translations(*[(index, f"English {index}") for index in range(1, len(lines) + 1)])

        self.post.side_effect = fake_post
        source = pipeline._build_srt_from_plain_lines([f"original {i}" for i in range(12)])
        with patch.object(pipeline, "GEMINI_ONE_SHOT_MAX_TEXTS", 4), \
                patch.object(pipeline, "GEMINI_BATCH_MAX_TEXTS", 4):
            result = pipeline.translate_with_gemini(source, FIXTURE_KEY, "model")
        self.assertEqual(len(pipeline._extract_plain_lines_from_srt(result)), 12)
        self.assertEqual(sizes, [4, 2, 2, 4, 2, 2, 2, 2])
        output = self.output.getvalue()
        self.assertIn("initial_batch=4, final_batch=2, requests=8, retries=0, splits=2", output)
        self.assertIn("invalid_response:2", output)
        self.assertNotIn("original", output)
        self.assertNotIn(FIXTURE_KEY, output)

    def test_default_batches_start_at_fifty(self):
        sizes = []

        def fake_post(*args, **kwargs):
            prompt = kwargs["json"]["contents"][0]["parts"][0]["text"]
            lines = prompt.split("\nInput:\n")[1].splitlines()
            sizes.append(len(lines))
            return translations(*[(index, f"English {index}") for index in range(1, len(lines) + 1)])

        self.post.side_effect = fake_post
        source = pipeline._build_srt_from_plain_lines([f"original {i}" for i in range(101)])
        with patch.object(pipeline, "GEMINI_ONE_SHOT_MAX_TEXTS", 50), \
                patch.object(pipeline, "GEMINI_BATCH_MAX_TEXTS", 120):
            pipeline.translate_with_gemini(source, FIXTURE_KEY, "model")
        self.assertEqual(sizes, [50, 50, 1])

    def test_timeout_type_and_summary_are_reported_on_failure(self):
        self.post.side_effect = requests.ReadTimeout(f"secret {FIXTURE_KEY}")
        source = pipeline._build_srt_from_plain_lines(["private text"])
        with self.assertRaises(pipeline.GeminiRequestError):
            pipeline.translate_with_gemini(source, FIXTURE_KEY, "model")
        output = self.output.getvalue()
        self.assertIn("error=read_timeout", output)
        self.assertIn("requests=3, retries=2, splits=0", output)
        self.assertIn("read_timeout:3", output)
        self.assertNotIn("private text", output)
        self.assertNotIn(FIXTURE_KEY, output)

    def test_read_timeout_splits_even_after_alignment_split(self):
        timeout = requests.ReadTimeout("read timed out")
        self.post.side_effect = [
            translations((1, "incomplete")),
            timeout, timeout, timeout,
            translations((1, "First")), translations((1, "Second")),
            translations((1, "Third"), (2, "Fourth")),
        ]
        result = pipeline.translate_lines_with_gemini(
            ["first", "second", "third", "fourth"], FIXTURE_KEY, "model",
        )
        self.assertEqual(result, {
            "first": "First", "second": "Second", "third": "Third", "fourth": "Fourth",
        })
        self.assertEqual(self.input_batches(), [
            "1\tfirst\n2\tsecond\n3\tthird\n4\tfourth",
            "1\tfirst\n2\tsecond", "1\tfirst\n2\tsecond", "1\tfirst\n2\tsecond",
            "1\tfirst", "1\tsecond", "1\tthird\n2\tfourth",
        ])
        self.assertIn("読み取りタイムアウト", self.output.getvalue())

    def test_timeout_splitting_is_bounded_and_keeps_completed_translations(self):
        self.post.side_effect = [
            *[requests.ReadTimeout("timeout") for _ in range(3)],
            translations((1, "First"), (2, "Second")),
            *[requests.ReadTimeout("timeout") for _ in range(3)],
        ]
        cache = {}
        with self.assertRaises(pipeline.GeminiRequestError) as raised:
            pipeline.translate_lines_with_gemini(
                ["first", "second", "third", "fourth"], FIXTURE_KEY, "model", cache=cache,
            )
        self.assertEqual(cache, {"first": "First", "second": "Second"})
        self.assertTrue(raised.exception.retryable)
        self.assertEqual(self.post.call_count, 7)

    def test_duplicate_invalid_ids_and_empty_text_never_pass(self):
        for invalid in (
            translations((1, "First"), (1, "Wrong")),
            translations((True, "Wrong"), (2, "Second")),
            translations((1, "First"), (2, " ")),
        ):
            with self.subTest():
                with self.assertRaises(pipeline.GeminiAlignmentError):
                    pipeline.parse_gemini_translations(invalid.json(), ["first", "second"])

    def test_permanent_outage_leaves_no_english_subtitles_and_masks_http_error(self):
        self.enter_context(patch.object(pipeline, "resolve_gemini_model_candidates", return_value=["a", "b"]))
        argos = self.enter_context(patch.object(pipeline, "translate_with_argos"))
        failed = response(503, payload={"message": f"UNAVAILABLE {FIXTURE_KEY}"})
        encoded_key = quote(FIXTURE_KEY, safe="")
        failed.url += f"?key={encoded_key}&access_token=other-fixture&alt=json"
        self.post.return_value = failed
        with tempfile.TemporaryDirectory() as directory:
            jp_srt = Path(directory) / "jp.srt"
            en_srt = Path(directory) / "en.srt"
            jp_srt.write_text(pipeline._build_srt_from_plain_lines(["first"]), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, r"status_code=503") as raised:
                pipeline.translate_jp_srt(jp_srt, en_srt, False, "gemini", FIXTURE_KEY, "a")
            self.assertFalse(en_srt.exists())
            self.assertTrue(jp_srt.exists())
        argos.assert_not_called()
        self.assertEqual(self.post.call_count, 6)
        self.assertIsNone(raised.exception.__context__)
        for text in (str(raised.exception), self.output.getvalue()):
            self.assertIn("UNAVAILABLE", text)
            self.assertIn("&alt=json", text)
            self.assertNotIn(FIXTURE_KEY, text)
            self.assertNotIn(encoded_key, text)
            self.assertNotIn("other-fixture", text)

    def test_auth_failure_does_not_retry_or_switch_model(self):
        self.enter_context(patch.object(pipeline, "resolve_gemini_model_candidates", return_value=["a", "b"]))
        for status in (400, 401, 403):
            with self.subTest(status=status):
                self.post.reset_mock()
                self.post.return_value = response(status, payload={"message": "quota exceeded"})
                with patch.object(pipeline, "translate_with_argos") as argos:
                    with self.assertRaisesRegex(pipeline.GeminiRequestError, rf"status_code={status}"):
                        pipeline.translate_plain_lines(["first"], "gemini", FIXTURE_KEY, "a")
                    argos.assert_not_called()
                self.post.assert_called_once()
                self.sleep.assert_not_called()

    def test_quota_only_failure_still_falls_back_to_argos(self):
        source = pipeline._build_srt_from_plain_lines(["first"])
        translated = pipeline._build_srt_from_plain_lines(["First"])
        self.post.return_value = response(429, retry_after="121")
        with patch.object(pipeline, "resolve_gemini_model_candidates", return_value=["a", "b"]), \
                patch.object(pipeline, "translate_with_argos", return_value=translated) as argos:
            self.assertEqual(pipeline.translate_with_gemini_candidates(source, FIXTURE_KEY, "a"), translated)
        argos.assert_called_once_with(source)
        self.assertEqual(self.post.call_count, 2)

    def test_auto_fallback_uses_only_catalog_stable_flash_models(self):
        catalog = {
            "gemini-2.5-flash", "gemini-3.8-flash", "gemini-3.1-flash-lite",
            "gemini-3.1-pro-preview", "gemini-3.1-pro-preview-customtools", "gemini-3-pro-image",
            "gemini-3.8-flash-preview", "gemini-3.8-flash-image", "gemini-3.8-flash-tts",
        }
        with patch.dict("os.environ", {"GEMINI_FALLBACK_MODELS": ""}), \
                patch.object(pipeline, "fetch_available_gemini_models", return_value=catalog):
            self.assertEqual(pipeline.resolve_gemini_model_candidates("gemini-3.1-flash-lite", FIXTURE_KEY),
                             ["gemini-3.1-flash-lite", "gemini-3.8-flash", "gemini-2.5-flash"])
        with patch.dict("os.environ", {"GEMINI_FALLBACK_MODELS": ""}), \
                patch.object(pipeline, "fetch_available_gemini_models", return_value=None):
            self.assertEqual(pipeline.resolve_gemini_model_candidates("primary", FIXTURE_KEY), ["primary"])

    def test_explicit_model_fallback_remains_supported(self):
        with patch.dict("os.environ", {"GEMINI_FALLBACK_MODELS": "gemini-pro,gemini-pro"}), \
                patch.object(pipeline, "fetch_available_gemini_models", return_value={"gemini-pro"}):
            self.assertEqual(pipeline.resolve_gemini_model_candidates("primary", FIXTURE_KEY),
                             ["primary", "gemini-pro"])

    def test_zero_quota_does_not_retry_and_moves_to_next_model(self):
        for error in (
            {"message": "Quota exceeded for metric: requests, limit: 0, model: fixture"},
            {"details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                          "violations": [{"quotaValue": "0"}]}]},
        ):
            with self.subTest(error=error):
                self.post.reset_mock()
                self.sleep.reset_mock()
                self.post.side_effect = [response(429, payload={"error": error}), translations((1, "First"))]
                with patch.object(pipeline, "resolve_gemini_model_candidates", return_value=["a", "b"]):
                    self.assertEqual(pipeline.translate_plain_lines(["first"], "gemini", FIXTURE_KEY, "a"),
                                     {"first": "First"})
                self.assertEqual(self.post.call_count, 2)
                self.sleep.assert_not_called()

    def test_busy_model_recovers_after_longer_backoff(self):
        self.post.side_effect = [response(503), response(503), translations((1, "First"))]
        self.assertEqual(pipeline.translate_lines_with_gemini(["first"], FIXTURE_KEY, "model"),
                         {"first": "First"})
        self.assertEqual(self.sleep.call_args_list, [call(15.0), call(30.0)])

    def test_model_discovery_keeps_auth_out_of_query(self):
        self.enter_context(patch.object(pipeline, "_GEMINI_AVAILABLE_MODELS_CACHE", None))
        self.enter_context(patch.dict("os.environ", {"GEMINI_DISCOVER_MODELS": "true"}))
        page = response(payload={"models": [
            {"name": "models/gemini-fixture", "supportedGenerationMethods": ["generateContent"]},
        ]})
        with patch("requests.get", return_value=page) as get:
            self.assertEqual(pipeline.fetch_available_gemini_models(FIXTURE_KEY), {"gemini-fixture"})
        self.assertEqual(get.call_args.kwargs["params"], {"pageSize": 100})
        self.assertEqual(get.call_args.kwargs["headers"], {"x-goog-api-key": FIXTURE_KEY})
        self.assertFalse(get.call_args.kwargs["allow_redirects"])

    def test_netrc_credentials_are_not_sent_for_translation_or_model_discovery(self):
        from lecture_poc.gemini import request_translations

        session = requests.Session()
        self.addCleanup(session.close)
        replies = [
            translations((1, "First")),
            response(payload={"models": [
                {"name": "models/gemini-fixture", "supportedGenerationMethods": ["generateContent"]},
            ]}),
        ]
        with patch("requests.sessions.get_netrc_auth", return_value=("user", "password")), \
                patch.object(session, "send", side_effect=replies) as send, \
                patch("requests.post", side_effect=session.post), \
                patch("requests.get", side_effect=session.get), \
                patch.object(pipeline, "_GEMINI_AVAILABLE_MODELS_CACHE", None), \
                patch.dict("os.environ", {"GEMINI_DISCOVER_MODELS": "true"}):
            self.assertEqual(request_translations(["first"], FIXTURE_KEY, "model"), {"first": "First"})
            self.assertEqual(pipeline.fetch_available_gemini_models(FIXTURE_KEY), {"gemini-fixture"})
        for call in send.call_args_list:
            prepared = call.args[0]
            self.assertEqual(prepared.headers["x-goog-api-key"], FIXTURE_KEY)
            self.assertNotIn("Authorization", prepared.headers)
            self.assertNotIn(FIXTURE_KEY, prepared.url)
        self.assertTrue(session.trust_env)

    def test_legacy_http_error_and_header_redaction(self):
        failed = response(503)
        failed.url += "?%6bey=query-fixture&alt=json"
        with self.assertRaises(requests.HTTPError) as raised:
            failed.raise_for_status()
        rendered = pipeline.build_exception_summary(raised.exception)
        self.assertNotIn("query-fixture", rendered)
        self.assertIn("?%6bey=[REDACTED]&alt=json", rendered)
        self.assertEqual(redact_secrets("{'x-goog-api-key': 'header fixture'}"),
                         "{'x-goog-api-key': [REDACTED]}")
