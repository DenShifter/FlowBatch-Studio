"""Generate assets/flowbatch.ico from the same drawing the launcher uses for its window and tray icon.

Run from the project root:  python tools/make_icon.py   (needs Pillow)
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from flowbatch.launcher import draw_logo  # noqa: E402

ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def main() -> int:
    target = ROOT / "assets" / "flowbatch.ico"
    target.parent.mkdir(parents=True, exist_ok=True)
    master = draw_logo(256)
    master.save(target, format="ICO", sizes=[(size, size) for size in ICON_SIZES])
    print(f"written {target} ({target.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
