import pytest

from flowbatch import translations


def test_windows_argos_path_is_moved_to_ascii_directory_and_model_is_migrated(tmp_path):
    unicode_home = tmp_path / "Даня"
    old_packages = unicode_home / ".local" / "share" / "argos-translate" / "packages"
    old_model = old_packages / "translate-en_ru-1_9"
    (old_model / "model").mkdir(parents=True)
    (old_model / "metadata.json").write_text("{}", encoding="utf-8")
    (old_model / "sentencepiece.model").write_bytes(b"sentencepiece")
    (old_model / "model" / "model.bin").write_bytes(b"weights")
    program_data = tmp_path / "ProgramData"
    env = {
        "ARGOS_PACKAGES_DIR": str(old_packages),
        "PROGRAMDATA": str(program_data),
        "PUBLIC": str(tmp_path / "Public"),
    }

    selected = translations._configure_argos_packages_dir(
        is_windows=True, environ=env, home=unicode_home,
    )

    expected = program_data / "FlowBatchStudio" / "argos-packages"
    assert selected == expected
    assert str(selected).isascii()
    assert env["ARGOS_PACKAGES_DIR"] == str(expected)
    assert (expected / old_model.name / "sentencepiece.model").is_file()
    assert (expected / old_model.name / "model" / "model.bin").is_file()


def test_windows_argos_path_redownloads_when_legacy_package_is_incomplete(tmp_path):
    unicode_home = tmp_path / "Даня"
    old_packages = unicode_home / ".local" / "share" / "argos-translate" / "packages"
    old_model = old_packages / "translate-en_ru-1_9"
    old_model.mkdir(parents=True)
    (old_model / "metadata.json").write_text("{}", encoding="utf-8")
    program_data = tmp_path / "ProgramData"
    env = {"ARGOS_PACKAGES_DIR": str(old_packages), "PROGRAMDATA": str(program_data)}

    selected = translations._configure_argos_packages_dir(
        is_windows=True, environ=env, home=unicode_home,
    )

    assert selected == program_data / "FlowBatchStudio" / "argos-packages"
    assert str(selected).isascii()
    assert not (selected / old_model.name).exists()


def test_offline_translation_preserves_order_and_rejects_empty_output(monkeypatch):
    class FakeTranslator:
        def translate(self, text):
            return f"RU: {text}"

    monkeypatch.setattr(translations, "_load_translator", lambda code: FakeTranslator())
    assert translations.translate_english_to_russian(["First.", "Second."]) == ["RU: First.", "RU: Second."]
    assert translations.translate_english_to_russian([]) == []

    class EmptyTranslator:
        def translate(self, _text):
            return " "

    monkeypatch.setattr(translations, "_load_translator", lambda code: EmptyTranslator())
    with pytest.raises(translations.TranslationError, match="пустой текст"):
        translations.translate_english_to_russian(["Some narration."])
