import shutil
import sys
import tempfile
import unittest
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from flowbatch import chatterbox_profiles as cp  # noqa: E402


def write_wav(path: Path, seconds: float, rate: int = 24000) -> None:
    frames = int(seconds * rate)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x00\x00" * frames)


def copy_converter(source: Path, target: Path) -> None:
    # In the app this is ffmpeg; the test just produces a WAV of the source's content.
    if source.suffix.lower() == ".wav":
        shutil.copyfile(source, target)
    else:
        raise AssertionError("test converter only handles WAV")


class LanguageListTests(unittest.TestCase):
    def test_all_23_chatterbox_languages_listed(self):
        codes = {item["code"] for item in cp.language_choices()}
        self.assertEqual(len(codes), 23)
        for code in ("ru", "en", "de", "zh"):
            self.assertIn(code, codes)

    def test_sorted_by_name_and_no_ukrainian(self):
        names = [item["name"] for item in cp.language_choices()]
        self.assertEqual(names, sorted(names))
        self.assertNotIn("uk", {item["code"] for item in cp.language_choices()})
        self.assertEqual(cp.unsupported_languages()[0]["code"], "uk")


class StressTests(unittest.TestCase):
    def test_plus_marks_become_accent_after_vowel(self):
        text = "Д+обрый д+ень! Сег+одня мы расск+ажем"
        result = cp.stress_to_accent(text)
        self.assertEqual(result, "До\u0301брый де\u0301нь! Сего\u0301дня мы расска\u0301жем")

    def test_text_without_marks_is_unchanged(self):
        self.assertEqual(cp.stress_to_accent("Hello, world!"), "Hello, world!")

    def test_plus_before_non_vowel_is_left_alone(self):
        self.assertEqual(cp.stress_to_accent("a+b"), "a+b")


class ProfileStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = cp.ProfileStore(self.tmp / "tts_local")
        self.source = self.tmp / "drop.wav"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_create_makes_folder_and_metadata_automatically(self):
        write_wav(self.source, 9.0)
        meta = self.store.create("Голос Ани", "ru", self.source, copy_converter)
        self.assertEqual(meta["language"], "ru")
        self.assertEqual(meta["language_name"], "Русский")
        self.assertTrue(meta["recommended"])
        folder = self.tmp / "tts_local" / "chatterbox" / "profiles" / meta["id"]
        self.assertTrue((folder / "reference.wav").is_file())
        self.assertTrue((folder / "profile.json").is_file())
        self.assertEqual(self.store.list()[0]["name"], "Голос Ани")
        self.assertEqual(self.store.reference_path(meta["id"]), folder / "reference.wav")

    def test_too_short_is_rejected_and_folder_removed(self):
        write_wav(self.source, 1.0)
        with self.assertRaisesRegex(cp.ProfileError, "слишком короткая"):
            self.store.create("Короткий", "ru", self.source, copy_converter)
        self.assertEqual(self.store.list(), [])
        self.assertFalse((self.tmp / "tts_local" / "chatterbox" / "profiles").exists() and any((self.tmp / "tts_local" / "chatterbox" / "profiles").iterdir()))

    def test_too_long_is_rejected(self):
        write_wav(self.source, 40.0)
        with self.assertRaisesRegex(cp.ProfileError, "слишком длинная"):
            self.store.create("Длинный", "ru", self.source, copy_converter)

    def test_unsupported_language_is_rejected(self):
        write_wav(self.source, 8.0)
        with self.assertRaisesRegex(cp.ProfileError, "Выберите язык"):
            self.store.create("Украинский", "uk", self.source, copy_converter)

    def test_empty_name_and_bad_suffix_are_rejected(self):
        write_wav(self.source, 8.0)
        with self.assertRaisesRegex(cp.ProfileError, "название"):
            self.store.create("   ", "ru", self.source, copy_converter)
        text_file = self.tmp / "notes.txt"
        text_file.write_text("hello", encoding="utf-8")
        with self.assertRaisesRegex(cp.ProfileError, "аудиофайл"):
            self.store.create("Голос", "ru", text_file, copy_converter)

    def test_delete_removes_profile_and_rejects_path_tricks(self):
        write_wav(self.source, 8.0)
        meta = self.store.create("Голос", "en", self.source, copy_converter)
        self.store.delete(meta["id"])
        self.assertEqual(self.store.list(), [])
        for bad in ("../x", "..", "a/b", ""):
            with self.assertRaises(cp.ProfileError):
                self.store.delete(bad)

    def test_folder_names_are_safe_for_cyrillic_names(self):
        write_wav(self.source, 8.0)
        meta = self.store.create("Мой голос: тест?", "ru", self.source, copy_converter)
        self.assertRegex(meta["id"], r"^[\w-]+$")


if __name__ == "__main__":
    unittest.main()
