from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Lock
from time import perf_counter, sleep

from .ffmpeg_filters import escape_filter_value
from .gemini import (
    DEFAULT_GEMINI_MODEL, GeminiAlignmentError, gemini_api_key_auth,
    parse_gemini_translations, parse_short_narrations, request_gemini, request_short_narrations,
)
from .jp_cleaner import clean_jp_srt
from .security import redact_secrets
from .srt_utils import (
    SRTBlock,
    SRTEntry,
    extract_srt_entries,
    format_timestamp,
    parse_srt_block,
    render_srt_block,
    split_srt_blocks,
    translate_srt_text_lines,
)
from .video_text_overlay import detect_video_text_regions, overlay_translated_regions
from .tts import (
    DEFAULT_TTS_MAX_TEMPO, DEFAULT_TTS_TIMING_MODE, TTS_TIMING_MODES,
    TTSError, create_backend, validate_max_tempo, validate_tts_settings, volume_gain,
)
from .tts_timing import NarrationPlan, plan_narration


@dataclass(frozen=True)
class PipelineConfig:
    input_video: Path
    outdir: Path
    model_size: str | None = None
    whisper_prompt_file: Path | None = None
    transcription_preset: str = "balanced"
    voice: str | None = None
    tts_volume: str = "+100%"
    tts_max_tempo: float = DEFAULT_TTS_MAX_TEMPO
    chunk_seconds: float = 600.0
    chunk_overlap_seconds: float = 1.5
    transcription_workers: int = 1
    transcription_cpu_threads: int = 0
    transcription_max_pending_chunks: int = 0
    transcription_device: str = "auto"
    transcription_compute_type: str | None = None
    tts_workers: int = 1
    tts_timing_mode: str = DEFAULT_TTS_TIMING_MODE
    tts_backend: str = "piper"
    subs_sync_mode: str = "tts-aligned"
    lowpass_cutoff_hz: float = 6500.0
    jp_clean_mode: str = "rule"
    ollama_model: str = "qwen2.5:7b-instruct"
    translation_backend: str = "gemini"
    gemini_api_key: str | None = field(default=None, repr=False)
    gemini_model: str = DEFAULT_GEMINI_MODEL
    burn_subs: bool = False
    embed_subs: bool = False
    embed_subs_container: str = "mp4"
    embed_subs_format: str = "srt"
    burn_subs_in_band: bool = False
    burn_subs_band_ratio: float = 0.0
    video_text_overlay: bool = False
    video_text_overlay_fps: float = 2.0
    video_text_overlay_min_chars: int = 3
    video_text_overlay_min_confidence: float = 70.0
    video_text_overlay_font: str = "Noto Sans"
    force: bool = False


@dataclass(frozen=True)
class TranscriptionSettings:
    model_size: str
    compute_type: str
    beam_size: int
    best_of: int
    condition_on_previous_text: bool
    temperature: float


@dataclass(frozen=True)
class TranscriptionChunk:
    index: int
    core_start: float
    core_end: float
    chunk_start: float
    chunk_end: float
    chunk_duration: float
    chunk_path: Path


TRANSCRIPTION_PRESETS: dict[str, TranscriptionSettings] = {
    "high-accuracy": TranscriptionSettings(
        model_size="large-v3",
        compute_type="float32",
        beam_size=10,
        best_of=5,
        condition_on_previous_text=True,
        temperature=0.0,
    ),
    "balanced": TranscriptionSettings(
        model_size="medium",
        compute_type="int8",
        beam_size=5,
        best_of=3,
        condition_on_previous_text=True,
        temperature=0.0,
    ),
    "fast": TranscriptionSettings(
        model_size="small",
        compute_type="int8",
        beam_size=1,
        best_of=1,
        condition_on_previous_text=False,
        temperature=0.0,
    ),
}

GEMINI_BATCH_MAX_TEXTS_DEFAULT = 120
GEMINI_BATCH_MAX_CHARS_DEFAULT = 48_000
GEMINI_ONE_SHOT_MAX_TEXTS_DEFAULT = 50
TTS_MIX_BATCH_SIZE = 32


def read_positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if value <= 0:
        return default
    return value


GEMINI_BATCH_MAX_TEXTS = read_positive_int_env(
    "GEMINI_BATCH_MAX_TEXTS",
    GEMINI_BATCH_MAX_TEXTS_DEFAULT,
)
GEMINI_BATCH_MAX_CHARS = read_positive_int_env(
    "GEMINI_BATCH_MAX_CHARS",
    GEMINI_BATCH_MAX_CHARS_DEFAULT,
)
GEMINI_ONE_SHOT_MAX_TEXTS = read_positive_int_env(
    "GEMINI_ONE_SHOT_MAX_TEXTS",
    GEMINI_ONE_SHOT_MAX_TEXTS_DEFAULT,
)

def read_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return default

# Automatic fallbacks come from the current model catalog, not obsolete pinned names.
GEMINI_FALLBACK_MODELS_DEFAULT: list[str] = []
GEMINI_DISCOVER_MODELS_DEFAULT = True

_GEMINI_AVAILABLE_MODELS_CACHE: set[str] | None = None


class PipelineStepError(RuntimeError):
    def __init__(self, step: str, message: str):
        super().__init__(message)
        self.step = step


PIPELINE_LOG_PATH: Path | None = None
_FFMPEG_WARNING_COUNTS: Counter[str] | None = None
_FFMPEG_WARNING_LOCK = Lock()
DEFAULT_WHISPER_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "whisper_initial_prompt.txt"
WHISPER_INITIAL_PROMPT_MAX_CHARS = 480


def log_pipeline(message: str) -> None:
    timestamp = datetime.now().strftime("%H:%M:%S")
    line = f"[pipeline {timestamp}] {redact_secrets(message)}"
    print(line, flush=True)
    if PIPELINE_LOG_PATH is not None:
        with PIPELINE_LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")


def run_pipeline_stage(stage_name: str, func, *args) -> bool | None:
    global _FFMPEG_WARNING_COUNTS

    started_at = perf_counter()
    log_pipeline(f"START {stage_name}")
    counts: Counter[str] = Counter()
    previous_counts = _FFMPEG_WARNING_COUNTS
    _FFMPEG_WARNING_COUNTS = counts
    try:
        result = func(*args)
    except Exception:
        elapsed = perf_counter() - started_at
        log_pipeline(f"FAIL  {stage_name} ({elapsed:.1f}s)")
        raise
    finally:
        _FFMPEG_WARNING_COUNTS = previous_counts
        log_ffmpeg_warning_summary(counts, stage_name)
    elapsed = perf_counter() - started_at
    log_pipeline(f"DONE  {stage_name} ({elapsed:.1f}s)")
    return result


def run_pipeline(config: PipelineConfig) -> None:
    global PIPELINE_LOG_PATH

    if config.translation_backend not in ("gemini", "argos"):
        raise PipelineStepError("translate_jp_srt", "翻訳はGeminiまたはArgosを選択してください。")
    try:
        validate_tts_settings(config.tts_backend, config.voice, config.tts_volume)
        validate_max_tempo(config.tts_max_tempo)
    except TTSError as exc:
        raise PipelineStepError("generate_en_mp3", str(exc)) from None
    if not config.input_video.exists():
        raise FileNotFoundError(f"Input video not found: {config.input_video}")

    ensure_ffmpeg()

    config.outdir.mkdir(parents=True, exist_ok=True)
    PIPELINE_LOG_PATH = config.outdir / "pipeline.log"
    PIPELINE_LOG_PATH.write_text("", encoding="utf-8")
    log_pipeline(f"INPUT {config.input_video}")
    log_pipeline(f"OUTDIR {config.outdir}")
    log_pipeline(f"LOGFILE {PIPELINE_LOG_PATH}")

    audio_wav = config.outdir / "audio.wav"
    jp_srt = config.outdir / "jp.srt"
    jp_clean_srt = config.outdir / "jp_clean.srt"
    en_srt = config.outdir / "en.srt"
    en_aligned_srt = config.outdir / "en_aligned.srt"
    en_txt = config.outdir / "en.txt"
    en_mp3 = config.outdir / "en.mp3"
    overlay_report_json = config.outdir / "video_text_regions.json"
    overlay_video = config.outdir / "video_overlay.mp4"
    final_mp4 = config.outdir / "final.mp4"
    final_sub_mp4 = config.outdir / "final_sub.mp4"
    final_soft_sub = config.outdir / f"final_soft_sub.{config.embed_subs_container}"

    run_pipeline_stage("extract_audio", extract_audio, config.input_video, audio_wav, config.lowpass_cutoff_hz, config.force)
    run_pipeline_stage("transcribe_audio", transcribe_audio, audio_wav, jp_srt, config)
    run_pipeline_stage(
        "clean_jp_srt",
        clean_jp_srt,
        jp_srt,
        jp_clean_srt,
        config.jp_clean_mode,
        config.ollama_model,
        config.force,
    )
    run_pipeline_stage(
        "translate_jp_srt",
        translate_jp_srt,
        jp_clean_srt,
        en_srt,
        config.force,
        config.translation_backend,
        config.gemini_api_key,
        config.gemini_model,
    )
    run_pipeline_stage("write_en_txt", write_en_txt, en_srt, en_txt, config.force)

    generate_force = config.force
    sync_mode = "tts-aligned" if config.tts_timing_mode == "smooth" else config.subs_sync_mode
    if (
        config.tts_timing_mode != "strict"
        and (sync_mode == "tts-aligned" or (
            config.translation_backend == "gemini"
            and bool(config.gemini_api_key or os.getenv("GEMINI_API_KEY"))
        ))
        and not en_aligned_srt.exists()
    ):
        generate_force = True

    audio_regenerated = run_pipeline_stage(
        "generate_en_mp3",
        generate_en_mp3,
        en_srt,
        jp_clean_srt,
        config.input_video,
        en_mp3,
        config.voice,
        config.tts_volume,
        generate_force,
        config.tts_workers,
        config.tts_timing_mode,
        config.tts_backend,
        sync_mode,
        en_aligned_srt,
        config.translation_backend,
        config.gemini_api_key,
        config.gemini_model,
        config.tts_max_tempo,
    )

    subtitle_for_video = en_srt
    if config.tts_timing_mode != "strict" and en_aligned_srt.exists():
        subtitle_for_video = en_aligned_srt
        log_pipeline("INFO  subtitle_timing source=en_aligned.srt")
    elif sync_mode == "tts-aligned" and config.tts_timing_mode != "strict":
        log_pipeline("WARN  subtitle_timing requested tts-aligned but en_aligned.srt was not found")
    else:
        log_pipeline("INFO  subtitle_timing source=en.srt")

    mux_input_video = config.input_video
    if config.video_text_overlay:
        run_pipeline_stage(
            "overlay_video_text",
            overlay_video_text,
            config.input_video,
            overlay_video,
            overlay_report_json,
            config.translation_backend,
            config.gemini_api_key,
            config.gemini_model,
            config.video_text_overlay_fps,
            config.video_text_overlay_min_chars,
            config.video_text_overlay_min_confidence,
            config.video_text_overlay_font,
            config.force,
        )
        mux_input_video = overlay_video

    final_force = config.force or audio_regenerated is True
    run_pipeline_stage("mux_final_video", mux_final_video, mux_input_video, en_mp3, final_mp4, final_force)

    if config.burn_subs:
        run_pipeline_stage(
            "burn_subtitles",
            burn_subtitles,
            final_mp4,
            subtitle_for_video,
            final_sub_mp4,
            config.burn_subs_in_band,
            config.burn_subs_band_ratio,
            final_force,
        )
    elif config.embed_subs:
        run_pipeline_stage(
            "embed_subtitles",
            embed_subtitles,
            final_mp4,
            subtitle_for_video,
            final_soft_sub,
            config.embed_subs_container,
            config.embed_subs_format,
            final_sub_mp4,
            config.burn_subs_in_band,
            config.burn_subs_band_ratio,
            final_force,
        )

    log_pipeline("COMPLETE all stages finished")


def ensure_ffmpeg() -> None:
    if shutil.which("ffmpeg") is None:
        raise FileNotFoundError(
            "ffmpeg が見つかりません。Ubuntu では `sudo apt update && sudo apt install -y ffmpeg`、"
            "macOS では `brew install ffmpeg` を実行してください。"
        )


