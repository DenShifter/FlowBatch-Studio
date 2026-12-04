"""In-app update (1.16.2): look up the newest GitHub release, download FlowBatchStudio.exe, check its SHA-256
when the release has a checksum file, and start the new exe as an installer helper.

Nothing here touches Windows-only APIs: the helper start is a plain Popen, and the update decision is pure logic."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Callable

from . import __version__

APP_EXE_NAME = "FlowBatchStudio.exe"
CHECKSUM_SUFFIX = ".sha256"
MAX_DOWNLOAD_BYTES = 300 * 1024 * 1024
USER_AGENT = "FlowBatchStudio-updater"
API_TEMPLATE = "https://api.github.com/repos/{repo}/releases/latest"
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


class UpdateError(Exception):
    """A message the user can read in the interface."""


def current_version() -> str:
    return __version__


def parse_version(text: str) -> tuple[int, int, int] | None:
    match = _VERSION_RE.search(str(text or ""))
    if not match:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def is_newer(latest: str, current: str) -> bool:
    new = parse_version(latest)
    old = parse_version(current)
    return new is not None and old is not None and new > old


DEFAULT_UPDATE_REPO = ""  # owner/repo of the GitHub repository with the releases, set before the first release


def configured_repo(settings: dict | None = None) -> str:
    """owner/repo from FLOWBATCH_UPDATE_REPO, settings.json (update_repo) or DEFAULT_UPDATE_REPO. Empty when not set."""
    raw = (os.environ.get("FLOWBATCH_UPDATE_REPO") or str((settings or {}).get("update_repo") or "")
           or DEFAULT_UPDATE_REPO)
    raw = raw.strip().strip("/")
    return raw if REPO_PATTERN.match(raw) else ""


def release_from_json(data: dict, repo: str) -> dict:
    """Picks the exe and its optional .sha256 out of a GitHub release object."""
    if not isinstance(data, dict):
        raise UpdateError("GitHub вернул неожиданный ответ.")
    tag = str(data.get("tag_name") or "")
    version = parse_version(tag)
    if version is None:
        raise UpdateError(f"в релизе {tag or '—'} нет номера версии.")
    assets = data.get("assets") or []
    exe = next((a for a in assets if str(a.get("name") or "") == APP_EXE_NAME), None)
    if exe is None or not str(exe.get("browser_download_url") or "").startswith("https://"):
        raise UpdateError(f"в релизе {tag} нет файла {APP_EXE_NAME}.")
    checksum = next((a for a in assets if str(a.get("name") or "") == APP_EXE_NAME + CHECKSUM_SUFFIX), None)
    return {
        "repo": repo,
        "tag": tag,
        "version": ".".join(str(part) for part in version),
        "exe_url": exe["browser_download_url"],
        "exe_size": int(exe.get("size") or 0),
        "sha_url": (checksum or {}).get("browser_download_url") or None,
        "page_url": str(data.get("html_url") or f"https://github.com/{repo}/releases"),
        "notes": str(data.get("body") or "")[:2000],
    }


def fetch_latest_release(repo: str, opener: Callable = urllib.request.urlopen) -> dict:
    if not repo:
        raise UpdateError("Не указан репозиторий для обновлений (update_repo в настройках).")
    request = urllib.request.Request(
        API_TEMPLATE.format(repo=repo),
        headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"},
    )
    try:
        with opener(request, timeout=15) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - any network or JSON failure becomes a readable message
        raise UpdateError(f"Не удалось проверить обновления: {exc}") from exc
    return release_from_json(data, repo)


def check_for_update(repo: str, opener: Callable = urllib.request.urlopen, current: str | None = None) -> dict:
    """Answer for the interface. Never raises: a failure is returned as «error»."""
    now = current or current_version()
    base = {"current": now, "repo": repo, "configured": bool(repo), "available": False,
            "latest": None, "notes": "", "page_url": None, "error": ""}
    if not repo:
        base["error"] = "Обновления не настроены: укажите репозиторий в настройках (update_repo)."
        return base
    try:
        release = fetch_latest_release(repo, opener)
    except UpdateError as exc:
        base["error"] = str(exc)
        return base
    base.update(latest=release["version"], notes=release["notes"], page_url=release["page_url"],
                available=is_newer(release["version"], now))
    return base


def _read_checksum(url: str, opener: Callable) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with opener(request, timeout=15) as response:
        text = response.read().decode("utf-8", errors="replace").strip()
    token = text.split()[0] if text else ""
    if not re.fullmatch(r"[0-9a-fA-F]{64}", token):
        raise UpdateError("Файл контрольной суммы повреждён.")
    return token.lower()


def download_update(release: dict, destination: Path, opener: Callable = urllib.request.urlopen) -> Path:
    """Downloads FlowBatchStudio.exe into destination. Checks SHA-256 when the release has a checksum file."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    expected = _read_checksum(release["sha_url"], opener) if release.get("sha_url") else None
    digest = hashlib.sha256()
    total = 0
    request = urllib.request.Request(release["exe_url"], headers={"User-Agent": USER_AGENT})
    try:
        with opener(request, timeout=60) as response, open(destination, "wb") as handle:
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise UpdateError("Файл обновления слишком большой. Загрузка остановлена.")
                digest.update(chunk)
                handle.write(chunk)
    except UpdateError:
        destination.unlink(missing_ok=True)
        raise
    except OSError as exc:
        destination.unlink(missing_ok=True)
        raise UpdateError(f"Не удалось скачать обновление: {exc}") from exc
    if total < 1024 * 1024:
        destination.unlink(missing_ok=True)
        raise UpdateError("Скачанный файл слишком мал для FlowBatch Studio.")
    if expected is not None and digest.hexdigest() != expected:
        destination.unlink(missing_ok=True)
        raise UpdateError("Контрольная сумма не совпала: файл повреждён или подменён. Обновление отменено.")
    return destination


def update_workdir() -> Path:
    return Path(tempfile.gettempdir()) / "flowbatch-update"


def helper_args(new_exe: Path, install_dir: Path) -> list[str]:
    """The command the new exe runs to install itself over the old copy (no window, no wizard)."""
    return [str(new_exe), "--silent-install", "--target", str(install_dir), "--relaunch"]


def start_update_helper(new_exe: Path, install_dir: Path) -> None:
    flags = 0
    if sys.platform == "win32":
        flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(
        helper_args(new_exe, install_dir), cwd=str(update_workdir()),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        close_fds=True, creationflags=flags,
    )


def installed_exe() -> Path | None:
    """Set by the launcher when the studio runs from an installed copy (has the install marker)."""
    raw = os.environ.get("FLOWBATCH_INSTALLED_EXE", "")
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_file() else None
