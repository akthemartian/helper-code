from pathlib import Path
import json
import os
import re
import subprocess
import sys
import time

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT_FOLDER = "./li_mp4_out"
DEFAULT_URL_INDEX_FILENAME = ".li2mp4_urls.json"


def load_dotenv(env_path: Path) -> None:
    """Load simple KEY=VALUE lines from a .env file into os.environ if not already set."""
    if not env_path.is_file():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def _resolve_path(raw_path: str) -> Path:
    """Resolve relative paths against the script directory; keep absolute/home paths as-is."""
    path = Path(raw_path).expanduser()
    return path if path.is_absolute() else (BASE_DIR / path)


def _env_lookup(suffix: str) -> str:
    """Look up LI2MP4_<SUFFIX> first, then fall back to MEDIA_<SUFFIX>."""
    for key in (f"LI2MP4_{suffix}", f"MEDIA_{suffix}"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    return ""


def get_output_folder() -> Path:
    """Return the output folder from LI2MP4_OUTPUT_FOLDER / MEDIA_OUTPUT_FOLDER or default."""
    raw_folder = _env_lookup("OUTPUT_FOLDER")
    return _resolve_path(raw_folder or DEFAULT_OUTPUT_FOLDER)


def get_url_index_filename() -> str:
    """Return the URL index filename from LI2MP4_URL_INDEX_FILENAME / MEDIA_URL_INDEX_FILENAME."""
    raw_name = _env_lookup("URL_INDEX_FILENAME")
    if not raw_name:
        return DEFAULT_URL_INDEX_FILENAME
    return Path(raw_name).name or DEFAULT_URL_INDEX_FILENAME


def get_cookiefile_config() -> str | None:
    """Return cookiefile path from LI2MP4_COOKIES_FILE / MEDIA_COOKIES_FILE if set and existing."""
    cookie_file = _env_lookup("COOKIES_FILE")
    if not cookie_file:
        return None
    expanded = _resolve_path(cookie_file)
    if expanded.is_file():
        return str(expanded)
    print(f"Warning: cookie file not found at {expanded}; continuing without cookiefile.")
    return None


def _load_url_index(folder: Path, index_filename: str | None = None) -> dict[str, str]:
    """Return mapping of normalized LinkedIn URL -> saved MP4 filename in folder."""
    filename = index_filename or get_url_index_filename()
    index_path = folder / filename
    if not index_path.is_file():
        return {}
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_url_index(folder: Path, index: dict[str, str], index_filename: str | None = None) -> None:
    """Persist URL -> saved MP4 filename mapping in folder."""
    filename = index_filename or get_url_index_filename()
    index_path = folder / filename
    index_path.write_text(json.dumps(index, indent=2), encoding="utf-8")


def _normalize_linkedin_url(url: str) -> str:
    """Normalize LinkedIn post/activity/UGC URLs so duplicate checks match reliably."""
    cleaned = url.strip()
    base, _, _ = cleaned.partition("?")
    base = base.rstrip("/")

    urn_match = re.search(r"urn:li:(activity|ugcPost|share):([A-Za-z0-9_-]+)", base)
    if urn_match:
        return f"https://www.linkedin.com/feed/update/urn:li:{urn_match.group(1)}:{urn_match.group(2)}"

    activity_slug_match = re.search(r"linkedin\.com/posts/([^/?#]+)", base)
    if activity_slug_match:
        return f"https://www.linkedin.com/posts/{activity_slug_match.group(1)}"

    return base


def find_existing_url_match(
    url: str,
    output_folder: Path,
    index_filename: str | None = None,
) -> Path | None:
    """Return existing MP4 path if url matches a previously downloaded video in output_folder."""
    normalized = _normalize_linkedin_url(url)
    index = _load_url_index(output_folder, index_filename=index_filename)

    for key in (normalized, url.strip()):
        matched_filename = index.get(key)
        if matched_filename:
            candidate = output_folder / matched_filename
            if candidate.is_file():
                return candidate
    return None


def _build_ytdlp_cmd(url: str, cookie_path: str | None) -> list[str]:
    """Build the python -m yt_dlp command for LinkedIn MP4 downloads."""
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--retries",
        "5",
        "--fragment-retries",
        "5",
        "--socket-timeout",
        "30",
        "-f",
        "bv*+ba/b",
        "--merge-output-format",
        "mp4",
        "--remux-video",
        "mp4",
    ]
    if cookie_path:
        cmd.extend(["--cookies", cookie_path])
    cmd.append(url)
    return cmd