def ensure_ffmpeg_subtitles_filter() -> None:
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        raise FileNotFoundError("ffmpeg のフィルタ一覧を取得できませんでした。") from exc

    filters_text = f"{result.stdout}\n{result.stderr}"
    if " subtitles " not in filters_text and not filters_text.strip().endswith(" subtitles"):
        raise FileNotFoundError(
            "現在の ffmpeg は字幕焼き込み用の subtitles フィルタをサポートしていません。"
            " libass 対応の ffmpeg をインストールして再実行してください。"
        )


def ffmpeg_has_encoder(encoder_name: str) -> bool:
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return False

    encoders_text = f"{result.stdout}\n{result.stderr}"
    return encoder_name in encoders_text


def build_burn_subtitles_video_encode_args() -> list[str]:
    # Prefer NVENC on NVIDIA hosts for faster subtitle burn-in while keeping quality.
    if ffmpeg_has_encoder("h264_nvenc"):
        return [
            "-c:v",
            "h264_nvenc",
            "-preset",
            "p5",
            "-rc",
            "vbr_hq",
            "-cq",
            "19",
            "-b:v",
            "0",
            "-pix_fmt",
            "yuv420p",
        ]

    return [
        "-c:v",
        "libx264",
        "-crf",
        "20",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
    ]


def build_en_mp3_metadata(
    en_srt: Path,
    jp_reference_srt: Path,
    input_video: Path,
    tts_backend: str,
    voice: str,
    tts_volume: str,
    tts_timing_mode: str,
    subs_sync_mode: str,
    translation_backend: str = "argos",
    gemini_model: str = "",
    shortening_enabled: bool = False,
    tts_max_tempo: float = DEFAULT_TTS_MAX_TEMPO,
) -> dict[str, str]:
    en_srt_text = en_srt.read_text(encoding="utf-8")
    jp_srt_text = jp_reference_srt.read_text(encoding="utf-8")
    input_stat = input_video.stat()
    return {
        "tts_pipeline_version": "10",
        "shortening_backend": translation_backend,
        "shortening_model": gemini_model if shortening_enabled else "",
        "shortening_enabled": str(shortening_enabled),
        "tts_max_tempo": str(tts_max_tempo),
        "tts_backend": tts_backend,
        "voice": voice,
        "tts_volume": tts_volume,
        "tts_timing_mode": tts_timing_mode,
        "subs_sync_mode": subs_sync_mode,
        "input_video_path": str(input_video.resolve()),
        "input_video_size": str(input_stat.st_size),
        "input_video_mtime_ns": str(input_stat.st_mtime_ns),
        "en_srt_sha256": hashlib.sha256(en_srt_text.encode("utf-8")).hexdigest(),
        "jp_srt_sha256": hashlib.sha256(jp_srt_text.encode("utf-8")).hexdigest(),
    }


def write_en_mp3_metadata(metadata_path: Path, metadata: dict[str, str]) -> None:
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def should_regenerate_en_mp3(
    en_mp3: Path,
    metadata_path: Path,
    expected_metadata: dict[str, str],
    input_video: Path,
    force: bool,
) -> bool:
    if force or not en_mp3.exists():
        return True

    try:
        existing_metadata = json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.exists() else None
    except json.JSONDecodeError:
        existing_metadata = None

    if existing_metadata != expected_metadata:
        print("[音声合成] 既存 en.mp3 の設定が変わったため、再生成します")
        return True

    try:
        en_duration = get_media_duration_seconds(en_mp3)
        video_duration = get_media_duration_seconds(input_video)
    except PipelineStepError:
        return True

    if en_duration + 0.5 < video_duration:
        print("[音声合成] 既存 en.mp3 が動画より短いため、タイムコード同期版を再生成します")
        return True
    print(f"[skip] en audio already exists: {en_mp3}")
    return False


def needs_narration_shortening(duration: float, available: float) -> bool:
    return duration > available + max(0.3, available * 0.01)


@dataclass(frozen=True)
class _SpeechClip:
    path: Path
    duration: float
    tempo: float = 1.0


def _try_short_clip(
    candidate: str, segment_dir: Path, index: int, subtitle_index: int, available: float,
    max_tempo: float, synthesize_text_segment,
) -> tuple[_SpeechClip, _SpeechClip] | None:
    path = segment_dir / f"segment_short_{index + 1:05d}.wav"
    text_file = path.with_suffix(".txt")
    try:
        text_file.write_text(candidate + "\n", encoding="utf-8")
        synthesize_text_segment(candidate, path, text_file)
        source = _SpeechClip(path, get_media_duration_seconds(path))
        if not math.isfinite(source.duration) or source.duration <= 0:
            raise PipelineStepError("generate_en_mp3", "invalid short narration duration")
        fitted = source
        if source.duration > available:
            target = segment_dir / f"segment_short_fitted_{index + 1:05d}.wav"
            duration, tempo = fit_tts_segment(path, target, source.duration, available, subtitle_index, max_tempo)
            fitted = _SpeechClip(target, duration, tempo)
    except (TTSError, PipelineStepError, OSError) as exc:
        log_pipeline(
            f"WARN  tts_shortening_rejected subtitle={subtitle_index}, "
            f"reason=synthesis_or_fit_failed, error={type(exc).__name__}: {exc}"
        )
        return None
    if fitted.duration > available:
        log_pipeline(
            f"INFO  tts_shortening_rejected subtitle={subtitle_index}, "
            f"reason=still_overrun, duration={fitted.duration:.6f}s, slot={available:.6f}s"
        )
        return None
    log_pipeline(
        f"INFO  tts_shortening_accepted subtitle={subtitle_index}, "
        f"duration={fitted.duration:.6f}s, tempo={fitted.tempo:.6f}"
    )
    return source, fitted


def _smooth_narration(
    entries: list[SRTEntry], starts_ms: list[int], video_end_ms: int, sources: list[_SpeechClip],
    segment_dir: Path, max_tempo: float, jp_entries: list[SRTEntry], display_texts: list[str],
    synthesize_text_segment, shorten_narration, prefetch_narration,
) -> tuple[list[int], list[_SpeechClip]]:
    ends_ms = [round(entry.end_seconds * 1000) for entry in entries]
    plan = plan_narration(starts_ms, ends_ms, [s.duration for s in sources], video_end_ms, max_tempo)

    def render(i: int, timing: NarrationPlan) -> _SpeechClip:
        source = sources[i]
        if timing.tempos[i] <= 1.0:
            return source
        target = segment_dir / f"segment_fitted_{i + 1:05d}.wav"
        duration, tempo = fit_tts_segment(
            source.path, target, source.duration, timing.slots_ms[i] / 1000, entries[i].index,
            max_tempo, minimum_tempo=timing.tempos[i], maximum_tempo=timing.tempos[i],
        )
        return _SpeechClip(target, duration, tempo)

    fitted = [render(i, plan) for i in range(len(entries))]
    measured = [clip.duration for clip in fitted]
    shortened = set()
    if shorten_narration is not None:
        available = plan.available_seconds(measured)
        pending = [
            i for i, clip in enumerate(fitted)
            if clip.tempo >= max_tempo and needs_narration_shortening(clip.duration, available[i])
        ]
        for pos, i in enumerate(pending):
            # Earlier replacements may already have freed enough time for this line.
            if not needs_narration_shortening(measured[i], available[i]):
                continue
            entry = entries[i]
            log_pipeline(
                f"INFO  tts_shortening_attempt subtitle={entry.index}, reason=overrun, "
                f"slot={available[i]:.6f}s, original_fitted={measured[i]:.6f}s"
            )
            if prefetch_narration is not None:
                prefetch_narration([
                    (entries[j].index, jp_entries[j].text, entries[j].text)
                    for j in pending[pos:pos + 20] if needs_narration_shortening(measured[j], available[j])
                ])
            candidate = shorten_narration(jp_entries[i].text, entry.text, entry.index)
            if candidate is None:
                continue
            result = _try_short_clip(
                candidate, segment_dir, i, entry.index, available[i], max_tempo, synthesize_text_segment,
            )
            if result is not None:
                sources[i], fitted[i] = result
                measured[i] = fitted[i].duration
                shortened.add(i)
                display_texts[i] = entry.shortened_display(candidate)
                available = plan.available_seconds(measured)

    if shortened:
        # Remove obsolete peaks and ramps. Re-render changed lines from their
        # uncompressed WAVs, never by stretching already compressed audio.
        revised = plan_narration(starts_ms, ends_ms, [s.duration for s in sources], video_end_ms, max_tempo)
        for i in range(len(entries)):
            if i in shortened:
                if revised.tempos[i] == fitted[i].tempo:
                    continue
                try:
                    replacement = render(i, revised)
                except PipelineStepError as exc:
                    log_pipeline(
                        f"WARN  tts_replan subtitle={entries[i].index}, keeping measured short clip: {exc}"
                    )
                    continue
                if replacement.duration <= revised.slots_ms[i] / 1000:
                    fitted[i] = replacement
            elif revised.tempos[i] != plan.tempos[i] or revised.slots_ms[i] != plan.slots_ms[i]:
                fitted[i] = render(i, revised)
        plan = revised
        measured = [clip.duration for clip in fitted]

    return plan.place(starts_ms, measured), fitted


def _log_narration_timing(
    mode: str, entries: list[SRTEntry], starts_ms: list[int], original_durations: list[float],
    actual: list[int], measured: list[float], tempos: list[float], display_texts: list[str],
    audio_duration: float,
) -> None:
    shifts = [a - s for a, s in zip(actual, starts_ms)]
    shortened = [text != entry.text for text, entry in zip(display_texts, entries)]
    for i, entry in enumerate(entries):
        log_pipeline(
            f"INFO  tts_segment subtitle={entry.index}, original_start={starts_ms[i] / 1000:.3f}s, "
            f"original_end={entry.end_seconds:.3f}s, raw={original_durations[i]:.6f}s, "
            f"actual_start={actual[i] / 1000:.3f}s, duration={measured[i]:.6f}s, "
            f"tempo={tempos[i]:.6f}, shortened={int(shortened[i])}"
        )
    jumps = [abs(a - b) for a, b in zip(tempos, tempos[1:])]
    gaps = [max(0, (b - a) / 1000 - d) for a, b, d in zip(actual, actual[1:], measured)]
    recoveries = sum(a > 0 and b == 0 for a, b in zip(shifts, shifts[1:]))
    log_pipeline(
        f"INFO  tts_timing mode={mode}, compressed={sum(t > 1 for t in tempos)}, "
        f"max_tempo={max(tempos):.6f}, max_shift={max(shifts) / 1000:.3f}s, "
        f"audio_duration={audio_duration:.3f}s, shortened={sum(shortened)}, "
        f"shift_recoveries={recoveries}, max_lead={-min(shifts) / 1000:.3f}s, "
        f"max_jump={max(jumps, default=0):.6f}, mean_jump={sum(jumps) / max(1, len(jumps)):.6f}, "
        f"gaps={sum(gaps):.3f}s"
    )


