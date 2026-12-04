from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Callable, Sequence

from . import process_registry

LogCallback = Callable[[str], None]
ProgressCallback = Callable[[float], None]


class FFmpegError(RuntimeError):
    pass


VIDEO_ENCODERS = {
    "libx264": "CPU · H.264 (libx264)",
    "h264_nvenc": "NVIDIA GPU · NVENC",
    "h264_qsv": "Intel GPU · Quick Sync",
    "h264_amf": "AMD GPU · AMF",
}


def video_encoder_args(encoder: str) -> list[str]:
    if encoder == "libx264":
        return ["-preset", "veryfast", "-crf", "18"]
    if encoder == "h264_nvenc":
        return ["-preset", "p5", "-rc", "vbr", "-cq", "20", "-b:v", "0"]
    if encoder == "h264_qsv":
        return ["-preset", "medium", "-global_quality", "20"]
    if encoder == "h264_amf":
        return ["-quality", "quality", "-qp_i", "20", "-qp_p", "22"]
    raise FFmpegError("Выбран неизвестный H.264-кодировщик.")


def validate_video_encoder(ffmpeg: str | Path, encoder: str) -> None:
    """Verify the requested encoder without falling back to another device."""
    if encoder not in VIDEO_ENCODERS:
        raise FFmpegError("Выберите CPU libx264, NVIDIA NVENC, Intel QSV или AMD AMF.")
    try:
        encoder_info = run_command([str(ffmpeg), "-hide_banner", "-h", f"encoder={encoder}"], timeout=20)
    except FFmpegError as exc:
        raise FFmpegError(
            f"Кодировщик {VIDEO_ENCODERS[encoder]} отсутствует или не запускается в выбранной сборке FFmpeg. "
            "FlowBatch не переключится на другое устройство автоматически."
        ) from exc
    if not re.search(rf"\b{re.escape(encoder)}\b", encoder_info, re.I):
        raise FFmpegError(
            f"Кодировщик {VIDEO_ENCODERS[encoder]} не подтверждён выбранной сборкой FFmpeg. "
            "FlowBatch не переключится на другое устройство автоматически."
        )
    if encoder == "libx264":
        return
    smoke = [
        str(ffmpeg), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "color=c=black:s=64x64:r=1", "-frames:v", "1", "-pix_fmt", "yuv420p",
        "-c:v", encoder, *video_encoder_args(encoder), "-f", "null", "-",
    ]
    try:
        run_command(smoke, timeout=30)
    except FFmpegError as exc:
        raise FFmpegError(
            f"{VIDEO_ENCODERS[encoder]} выбран, но пробное кодирование не прошло. "
            "Проверьте драйвер GPU, поддержку FFmpeg и доступность устройства; автопереключения на CPU нет. "
            f"Подробности: {exc}"
        ) from exc


def _windows_ffmpeg_candidates() -> list[Path]:
    """Typical Windows install locations for ffmpeg.exe, checked when PATH does not contain it."""
    local = Path(os.environ.get("LOCALAPPDATA", "")) if os.environ.get("LOCALAPPDATA") else None
    program_data = Path(os.environ.get("ProgramData", r"C:\ProgramData"))
    candidates: list[Path] = [
        # 1.16.2: the one-file install unpacks ffmpeg.exe into bin\ next to the program code
        Path(__file__).resolve().parents[1] / "bin" / "ffmpeg.exe",
        Path.cwd() / "tools" / "ffmpeg" / "bin" / "ffmpeg.exe",
        Path.cwd() / "ffmpeg" / "bin" / "ffmpeg.exe",
        Path(__file__).resolve().parents[1] / "tools" / "ffmpeg" / "bin" / "ffmpeg.exe",
        Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
    ]
    for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_name)
        if base:
            candidates.append(Path(base) / "ffmpeg" / "bin" / "ffmpeg.exe")
    if local:
        candidates.append(local / "Programs" / "ffmpeg" / "bin" / "ffmpeg.exe")
        candidates.append(local / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe")
    candidates.append(program_data / "chocolatey" / "bin" / "ffmpeg.exe")
    candidates.append(Path.home() / "scoop" / "shims" / "ffmpeg.exe")
    # winget unpacks the Gyan build into a versioned folder; look there last.
    if local:
        try:
            candidates.extend(sorted((local / "Microsoft" / "WinGet" / "Packages").glob("Gyan.FFmpeg*/**/bin/ffmpeg.exe")))
        except OSError:
            pass
    return candidates


def find_ffmpeg(configured: str | Path | None = None) -> str | None:
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate)
        resolved = shutil.which(str(configured))
        if resolved:
            return resolved
    found = shutil.which("ffmpeg")
    if found:
        return found
    if os.name == "nt":
        for candidate in _windows_ffmpeg_candidates():
            try:
                if candidate.is_file():
                    return str(candidate)
            except OSError:
                continue
    return None


