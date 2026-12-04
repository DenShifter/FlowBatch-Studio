"""Finished videos: automatic runs skip languages that already have a video; deleting one re-enables it."""
from pathlib import Path

import pytest

from flowbatch.web_server import WebState, final_video_name

ROOT = Path(__file__).resolve().parents[1]


def test_final_video_names_follow_the_render_rule():
    assert final_video_name("en") == "final_video.mp4"
    assert final_video_name("ru") == "final_video_ru.mp4"
    assert final_video_name("de") == "final_video_de.mp4"


def test_delete_removes_only_the_chosen_final_video(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.output_dir.mkdir(parents=True, exist_ok=True)
    (state.output_dir / "final_video_ru.mp4").write_bytes(b"x")
    (state.output_dir / "render_manifest_ru.json").write_text("{}", encoding="utf-8")
    (state.output_dir / "final_video.mp4").write_bytes(b"y")

    assert state.delete_final_video("final_video_ru.mp4") == {"deleted": "final_video_ru.mp4"}
    assert not (state.output_dir / "final_video_ru.mp4").exists()
    assert not (state.output_dir / "render_manifest_ru.json").exists()
    assert (state.output_dir / "final_video.mp4").exists()  # other languages are untouched


@pytest.mark.parametrize("name", ["timeline.csv", "../settings.json", "final_video_xx_bad.mp4", ""])
def test_delete_refuses_anything_that_is_not_a_final_video(tmp_path, name):
    state = WebState(tmp_path / "workspace")
    state.output_dir.mkdir(parents=True, exist_ok=True)
    (state.output_dir / "timeline.csv").write_text("a", encoding="utf-8")
    with pytest.raises(ValueError):
        state.delete_final_video(name)
    assert (state.output_dir / "timeline.csv").exists()


def test_automatic_render_skips_languages_with_a_finished_video():
    source = (ROOT / "flowbatch" / "web_server.py").read_text(encoding="utf-8")
    assert '{**dict(render_options), "skip_existing": True}' in source
    assert "(output / final_video_name(code)).is_file()" in source
    assert "/api/outputs/delete" in source