def generate_tts_mp3_from_segments(
    en_srt: Path,
    input_video: Path,
    en_mp3: Path,
    tts_workers: int,
    tts_timing_mode: str,
    subs_sync_mode: str,
    aligned_srt_output: Path | None,
    synthesize_text_segment,
    tts_volume: str = "+0%",
    jp_reference_srt: Path | None = None,
    shorten_narration=None,
    tts_max_tempo: float = DEFAULT_TTS_MAX_TEMPO,
    prefetch_narration=None,
) -> None:
    validate_max_tempo(tts_max_tempo)
    gain = volume_gain(tts_volume)
    ensure_display_output = shorten_narration is not None
    raw_entries = extract_srt_entries(en_srt.read_text(encoding="utf-8"), for_tts=True)
    entries = [entry for entry in raw_entries if entry.text.strip()]
    video_duration = get_media_duration_seconds(input_video)
    start_times_ms = build_tts_start_times(entries, tts_timing_mode)
    no_overlap = tts_timing_mode != "strict"
    if tts_timing_mode == "smooth":
        subs_sync_mode = "tts-aligned"
    if no_overlap:
        build_tts_time_slots(entries, start_times_ms, video_duration)

    if not entries:
        generate_silence_mp3(en_mp3, video_duration)
        if no_overlap and aligned_srt_output is not None:
            if subs_sync_mode == "tts-aligned" or ensure_display_output:
                aligned_srt_output.write_text(en_srt.read_text(encoding="utf-8"), encoding="utf-8")
            else:
                aligned_srt_output.unlink(missing_ok=True)
        return

    if len(entries) != len(raw_entries):
        print(f"[音声合成] 空字幕行を除外: {len(raw_entries) - len(entries)}")

    segment_dir = en_mp3.parent / ".tts_segments"
    if segment_dir.exists():
        shutil.rmtree(segment_dir)
    segment_dir.mkdir(parents=True, exist_ok=True)

    resolved_tts_workers = resolve_tts_workers(tts_workers)

    try:
        unique_texts: list[str] = []
        segment_path_by_text: dict[str, Path] = {}
        segment_text_file_by_text: dict[str, Path] = {}
        for entry in entries:
            text_key = entry.text.strip()
            if text_key not in segment_path_by_text:
                segment_path = segment_dir / f"segment_unique_{len(unique_texts) + 1:05d}.wav"
                text_file = segment_dir / f"segment_unique_{len(unique_texts) + 1:05d}.txt"
                segment_path_by_text[text_key] = segment_path
                text_file.write_text(text_key + "\n", encoding="utf-8")
                segment_text_file_by_text[text_key] = text_file
                unique_texts.append(text_key)

        print(
            "[音声合成] "
            f"subtitles={len(entries)}, unique_lines={len(unique_texts)}, tts_workers={resolved_tts_workers}"
        )

        if resolved_tts_workers == 1:
            for i, text_value in enumerate(unique_texts, start=1):
                synthesize_text_segment(
                    text_value,
                    segment_path_by_text[text_value],
                    segment_text_file_by_text[text_value],
                )
                if i < len(unique_texts):
                    sleep(0.15)
        else:
            with ThreadPoolExecutor(max_workers=resolved_tts_workers) as executor:
                futures = [
                    executor.submit(
                        synthesize_text_segment,
                        text_value,
                        segment_path_by_text[text_value],
                        segment_text_file_by_text[text_value],
                    )
                    for text_value in unique_texts
                ]
                for future in as_completed(futures):
                    future.result()

        segment_duration_by_text: dict[str, float] = {}
        probe_workers = max(1, min(8, resolved_tts_workers * 2, len(unique_texts)))
        if probe_workers == 1:
            for text_key in unique_texts:
                segment_duration_by_text[text_key] = get_media_duration_seconds(segment_path_by_text[text_key])
        else:
            with ThreadPoolExecutor(max_workers=probe_workers) as executor:
                future_by_text = {
                    executor.submit(get_media_duration_seconds, segment_path_by_text[text_key]): text_key
                    for text_key in unique_texts
                }
                for future in as_completed(future_by_text):
                    text_key = future_by_text[future]
                    segment_duration_by_text[text_key] = future.result()

        segment_paths = [segment_path_by_text[entry.text.strip()] for entry in entries]
        segment_durations = [segment_duration_by_text[entry.text.strip()] for entry in entries]
        original_durations = segment_durations.copy()
        tempos = [1.0] * len(entries)
        scheduled_start_times_ms = list(start_times_ms)
        display_texts = [entry.text for entry in entries]
        jp_entries = extract_srt_entries(jp_reference_srt.read_text(encoding="utf-8")) if (
            no_overlap and shorten_narration is not None and jp_reference_srt is not None
        ) else []
        references_match = (
            len(jp_entries) == len(entries)
            and len({entry.index for entry in entries}) == len(entries)
            and all(
                jp.index == en.index and jp.start_seconds == en.start_seconds
                and jp.end_seconds == en.end_seconds
                for jp, en in zip(jp_entries, entries)
            )
        )
        if shorten_narration is not None and not references_match:
            log_pipeline("WARN  tts_shortening disabled reason=subtitle_alignment_mismatch")
            shorten_narration = None
        if no_overlap:
            for entry, duration in zip(entries, segment_durations):
                if not math.isfinite(duration) or duration <= 0:
                    raise PipelineStepError(
                        "generate_en_mp3", f"字幕 #{entry.index}: 音声の長さが不正です: {duration}"
                    )
        if tts_timing_mode == "smooth":
            scheduled_start_times_ms, fitted = _smooth_narration(
                entries, start_times_ms, math.floor(video_duration * 1000),
                [_SpeechClip(path, d) for path, d in zip(segment_paths, segment_durations)],
                segment_dir, tts_max_tempo, jp_entries, display_texts,
                synthesize_text_segment, shorten_narration, prefetch_narration,
            )
            segment_paths = [clip.path for clip in fitted]
            segment_durations = [clip.duration for clip in fitted]
            tempos = [clip.tempo for clip in fitted]
        elif no_overlap:
            previous_end = 0.0
            previous_shift_ms = 0
            for index, (entry, duration) in enumerate(zip(entries, segment_durations)):
                original_start = start_times_ms[index]
                actual_start = max(original_start, math.ceil(previous_end * 1000.0))
                scheduled_start_times_ms[index] = actual_start
                shift_ms = actual_start - original_start
                if previous_shift_ms > 0 and shift_ms == 0:
                    log_pipeline(
                        f"INFO  tts_shift_recovered subtitle={entry.index}, "
                        f"start={original_start / 1000:.3f}s, previous_shift={previous_shift_ms / 1000:.3f}s"
                    )
                previous_shift_ms = shift_ms
                if actual_start > original_start:
                    log_pipeline(
                        f"INFO  tts_shift subtitle={entry.index}, "
                        f"original_start={original_start / 1000:.3f}s, "
                        f"actual_start={actual_start / 1000:.3f}s"
                    )
                next_original_start = (
                    start_times_ms[index + 1]
                    if index + 1 < len(start_times_ms)
                    else math.floor(video_duration * 1000.0)
                )
                available = max(0.0, (next_original_start - actual_start) / 1000.0)
                has_remaining_slot = available > 0
                if available <= 0:
                    available = max(0.0, (next_original_start - original_start) / 1000.0)
                if duration <= available:
                    previous_end = actual_start / 1000.0 + duration
                    continue
                if available <= 0:
                    previous_end = actual_start / 1000.0 + duration
                    continue
                fitted_path = segment_dir / f"segment_fitted_{index + 1:05d}.wav"
                fitted_duration, tempo = fit_tts_segment(
                    segment_paths[index], fitted_path, duration, available, entry.index, tts_max_tempo,
                )
                if (
                    has_remaining_slot and shorten_narration is not None
                    and needs_narration_shortening(fitted_duration, available)
                ):
                    log_pipeline(
                        f"INFO  tts_shortening_attempt subtitle={entry.index}, "
                        f"reason=overrun, slot={available:.6f}s, original_fitted={fitted_duration:.6f}s"
                    )
                    if prefetch_narration is not None:
                        future = [(entry.index, jp_entries[index].text, entry.text)]
                        for next_index in range(index + 1, len(entries)):
                            next_end = (
                                start_times_ms[next_index + 1] if next_index + 1 < len(entries)
                                else math.floor(video_duration * 1000.0)
                            )
                            slot = (next_end - start_times_ms[next_index]) / 1000.0
                            estimated_duration = segment_durations[next_index] / (tts_max_tempo * 0.95)
                            if needs_narration_shortening(estimated_duration, slot):
                                future.append((
                                    entries[next_index].index, jp_entries[next_index].text,
                                    entries[next_index].text,
                                ))
                        prefetch_narration(future)
                    candidate = shorten_narration(jp_entries[index].text, entry.text, entry.index)
                    if candidate is not None:
                        result = _try_short_clip(
                            candidate, segment_dir, index, entry.index, available, tts_max_tempo,
                            synthesize_text_segment,
                        )
                        if result is not None:
                            _, clip = result
                            fitted_path, fitted_duration, tempo = clip.path, clip.duration, clip.tempo
                            display_texts[index] = entry.shortened_display(candidate)
                segment_paths[index] = fitted_path
                segment_durations[index] = fitted_duration
                tempos[index] = tempo
                previous_end = actual_start / 1000.0 + fitted_duration

        audio_duration = video_duration
        if no_overlap:
            audio_duration = max(video_duration, scheduled_start_times_ms[-1] / 1000 + segment_durations[-1])
            _log_narration_timing(
                tts_timing_mode, entries, start_times_ms, original_durations, scheduled_start_times_ms,
                segment_durations, tempos, display_texts, audio_duration,
            )

        aligned_srt_text = None
        timing_changed = scheduled_start_times_ms != start_times_ms or audio_duration > video_duration
        if no_overlap and aligned_srt_output is not None and (
            subs_sync_mode == "tts-aligned" or timing_changed or ensure_display_output
        ):
            use_original_times = subs_sync_mode == "original" and not timing_changed
            aligned_srt_text = build_aligned_srt_text(
                en_srt.read_text(encoding="utf-8"),
                entries,
                scheduled_start_times_ms,
                segment_durations,
                display_texts=display_texts,
                preserve_timecodes=use_original_times,
            )
        segment_files = list(zip(scheduled_start_times_ms, segment_paths))

        layers: list[Path] = []
        for batch_index, offset in enumerate(range(0, len(segment_files), TTS_MIX_BATCH_SIZE)):
            batch = segment_files[offset : offset + TTS_MIX_BATCH_SIZE]
            layer_path = segment_dir / f"mix_layer_0_{batch_index:05d}.flac"
            _run_tts_mix_layer(
                [path for _, path in batch],
                layer_path,
                audio_duration,
                start_times_ms=[start_ms for start_ms, _ in batch],
                include_silence=True,
            )
            layers.append(layer_path)

        level = 1
        while len(layers) > TTS_MIX_BATCH_SIZE:
            next_layers: list[Path] = []
            for batch_index, offset in enumerate(range(0, len(layers), TTS_MIX_BATCH_SIZE)):
                batch = layers[offset : offset + TTS_MIX_BATCH_SIZE]
                layer_path = segment_dir / f"mix_layer_{level}_{batch_index:05d}.flac"
                _run_tts_mix_layer(batch, layer_path, audio_duration)
                next_layers.append(layer_path)
            layers = next_layers
            level += 1

        generated_mp3 = segment_dir / "en.mp3"
        _run_tts_mix_layer(layers, generated_mp3, audio_duration, volume=gain, codec="mp3")
        generated_mp3.replace(en_mp3)
        if aligned_srt_text is not None and aligned_srt_output is not None:
            aligned_srt_output.write_text(aligned_srt_text, encoding="utf-8")
            log_pipeline(f"INFO  aligned_subtitles written path={aligned_srt_output.name}")
        elif no_overlap and aligned_srt_output is not None:
            aligned_srt_output.unlink(missing_ok=True)
    finally:
        shutil.rmtree(segment_dir, ignore_errors=True)


def _run_tts_mix_layer(
    input_paths: list[Path],
    output_path: Path,
    duration: float,
    start_times_ms: list[int] | None = None,
    include_silence: bool = False,
    volume: float = 1.0,
    codec: str = "flac",
) -> None:
    command = ["ffmpeg", "-y"]
    if include_silence:
        command.extend(["-f", "lavfi", "-t", f"{duration:.3f}", "-i", "anullsrc=r=24000:cl=mono"])
    command.extend(["-i", str(input_paths[0])])
    for input_path in input_paths[1:]:
        command.extend(["-i", str(input_path)])

    filter_parts: list[str] = []
    mixed_labels: list[str] = []
    first_input_index = 0
    if include_silence:
        mixed_labels.append("[0:a]")
        first_input_index = 1
    for index, input_path in enumerate(input_paths, start=first_input_index):
        label = f"d{index}"
        audio_filter = f"[{index}:a]aresample=24000"
        if start_times_ms is not None:
            start_ms = start_times_ms[index - first_input_index]
            audio_filter += f",adelay={start_ms}|{start_ms}"
        filter_parts.append(f"{audio_filter}[{label}]")
        mixed_labels.append(f"[{label}]")

    filter_parts.append(
        f"{''.join(mixed_labels)}amix=inputs={len(mixed_labels)}:duration=longest:"
        f"dropout_transition=0:normalize=0,volume={volume:.6f}[mix]"
    )
    command.extend(
        [
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[mix]",
            "-t",
            f"{duration:.3f}",
            "-c:a",
            codec,
        ]
    )
    if codec == "mp3":
        command.extend(["-b:a", "128k"])
    command.append(str(output_path))
    run_command(command, "generate_en_mp3")


