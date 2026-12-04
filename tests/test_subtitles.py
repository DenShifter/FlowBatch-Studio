from flowbatch.models import SceneSpec, ScheduledScene
from flowbatch.subtitles import karaoke_groups, make_ass, make_srt


def test_karaoke_groups_are_short_and_cover_whole_scene():
    groups = karaoke_groups("Это короткая фраза, которую нужно читать вслух.", 4.0)
    assert groups
    assert groups[0].start == 0
    assert groups[-1].end == 4.0
    assert all(len(group.words) <= 3 for group in groups)
    assert groups[0].words[0].text == "Это"


def test_ass_has_extension_like_red_active_word_and_white_rest():
    scene = SceneSpec(number=1, prompt="", narration="Первое слово здесь.")
    scheduled = ScheduledScene(scene=scene, start_frame=0, end_frame=72, frames=72, start_sec=0, end_sec=3)
    ass = make_ass([scheduled], style="karaoke", highlight_color="#ff2a2a")
    assert "Arial Black" in ass
    assert "&H002A2AFF&" in ass
    assert "&H00FFFFFF&" in ass
    assert "\\pos(640,644)" in ass
    assert "ПЕРВОЕ" in ass


def test_ass_accepts_custom_font_size_position_colors_and_outline():
    scene = SceneSpec(number=1, prompt="", narration="Первое слово здесь.")
    scheduled = ScheduledScene(scene=scene, start_frame=0, end_frame=72, frames=72, start_sec=0, end_sec=3)
    ass = make_ass(
        [scheduled],
        style="karaoke",
        highlight_color="#ff2a2a",
        font_name="Segoe UI",
        text_color="#00ff00",
        outline_color="#123456",
        font_scale=150,
        bottom_margin_percent=20,
        outline_percent=10,
    )
    assert "Style: Default,Segoe UI,99,&H0000FF00&,&H0000FF00&,&H00563412&" in ass
    assert "\\pos(640,576)\\bord10\\shad7" in ass
    assert "&H002A2AFF&" in ass


def test_classic_subtitle_box_opacity_is_customizable():
    scene = SceneSpec(number=1, prompt="", narration="Текст на подложке.")
    scheduled = ScheduledScene(scene=scene, start_frame=0, end_frame=72, frames=72, start_sec=0, end_sec=3)
    ass = make_ass([scheduled], style="classic", box_color="#123456", box_opacity=80)
    assert "&H33563412&" in ass
    assert ",3," in ass


def test_srt_has_valid_scene_local_text_and_global_time():
    scene = SceneSpec(number=1, prompt="", narration="Привет мир.")
    scheduled = ScheduledScene(scene=scene, start_frame=48, end_frame=96, frames=48, start_sec=2, end_sec=4)
    srt = make_srt([scheduled])
    assert "00:00:02,000 --> 00:00:04,000" in srt
    assert "Привет мир" in srt
