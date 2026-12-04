"""espeak-ng data for Piper: a profile path with non-Latin letters is copied to an ASCII folder.

On Windows the native espeak-ng library cannot open files under such a path ("phontab: No such file").
These tests run the path logic with a Cyrillic folder name; no Piper or espeak install is needed.
"""
from pathlib import Path

import pytest

from flowbatch import local_tts_worker


def _make_package(root: Path) -> Path:
    package = root / "Пользователь" / "site-packages" / "piper"
    data = package / "espeak-ng-data"
    data.mkdir(parents=True)
    (data / "phontab").write_bytes(b"phontab")
    (data / "phondata").write_bytes(b"phondata")
    return package


def test_ascii_package_path_is_used_as_is(tmp_path):
    package = tmp_path / "piper"
    (package / "espeak-ng-data").mkdir(parents=True)
    (package / "espeak-ng-data" / "phontab").write_bytes(b"x")

    location = local_tts_worker.espeak_data_location(str(package), [str(tmp_path / "cache")])

    assert location == str(package / "espeak-ng-data")
    assert not (tmp_path / "cache").exists()


def test_non_ascii_package_path_is_copied_to_ascii_folder(tmp_path):
    package = _make_package(tmp_path)
    cache = tmp_path / "ProgramData"

    location = local_tts_worker.espeak_data_location(str(package), [str(cache)])

    assert location.isascii()
    assert (Path(location) / "phontab").read_bytes() == b"phontab"
    assert (Path(location) / "phondata").is_file()


def test_second_cache_root_is_used_when_first_is_not_writable(tmp_path):
    package = _make_package(tmp_path)
    blocked = tmp_path / "blocked"
    blocked.write_text("обычный файл, а не папка")  # a file where a folder is needed
    fallback = tmp_path / "public"

    location = local_tts_worker.espeak_data_location(str(package), [str(blocked), str(fallback)])

    assert location.startswith(str(fallback))
    assert (Path(location) / "phontab").is_file()


def test_copy_failure_is_reported_in_russian(tmp_path):
    package = tmp_path / "Пользователь" / "piper"  # no espeak-ng-data folder at all
    package.mkdir(parents=True)

    with pytest.raises(OSError, match="espeak-ng"):
        local_tts_worker.espeak_data_location(str(package), [str(tmp_path / "cache")])