def _run_ytdlp_cli(url: str, target_dir: Path, cookie_path: str | None) -> tuple[bool, str]:
    """Execute python -m yt_dlp inside target_dir and stream its output live."""
    cmd = _build_ytdlp_cmd(url, cookie_path)
    captured_lines: list[str] = []

    proc = subprocess.Popen(
        cmd,
        cwd=str(target_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        print(line, end="")
        captured_lines.append(line)

    rc = proc.wait()
    return rc == 0, "".join(captured_lines)


def _locate_saved_mp4(target_dir: Path, output_text: str, before_mtimes: dict[Path, float]) -> Path | None:
    """Find the .mp4 file created or updated in target_dir during the run."""
    for pattern in (
        r"\[VideoRemuxer\].*?Destination:\s*(.+)$",
        r"\[Merger\]\s+Merging formats into\s+\"(.+?)\"$",
    ):
        match = re.search(pattern, output_text, flags=re.MULTILINE)
        if match:
            dest = (target_dir / match.group(1).strip()).resolve()
            if dest.is_file():
                return dest

    download_match = re.search(r"\[download\]\s+Destination:\s*(.+)$", output_text, flags=re.MULTILINE)
    if download_match:
        dl_path = (target_dir / download_match.group(1).strip()).resolve()
        for candidate in (
            Path(f"{dl_path}.mp4") if dl_path.suffix.lower() != ".mp4" else dl_path,
            dl_path.with_suffix(".mp4"),
        ):
            if candidate.is_file():
                return candidate

    changed: list[Path] = []
    for candidate in target_dir.glob("*.mp4"):
        try:
            mtime = candidate.stat().st_mtime
        except OSError:
            continue
        prev = before_mtimes.get(candidate)
        if prev is None or mtime > prev:
            changed.append(candidate)

    if changed:
        return max(changed, key=lambda p: p.stat().st_mtime)

    all_mp4 = [p for p in target_dir.glob("*.mp4") if p.is_file()]
    return max(all_mp4, key=lambda p: p.stat().st_mtime) if all_mp4 else None


def linkedin_to_mp4(
    url: str,
    output_folder: str | Path | None = None,
    url_index_filename: str | None = None,
) -> tuple[Path, str]:
    """Download a LinkedIn video via python -m yt_dlp and merge/remux to MP4."""
    target_dir = Path(output_folder).expanduser() if output_folder is not None else get_output_folder()
    target_dir.mkdir(parents=True, exist_ok=True)
    index_name = url_index_filename or get_url_index_filename()

    existing_file = find_existing_url_match(url, target_dir, index_filename=index_name)
    if existing_file is not None:
        print(f"the video already exists in your folder {target_dir}")
        return existing_file, "Cached"

    before_mtimes: dict[Path, float] = {}
    for item in target_dir.glob("*.mp4"):
        try:
            before_mtimes[item] = item.stat().st_mtime
        except OSError:
            pass

    cookie_path = get_cookiefile_config()
    ok, output_text = _run_ytdlp_cli(url, target_dir, cookie_path)

    if not ok and cookie_path:
        print("Cookie-backed run failed; retrying without cookies...")
        ok, output_text = _run_ytdlp_cli(url, target_dir, None)

    if not ok:
        raise RuntimeError("yt-dlp command exited with a non-zero status.")

    mp4_path = _locate_saved_mp4(target_dir, output_text, before_mtimes)
    if mp4_path is None or not mp4_path.is_file():
        raise RuntimeError("yt-dlp finished, but no .mp4 file was found in the output folder.")

    index = _load_url_index(target_dir, index_filename=index_name)
    for key in {_normalize_linkedin_url(url), url.strip()}:
        if key:
            index[key] = mp4_path.name
    _save_url_index(target_dir, index, index_filename=index_name)

    return mp4_path, "Remuxed MP4"


def _format_size_mb(file_path: Path) -> str:
    """Return human-readable file size in MB."""
    try:
        size_mb = file_path.stat().st_size / (1024 * 1024)
        return f"{size_mb:.2f} MB"
    except OSError:
        return "unknown size"


def _print_loop_banner(
    saved_file: Path | None,
    quality_summary: str,
    elapsed_sec: float,
    videos_processed: int,
) -> None:
    """Print a stylized end-of-loop summary card in the terminal."""
    cyan = "\033[96m"
    green = "\033[92m"
    yellow = "\033[93m"
    dim = "\033[2m"
    bold = "\033[1m"
    reset = "\033[0m"

    width = 62
    border = f"{cyan}{'─' * width}{reset}"

    print(f"\n{border}")
    if saved_file and saved_file.is_file():
        size_str = _format_size_mb(saved_file)
        print(
            f"{green}{bold}  ◈ LI MP4 READY{reset}  "
            f"{dim}| {quality_summary} | {elapsed_sec:.1f}s | Session #{videos_processed}{reset}"
        )
        print(f"  {bold}File:{reset} {saved_file.name} {dim}({size_str}){reset}")
        print(f"  {bold}Path:{reset} {saved_file.parent}")
    else:
        print(
            f"{yellow}{bold}  ◈ LOOP COMPLETE{reset}  "
            f"{dim}| {elapsed_sec:.1f}s | No new MP4 saved{reset}"
        )
    print(f"{dim}  Next: paste a LinkedIn video URL, or type 'q' / 'exit' to quit.{reset}")
    print(f"{border}\n")


if __name__ == "__main__":
    load_dotenv(BASE_DIR / ".env")
    load_dotenv(Path(".env"))

    out_dir = get_output_folder()
    index_name = get_url_index_filename()
    active_cookie = get_cookiefile_config()
    videos_processed = 0

    print("\033[96m\033[1m=== LI2MP4 STUDIO (MAX QUALITY) ===\033[0m")
    print(f"Output folder : {out_dir.resolve()}")
    print(f"URL index file: {index_name}")
    print(f"Cookies       : {active_cookie or 'none (public/anonymous)'}")
    print("Type 'q' or 'exit' (or press Ctrl+C) to quit.\n")

    try:
        while True:
            user_input = input("Enter LinkedIn video URL: ").strip()
            if user_input.lower() in {"q", "quit", "exit"}:
                print("\nSession ended. Enjoy your clips!")
                break

            if not user_input:
                continue

            start_ts = time.perf_counter()
            saved_file: Path | None = None
            quality_summary = "Unknown"
            try:
                saved_file, quality_summary = linkedin_to_mp4(
                    url=user_input,
                    output_folder=out_dir,
                    url_index_filename=index_name,
                )
            except Exception as exc:
                print(f"Download failed: {exc}")

            elapsed = time.perf_counter() - start_ts

            if saved_file:
                videos_processed += 1
                print("Saved MP4:", saved_file)

            _print_loop_banner(
                saved_file=saved_file,
                quality_summary=quality_summary,
                elapsed_sec=elapsed,
                videos_processed=videos_processed,
            )
    except KeyboardInterrupt:
        print("\nInterrupted. Enjoy your clips!")