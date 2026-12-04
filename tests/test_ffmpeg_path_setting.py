import os
import stat

import pytest

from flowbatch import ffmpeg as ffmpeg_module
from flowbatch.ffmpeg import FFmpegError, check_ffmpeg, find_ffmpeg
from flowbatch.web_server import WebState


def _fake_ffmpeg(path, libass=True):
    filter_line = "Filter subtitles  libass" if libass else "Filter nothing here"
    path.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        '  -version) echo "ffmpeg version 7.1-test";;\n'
        f'  *) echo "{filter_line}";;\n'
        "esac\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


posix_only = pytest.mark.skipif(os.name == "nt", reason="fake ffmpeg is a POSIX shell script")


@posix_only
def test_saved_ffmpeg_path_is_validated_stored_and_used_by_status(tmp_path):
    fake = _fake_ffmpeg(tmp_path / "ffmpeg.sh")
    state = WebState(tmp_path / "workspace")
    status = state.set_ffmpeg_path(str(fake))
    assert status["available"] is True and status["subtitles"] is True
    assert state.saved_ffmpeg_path() == str(fake)
    assert find_ffmpeg(state.saved_ffmpeg_path()) == str(fake)

    # A new WebState reads the same settings file.
    reopened = WebState(tmp_path / "workspace")
    assert reopened.saved_ffmpeg_path() == str(fake)
    assert reopened._ffmpeg_status()["path"] == str(fake)

    # Clearing the path returns to automatic search.
    reopened.set_ffmpeg_path("")
    assert reopened.saved_ffmpeg_path() == ""


@posix_only
def test_build_without_libass_and_missing_files_are_rejected_with_clear_errors(tmp_path):
    state = WebState(tmp_path / "workspace")
    with pytest.raises(ValueError, match="Файл не найден"):
        state.set_ffmpeg_path(str(tmp_path / "missing" / "ffmpeg.exe"))
    no_libass = _fake_ffmpeg(tmp_path / "nolibass.sh", libass=False)
    with pytest.raises(ValueError, match="Этот файл не подходит"):
        state.set_ffmpeg_path(str(no_libass))
    assert state.saved_ffmpeg_path() == ""


def test_not_found_message_points_to_real_steps(monkeypatch, tmp_path):
    monkeypatch.setattr(ffmpeg_module, "find_ffmpeg", lambda configured=None: None)
    with pytest.raises(FFmpegError) as info:
        check_ffmpeg(None)
    text = str(info.value)
    assert "winget install -e --id Gyan.FFmpeg --source winget" in text
    assert "«Сохранить путь»" in text


def test_windows_candidates_include_common_install_locations(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "pf"))
    monkeypatch.setenv("ProgramData", str(tmp_path / "pd"))
    candidates = [str(path) for path in ffmpeg_module._windows_ffmpeg_candidates()]
    joined = "\n".join(candidates)
    assert str(tmp_path / "pf" / "ffmpeg" / "bin" / "ffmpeg.exe") in candidates
    assert "chocolatey" in joined and "scoop" in joined and "WinGet" in joined
