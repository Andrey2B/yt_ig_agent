"""Локальная транскрибация видео без субтитров — фолбэк (faster-whisper, работает офлайн).

Зачем: у больших интервью часто нет ни ручных, ни авто-субтитров. Раньше такой ролик
просто пропускался. Теперь — скачиваем аудио (yt-dlp) и распознаём локально.
Никаких Groq/Gemini/DeepSeek: модель качается один раз и дальше работает на вашем CPU/GPU.

Установка (по желанию, по умолчанию выключено):
    pip install faster-whisper
    # ffmpeg в PATH; модель скачается автоматически при первом запуске
Включение в config.yaml:
    collect.youtube.whisper.enabled: true
    collect.youtube.whisper.model: small      # tiny / base / small / medium / large-v3
    collect.youtube.whisper.language: ru
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

YTDLP = shutil.which("yt-dlp") or shutil.which("yt_dlp") or "yt-dlp"


def _ytdlp_cookies(cfg: dict) -> list[str]:
    ycfg = cfg.get("collect", {}).get("youtube", {})
    c = ycfg.get("cookies_file") or os.environ.get("YT_COOKIES", "")
    return ["--cookies", c] if c else []


def download_audio(video_url: str, cfg: dict, out_dir: str) -> str:
    """Скачивает аудио в mp3 (64 kbps — достаточно для речи). Возвращает путь или ''."""
    if not shutil.which("ffmpeg"):
        print("  ! ffmpeg не найден в PATH — транскрибация невозможна")
        return ""
    out_tmpl = os.path.join(out_dir, "audio.%(ext)s")
    args = [YTDLP, video_url, "-x", "--audio-format", "mp3", "--audio-quality", "9",
            "--no-warnings", "--ignore-errors", *_ytdlp_cookies(cfg),
            "-o", out_tmpl]
    subprocess.run(args, capture_output=True, text=True, timeout=1800)
    mp3 = os.path.join(out_dir, "audio.mp3")
    return mp3 if Path(mp3).exists() else ""


def transcribe_local(video_url: str, cfg: dict) -> tuple[str, str]:
    """Скачать аудио и распознать локально. Возвращает (текст, 'whisper:<модель>') или ('', '')."""
    wcfg = cfg.get("collect", {}).get("youtube", {}).get("whisper", {}) or {}
    if not wcfg.get("enabled", False):
        return "", ""
    model_name = wcfg.get("model", "small")
    language = wcfg.get("language", "ru") or None

    try:
        from faster_whisper import WhisperModel  # lazy import: без пакета фолбэк просто выключен
    except ImportError:
        print("  ! faster-whisper не установлен (pip install faster-whisper) — транскрибация пропущена")
        return "", ""

    tmp = tempfile.mkdtemp(prefix="yt_audio_")
    try:
        audio = download_audio(video_url, cfg, tmp)
        if not audio:
            print("  ! не удалось скачать аудио для транскрибации")
            return "", ""
        print(f"  … локальная транскрибация ({model_name}), это может занять несколько минут")
        model = WhisperModel(model_name, device="auto", compute_type="int8")
        segments, _info = model.transcribe(audio, language=language, vad_filter=True,
                                           beam_size=1, condition_on_previous_text=False)
        text = " ".join(seg.text.strip() for seg in segments if seg.text.strip())
        return text.strip(), f"whisper:{model_name}"
    except Exception as e:  # noqa: BLE001
        print(f"  ! ошибка локальной транскрибации: {str(e)[:120]}")
        return "", ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
