from __future__ import annotations

import argparse
import sys
from pathlib import Path

from flowbatch.assets import match_scene_audio, match_scene_images
from flowbatch.ffmpeg import FFmpegError, check_ffmpeg, find_ffmpeg, validate_video_encoder
from flowbatch.prompt_parser import load_master_prompt
from flowbatch.renderer import RenderError, build_timeline_plan, render_project


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="FlowBatch Studio: browser-based workflow for scenes, voiceover and video assembly.",
    )
    parser.add_argument("--headless", "--render-only", action="store_true", help="Собрать видео без браузерного интерфейса")
    parser.add_argument("--host", default="127.0.0.1", help="Адрес локального веб-сервера (по умолчанию только этот компьютер)")
    parser.add_argument(
        "--port", type=int, default=None,
        help="Порт веб-интерфейса. По умолчанию 8765; если он закрыт Windows или занят, выбирается следующий из 8766–8770 и 8080",
    )
    parser.add_argument("--workspace", type=Path, help="Папка данных проектов; по умолчанию ~/FlowBatchStudioData")
    parser.add_argument("--no-open", action="store_true", help="Не открывать браузер автоматически")
    parser.add_argument("--topmost", action="store_true", help="Открыть программу отдельным окном поверх других приложений (Windows)")
    parser.add_argument("--master", type=Path, help="Мастер-промпт/тайминги TXT или DOCX")
    parser.add_argument("--assets", type=Path, help="Папка с фото и аудио; по умолчанию папка master.txt")
    parser.add_argument("--output", type=Path, help="Папка результата; по умолчанию <assets>/FlowBatch_Output")
    parser.add_argument("--ffmpeg", type=str, help="Путь к ffmpeg.exe или команда ffmpeg из PATH")
    parser.add_argument("--fps", type=int, default=24, help="Частота кадров (по умолчанию 24)")
    parser.add_argument("--width", type=int, default=1280, help="Ширина кадра (по умолчанию 1280)")
    parser.add_argument("--height", type=int, default=720, help="Высота кадра (по умолчанию 720)")
    parser.add_argument("--zoom", type=float, default=0.08, help="Сила Ken Burns zoom, например 0.08")
    parser.add_argument("--transition", type=float, default=0.4, help="Длительность затемнения на стыке, секунд")
    parser.add_argument("--encoder", choices=("libx264", "h264_nvenc", "h264_qsv", "h264_amf"), default="libx264", help="Явный H.264-кодировщик; без автоматического переключения")
    parser.add_argument("--threads", type=int, default=4, help="Число потоков CPU/фильтров (1–32)")
    parser.add_argument("--subtitle-style", choices=("karaoke", "outline", "classic"), default="karaoke")
    parser.add_argument("--subtitle-color", default="#ff2a2a")
    return parser


def _run_headless(args: argparse.Namespace) -> int:
    if not args.master:
        print("Ошибка: в режиме --headless укажите --master path\\to\\master.txt или path\\to\\master.docx", file=sys.stderr)
        return 2
    master = args.master.expanduser().resolve()
    if not master.is_file():
        print(f"Файл мастер-промпта не найден: {master}", file=sys.stderr)
        return 2
    assets = (args.assets or master.parent).expanduser().resolve()
    output = (args.output or assets / "FlowBatch_Output").expanduser().resolve()
    try:
        _, scenes = load_master_prompt(master)
        if not scenes:
            raise ValueError("В мастер-промпте не найдены сцены.")
        missing = match_scene_images(scenes, assets)
        if missing:
            raise ValueError("Не найдены фото для сцен: " + ", ".join(missing))
        audio = match_scene_audio(scenes, assets)
        plan = build_timeline_plan(scenes, args.fps)
        ffmpeg, version = check_ffmpeg(args.ffmpeg or find_ffmpeg())
        validate_video_encoder(ffmpeg, args.encoder)
        print(f"FFmpeg: {version} · encoder {args.encoder} · threads {args.threads}")
        print(f"Сцен: {len(scenes)} · длина: {plan.duration_sec:.3f} с · озвучек: {len(audio)}")
        for warning in plan.warnings:
            print("Предупреждение:", warning)
        result = render_project(
            scenes,
            output,
            ffmpeg=ffmpeg,
            width=args.width,
            height=args.height,
            fps=args.fps,
            zoom=args.zoom,
            transition_sec=args.transition,
            encoder=args.encoder,
            threads=args.threads,
            subtitle_style=args.subtitle_style,
            subtitle_color=args.subtitle_color,
            audio_files=audio,
            log=print,
            progress=lambda phase, fraction: print(f"[{fraction * 100:5.1f}%] {phase}"),
        )
        print("Готово:", result["video"])
        return 0
    except (ValueError, FFmpegError, RenderError, OSError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1


def main() -> int:
    args = _parser().parse_args()
    if args.headless:
        return _run_headless(args)
    try:
        from flowbatch.web_server import serve
        serve(
            args.host, args.port or 8765, args.workspace, not args.no_open,
            explicit_port=args.port is not None,
            pin_on_top=args.topmost,
        )
        return 0
    except Exception as exc:
        print(f"Не удалось запустить браузерный интерфейс: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