def log_ffmpeg_warning_summary(counts: Counter[str], step_name: str) -> None:
    if counts:
        summary = ", ".join(f"{name}={count}" for name, count in sorted(counts.items()))
        log_pipeline(f"WARN  ffmpeg_warning_summary step={step_name}, {summary}")


def ffmpeg_known_warning(line: str) -> str | None:
    if (
        re.fullmatch(r"Guessed Channel Layout for Input Stream #\d+[:.]\d+ : mono", line)
        or re.fullmatch(r"\[in#\d+/[a-zA-Z0-9_,]+ @ 0x[0-9a-fA-F]+\] Guessed Channel Layout: mono", line)
        or re.fullmatch(r"\[aist#\d+:\d+/pcm_s16le @ 0x[0-9a-fA-F]+\] Guessed Channel Layout: mono", line)
    ):
        return "guessed_mono_layout"
    if re.fullmatch(
        r"\[flac @ 0x[0-9a-fA-F]+\] encoding as 24 bits-per-sample"
        r"(?:, more is considered experimental\. Add -strict experimental if you want to encode more than 24 bits-per-sample)?",
        line,
    ):
        return "flac_24bit"
    return None


def run_command(command: list[str], step_name: str) -> None:
    is_ffmpeg = Path(command[0]).name.lower() in {"ffmpeg", "ffmpeg.exe"}
    if is_ffmpeg:
        command = [command[0], "-hide_banner", "-loglevel", "warning", "-nostats", *command[1:]]
    try:
        if not is_ffmpeg:
            subprocess.run(command, check=True)
            return
        local_counts: Counter[str] = Counter()
        with subprocess.Popen(command, stderr=subprocess.PIPE, text=True, errors="replace") as process:
            assert process.stderr is not None
            for line in process.stderr:
                warning = ffmpeg_known_warning(line.rstrip("\r\n"))
                if warning:
                    local_counts[warning] += 1
                else:
                    print(line, end="", file=sys.stderr, flush=True)
            returncode = process.wait()
        with _FFMPEG_WARNING_LOCK:
            counts = _FFMPEG_WARNING_COUNTS
            if counts is not None:
                counts.update(local_counts)
        if counts is None:
            log_ffmpeg_warning_summary(local_counts, step_name)
        if returncode:
            raise subprocess.CalledProcessError(returncode, command)
    except subprocess.CalledProcessError as exc:
        raise PipelineStepError(step_name, f"{step_name} failed (exit code {exc.returncode})") from exc


def run_command_with_output(command: list[str], step_name: str) -> str:
    try:
        result = subprocess.run(command, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        if exc.stderr:
            log_pipeline(f"ERROR {step_name}: {exc.stderr.strip()}")
        raise PipelineStepError(step_name, f"{step_name} failed (exit code {exc.returncode})") from exc
    return result.stdout.strip()


def sanitize_whisper_initial_prompt(prompt: str) -> str | None:
    terms: list[str] = []
    seen_terms: set[str] = set()
    keep_section_terms = False
    in_user_defined_section = False

    for raw_line in prompt.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("【") and line.endswith("】"):
            in_user_defined_section = line == "【ユーザー定義欄（蓄積）】"
            keep_section_terms = "短い例文" not in line
            continue
        if not keep_section_terms:
            continue

        normalized = line.replace("，", "、").replace(",", "、")
        if normalized.count("、") < 3 and not in_user_defined_section:
            continue

        for raw_term in normalized.split("、"):
            term = raw_term.strip(" 　,，、。")
            if not term or len(term) > 40:
                continue
            if term in seen_terms:
                continue
            seen_terms.add(term)
            terms.append(term)

    if not terms:
        return None

    safe_terms: list[str] = []
    current_length = 0
    for term in terms:
        added_length = len(term) if not safe_terms else len(term) + 1
        if current_length + added_length > WHISPER_INITIAL_PROMPT_MAX_CHARS:
            break
        safe_terms.append(term)
        current_length += added_length

    if not safe_terms:
        return None
    return "、".join(safe_terms)


def load_whisper_initial_prompt(prompt_file: Path | None) -> str | None:
    prompt_path = prompt_file if prompt_file is not None else DEFAULT_WHISPER_PROMPT_PATH
    if not prompt_path.exists():
        return None

    prompt = prompt_path.read_text(encoding="utf-8").strip()
    if not prompt:
        return None
    return sanitize_whisper_initial_prompt(prompt)


def skip_if_exists(output_path: Path, force: bool, message: str) -> bool:
    if output_path.exists() and not force:
        print(f"[skip] {message}: {output_path}")
        return True
    return False


def extract_audio(input_video: Path, audio_wav: Path, lowpass_cutoff_hz: float, force: bool) -> None:
    if skip_if_exists(audio_wav, force, "audio already exists"):
        return
    print(f"[音声抽出] {audio_wav}")
    filter_parts = [
        "loudnorm=I=-16",
        "highpass=f=100:poles=2",
    ]
    if lowpass_cutoff_hz > 0:
        filter_parts.append(f"lowpass=f={lowpass_cutoff_hz:g}:poles=2")
    filter_parts.append("acompressor=threshold=0.1:ratio=4:attack=0.01:release=0.1")
    audio_filters = ",".join(filter_parts)
    run_command(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(input_video),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-af",
            audio_filters,
            "-c:a",
            "pcm_s16le",
            str(audio_wav),
        ],
        "extract_audio",
    )


def get_transcription_settings(config: PipelineConfig) -> TranscriptionSettings:
    if config.transcription_preset not in TRANSCRIPTION_PRESETS:
        raise PipelineStepError(
            "transcribe_audio",
            f"Unknown transcription preset: {config.transcription_preset}",
        )

    preset = TRANSCRIPTION_PRESETS[config.transcription_preset]
    if config.model_size:
        return TranscriptionSettings(
            model_size=config.model_size,
            compute_type=preset.compute_type,
            beam_size=preset.beam_size,
            best_of=preset.best_of,
            condition_on_previous_text=preset.condition_on_previous_text,
            temperature=preset.temperature,
        )
    return preset


def transcribe_audio(audio_wav: Path, jp_srt: Path, config: PipelineConfig) -> None:
    if skip_if_exists(jp_srt, config.force, "jp subtitle already exists"):
        return

    settings = get_transcription_settings(config)
    print(f"[文字起こし] {jp_srt}")
    print(
        "[文字起こし] "
        f"preset={config.transcription_preset}, model={settings.model_size}, "
        f"beam={settings.beam_size}, best_of={settings.best_of}"
    )
    from faster_whisper import WhisperModel

    transcription_workers = resolve_transcription_workers(config)
    transcription_cpu_threads = resolve_transcription_cpu_threads(config)
    subtitle_segments: list[tuple[float, float, str]] = []
    duration_seconds = get_media_duration_seconds(audio_wav)
    initial_prompt = load_whisper_initial_prompt(config.whisper_prompt_file)

    device, compute_type = resolve_transcription_runtime(settings, config)
    try:
        model = WhisperModel(
            settings.model_size,
            device=device,
            compute_type=compute_type,
            cpu_threads=transcription_cpu_threads,
            num_workers=transcription_workers,
        )
    except Exception as exc:
        if device == "cpu":
            raise
        print(f"[文字起こし] WARN device={device} を初期化できないため cpu にフォールバックします: {exc}")
        device = "cpu"
        compute_type = settings.compute_type
        model = WhisperModel(
            settings.model_size,
            device=device,
            compute_type=compute_type,
            cpu_threads=transcription_cpu_threads,
            num_workers=transcription_workers,
        )

    print(
        "[文字起こし] "
        f"workers={transcription_workers}, cpu_threads={transcription_cpu_threads}"
    )
    print(f"[文字起こし] device={device}, compute_type={compute_type}")
    print(f"[文字起こし] initial_prompt={'on' if initial_prompt else 'off'}")
    if device == "cpu" and config.transcription_preset == "high-accuracy" and duration_seconds >= 1800:
        print(
            "[文字起こし] WARN 長尺 + high-accuracy + CPU のため非常に時間がかかる可能性があります。"
            " 速度重視なら --transcription-preset balanced か fast を検討してください"
        )

    if config.chunk_seconds > 0 and duration_seconds > config.chunk_seconds:
        print(
            "[文字起こし] 長尺音声を自動分割します: "
            f"duration={duration_seconds:.1f}s, chunk={config.chunk_seconds:.1f}s, "
            f"overlap={config.chunk_overlap_seconds:.1f}s"
        )
        subtitle_segments = transcribe_audio_in_chunks(
            audio_wav,
            model,
            settings,
            duration_seconds,
            config,
            initial_prompt,
        )
    else:
        subtitle_segments = transcribe_audio_segments(
            model=model,
            audio_path=audio_wav,
            settings=settings,
            offset_seconds=0.0,
            initial_prompt=initial_prompt,
        )

    subtitle_segments = collapse_repeated_subtitle_segments(subtitle_segments)

    subtitle_blocks: list[str] = []
    for start_seconds, end_seconds, text in subtitle_segments:
        if not text:
            continue
        subtitle_blocks.append(
            "\n".join(
                [
                    str(len(subtitle_blocks) + 1),
                    f"{format_timestamp(start_seconds)} --> {format_timestamp(end_seconds)}",
                    text,
                ]
            )
        )

    jp_srt.write_text("\n\n".join(subtitle_blocks) + ("\n" if subtitle_blocks else ""), encoding="utf-8")


def collapse_repeated_subtitle_segments(
    segments: list[tuple[float, float, str]],
    max_gap_seconds: float = 1.0,
) -> list[tuple[float, float, str]]:
    if not segments:
        return []

    collapsed: list[tuple[float, float, str]] = []
    current_start, current_end, current_text = segments[0]

    for start_seconds, end_seconds, text in segments[1:]:
        if text == current_text and start_seconds - current_end <= max_gap_seconds:
            current_end = max(current_end, end_seconds)
            continue

        collapsed.append((current_start, current_end, current_text))
        current_start, current_end, current_text = start_seconds, end_seconds, text

    collapsed.append((current_start, current_end, current_text))

    if len(collapsed) != len(segments):
        print(f"[文字起こし] 連続重複字幕を圧縮: {len(segments)} -> {len(collapsed)}")

    return collapsed


def transcribe_audio_segments(
    model,
    audio_path: Path,
    settings: TranscriptionSettings,
    offset_seconds: float,
    initial_prompt: str | None,
) -> list[tuple[float, float, str]]:
    segments, _info = model.transcribe(
        str(audio_path),
        language="ja",
        beam_size=settings.beam_size,
        best_of=settings.best_of,
        condition_on_previous_text=settings.condition_on_previous_text,
        temperature=settings.temperature,
        vad_filter=True,
        initial_prompt=initial_prompt,
    )

    results: list[tuple[float, float, str]] = []
    for segment in segments:
        text = segment.text.strip()
        if not text:
            continue
        results.append((segment.start + offset_seconds, segment.end + offset_seconds, text))
    return results


def resolve_transcription_workers(config: PipelineConfig) -> int:
    if config.transcription_workers > 0:
        return config.transcription_workers

    cpu_count = os.cpu_count() or 1
    if cpu_count >= 16:
        return 4
    if cpu_count >= 10:
        return 3
    if cpu_count >= 6:
        return 2
    return 1


