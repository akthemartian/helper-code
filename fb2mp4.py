from pathlib import Path
import json
import os
import re
import time
import yt_dlp

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT_FOLDER = "./fb2mp4_out"
DEFAULT_URL_INDEX_FILENAME = ".fb2mp4_urls.json"


def load_dotenv(env_path: Path = Path(".env")) -> None:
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


def get_output_folder() -> Path:
    """Return the output folder from FB2MP4_OUTPUT_FOLDER in .env or environment."""
    raw_folder = os.environ.get("FB2MP4_OUTPUT_FOLDER", "").strip()
    if raw_folder:
        return _resolve_path(raw_folder)
    return _resolve_path(DEFAULT_OUTPUT_FOLDER)


def get_url_index_filename() -> str:
    """Return the URL index filename from FB2MP4_URL_INDEX_FILENAME in .env or environment."""
    raw_name = os.environ.get("FB2MP4_URL_INDEX_FILENAME", "").strip()
    if not raw_name:
        return DEFAULT_URL_INDEX_FILENAME
    return Path(raw_name).name or DEFAULT_URL_INDEX_FILENAME


def get_cookiefile_config() -> str | None:
    """Return cookiefile path from FB2MP4_COOKIES_FILE if set and existing."""
    cookie_file = os.environ.get("FB2MP4_COOKIES_FILE", "").strip()
    if not cookie_file:
        return None
    expanded = _resolve_path(cookie_file)
    if expanded.is_file():
        return str(expanded)
    print(f"Warning: FB2MP4_COOKIES_FILE not found at {expanded}; continuing without cookiefile.")
    return None


def _load_url_index(folder: Path, index_filename: str | None = None) -> dict[str, str]:
    """Return mapping of normalized Facebook URL -> saved MP4 filename in folder."""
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


def _normalize_facebook_url(url: str) -> str:
    """Normalize Facebook video/reel/share URLs so duplicate checks match reliably."""
    cleaned = url.strip()

    reel_match = re.search(r"facebook\.com/(?:reel|share/r)/([^/?#]+)", cleaned)
    if reel_match:
        return f"https://www.facebook.com/reel/{reel_match.group(1)}"

    share_video_match = re.search(r"facebook\.com/share/v/([^/?#]+)", cleaned)
    if share_video_match:
        return f"https://www.facebook.com/share/v/{share_video_match.group(1)}"

    watch_match = re.search(r"[?&]v=(\d+)", cleaned)
    if "facebook.com" in cleaned and watch_match:
        return f"https://www.facebook.com/watch/?v={watch_match.group(1)}"

    videos_match = re.search(r"facebook\.com/([^/]+)/videos/(\d+)", cleaned)
    if videos_match:
        owner, vid = videos_match.group(1), videos_match.group(2)
        return f"https://www.facebook.com/{owner}/videos/{vid}"

    base, _, _ = cleaned.partition("?")
    return base.rstrip("/")


def find_existing_url_match(
    url: str,
    output_folder: Path,
    index_filename: str | None = None,
) -> Path | None:
    """Return existing MP4 path if url matches a previously downloaded video in output_folder."""
    normalized = _normalize_facebook_url(url)
    index = _load_url_index(output_folder, index_filename=index_filename)

    for key in (normalized, url.strip()):
        matched_filename = index.get(key)
        if matched_filename:
            candidate = output_folder / matched_filename
            if candidate.is_file():
                return candidate
    return None


def _extract_stream_summary(info: dict) -> str:
    """Build a concise resolution/fps/codec label from yt-dlp extracted metadata."""
    width = info.get("width")
    height = info.get("height")
    fps = info.get("fps")
    vcodec = info.get("vcodec")

    if not (width and height):
        requested = info.get("requested_formats") or []
        for fmt in requested:
            if fmt.get("vcodec") and fmt.get("vcodec") != "none":
                width = width or fmt.get("width")
                height = height or fmt.get("height")
                fps = fps or fmt.get("fps")
                vcodec = vcodec or fmt.get("vcodec")
                break

    parts: list[str] = []
    if width and height:
        parts.append(f"{width}x{height}")
    elif height:
        parts.append(f"{height}p")
    if fps:
        parts.append(f"{int(fps)}fps")
    if vcodec and vcodec != "none":
        parts.append(vcodec.split(".")[0])

    return " • ".join(parts) if parts else "Best Available"


