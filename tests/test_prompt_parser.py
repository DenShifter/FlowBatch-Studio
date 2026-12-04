from flowbatch.prompt_parser import parse_master_prompt


def test_flow_scene_format_uses_range_and_extracts_narration():
    scenes = parse_master_prompt(
        "SCENE 001 | 00:00–00:07 | 7 seconds\n"
        "A cinematic establishing shot.\n"
        "Narration excerpt: “Первый текст для озвучки.”\n\n"
        "SCENE 002 | 00:07–00:12 | 5 seconds\n"
        "A close-up shot.\n"
        "Narration excerpt: ‘ignored single quote’\n"
    )
    assert len(scenes) == 2
    assert scenes[0].number == 1
    assert scenes[0].start_sec == 0
    assert scenes[0].end_sec == 7
    assert scenes[0].duration_sec == 7
    assert scenes[0].narration == "Первый текст для озвучки."
    assert scenes[1].duration_sec == 5


def test_russian_production_package_scene_format_keeps_only_scene_blocks():
    scenes = parse_master_prompt(
        "Сцена 01 — 00:00–00:10 (10 сек.)\n"
        "Озвучка (EN): Marcus wakes before dawn.\n"
        "Описание изображения (RU): Солдат просыпается в казарме.\n"
        "Монтаж (RU): Slow push-in to Marcus.\n"
        "Текст на экране: No text.\n"
        "IMAGE PROMPT — ENGLISH:\n"
        "Marcus wakes in a frontier barracks, dawn through a shuttered window.\n"
        "Сцена 02 — 00:10–00:20 (10 сек.)\n"
        "Озвучка (EN): He leaves the camp.\n"
        "IMAGE PROMPT — ENGLISH:\n"
        "Marcus walks toward the gate.\n"
    )
    assert len(scenes) == 2
    assert (scenes[0].start_sec, scenes[0].end_sec, scenes[0].duration_sec) == (0, 10, 10)
    assert scenes[0].narration == "Marcus wakes before dawn."
    assert "IMAGE PROMPT" in scenes[0].prompt
    assert scenes[1].number == 2
    assert scenes[1].start_sec == 10


def test_multiline_narration_heading_is_read_until_next_visual_section():
    scenes = parse_master_prompt(
        "СЦЕНА 01: 00:00–00:23 (23 сек.)\n"
        "Озвучка (EN):\n"
        "Imagine waking before sunrise in a cold military barracks.\n"
        "Your blanket is rough and the room smells of smoke.\n\n"
        "Описание изображения (RU):\n"
        "Марк просыпается в казарме.\n\n"
        "Монтаж (RU):\n"
        "Медленный zoom-in.\n\n"
        "IMAGE PROMPT — ENGLISH:\n"
        "Wide interior of a timber barracks before dawn."
    )
    assert len(scenes) == 1
    assert scenes[0].number == 1
    assert scenes[0].duration_sec == 23
    assert scenes[0].narration == (
        "Imagine waking before sunrise in a cold military barracks. "
        "Your blanket is rough and the room smells of smoke."
    )
    assert "Wide interior" in scenes[0].prompt
    assert "Марк просыпается" in scenes[0].prompt


def test_zero_duration_scene_is_kept_for_prompt_generation_with_warning():
    scenes = parse_master_prompt(
        "Сцена 97 — 15:00–15:00 (0 сек.)\n"
        "Озвучка (EN): The final step.\n"
        "IMAGE PROMPT — ENGLISH:\nA final wide image."
    )
    assert len(scenes) == 1
    assert scenes[0].duration_sec == 0
    assert scenes[0].warnings


def test_legacy_filename_and_time_range_format():

    scenes = parse_master_prompt(
        "1. scene_001.png | 00:00–00:07 | 7 sec\n"
        "Photo prompt one\n\n"
        "2. scene_002.png | 00:07–00:14 | 7 sec\n"
        "Photo prompt two\n"
    )
    assert [scene.number for scene in scenes] == [1, 2]
    assert scenes[1].start_sec == 7
    assert scenes[1].end_sec == 14
    assert scenes[1].prompt == "Photo prompt two"


def test_duration_only_format():
    scenes = parse_master_prompt("001 — 5 sec\nA first image prompt.\n\n002 — 3 sec\nA second image prompt.")
    assert [scene.duration_sec for scene in scenes] == [5, 3]
    assert scenes[0].start_sec is None


def test_time_range_is_authoritative_when_duration_disagrees():
    scenes = parse_master_prompt("SCENE 004 | 00:00–00:08 | 7 sec\nPrompt.\n")
    assert scenes[0].duration_sec == 8
    assert scenes[0].warnings


def test_duplicate_scene_numbers_are_rejected():
    try:
        parse_master_prompt("SCENE 001 | 00:00–00:02 | 2 sec\nA\nSCENE 001 | 00:02–00:04 | 2 sec\nB")
    except ValueError as exc:
        assert "больше одного раза" in str(exc).lower()
    else:
        raise AssertionError("expected duplicate scene error")