def resolve_transcription_cpu_threads(config: PipelineConfig) -> int:
    if config.transcription_cpu_threads > 0:
        return config.transcription_cpu_threads
    cpu_count = os.cpu_count() or 1
    workers = resolve_transcription_workers(config)
    return max(1, cpu_count // workers)


def resolve_transcription_max_pending_chunks(config: PipelineConfig) -> int:
    workers = resolve_transcription_workers(config)
    if config.transcription_max_pending_chunks > 0:
        return max(workers, config.transcription_max_pending_chunks)
    return max(workers, workers * 2)


def resolve_transcription_runtime(
    settings: TranscriptionSettings,
    config: PipelineConfig,
) -> tuple[str, str]:
    device = config.transcription_device.strip().lower() if config.transcription_device else "cpu"
    if device not in {"cpu", "cuda", "auto"}:
        raise PipelineStepError(
            "transcribe_audio",
            f"Unknown transcription device: {config.transcription_device}",
        )

    if config.transcription_compute_type:
        return device, config.transcription_compute_type

    # non-CPU devices are typically faster with float16 than float32.
    if device in {"cuda", "auto"} and settings.compute_type == "float32":
        return device, "float16"
    return device, settings.compute_type


def resolve_tts_workers(tts_workers: int) -> int:
    if tts_workers > 0:
        return tts_workers

    cpu_count = os.cpu_count() or 1
    # Keep automatic parallelism conservative for memory use and cloud quotas.
    if cpu_count >= 16:
        return 3
    if cpu_count >= 8:
        return 2
    return 1


def build_tts_start_times(
    entries: list[SRTEntry],
    tts_timing_mode: str,
) -> list[int]:
    if tts_timing_mode not in TTS_TIMING_MODES:
        raise PipelineStepError("generate_en_mp3", f"Unknown tts timing mode: {tts_timing_mode}")

    start_times_ms: list[int] = []
    for entry in entries:
        if not math.isfinite(entry.start_seconds) or entry.start_seconds < 0:
            raise PipelineStepError("generate_en_mp3", f"字幕 #{entry.index}: 開始時刻が不正です。")
        start_times_ms.append(int(round(entry.start_seconds * 1000.0)))
    return start_times_ms


def build_tts_time_slots(
    entries: list[SRTEntry], start_times_ms: list[int], video_duration: float,
) -> list[float]:
    if not math.isfinite(video_duration) or video_duration <= 0:
        raise PipelineStepError("generate_en_mp3", "動画の長さが不正です。")
    video_end_ms = math.floor(video_duration * 1000.0)
    slots: list[float] = []
    for index, (entry, start_ms) in enumerate(zip(entries, start_times_ms)):
        end_ms = (
            min(start_times_ms[index + 1], video_end_ms)
            if index + 1 < len(start_times_ms)
            else video_end_ms
        )
        if end_ms <= start_ms:
            raise PipelineStepError(
                "generate_en_mp3",
                f"字幕 #{entry.index}: 音声の時間枠を確保できません "
                f"({start_ms / 1000:.3f}s → {end_ms / 1000:.3f}s)。"
                "開始時刻の重複・逆順・動画の範囲外を確認してください。",
            )
        slots.append((end_ms - start_ms) / 1000.0)
    return slots


def fit_tts_segment(
    source: Path, target: Path, duration: float, available: float, subtitle_index: int,
    max_tempo: float = DEFAULT_TTS_MAX_TEMPO, *,
    minimum_tempo: float = 1.0, maximum_tempo: float | None = None,
) -> tuple[float, float]:
    validate_max_tempo(max_tempo)
    effective_max_tempo = max_tempo if maximum_tempo is None else min(max_tempo, maximum_tempo)
    effective_max_tempo = max(1.0, effective_max_tempo)
    if not math.isfinite(available) or available <= 0:
        raise PipelineStepError(
            "generate_en_mp3", f"字幕 #{subtitle_index}: 音声の時間枠が不正です: {available}"
        )
    required_tempo = duration / available
    detail = (
        f"字幕 #{subtitle_index}: 音声長={duration:.3f}s、時間枠={available:.3f}s、"
        f"必要倍率={required_tempo:.6f}、上限={max_tempo:.1f}倍。"
    )
    if max_tempo == 1.0:
        shutil.copyfile(source, target)
        log_pipeline(
            f"INFO  tts_shift_required subtitle={subtitle_index}, "
            f"duration={duration:.6f}s, slot={available:.6f}s, "
            f"required_tempo={required_tempo:.6f}, tempo=1.000000"
        )
        return duration, 1.0
    tempo = min(max(required_tempo, minimum_tempo), effective_max_tempo)
    minimum_step = 0.001
    while True:
        try:
            run_command(
                [
                    "ffmpeg", "-y", "-i", str(source), "-vn",
                    "-af", build_atempo_filter(tempo), "-ar", "24000", "-ac", "1",
                    "-c:a", "pcm_s16le", str(target),
                ],
                "generate_en_mp3",
            )
            fitted_duration = get_media_duration_seconds(target)
        except PipelineStepError as exc:
            raise PipelineStepError(
                "generate_en_mp3", detail + " 局所圧縮または音声長の確認に失敗しました。",
            ) from exc
        if not math.isfinite(fitted_duration) or fitted_duration <= 0:
            raise PipelineStepError("generate_en_mp3", detail + " 圧縮後の音声長が不正です。")
        if fitted_duration <= available:
            log_pipeline(
                f"INFO  tts_compressed subtitle={subtitle_index}, tempo={tempo:.6f}, "
                f"duration={duration:.6f}s -> {fitted_duration:.6f}s, slot={available:.6f}s"
            )
            return fitted_duration, tempo
        if tempo >= effective_max_tempo:
            log_pipeline(
                f"INFO  tts_shift_required subtitle={subtitle_index}, "
                f"duration={fitted_duration:.6f}s, slot={available:.6f}s, "
                f"required_tempo={required_tempo:.6f}, tempo={tempo:.6f}"
            )
            return fitted_duration, tempo
        # atempo alignment can plateau or regress; grow the step until a fit or the cap is tested.
        tempo = min(effective_max_tempo, max(tempo * fitted_duration / available, tempo + minimum_step))
        minimum_step *= 2


def build_atempo_filter(tempo: float) -> str:
    factors: list[float] = []
    remaining = tempo
    while remaining > 2.0:
        factors.append(2.0)
        remaining /= 2.0
    factors.append(remaining)
    return ",".join(f"atempo={factor:.12f}" for factor in factors)


def narration_numbers(text: str) -> Counter[str]:
    normalized = unicodedata.normalize("NFKC", text).replace("−", "-")
    return Counter(
        match.group().replace(",", "").lstrip("+")
        for match in re.finditer(r"[+-]?\d+(?:,\d{3})*(?:\.\d+)?", normalized)
    )


def valid_short_narration(candidate: str, japanese: str, english: str) -> str | None:
    if (
        len(candidate) >= len(english)
        or any(ord(char) < 32 or ord(char) == 127 for char in candidate)
        or any(char in candidate for char in "()（）<>")
        or "-->" in candidate
    ):
        return "invalid_text"
    source_numbers = narration_numbers(english) | narration_numbers(japanese)
    if narration_numbers(candidate) - source_numbers:
        return "number_mismatch"
    return None


class GeminiNarrationShortener:
    def __init__(self, api_key: str, model: str):
        self.api_key = api_key
        self.model = model
        self.disabled = False
        self.results: dict[int, str | None] = {}
        self.last_request: float | None = None

    def prefetch(self, candidates: list[tuple[int, str, str]]) -> None:
        if not candidates or candidates[0][0] in self.results:
            return
        if self.disabled:
            return
        batch: list[tuple[int, str, str]] = []
        size = 0
        for item in candidates:
            if item[0] in self.results:
                continue
            item_size = len(item[1]) + len(item[2])
            if item_size > 16000:
                self.results[item[0]] = None
                log_pipeline(f"WARN  tts_shortening_rejected subtitle={item[0]}, reason=input_too_long")
                continue
            if batch and (len(batch) >= 20 or size + item_size > 16000):
                break
            batch.append(item)
            size += item_size
        if not batch:
            return
        payload = [{"id": index, "japanese": japanese, "english": english}
                   for index, japanese, english in batch]
        for index, _, _ in batch:
            self.results[index] = None
        self._request_batch(batch, payload)

    def _request_batch(self, batch: list[tuple[int, str, str]], payload: list[dict]) -> None:
        import requests

        for attempt in range(1, 4):
            if self.last_request is not None:
                delay = max(0.0, 12.0 - (perf_counter() - self.last_request))
                if delay > 0:
                    log_pipeline(f"INFO  tts_shortening_rate_wait seconds={delay:.1f}")
                    sleep(delay)
            response = None
            retry_delay = None
            try:
                self.last_request = perf_counter()
                log_pipeline(f"INFO  tts_shortening_batch size={len(batch)}, attempt={attempt}")
                response = request_short_narrations(payload, self.api_key, self.model)
                response.raise_for_status()
                if not 200 <= response.status_code < 300:
                    raise requests.HTTPError("Unexpected Gemini HTTP status", response=response)
                parsed = parse_short_narrations(response.json(), {item[0] for item in batch})
            except requests.RequestException as exc:
                error_response = exc.response if exc.response is not None else response
                status = error_response.status_code if error_response is not None else None
                retryable = status in GEMINI_RETRY_STATUSES if status is not None else isinstance(
                    exc, (requests.Timeout, requests.ConnectionError)
                )
                if gemini_zero_quota(error_response):
                    retryable = False
                if retryable and attempt < 3:
                    retry_after = error_response.headers.get("Retry-After") if error_response is not None else None
                    retry_delay = gemini_retry_delay_for_status(attempt, status, retry_after)
                    if retry_delay > 120:
                        retry_delay = None
                log_pipeline(
                    f"WARN  tts_shortening_batch_error status={status}, error={type(exc).__name__}, "
                    f"attempt={attempt}, retry_wait={retry_delay if retry_delay is not None else 'none'}"
                )
                if retry_delay is None:
                    self.disabled = True
                    log_pipeline("WARN  tts_shortening disabled reason=api_error")
                    return
            except (GeminiAlignmentError, ValueError):
                log_pipeline(f"WARN  tts_shortening_batch_rejected reason=invalid_response, size={len(batch)}")
                return
            else:
                valid_count = 0
                for index, japanese, english in batch:
                    candidate = parsed[index]
                    reason = valid_short_narration(candidate, japanese, english)
                    if reason is None:
                        self.results[index] = candidate
                        valid_count += 1
                    else:
                        log_pipeline(f"WARN  tts_shortening_rejected subtitle={index}, reason={reason}")
                log_pipeline(
                    f"INFO  tts_shortening_batch_result size={len(batch)}, valid={valid_count}"
                )
                return
            finally:
                if response is not None:
                    response.close()
            if retry_delay is not None:
                sleep(retry_delay)
                if retry_delay >= 12:
                    self.last_request = None

    def __call__(self, japanese: str, english: str, subtitle_index: int) -> str | None:
        if subtitle_index not in self.results:
            self.prefetch([(subtitle_index, japanese, english)])
        if subtitle_index not in self.results or self.results[subtitle_index] is None:
            log_pipeline(
                f"INFO  tts_shortening_rejected subtitle={subtitle_index}, "
                f"reason={'api_disabled' if self.disabled else 'no_valid_candidate'}"
            )
            return None
        return self.results[subtitle_index]


def build_aligned_srt_text(
    source_srt_text: str,
    entries: list[SRTEntry],
    start_times_ms: list[int],
    segment_durations: list[float],
    *,
    display_texts: list[str] | None = None,
    preserve_timecodes: bool = False,
) -> str:
    if not (len(entries) == len(start_times_ms) == len(segment_durations)) or (
        display_texts is not None and len(display_texts) != len(entries)
    ):
        raise PipelineStepError(
            "generate_en_mp3",
            "aligned subtitle generation failed: entries/start_times/durations length mismatch",
        )

    rendered_blocks: list[str] = []
    entry_index = 0

    for block_lines in split_srt_blocks(source_srt_text):
        block = parse_srt_block(block_lines)
        text_key = " ".join(line.strip() for line in block.text_lines if line.strip())
        if not text_key:
            rendered_blocks.append(render_srt_block(block))
            continue

        if entry_index >= len(entries):
            raise PipelineStepError(
                "generate_en_mp3",
                "aligned subtitle generation failed: source srt blocks mismatch",
            )

        start_seconds = max(0.0, start_times_ms[entry_index] / 1000.0)
        end_seconds = start_seconds + segment_durations[entry_index]
        if entry_index + 1 < len(start_times_ms):
            next_start = start_times_ms[entry_index + 1] / 1000.0
            end_seconds = min(end_seconds, next_start)

        aligned_timecode = (
            block.timecode if preserve_timecodes
            else f"{format_timestamp(start_seconds)} --> {format_timestamp(end_seconds)}"
        )
        if display_texts is None or display_texts[entry_index] == entries[entry_index].text:
            text_lines = block.text_lines
        else:
            text_lines = display_texts[entry_index].splitlines()
        rendered_blocks.append(render_srt_block(SRTBlock(block.index, aligned_timecode, text_lines)))
        entry_index += 1

    if entry_index != len(entries):
        raise PipelineStepError(
            "generate_en_mp3",
            "aligned subtitle generation failed: not all entries were consumed",
        )

    return "\n\n".join(rendered_blocks) + ("\n" if rendered_blocks else "")


def iter_transcription_chunks(
    audio_wav: Path,
    duration_seconds: float,
    config: PipelineConfig,
    chunk_dir: Path,
) -> list[TranscriptionChunk]:
    overlap = max(0.0, config.chunk_overlap_seconds)
    chunk_seconds = config.chunk_seconds
    chunks: list[TranscriptionChunk] = []
    chunk_index = 0

    while True:
        core_start = chunk_index * chunk_seconds
        if core_start >= duration_seconds:
            break
        core_end = min(duration_seconds, (chunk_index + 1) * chunk_seconds)
        chunk_start = max(0.0, core_start - overlap)
        chunk_end = min(duration_seconds, core_end + overlap)
        chunk_duration = max(0.1, chunk_end - chunk_start)
        chunk_path = chunk_dir / f"chunk_{chunk_index:04d}.wav"
        chunks.append(
            TranscriptionChunk(
                index=chunk_index,
                core_start=core_start,
                core_end=core_end,
                chunk_start=chunk_start,
                chunk_end=chunk_end,
                chunk_duration=chunk_duration,
                chunk_path=chunk_path,
            )
        )
        chunk_index += 1

    return chunks


def extract_transcription_chunk(audio_wav: Path, chunk: TranscriptionChunk) -> None:
    run_command(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(audio_wav),
            "-ss",
            f"{chunk.chunk_start:.3f}",
            "-t",
            f"{chunk.chunk_duration:.3f}",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(chunk.chunk_path),
        ],
        "split_audio_for_transcription",
    )


