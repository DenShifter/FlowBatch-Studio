import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from flowbatch import chatterbox_profiles as cp  # noqa: E402
from flowbatch.ffmpeg import find_ffmpeg  # noqa: E402
from flowbatch.web_server import WebState  # noqa: E402

FFMPEG = find_ffmpeg()


def make_wav(path: Path, seconds: float, rate: int = 16000) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x00\x00" * int(seconds * rate))


class ChatterboxStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = WebState(self.tmp / "workspace")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_snapshot_offers_chatterbox_engine_without_silero(self):
        snapshot = self.state.local_voice_snapshot()
        self.assertEqual(snapshot["engine"], "chatterbox")
        self.assertFalse(snapshot["installed"])
        self.assertEqual(snapshot["profiles"], [])
        codes = {row["code"] for row in snapshot["chatterbox_languages"]}
        self.assertEqual(len(codes), 23)
        self.assertIn("uk", {row["code"] for row in snapshot["unsupported_languages"]})
        self.assertNotIn("silero", str(snapshot).casefold())

    def test_profile_listed_under_its_language(self):
        source = self.tmp / "drop.wav"
        make_wav(source, 9.0)
        store = self.state.chatterbox_store()
        meta = store.create("Мой голос", "ru", source, lambda src, dst: shutil.copyfile(src, dst))
        snapshot = self.state.local_voice_snapshot()
        ru = next(row for row in snapshot["languages"] if row["code"] == "ru")
        self.assertEqual(ru["default"], meta["id"])
        self.assertEqual(ru["voices"][0]["label"], "Мой голос · Русский")
        en = next(row for row in snapshot["languages"] if row["code"] == "en")
        self.assertEqual(en["voices"], [])

    def test_start_refuses_without_install_and_without_profile(self):
        with self.assertRaisesRegex(ValueError, "установите Chatterbox"):
            self.state.start_local_voice({"language": "ru"})

    def test_upload_without_ffmpeg_gives_a_clear_message(self):
        source = self.tmp / "drop.wav"
        make_wav(source, 9.0)
        original = self.state.saved_ffmpeg_path
        self.state.saved_ffmpeg_path = lambda: str(self.tmp / "no-such-ffmpeg")
        try:
            import flowbatch.web_server as web_server

            real_find = web_server.find_ffmpeg
            web_server.find_ffmpeg = lambda configured=None: None
            try:
                with self.assertRaisesRegex(ValueError, "ffmpeg"):
                    self.state.create_chatterbox_profile("Голос", "ru", source)
            finally:
                web_server.find_ffmpeg = real_find
        finally:
            self.state.saved_ffmpeg_path = original

    def test_delete_and_audio_of_a_profile(self):
        source = self.tmp / "drop.wav"
        make_wav(source, 9.0)
        meta = self.state.chatterbox_store().create("Голос", "en", source, lambda src, dst: shutil.copyfile(src, dst))
        audio = self.state.chatterbox_profile_audio(meta["id"])["audio"]
        self.assertTrue(audio.startswith("data:audio/wav;base64,"))
        self.state.delete_chatterbox_profile(meta["id"])
        self.assertEqual(self.state.chatterbox_store().list(), [])
        with self.assertRaises(cp.ProfileError):
            self.state.chatterbox_profile_audio(meta["id"])


@unittest.skipUnless(FFMPEG, "ffmpeg is not installed in this environment")
class FfmpegConversionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_stereo_44k_is_converted_to_mono_24k_wav(self):
        source = self.tmp / "clip.wav"
        result = subprocess.run(
            [FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=8", "-ac", "2", "-ar", "44100", str(source)],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        target = self.tmp / "reference.wav"
        cp.convert_to_reference_wav(FFMPEG, source, target)
        with wave.open(str(target), "rb") as wav:
            self.assertEqual(wav.getnchannels(), 1)
            self.assertEqual(wav.getframerate(), 24000)
        self.assertAlmostEqual(cp.wav_duration_seconds(target), 8.0, delta=0.2)

    def test_damaged_file_is_reported(self):
        source = self.tmp / "broken.wav"
        source.write_bytes(b"not audio at all")
        with self.assertRaisesRegex(cp.ProfileError, "ffmpeg|Не удалось"):
            cp.convert_to_reference_wav(FFMPEG, source, self.tmp / "out.wav")


if __name__ == "__main__":
    unittest.main()
