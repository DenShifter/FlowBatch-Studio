"""Manual smoke check: runs the real Piper worker with a real voice model (not part of pytest).

Usage: python tests/smoke_piper_worker.py <model.onnx> <config.json> <out.wav>
"""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    model, config, out = sys.argv[1:4]
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "flowbatch.local_tts_worker"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", cwd=str(ROOT),
    )
    requests = [
        {"op": "load", "model": model, "config": config},
        {"op": "synth", "text": "Проверка локального голоса для видео.", "path": out},
        {"op": "quit"},
    ]
    for request in requests:
        proc.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        reply = proc.stdout.readline()
        print(request["op"], "->", reply.strip())
        if not reply or '"ok": false' in reply:
            break
    proc.stdin.close()
    proc.wait(timeout=60)
    stderr = proc.stderr.read()
    if stderr.strip():
        print("stderr tail:", stderr.strip().splitlines()[-3:])
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