def filter_chunk_segments(
    chunk_segments: list[tuple[float, float, str]],
    chunk: TranscriptionChunk,
    duration_seconds: float,
) -> list[tuple[float, float, str]]:
    filtered_segments: list[tuple[float, float, str]] = []
    for start_seconds, end_seconds, text in chunk_segments:
        if chunk.index == 0:
            in_core = start_seconds < chunk.core_end
        elif chunk.core_end >= duration_seconds:
            in_core = start_seconds >= chunk.core_start
        else:
            in_core = chunk.core_start <= start_seconds < chunk.core_end
        if in_core:
            filtered_segments.append((start_seconds, end_seconds, text))
    return filtered_segments


def transcribe_chunk(
    model,
    settings: TranscriptionSettings,
    chunk: TranscriptionChunk,
    duration_seconds: float,
    initial_prompt: str | None,
) -> list[tuple[float, float, str]]:
    chunk_segments = transcribe_audio_segments(
        model=model,
        audio_path=chunk.chunk_path,
        settings=settings,
        offset_seconds=chunk.chunk_start,
        initial_prompt=initial_prompt,
    )
    return filter_chunk_segments(chunk_segments, chunk, duration_seconds)


def collect_transcription_result(
    pending_futures: dict[Future, TranscriptionChunk],
    results_by_index: dict[int, list[tuple[float, float, str]]],
) -> None:
    done, _ = wait(set(pending_futures), return_when=FIRST_COMPLETED)
    for future in done:
        chunk = pending_futures.pop(future)
        try:
            results_by_index[chunk.index] = future.result()
        finally:
            chunk.chunk_path.unlink(missing_ok=True)
        print(
            "[文字起こし] "
            f"chunk {chunk.index + 1}: core={chunk.core_start:.1f}-{chunk.core_end:.1f}s "
            f"window={chunk.chunk_start:.1f}-{chunk.chunk_end:.1f}s"
        )


def transcribe_audio_in_chunks(
    audio_wav: Path,
    model,
    settings: TranscriptionSettings,
    duration_seconds: float,
    config: PipelineConfig,
    initial_prompt: str | None,
) -> list[tuple[float, float, str]]:
    chunk_dir = audio_wav.parent / ".asr_chunks"
    if chunk_dir.exists():
        shutil.rmtree(chunk_dir)
    chunk_dir.mkdir(parents=True, exist_ok=True)

    transcription_workers = resolve_transcription_workers(config)
    max_pending_chunks = resolve_transcription_max_pending_chunks(config)
    results_by_index: dict[int, list[tuple[float, float, str]]] = {}
    chunks = iter_transcription_chunks(audio_wav, duration_seconds, config, chunk_dir)

    try:
        print(
            "[文字起こし] "
            f"parallel_chunks={transcription_workers}, max_pending_chunks={max_pending_chunks}"
        )
        with ThreadPoolExecutor(max_workers=transcription_workers) as executor:
            pending_futures: dict[Future, TranscriptionChunk] = {}
            for chunk in chunks:
                extract_transcription_chunk(audio_wav, chunk)
                future = executor.submit(
                    transcribe_chunk,
                    model,
                    settings,
                    chunk,
                    duration_seconds,
                    initial_prompt,
                )
                pending_futures[future] = chunk
                while len(pending_futures) >= max_pending_chunks:
                    collect_transcription_result(pending_futures, results_by_index)

            while pending_futures:
                collect_transcription_result(pending_futures, results_by_index)

    finally:
        shutil.rmtree(chunk_dir, ignore_errors=True)

    merged_segments: list[tuple[float, float, str]] = []
    for chunk_index in sorted(results_by_index):
        merged_segments.extend(results_by_index[chunk_index])
    merged_segments.sort(key=lambda item: item[0])
    return merged_segments


def ensure_argos_ja_en() -> None:
    import argostranslate.package

    installed = argostranslate.package.get_installed_packages()
    if any(package.from_code == "ja" and package.to_code == "en" for package in installed):
        return

    print("[Argos] ja->en モデルをダウンロードしています")
    argostranslate.package.update_package_index()
    available_packages = argostranslate.package.get_available_packages()
    package = next(
        (candidate for candidate in available_packages if candidate.from_code == "ja" and candidate.to_code == "en"),
        None,
    )
    if package is None:
        raise RuntimeError("Could not find an Argos Translate ja->en package")

    download_path = package.download()
    argostranslate.package.install_from_path(download_path)


def get_gemini_api_key(config_value: str | None) -> str:
    if config_value:
        return config_value
    env_value = os.getenv("GEMINI_API_KEY")
    if env_value:
        return env_value
    raise RuntimeError(
        "Gemini を使うには --gemini-api-key か環境変数 GEMINI_API_KEY を設定してください"
    )


def iterate_exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    current: BaseException | None = exc
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        chain.append(current)
        if current.__cause__ is not None:
            current = current.__cause__
            continue
        current = current.__context__
    return chain


def build_exception_summary(
    exc: BaseException, *, response_text_limit: int = 400, secrets: tuple[str, ...] = (),
) -> str:
    lines: list[str] = []
    for index, item in enumerate(iterate_exception_chain(exc), start=1):
        item_type = item.__class__.__name__
        item_message = redact_secrets(item, secrets=secrets).strip()
        lines.append(f"[{index}] {item_type}: {item_message}")

        response = getattr(item, "response", None)
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int):
            lines.append(f"[{index}] status_code={status_code}")

        response_text = getattr(response, "text", None)
        if isinstance(response_text, str) and response_text.strip():
            normalized = " ".join(redact_secrets(response_text, secrets=secrets).split())
            if len(normalized) > response_text_limit:
                normalized = normalized[:response_text_limit] + "..."
            lines.append(f"[{index}] response_body={normalized}")

    return "\n".join(lines)


class GeminiRequestError(RuntimeError):
    def __init__(self, detail: str, *, status: int | None, retryable: bool):
        super().__init__(detail)
        self.status = status
        self.retryable = retryable


GEMINI_REQUEST_ATTEMPTS = 3
GEMINI_RETRY_STATUSES = {408, 429, 500, 502, 503, 504}
GEMINI_TRANSLATION_MAX_RETRY_DELAY = 120


def gemini_zero_quota(response) -> bool:
    if response is None or response.status_code != 429:
        return False
    try:
        error = response.json().get("error", {})
        for detail in error.get("details", []):
            if detail.get("@type", "").endswith("google.rpc.QuotaFailure"):
                for violation in detail.get("violations", []):
                    if str(violation.get("quotaValue")) == "0":
                        return True
        return bool(re.search(r"\blimit:\s*0(?:\D|$)", str(error.get("message", ""))))
    except (ValueError, TypeError, AttributeError):
        return False


