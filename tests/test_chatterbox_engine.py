import shutil
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from flowbatch import chatterbox_engine as engine  # noqa: E402
from flowbatch.chatterbox_engine import ChatterboxError, ChatterboxInstall, ChatterboxVoice, ChatterboxWorker  # noqa: E402
from flowbatch.local_tts import LocalVoiceJob  # noqa: E402

FAKE_ENV = {"FLOWBATCH_CHATTERBOX_FAKE": "1"}


def fake_worker(workspace: Path) -> ChatterboxWorker:
    # The fake mode needs no venv and no model: the worker writes silence of the right length.
    return ChatterboxWorker(
        workspace,
        command=[sys.executable, "-u", str(engine.WORKER_SCRIPT)],
        env_extra=FAKE_ENV,
    )


class DeviceAndStressTests(unittest.TestCase):
    def test_chosen_sampling_settings(self):
        from flowbatch import chatterbox_worker

        self.assertEqual(chatterbox_worker.TEMPERATURE, 0.6)
        self.assertTrue(chatterbox_worker.HALF)

    def test_fake_worker_reports_device_and_prepares_stress(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            worker = fake_worker(tmp)
            try:
                self.assertEqual(worker.device, "fake")
                worker.prepare_stress()
            finally:
                worker.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_running_note_names_the_device(self):
        class Stub:
            device = "cpu"

        voice = ChatterboxVoice(Stub(), "ru", Path("ref.wav"))
        self.assertIn("процессор", voice.running_note)
        Stub.device = "cuda"
        Stub.free_gb = 3.2
        self.assertIn("видеокарта NVIDIA, свободно 3.2 ГБ", voice.running_note)
        Stub.free_gb = 0.3
        self.assertIn("мало", voice.running_note)

    def test_failed_load_stops_the_child_process(self):
        from unittest import mock

        tmp = Path(tempfile.mkdtemp())
        created = []
        real_popen = engine.subprocess.Popen

        def spy(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            created.append(proc)
            return proc

        try:
            with mock.patch.object(engine.subprocess, "Popen", side_effect=spy):
                with self.assertRaises(ChatterboxError):
                    ChatterboxWorker(
                        tmp,
                        command=[sys.executable, "-c", "import time; time.sleep(60)"],
                        load_timeout=1,
                    )
            self.assertTrue(created)
            self.assertIsNotNone(created[0].poll())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class EnginePathsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        # The engine works in a temporary folder for these tests.
        self.saved = (engine.ENGINE_ROOT, engine.ENGINE_DIR, engine.MODEL_CACHE)
        engine.ENGINE_ROOT = self.tmp / "tts_local"
        engine.ENGINE_DIR = engine.ENGINE_ROOT / "chatterbox"
        engine.MODEL_CACHE = engine.ENGINE_ROOT / "huggingface"

    def tearDown(self):
        engine.ENGINE_ROOT, engine.ENGINE_DIR, engine.MODEL_CACHE = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_everything_lives_in_the_program_folder_not_in_the_workspace(self):
        folder = engine.engine_dir(self.tmp / "data")
        self.assertEqual(folder, engine.ENGINE_DIR)
        self.assertTrue(str(engine.venv_python(self.tmp / "data")).startswith(str(folder / "venv")))

    def test_model_process_downloads_into_the_program_folder(self):
        env = engine.worker_env({"FLOWBATCH_CHATTERBOX_FAKE": "1"})
        self.assertEqual(env["HF_HOME"], str(engine.MODEL_CACHE))
        self.assertEqual(env["FLOWBATCH_CHATTERBOX_FAKE"], "1")
        self.assertEqual(env["PYTHONUTF8"], "1")

    def test_installed_needs_both_the_venv_python_and_the_marker(self):
        self.assertFalse(engine.installed(self.tmp))
        python = engine.venv_python(self.tmp)
        python.parent.mkdir(parents=True)
        python.write_text("", encoding="utf-8")
        self.assertFalse(engine.installed(self.tmp))
        (engine.engine_dir(self.tmp) / engine.MARKER_NAME).write_text("{}", encoding="utf-8")
        self.assertTrue(engine.installed(self.tmp))

    def test_worker_refuses_to_start_when_not_installed(self):
        with self.assertRaisesRegex(ChatterboxError, "не установлен"):
            ChatterboxWorker(self.tmp)

    def test_pip_failure_is_reported_in_russian(self):
        install = ChatterboxInstall()
        with self.assertRaisesRegex(ChatterboxError, "Не удалось установить пакеты"):
            install._pip(Path(sys.executable), "--this-option-does-not-exist-xyz")


class FakeWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_worker_writes_a_scene_wav(self):
        worker = fake_worker(self.tmp)
        try:
            target = self.tmp / "out" / "001.wav"
            seconds = worker.synth("Привет, это проверка.", "ru", self.tmp / "ref.wav", target)
        finally:
            worker.close()
        self.assertTrue(target.is_file())
        self.assertGreater(seconds, 0.5)
        with wave.open(str(target), "rb") as wav:
            self.assertEqual(wav.getframerate(), 24000)
            self.assertGreater(wav.getnframes(), 0)

    def test_voice_wrapper_keeps_language_and_reference(self):
        worker = fake_worker(self.tmp)
        voice = ChatterboxVoice(worker, "en", self.tmp / "ref.wav")
        try:
            target = self.tmp / "002.wav"
            self.assertGreater(voice.synthesize("Hello there.", target), 0)
            self.assertTrue(target.is_file())
        finally:
            voice.close()

    def test_local_voice_job_runs_scenes_through_chatterbox(self):
        job = LocalVoiceJob()
        targets = [self.tmp / "audio" / f"{number:03d}.wav" for number in (1, 2)]
        items = [(1, "Первая сцена.", targets[0]), (2, "Вторая сцена.", targets[1])]

        def load(_key):
            return ChatterboxVoice(fake_worker(self.tmp), "en", self.tmp / "ref.wav")

        job.start(language="en", voice_key="voice-1", build_items=lambda: (items, ""), load=load)
        deadline = time.time() + 60
        while time.time() < deadline:
            state = job.snapshot()
            if state["state"] in {"done", "error", "stopped"}:
                break
            time.sleep(0.05)
        self.assertEqual(job.snapshot()["state"], "done", job.snapshot())
        self.assertTrue(all(path.is_file() for path in targets))


if __name__ == "__main__":
    unittest.main()