def _creation_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def run_command(
    command: Sequence[str],
    *,
    cwd: str | Path | None = None,
    log: LogCallback | None = None,
    progress: ProgressCallback | None = None,
    expected_duration: float | None = None,
    cancel_event: threading.Event | None = None,
    timeout: float | None = None,
) -> str:
    """Run a command without opening a console window and stream FFmpeg progress."""
    args = [str(item) for item in command]
    try:
        process = subprocess.Popen(
            args,
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=_creation_flags(),
        )
    except FileNotFoundError as exc:
        raise FFmpegError(f"Не удалось найти программу: {args[0]}") from exc
    except OSError as exc:
        raise FFmpegError(f"Не удалось запустить {args[0]}: {exc}") from exc

    process_registry.register(process)  # 1.16.2: a shutdown ends a running render's ffmpeg too
    output_lines: list[str] = []
    last_out_time = 0.0
    try:
        assert process.stdout is not None
        for raw_line in process.stdout:
            line = raw_line.rstrip()
            if not line:
                continue
            # FFmpeg's -progress protocol emits out_time_us=<microseconds>.
            if line.startswith("out_time_us="):
                try:
                    last_out_time = int(line.split("=", 1)[1]) / 1_000_000
                    if progress and expected_duration and expected_duration > 0:
                        progress(min(1.0, max(0.0, last_out_time / expected_duration)))
                except ValueError:
                    pass
            elif line.startswith("out_time=") and not last_out_time:
                # Fallback for FFmpeg builds that only emit the formatted clock.
                try:
                    h, m, s = line.split("=", 1)[1].split(":")
                    last_out_time = int(h) * 3600 + int(m) * 60 + float(s)
                    if progress and expected_duration and expected_duration > 0:
                        progress(min(1.0, last_out_time / expected_duration))
                except (ValueError, TypeError):
                    pass
            else:
                output_lines.append(line)
                if len(output_lines) > 100:
                    output_lines = output_lines[-100:]
                if log:
                    log(line)
            if cancel_event and cancel_event.is_set():
                process.terminate()
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()
                raise FFmpegError("Операция остановлена пользователем.")
        return_code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        process.wait()
        raise FFmpegError(f"Превышено время ожидания команды: {args[0]}") from exc
    finally:
        process_registry.unregister(process)
        try:
            if process.stdout:
                process.stdout.close()
        except OSError:
            pass

    if return_code != 0:
        tail = "\n".join(output_lines[-20:])
        raise FFmpegError(f"Команда завершилась с кодом {return_code}.\n{tail}".strip())
    if progress:
        progress(1.0)
    return "\n".join(output_lines)


def check_ffmpeg(ffmpeg_path: str | Path | None = None) -> tuple[str, str]:
    executable = find_ffmpeg(ffmpeg_path)
    if not executable:
        raise FFmpegError(
            "FFmpeg не найден ни в PATH, ни в стандартных папках.\n"
            "Что сделать:\n"
            "  1) В PowerShell выполните: winget install -e --id Gyan.FFmpeg --source winget\n"
            "     Затем полностью закройте FlowBatch (значок в трее, «Выход») и запустите FlowBatchStudio.exe снова.\n"
            "  2) Или на вкладке «Настройки» в блоке «FFmpeg / libass» укажите полный путь к ffmpeg.exe "
            "(например C:\\ffmpeg\\bin\\ffmpeg.exe) и нажмите «Сохранить путь»."
        )
    version = run_command([executable, "-version"], timeout=15)
    filters = run_command([executable, "-hide_banner", "-h", "filter=subtitles"], timeout=15)
    if "libass" not in filters.lower():
        raise FFmpegError(
            "В найденной сборке FFmpeg нет фильтра subtitles (libass). "
            "Нужна полная сборка с поддержкой libass; см. README."
        )
    version_line = version.splitlines()[0] if version else executable
    return executable, version_line


# ISO 639-2 codes for the MP4 audio 'language' tag. Unknown codes get no tag rather than a wrong one.
ISO_639_2 = {
    "en": "eng", "ru": "rus", "uk": "ukr", "de": "deu", "fr": "fra", "es": "spa", "it": "ita",
    "pt": "por", "pl": "pol", "nl": "nld", "ro": "ron", "tr": "tur", "ar": "ara", "hi": "hin",
    "id": "ind", "ja": "jpn", "ko": "kor", "th": "tha", "bn": "ben", "vi": "vie",
}


def audio_language_tag(code: str | None) -> str | None:
    if not code:
        return None
    return ISO_639_2.get(str(code).strip().casefold())