def gemini_retry_delay(attempt: int, retry_after: str | None) -> float:
    delay = 1.5 * (2 ** (attempt - 1))
    if retry_after:
        try:
            seconds = int(retry_after)
        except ValueError:
            try:
                date = parsedate_to_datetime(retry_after)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                seconds = (date - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                return delay
        return max(delay, seconds)
    return delay


def gemini_retry_delay_for_status(
    attempt: int,
    status: int | None,
    retry_after: str | None,
) -> float:
    delay = gemini_retry_delay(attempt, retry_after)
    if status == 429:
        return max(delay, 60.0)
    if status in {500, 502, 503, 504}:
        return max(delay, 15.0 * 2 ** (attempt - 1))
    return delay


def get_gemini_fallback_models(primary_model: str) -> list[str]:
    raw = os.getenv("GEMINI_FALLBACK_MODELS", "").strip()
    if not raw:
        raw_models = GEMINI_FALLBACK_MODELS_DEFAULT
    else:
        raw_models = [part.strip() for part in raw.split(",")]

    models: list[str] = []
    seen: set[str] = {primary_model}
    for model in raw_models:
        if not model or model in seen:
            continue
        seen.add(model)
        models.append(model)
    return models


def normalize_gemini_model_name(name: str) -> str:
    return name[len("models/") :] if name.startswith("models/") else name


def fetch_available_gemini_models(gemini_api_key: str) -> set[str] | None:
    global _GEMINI_AVAILABLE_MODELS_CACHE
    if _GEMINI_AVAILABLE_MODELS_CACHE is not None:
        return _GEMINI_AVAILABLE_MODELS_CACHE

    if not read_bool_env("GEMINI_DISCOVER_MODELS", GEMINI_DISCOVER_MODELS_DEFAULT):
        return None

    try:
        import requests

        discovered: set[str] = set()
        page_token: str | None = None
        for _ in range(5):
            params: dict[str, str | int] = {"pageSize": 100}
            if page_token:
                params["pageToken"] = page_token

            response = requests.get(
                "https://generativelanguage.googleapis.com/v1beta/models",
                params=params,
                headers={"x-goog-api-key": gemini_api_key},
                auth=gemini_api_key_auth,
                allow_redirects=False,
                timeout=15,
            )
            response.raise_for_status()
            if not 200 <= response.status_code < 300:
                return None
            payload = response.json()

            for model in payload.get("models", []):
                methods = model.get("supportedGenerationMethods") or []
                if "generateContent" not in methods:
                    continue
                raw_name = str(model.get("name", "")).strip()
                if not raw_name:
                    continue
                normalized = normalize_gemini_model_name(raw_name)
                if not normalized.startswith("gemini"):
                    continue
                discovered.add(normalized)

            page_token = payload.get("nextPageToken")
            if not page_token:
                break

        if discovered:
            _GEMINI_AVAILABLE_MODELS_CACHE = discovered
        return discovered or None
    except Exception:
        return None


def gemini_model_rank(model_name: str) -> tuple[int, int, str]:
    name = model_name.lower()
    if "flash-lite" in name:
        tier = 0
    elif "flash" in name:
        tier = 1
    elif "pro" in name:
        tier = 2
    else:
        tier = 3

    m = re.search(r"gemini-(\d+)(?:\.(\d+))?", name)
    if m:
        major = int(m.group(1))
        minor = int(m.group(2) or "0")
    else:
        major = 0
        minor = 0

    # Higher version first.
    return (tier, -major * 1000 - minor, model_name)


def resolve_gemini_model_candidates(primary_model: str, gemini_api_key: str) -> list[str]:
    configured = [primary_model, *get_gemini_fallback_models(primary_model)]
    discovered = fetch_available_gemini_models(gemini_api_key)
    if not discovered:
        return configured

    resolved: list[str] = [primary_model]
    seen: set[str] = {primary_model}

    for model in configured[1:]:
        if model in seen or model not in discovered:
            continue
        seen.add(model)
        resolved.append(model)

    extras = sorted(
        (m for m in discovered if m not in seen
         and re.fullmatch(r"gemini-\d+(?:\.\d+)?-flash(?:-lite)?(?:-\d+)?", m)),
        key=gemini_model_rank,
    )
    return resolved + extras[:3]


def translate_with_argos(source_text: str) -> str:
    ensure_argos_ja_en()
    import argostranslate.translate

    def translate_line(line: str) -> str:
        return argostranslate.translate.translate(line, "ja", "en")

    return translate_srt_text_lines(source_text, translate_line)


@dataclass
class GeminiTranslationStats:
    requests: int = 0
    retries: int = 0
    splits: int = 0
    errors: Counter[str] = field(default_factory=Counter)


def translate_lines_with_gemini(
    lines: list[str],
    gemini_api_key: str,
    gemini_model: str,
    _split_depth: int = 0,
    *,
    cache: dict[str, str] | None = None,
    _timeout_split_depth: int = 0,
    _stats: GeminiTranslationStats | None = None,
) -> dict[str, str]:
    import requests

    if cache is None:
        cache = {}
    if _stats is None:
        _stats = GeminiTranslationStats()

    def split_batch(detail: str, *, timeout: bool = False) -> dict[str, str]:
        _stats.splits += 1
        midpoint = len(lines) // 2
        left, right = lines[:midpoint], lines[midpoint:]
        print(
            "[翻訳] "
            f"gemini split retry: depth={_split_depth}, size={len(lines)} -> "
            f"{len(left)} + {len(right)} ({detail})"
        )
        translated_left = translate_lines_with_gemini(
            left, gemini_api_key, gemini_model, _split_depth=_split_depth + 1,
            cache=cache, _timeout_split_depth=_timeout_split_depth + int(timeout), _stats=_stats,
        )
        translated_right = translate_lines_with_gemini(
            right, gemini_api_key, gemini_model, _split_depth=_split_depth + 1,
            cache=cache, _timeout_split_depth=_timeout_split_depth + int(timeout), _stats=_stats,
        )
        return translated_left | translated_right

    for attempt in range(1, GEMINI_REQUEST_ATTEMPTS + 1):
        response = None
        try:
            _stats.requests += 1
            response = request_gemini(lines, gemini_api_key, gemini_model)
            response.raise_for_status()
            if not 200 <= response.status_code < 300:
                raise requests.HTTPError("Unexpected Gemini HTTP status", response=response)
        except requests.RequestException as exc:
            error_response = exc.response if exc.response is not None else response
            status = error_response.status_code if error_response is not None else None
            error_kind = (
                f"http_{status}" if status is not None else
                "read_timeout" if isinstance(exc, requests.ReadTimeout) else
                "connect_timeout" if isinstance(exc, requests.ConnectTimeout) else
                "timeout" if isinstance(exc, requests.Timeout) else
                "connection_error" if isinstance(exc, requests.ConnectionError) else "request_error"
            )
            _stats.errors[error_kind] += 1
            retryable = (
                status in GEMINI_RETRY_STATUSES if status is not None else
                isinstance(exc, (requests.Timeout, requests.ConnectionError))
            )
            if gemini_zero_quota(error_response):
                retryable = False
                print("[翻訳] gemini quota limit=0; このモデルの再試行を省略します")
            detail = build_exception_summary(exc, secrets=(gemini_api_key,))
            hint = (
                "APIキーとアクセス権限を「APIキー設定」で確認してください。"
                if status in (400, 401, 403) else ""
            )
            last_error = GeminiRequestError(
                f"Gemini 翻訳 API の呼び出しに失敗しました: {hint}\n{detail}",
                status=status,
                retryable=retryable,
            )
            read_timeout = status is None and isinstance(exc, requests.ReadTimeout)
            retry_after = error_response.headers.get("Retry-After") if error_response is not None else None
        else:
            break
        delay = gemini_retry_delay_for_status(attempt, status, retry_after)
        if not retryable or attempt == GEMINI_REQUEST_ATTEMPTS or delay > GEMINI_TRANSLATION_MAX_RETRY_DELAY:
            if read_timeout and len(lines) >= 2 and _timeout_split_depth < 1:
                return split_batch("読み取りタイムアウト", timeout=True)
            # Raise outside the handler so the raw requests exception is not chained.
            raise last_error
        print(
            "[翻訳] "
            f"gemini retry: status={status}, error={error_kind}, "
            f"attempt={attempt}/{GEMINI_REQUEST_ATTEMPTS}, wait={delay:.1f}s"
        )
        _stats.retries += 1
        sleep(delay)

    try:
        translated = parse_gemini_translations(response.json(), lines)
    except (GeminiAlignmentError, ValueError) as exc:
        _stats.errors["invalid_response"] += 1
        detail = str(exc) if isinstance(exc, GeminiAlignmentError) else "Gemini の応答 JSON が不正です"
    else:
        cache.update(translated)
        return translated

    if len(lines) >= 2:
        return split_batch(detail)
    raise GeminiAlignmentError(detail)


def translate_with_gemini(
    source_text: str, gemini_api_key: str, gemini_model: str,
    *, translation_cache: dict[str, str] | None = None,
) -> str:
    if translation_cache is None:
        translation_cache = {}

    unique_lines: list[str] = []
    seen_lines: set[str] = set()
    for block_lines in split_srt_blocks(source_text):
        block = parse_srt_block(block_lines)
        for line in block.text_lines:
            stripped = line.strip()
            if not stripped or stripped in seen_lines:
                continue
            seen_lines.add(stripped)
            unique_lines.append(stripped)

    pending_lines = [line for line in unique_lines if line not in translation_cache]
    # The former one-shot path could resend the same failed batch.
    max_texts = min(GEMINI_ONE_SHOT_MAX_TEXTS, GEMINI_BATCH_MAX_TEXTS)
    initial_max_texts = max_texts
    consecutive_splits = 0
    stats = GeminiTranslationStats()
    started_at = perf_counter()
    batch: list[str] = []
    batch_chars = 0

    def flush_batch() -> None:
        nonlocal batch, batch_chars, max_texts, consecutive_splits
        if batch:
            splits_before = stats.splits
            translate_lines_with_gemini(
                batch, gemini_api_key, gemini_model, cache=translation_cache, _stats=stats,
            )
            consecutive_splits = consecutive_splits + 1 if stats.splits > splits_before else 0
            if consecutive_splits >= 2 and max_texts > 1:
                max_texts = max(1, max_texts // 2)
                consecutive_splits = 0
                print(f"[翻訳] gemini batch size reduced: max={max_texts}")
            batch = []
            batch_chars = 0

    try:
        for line in pending_lines:
            if batch and (
                len(batch) >= max_texts or batch_chars + len(line) > GEMINI_BATCH_MAX_CHARS
            ):
                flush_batch()
            batch.append(line)
            batch_chars += len(line)
        flush_batch()
    finally:
        errors = ",".join(f"{key}:{value}" for key, value in sorted(stats.errors.items())) or "none"
        print(
            f"[翻訳] gemini summary: initial_batch={initial_max_texts}, final_batch={max_texts}, "
            f"requests={stats.requests}, retries={stats.retries}, splits={stats.splits}, "
            f"errors={errors}, elapsed={perf_counter() - started_at:.1f}s"
        )

    rendered_blocks: list[str] = []
    for block_lines in split_srt_blocks(source_text):
        block = parse_srt_block(block_lines)
        translated_lines: list[str] = []
        for line in block.text_lines:
            stripped = line.strip()
            if not stripped:
                translated_lines.append("")
                continue
            translated_lines.append(translation_cache[stripped])
        rendered_blocks.append(render_srt_block(SRTBlock(block.index, block.timecode, translated_lines)))

    return "\n\n".join(rendered_blocks) + ("\n" if rendered_blocks else "")


def translate_with_gemini_candidates(source_text: str, api_key: str, model: str) -> str:
    candidates = resolve_gemini_model_candidates(model, api_key)
    cache: dict[str, str] = {}
    failures: list[str] = []
    exhausted_quota = False
    other_failures = False
    for current_model in candidates:
        label = redact_secrets(current_model, secrets=(api_key,))
        print(f"[翻訳] Gemini model={label}")
        try:
            return translate_with_gemini(source_text, api_key, current_model, translation_cache=cache)
        except GeminiRequestError as exc:
            if not exc.retryable and exc.status not in {404, 429}:
                raise
            exhausted_quota |= exc.status == 429
            other_failures |= exc.status not in {404, 429}
            detail = str(exc)
        except GeminiAlignmentError as exc:
            other_failures = True
            detail = str(exc)
        failures.append(f"{label}: {detail}")
        print(f"[翻訳] Gemini model failed: {failures[-1]}")

    if exhausted_quota and not other_failures:
        print("[翻訳] Gemini limit reached; fallback to Argos")
        return translate_with_argos(source_text)
    raise RuntimeError("Gemini 翻訳候補がすべて失敗しました:\n" + "\n".join(failures))


def translate_jp_srt(
    jp_srt: Path,
    en_srt: Path,
    force: bool,
    translation_backend: str,
    gemini_api_key: str | None,
    gemini_model: str,
) -> None:
    if translation_backend not in ("gemini", "argos"):
        raise RuntimeError(f"Unknown translation backend: {translation_backend}")
    if skip_if_exists(en_srt, force, "en subtitle already exists"):
        return

    print(f"[翻訳] {en_srt}")
    print(f"[翻訳] backend={translation_backend}")

    source_text = jp_srt.read_text(encoding="utf-8")

    if translation_backend == "argos":
        translated = translate_with_argos(source_text)
    else:
        translated = translate_with_gemini_candidates(
            source_text, get_gemini_api_key(gemini_api_key), gemini_model,
        )

    en_srt.write_text(translated, encoding="utf-8")


def _build_srt_from_plain_lines(lines: list[str]) -> str:
    blocks: list[str] = []
    for index, line in enumerate(lines, start=1):
        blocks.append(
            "\n".join(
                [
                    str(index),
                    "00:00:00,000 --> 00:00:01,000",
                    line,
                ]
            )
        )
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def _extract_plain_lines_from_srt(srt_text: str) -> list[str]:
    lines: list[str] = []
    for block_lines in split_srt_blocks(srt_text):
        block = parse_srt_block(block_lines)
        text = " ".join([line.strip() for line in block.text_lines if line.strip()]).strip()
        lines.append(text)
    return lines


def translate_plain_lines(
    lines: list[str],
    translation_backend: str,
    gemini_api_key: str | None,
    gemini_model: str,
) -> dict[str, str]:
    if translation_backend not in ("gemini", "argos"):
        raise RuntimeError(f"Unknown translation backend: {translation_backend}")
    unique_lines: list[str] = []
    seen: set[str] = set()
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped in seen:
            continue
        seen.add(stripped)
        unique_lines.append(stripped)

    if not unique_lines:
        return {}

    source_srt = _build_srt_from_plain_lines(unique_lines)

    if translation_backend == "argos":
        translated_srt = translate_with_argos(source_srt)
    else:
        translated_srt = translate_with_gemini_candidates(
            source_srt, get_gemini_api_key(gemini_api_key), gemini_model,
        )

    translated_lines = _extract_plain_lines_from_srt(translated_srt)
    if len(translated_lines) != len(unique_lines):
        raise RuntimeError("動画内テキスト翻訳の件数が一致しません")

    mapping: dict[str, str] = {}
    for source_line, translated_line in zip(unique_lines, translated_lines):
        mapping[source_line] = translated_line.strip() or source_line
    return mapping


def overlay_video_text(
    input_video: Path,
    output_video: Path,
    report_json: Path,
    translation_backend: str,
    gemini_api_key: str | None,
    gemini_model: str,
    sample_fps: float,
    min_chars: int,
    min_confidence: float,
    font_family: str,
    force: bool,
) -> None:
    if skip_if_exists(output_video, force, "video text overlay already exists"):
        return

    regions = detect_video_text_regions(
        input_video,
        report_json,
        sample_fps=sample_fps,
        min_chars=min_chars,
        min_confidence=min_confidence,
    )
    print(f"[動画内テキスト] detected_regions={len(regions)}")

    if not regions:
        shutil.copy2(input_video, output_video)
        return

    source_lines = [str(item["text"]) for item in regions]
    translations = translate_plain_lines(
        source_lines,
        translation_backend,
        gemini_api_key,
        gemini_model,
    )
    print(
        "[動画内テキスト] "
        f"translation_candidates={len(source_lines)}, unique={len(translations)}"
    )

    overlay_translated_regions(
        input_video=input_video,
        output_video=output_video,
        regions=regions,
        translations=translations,
        font_family=font_family,
    )


def write_en_txt(en_srt: Path, en_txt: Path, force: bool) -> None:
    if skip_if_exists(en_txt, force, "en text already exists"):
        return

    print(f"[テキスト生成] {en_txt}")
    from .srt_utils import parse_srt_block, split_srt_blocks

    subtitle_lines: list[str] = []
    for block_lines in split_srt_blocks(en_srt.read_text(encoding="utf-8")):
        block = parse_srt_block(block_lines)
        text_lines = [line.strip() for line in block.text_lines if line.strip()]
        if text_lines:
            subtitle_lines.append(" ".join(text_lines))

    en_txt.write_text("\n".join(subtitle_lines) + ("\n" if subtitle_lines else ""), encoding="utf-8")


def get_media_duration_seconds(media_path: Path) -> float:
    output = run_command_with_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        "probe_duration",
    )
    try:
        return float(output)
    except ValueError as exc:
        raise PipelineStepError("probe_duration", f"Could not parse duration for {media_path}") from exc


def generate_silence_mp3(output_path: Path, duration_seconds: float) -> None:
    run_command(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-t",
            f"{duration_seconds:.3f}",
            "-i",
            "anullsrc=r=24000:cl=mono",
            "-c:a",
            "mp3",
            "-b:a",
            "128k",
            str(output_path),
        ],
        "generate_en_mp3",
    )


