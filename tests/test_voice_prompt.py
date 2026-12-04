from flowbatch.voice import AI_STUDIO_VOICE_URL, VOICE_MODEL_ID, VOICE_MODELS, VOICE_MODEL_IDS, VOICE_OPTIONS, add_random_short_pause_cues, build_tts_prompt


def test_tts_request_keeps_one_narration_and_adds_only_tts_pause_cues():
    text = "Marcus wakes before dawn. He listens to the quiet camp. Then he stands."
    prompt = build_tts_prompt(text, "Warm, natural narration.", seed=7)
    assert "Narration:" in prompt
    assert "Marcus wakes before dawn." in prompt
    assert "He listens to the quiet camp." in prompt
    assert "Then he stands." in prompt
    assert prompt.count("<short pause>") >= 1
    # No injected silence markers or extra audio block delimiters.
    assert "[SILENCE" not in prompt
    assert "BLOCK 2" not in prompt


def test_pause_cues_are_deterministic_for_a_scene_seed_and_leave_text_words_unchanged():
    text = "First sentence. Second sentence! Third sentence?"
    one = add_random_short_pause_cues(text, seed="scene-12")
    two = add_random_short_pause_cues(text, seed="scene-12")
    assert one == two
    assert one.replace("<short pause> ", "") == text


def test_one_sentence_is_not_split_or_given_an_artificial_pause():
    text = "A quiet dawn over the frontier camp."
    assert add_random_short_pause_cues(text, seed=2) == text
    assert build_tts_prompt(text, seed=2).count("Narration:") == 1


def test_voice_model_and_preset_list_are_explicit():
    assert VOICE_MODEL_ID == "gemini-2.5-pro-preview-tts"
    assert VOICE_MODEL_ID in AI_STUDIO_VOICE_URL
    assert VOICE_MODEL_IDS == {
        "gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts", "gemini-3.1-flash-tts-preview",
        "gemini-2.5-pro-preview-tts", "gemini-2.5-flash-preview-tts",
    }
    assert len(VOICE_MODELS) == 5
    assert len(VOICE_OPTIONS) == 30
    assert {name for name, _ in VOICE_OPTIONS} >= {"Kore", "Charon", "Aoede", "Puck"}