def final_metadata_args(language_code: str | None, title: str | None = None) -> list[str]:
    """Output options for the final MP4: drop every technical tag, then write only the clean ones.

    -map_metadata -1 removes the encoder and source tags. Only the title (optional) and the audio
    language are written back, so the file says which language it is.
    """
    # -fflags +bitexact stops the muxer from writing its own "Lavf" encoder tag.
    args = ["-map_metadata", "-1", "-fflags", "+bitexact"]
    clean_title = " ".join(str(title or "").split())[:120]
    if clean_title:
        args.extend(["-metadata", f"title={clean_title}"])
    tag = audio_language_tag(language_code)
    if tag:
        args.extend(["-metadata:s:a:0", f"language={tag}"])
    return args


# ---- 1.15.47: background music, auto-ducking and YouTube loudness -------------------------------------

BG_MUSIC_FADE_IN_SEC = 2.0
BG_MUSIC_FADE_OUT_SEC = 3.0
DUCK_THRESHOLD = 0.02   # linear sidechain level (about -34 dBFS): speech above it pulls the music down
DUCK_RATIO = 6
DUCK_ATTACK_MS = 150
DUCK_RELEASE_MS = 600
LOUDNESS_FILTER = "loudnorm=I=-14:TP=-1.5:LRA=11"


def build_audio_mix_filter(
    *,
    voice_label: str | None,
    music_label: str | None,
    total_sec: float,
    music_volume: float = 0.18,
    ducking: bool = True,
    loudnorm: bool = True,
) -> tuple[str, str | None]:
    """filter_complex for the final audio: voice + looped music + auto-ducking + loudness normalization.

    voice_label / music_label are input pads such as "[1:a:0]". Returns (filter_graph, output_pad);
    output_pad is None when there is no audio at all. Music is trimmed to total_sec (the outro included),
    fades in over 2 s and out over the last 3 s. The voice is the sidechain: while it speaks the music is
    compressed, and between phrases it returns to music_volume.
    """
    if voice_label is None and music_label is None:
        return "", None
    total = max(0.1, float(total_sec))
    volume = min(0.5, max(0.0, float(music_volume)))
    parts: list[str] = []
    branches: list[str] = []
    if voice_label is not None:
        parts.append(f"{voice_label}aresample=48000:async=1:first_pts=0,apad,atrim=duration={total:.6f},"
                     "aformat=sample_fmts=fltp:channel_layouts=stereo[voice]")
    if music_label is not None:
        fade_out_start = max(0.0, total - BG_MUSIC_FADE_OUT_SEC)
        parts.append(
            f"{music_label}aresample=48000,atrim=duration={total:.6f},asetpts=PTS-STARTPTS,"
            f"afade=t=in:st=0:d={BG_MUSIC_FADE_IN_SEC:.2f},afade=t=out:st={fade_out_start:.6f}:d={BG_MUSIC_FADE_OUT_SEC:.2f},"
            f"volume={volume:.4f},aformat=sample_fmts=fltp:channel_layouts=stereo[music]"
        )
        if voice_label is not None and ducking:
            parts.append("[voice]asplit=2[voice_mix][voice_side]")
            parts.append(
                f"[music][voice_side]sidechaincompress=threshold={DUCK_THRESHOLD}:ratio={DUCK_RATIO}:"
                f"attack={DUCK_ATTACK_MS}:release={DUCK_RELEASE_MS}[music_ducked]"
            )
            branches = ["[voice_mix]", "[music_ducked]"]
        else:
            branches = (["[voice]"] if voice_label is not None else []) + ["[music]"]
    else:
        branches = ["[voice]"]
    if len(branches) == 2:
        parts.append(f"{branches[0]}{branches[1]}amix=inputs=2:duration=first:dropout_transition=0:normalize=0[mix]")
        source = "[mix]"
    else:
        source = branches[0]
    if loudnorm:
        parts.append(f"{source}{LOUDNESS_FILTER},aresample=48000[aout]")
    else:
        parts.append(f"{source}anull[aout]")
    return ";".join(parts), "[aout]"


# ---- 1.15.48: 9:16 reframing of 16:9 footage ----------------------------------------------------

def shorts_reframe_filter(mode: str, width: int = 1080, height: int = 1920) -> str:
    """filter_complex that turns a 16:9 source ([0:v]) into a vertical picture ([v]).

    smart_crop: the frame is scaled to the full height and a 1080-wide window drifts slowly across it.
    blurred_bg: a blurred, darkened copy fills the frame; the sharp 16:9 image sits centred in the top half.
    """
    if mode == "smart_crop":
        return (
            f"[0:v]scale=-2:{height},"
            f"crop={width}:{height}:x='(iw-{width})*(0.5+0.5*sin(t*0.35))':y=0,setsar=1[v]"
        )
    if mode == "blurred_bg":
        return (
            "[0:v]split=2[bg_src][fg_src];"
            f"[bg_src]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},"
            "boxblur=25:5,eq=brightness=-0.12[bg];"
            f"[fg_src]scale={width}:-2[fg];"
            "[bg][fg]overlay=(W-w)/2:(H/2-h)/2,setsar=1[v]"
        )
    raise ValueError(f"Неизвестный режим кадрирования: {mode}")