def generate_en_mp3(
    en_srt: Path,
    jp_reference_srt: Path,
    input_video: Path,
    en_mp3: Path,
    voice: str | None,
    tts_volume: str,
    force: bool,
    tts_workers: int,
    tts_timing_mode: str,
    tts_backend: str,
    subs_sync_mode: str,
    aligned_srt_output: Path | None,
    translation_backend: str = "argos",
    gemini_api_key: str | None = None,
    gemini_model: str = DEFAULT_GEMINI_MODEL,
    tts_max_tempo: float = DEFAULT_TTS_MAX_TEMPO,
) -> bool:
    try:
        voice = validate_tts_settings(tts_backend, voice, tts_volume)
        tts_max_tempo = validate_max_tempo(tts_max_tempo)
    except TTSError as exc:
        raise PipelineStepError("generate_en_mp3", str(exc)) from None
    if tts_timing_mode not in TTS_TIMING_MODES:
        raise PipelineStepError("generate_en_mp3", "Unknown TTS timing mode.")
    if subs_sync_mode not in {"original", "tts-aligned"}:
        raise PipelineStepError("generate_en_mp3", "Unknown subtitle sync mode.")
    if tts_timing_mode == "smooth":
        subs_sync_mode = "tts-aligned"
    api_key = gemini_api_key or os.getenv("GEMINI_API_KEY")
    shortening_enabled = bool(
        translation_backend == "gemini" and tts_timing_mode != "strict"
        and api_key and aligned_srt_output is not None
    )
    if translation_backend == "gemini" and tts_timing_mode != "strict" and not shortening_enabled:
        log_pipeline("WARN  tts_shortening disabled reason=missing_key_or_subtitle_output")
    metadata_path = en_mp3.parent / f"{en_mp3.name}.meta.json"
    expected_metadata = build_en_mp3_metadata(
        en_srt,
        jp_reference_srt,
        input_video,
        tts_backend,
        voice,
        tts_volume,
        tts_timing_mode,
        subs_sync_mode,
        translation_backend,
        gemini_model,
        shortening_enabled,
        tts_max_tempo,
    )
    missing_display = (
        (shortening_enabled or tts_timing_mode == "smooth")
        and aligned_srt_output is not None and not aligned_srt_output.exists()
    )
    if not should_regenerate_en_mp3(en_mp3, metadata_path, expected_metadata, input_video, force or missing_display):
        return False

    print(f"[音声合成] {en_mp3}")
    try:
        backend = create_backend(tts_backend, voice)

        def synthesize_text_segment(text_value: str, target_path: Path, text_file: Path) -> None:
            del text_file
            backend.synthesize(text_value, target_path)

        shortener = GeminiNarrationShortener(api_key, gemini_model) if shortening_enabled and api_key else None
        generate_tts_mp3_from_segments(
            en_srt,
            input_video,
            en_mp3,
            tts_workers,
            tts_timing_mode,
            subs_sync_mode,
            aligned_srt_output,
            synthesize_text_segment,
            tts_volume,
            jp_reference_srt,
            shortener,
            tts_max_tempo,
            shortener.prefetch if shortener is not None else None,
        )
    except TTSError as exc:
        raise PipelineStepError("generate_en_mp3", str(exc)) from None

    write_en_mp3_metadata(metadata_path, expected_metadata)
    return True


def mux_final_video(input_video: Path, en_mp3: Path, final_mp4: Path, force: bool) -> None:
    if skip_if_exists(final_mp4, force, "final video already exists"):
        return

    print(f"[mux] {final_mp4}")
    video_duration = get_media_duration_seconds(input_video)
    audio_duration = get_media_duration_seconds(en_mp3)
    command = [
        "ffmpeg", "-y", "-i", str(input_video), "-i", str(en_mp3),
        "-map", "0:v:0", "-map", "1:a:0",
    ]
    if audio_duration > video_duration + 0.05:
        extension = audio_duration - video_duration
        log_pipeline(f"INFO  video_extended_by={extension:.3f}s to preserve final narration")
        command.extend([
            "-vf", f"tpad=stop_mode=clone:stop_duration={extension:.6f}",
            *build_burn_subtitles_video_encode_args(),
        ])
    else:
        command.extend(["-c:v", "copy"])
    command.extend([
        "-c:a", "aac", "-shortest", "-movflags", "+faststart", str(final_mp4),
    ])
    run_command(command, "mux_final_video")


def escape_ffmpeg_filter_path(path: Path) -> str:
    return escape_filter_value(str(path.resolve()))


def estimate_subtitle_band_ratio(en_srt: Path) -> float:
    max_lines = 1
    max_chars_per_line = 0
    max_total_chars = 0

    for block_lines in split_srt_blocks(en_srt.read_text(encoding="utf-8")):
        block = parse_srt_block(block_lines)
        text_lines = [line.strip() for line in block.text_lines if line.strip()]
        if not text_lines:
            continue
        max_lines = max(max_lines, len(text_lines))
        max_chars_per_line = max(max_chars_per_line, *(len(line) for line in text_lines))
        max_total_chars = max(max_total_chars, sum(len(line) for line in text_lines))

    # Favor taller bands so up to 4 subtitle lines fit without crowding.
    ratio = 0.28
    if max_lines >= 2:
        ratio += 0.05 * min(max_lines - 1, 3)
    if max_chars_per_line > 42:
        ratio += 0.03
    if max_chars_per_line > 56:
        ratio += 0.03
    if max_chars_per_line > 72:
        ratio += 0.03
    if max_total_chars > 84:
        ratio += 0.02
    if max_total_chars > 120:
        ratio += 0.02

    return min(max(ratio, 0.28), 0.52)


def estimate_font_scale(en_srt: Path) -> float:
    max_lines = 1
    for block_lines in split_srt_blocks(en_srt.read_text(encoding="utf-8")):
        block = parse_srt_block(block_lines)
        text_lines = [line.strip() for line in block.text_lines if line.strip()]
        if text_lines:
            max_lines = max(max_lines, len(text_lines))

    # Smaller font for 3+ line subtitles so they fit in the band without crowding.
    if max_lines >= 4:
        return 0.85
    if max_lines >= 3:
        return 0.90
    return 1.0


def build_subtitles_filter(en_srt: Path, burn_subs_in_band: bool, burn_subs_band_ratio: float) -> tuple[str, float | None]:
    subtitle_path = escape_ffmpeg_filter_path(en_srt)
    if not burn_subs_in_band:
        return f"subtitles=filename={subtitle_path}", None

    # Add a black band below the source frame and anchor subtitles inside it.
    band_ratio = burn_subs_band_ratio if burn_subs_band_ratio > 0 else estimate_subtitle_band_ratio(en_srt)
    font_scale = estimate_font_scale(en_srt)
    force_style = (
        f"Alignment=2,MarginV=24,MarginL=36,MarginR=36,"
        f"FontScale={font_scale:g},"
        f"Outline=1,Shadow=0,BorderStyle=1"
    )
    return (
        f"pad=iw:ih+ceil(ih*{band_ratio:g}):0:0:black,"
        f"subtitles=filename={subtitle_path}:force_style={escape_filter_value(force_style)}"
    ), band_ratio


def burn_subtitles(
    input_video: Path,
    en_srt: Path,
    final_sub_mp4: Path,
    burn_subs_in_band: bool,
    burn_subs_band_ratio: float,
    force: bool,
) -> None:
    if skip_if_exists(final_sub_mp4, force, "burned subtitle video already exists"):
        return

    ensure_ffmpeg_subtitles_filter()

    print(f"[字幕焼き込み] {final_sub_mp4}")
    subtitles_filter, resolved_band_ratio = build_subtitles_filter(
        en_srt,
        burn_subs_in_band,
        burn_subs_band_ratio,
    )
    video_encode_args = build_burn_subtitles_video_encode_args()
    if resolved_band_ratio is not None:
        print(f"[字幕焼き込み] band_ratio={resolved_band_ratio:.2f}")
    print(f"[字幕焼き込み] video_encode={' '.join(video_encode_args)}")
    run_command(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(input_video),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-vf",
            subtitles_filter,
            *video_encode_args,
            "-c:a",
            "copy",
            "-movflags",
            "+faststart",
            str(final_sub_mp4),
        ],
        "burn_subtitles",
    )


def resolve_subtitle_codec(embed_subs_container: str, embed_subs_format: str) -> str:
    container = embed_subs_container.lower()
    subtitle_format = embed_subs_format.lower()
    if container == "mp4":
        # MP4 subtitle track is typically mov_text for broad player compatibility.
        return "mov_text"
    if subtitle_format == "ass":
        return "ass"
    return "srt"


def embed_subtitles(
    input_video: Path,
    en_srt: Path,
    output_video: Path,
    embed_subs_container: str,
    embed_subs_format: str,
    fallback_burn_output: Path,
    burn_subs_in_band: bool,
    burn_subs_band_ratio: float,
    force: bool,
) -> None:
    if skip_if_exists(output_video, force, "embedded subtitle video already exists"):
        return

    subtitle_codec = resolve_subtitle_codec(embed_subs_container, embed_subs_format)
    print(
        "[字幕埋め込み] "
        f"{output_video} "
        f"(container={embed_subs_container}, codec={subtitle_codec})"
    )

    command = [
        "ffmpeg",
        "-y",
        "-i",
        str(input_video),
        "-i",
        str(en_srt),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0",
        "-map",
        "1:0",
        "-c:v",
        "copy",
        "-c:a",
        "copy",
        "-c:s",
        subtitle_codec,
        "-metadata:s:s:0",
        "language=eng",
    ]
    if embed_subs_container.lower() == "mp4":
        command.extend(["-movflags", "+faststart"])
    command.append(str(output_video))

    try:
        run_command(command, "embed_subtitles")
    except PipelineStepError:
        log_pipeline("WARN  embed_subtitles failed; fallback to burn_subtitles")
        print("[字幕埋め込み] 埋め込みに失敗したため、字幕焼き込みにフォールバックします")
        burn_subtitles(
            input_video,
            en_srt,
            fallback_burn_output,
            burn_subs_in_band,
            burn_subs_band_ratio,
            force,
        )