def facebook_to_mp4(
    url: str,
    output_folder: str | Path | None = None,
    url_index_filename: str | None = None,
) -> tuple[Path, str]:
    """Download a Facebook video/reel at finest available quality and merge/remux to MP4."""
    target_dir = Path(output_folder).expanduser() if output_folder is not None else get_output_folder()
    target_dir.mkdir(parents=True, exist_ok=True)
    index_name = url_index_filename or get_url_index_filename()

    existing_file = find_existing_url_match(url, target_dir, index_filename=index_name)
    if existing_file is not None:
        print(f"the video already exists in your folder {target_dir}")
        return existing_file, "Cached"

    cookie_path = get_cookiefile_config()

    ydl_opts: dict = {
        "format": "bv*+ba/b",
        "format_sort": ["res", "fps", "vbr", "abr", "proto:https"],
        "merge_output_format": "mp4",
        "noplaylist": True,
        "outtmpl": str(target_dir / "%(uploader|channel|facebook)s - %(title|id)s.%(ext)s"),
    }
    if cookie_path:
        ydl_opts["cookiefile"] = cookie_path

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if isinstance(info, dict) and "entries" in info and info["entries"]:
            info = info["entries"][0]
        base_path = Path(ydl.prepare_filename(info))
        mp4_path = base_path.with_suffix(".mp4")
        quality_summary = _extract_stream_summary(info)

    index = _load_url_index(target_dir, index_filename=index_name)
    canonical_source = info.get("webpage_url") if isinstance(info, dict) else ""
    for key in {_normalize_facebook_url(url), _normalize_facebook_url(canonical_source or "")}:
        if key:
            index[key] = mp4_path.name
    _save_url_index(target_dir, index, index_filename=index_name)

    return mp4_path, quality_summary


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
            f"{green}{bold}  ◈ FB MP4 READY{reset}  "
            f"{dim}| {quality_summary} | {elapsed_sec:.1f}s | Session #{videos_processed}{reset}"
        )
        print(f"  {bold}File:{reset} {saved_file.name} {dim}({size_str}){reset}")
        print(f"  {bold}Path:{reset} {saved_file.parent}")
    else:
        print(
            f"{yellow}{bold}  ◈ LOOP COMPLETE{reset}  "
            f"{dim}| {elapsed_sec:.1f}s | No new MP4 saved{reset}"
        )
    print(f"{dim}  Next: paste a Facebook Reel/Video URL, or type 'q' / 'exit' to quit.{reset}")
    print(f"{border}\n")


if __name__ == "__main__":
    load_dotenv(BASE_DIR / ".env")
    load_dotenv(Path(".env"))

    out_dir = get_output_folder()
    index_name = get_url_index_filename()
    active_cookie = get_cookiefile_config()
    videos_processed = 0

    print("\033[96m\033[1m=== FB2MP4 STUDIO (MAX QUALITY) ===\033[0m")
    print(f"Output folder : {out_dir.resolve()}")
    print(f"URL index file: {index_name}")
    print(f"Cookies       : {active_cookie or 'none (public/anonymous)'}")
    print("Type 'q' or 'exit' (or press Ctrl+C) to quit.\n")

    try:
        while True:
            user_input = input("Enter Facebook video/reel URL: ").strip()
            if user_input.lower() in {"q", "quit", "exit"}:
                print("\nSession ended. Enjoy your clips!")
                break

            if not user_input:
                continue

            start_ts = time.perf_counter()
            saved_file: Path | None = None
            quality_summary = "Unknown"
            try:
                saved_file, quality_summary = facebook_to_mp4(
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