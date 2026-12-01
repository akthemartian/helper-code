from pathlib import Path
import curses
import json
import os
import sys
import time
import yt_dlp

DEFAULT_URL_INDEX_FILENAME = ".yt2mp3_urls.json"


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


def get_output_folder() -> Path:
    """Return the output folder from YT2MP3_OUTPUT_FOLDER in .env or environment."""
    raw_folder = os.environ.get("YT2MP3_OUTPUT_FOLDER", "").strip()
    if raw_folder:
        return Path(raw_folder).expanduser()
    return Path("./yt2mp3_out")


def get_url_index_filename() -> str:
    """Return the URL index filename from YT2MP3_URL_INDEX_FILENAME in .env or environment."""
    raw_name = os.environ.get("YT2MP3_URL_INDEX_FILENAME", "").strip()
    if not raw_name:
        return DEFAULT_URL_INDEX_FILENAME
    return Path(raw_name).name or DEFAULT_URL_INDEX_FILENAME


def _load_url_index(folder: Path, index_filename: str | None = None) -> dict[str, str]:
    """Return mapping of normalized URL -> saved MP3 filename in folder."""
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
    """Persist URL -> saved MP3 filename mapping in folder."""
    filename = index_filename or get_url_index_filename()
    index_path = folder / filename
    index_path.write_text(json.dumps(index, indent=2), encoding="utf-8")


def _normalize_youtube_url(url: str) -> str:
    """Normalize common YouTube URL forms so matching URLs compare consistently."""
    cleaned = url.strip()
    if "youtu.be/" in cleaned:
        video_id = cleaned.split("youtu.be/", 1)[1].split("?", 1)[0].split("&", 1)[0].strip("/")
        if video_id:
            return f"https://www.youtube.com/watch?v={video_id}"
    if "watch?v=" in cleaned:
        after_v = cleaned.split("watch?v=", 1)[1]
        video_id = after_v.split("&", 1)[0].strip()
        if video_id:
            return f"https://www.youtube.com/watch?v={video_id}"
    return cleaned


def find_existing_url_match(
    url: str,
    output_folder: Path,
    index_filename: str | None = None,
) -> Path | None:
    """Return existing MP3 path if url matches a previously downloaded track in output_folder."""
    normalized = _normalize_youtube_url(url)
    index = _load_url_index(output_folder, index_filename=index_filename)

    matched_filename = index.get(normalized) or index.get(url.strip())
    if matched_filename:
        candidate = output_folder / matched_filename
        if candidate.is_file():
            return candidate
    return None


def _format_duration(seconds: float | int | None) -> str:
    """Format seconds as MM:SS or HH:MM:SS."""
    if not seconds:
        return "??:??"
    total = int(seconds)
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _fit_text(text: str, max_len: int) -> str:
    """Truncate text with ellipsis if it exceeds max_len."""
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len == 1:
        return "…"
    return text[: max_len - 1] + "…"


def search_youtube_music(music_name: str, num_results: int = 10) -> list[dict]:
    """Search YouTube for a music track and return up to num_results candidates."""
    query = f"ytsearch{num_results}:{music_name}"
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        result = ydl.extract_info(query, download=False)

    entries = [e for e in (result.get("entries") or []) if e][:num_results]
    candidates: list[dict] = []

    for entry in entries:
        video_id = entry.get("id")
        url = entry.get("url") or (f"https://www.youtube.com/watch?v={video_id}" if video_id else None)
        if not url:
            continue
        candidates.append(
            {
                "title": entry.get("title") or "Untitled",
                "uploader": entry.get("uploader") or entry.get("channel") or "Unknown",
                "duration_sec": entry.get("duration"),
                "url": url,
            }
        )

    return candidates


def _curses_picker(stdscr: "curses.window", candidates: list[dict], query: str) -> dict | None:
    curses.curs_set(0)
    stdscr.keypad(True)
    if curses.has_colors():
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)
        curses.init_pair(2, curses.COLOR_GREEN, -1)
        curses.init_pair(3, curses.COLOR_YELLOW, -1)

    selected = 0

    while True:
        stdscr.erase()
        height, width = stdscr.getmaxyx()
        safe_w = max(10, width - 1)

        header = _fit_text(
            f" YT2MP3 PICKER  •  Query: \"{query}\"  •  Top {len(candidates)} matches",
            safe_w,
        )
        help_line = _fit_text(
            " ↑/↓: Move   Enter: Convert to 320kbps MP3   Esc / q: Cancel",
            safe_w,
        )

        if height >= 4:
            attr_hdr = curses.color_pair(1) | curses.A_BOLD if curses.has_colors() else curses.A_BOLD
            stdscr.addnstr(0, 0, header, safe_w, attr_hdr)
            stdscr.addnstr(1, 0, "─" * min(safe_w, max(1, width - 1)), safe_w)

            list_start = 2
            list_end = max(list_start + 1, height - 2)
            visible_count = list_end - list_start

            scroll_offset = 0
            if selected >= visible_count:
                scroll_offset = selected - visible_count + 1

            for row_idx in range(visible_count):
                item_idx = scroll_offset + row_idx
                if item_idx >= len(candidates):
                    break
                item = candidates[item_idx]
                dur = _format_duration(item.get("duration_sec"))
                prefix = "❯ " if item_idx == selected else "  "
                meta = f" [{dur}]  •  {item['uploader']}"
                title_budget = max(8, safe_w - len(prefix) - 3 - len(meta))
                title_str = _fit_text(item["title"], title_budget)
                line = f"{prefix}{item_idx + 1:2d}. {title_str}{meta}"

                if item_idx == selected:
                    attr = (
                        curses.color_pair(2) | curses.A_BOLD | curses.A_REVERSE
                        if curses.has_colors()
                        else curses.A_BOLD | curses.A_REVERSE
                    )
                else:
                    attr = curses.A_NORMAL

                stdscr.addnstr(list_start + row_idx, 0, line.ljust(min(safe_w, len(line))), safe_w, attr)

            footer_y = height - 1
            attr_ftr = curses.color_pair(3) if curses.has_colors() else curses.A_DIM
            stdscr.addnstr(footer_y, 0, help_line, safe_w, attr_ftr)

        stdscr.refresh()
        key = stdscr.getch()

        if key == curses.KEY_UP:
            selected = (selected - 1) % len(candidates)
        elif key == curses.KEY_DOWN:
            selected = (selected + 1) % len(candidates)
        elif key in (10, 13, curses.KEY_ENTER):
            return candidates[selected]
        elif key in (27, ord("q"), ord("Q")):
            return None


def choose_video_interactive(candidates: list[dict], query: str = "") -> dict | None:
    """Let the user pick a video from candidates using Up/Down arrow keys."""
    if not candidates:
        return None

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        for idx, item in enumerate(candidates, start=1):
            dur = _format_duration(item.get("duration_sec"))
            print(f"  {idx:2d}. [{dur}] {item['title']} — {item['uploader']}")
        raw = input(f"Select 1-{len(candidates)} (or blank to cancel): ").strip()
        if not raw.isdigit():
            return None
        choice = int(raw) - 1
        return candidates[choice] if 0 <= choice < len(candidates) else None

    try:
        return curses.wrapper(_curses_picker, candidates, query)
    except curses.error:
        for idx, item in enumerate(candidates, start=1):
            dur = _format_duration(item.get("duration_sec"))
            print(f"  {idx:2d}. [{dur}] {item['title']} — {item['uploader']}")
        raw = input(f"Select 1-{len(candidates)} (or blank to cancel): ").strip()
        if not raw.isdigit():
            return None
        choice = int(raw) - 1
        return candidates[choice] if 0 <= choice < len(candidates) else None


def youtube_to_mp3(
    url: str,
    output_folder: str | Path | None = None,
    bitrate: str = "320",
    url_index_filename: str | None = None,
) -> Path:
    """Download audio from a YouTube URL, convert it to MP3, and save in output_folder."""
    target_dir = Path(output_folder).expanduser() if output_folder is not None else get_output_folder()
    target_dir.mkdir(parents=True, exist_ok=True)
    index_name = url_index_filename or get_url_index_filename()

    existing_file = find_existing_url_match(url, target_dir, index_filename=index_name)
    if existing_file is not None:
        print(f"the music already exists in your folder {target_dir}")
        return existing_file

    ydl_opts = {
        "format": "bestaudio/best",
        "noplaylist": True,
        "outtmpl": str(target_dir / "%(title)s.%(ext)s"),
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": bitrate,
            }
        ],
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        base_path = Path(ydl.prepare_filename(info))
        mp3_path = base_path.with_suffix(".mp3")

    index = _load_url_index(target_dir, index_filename=index_name)
    canonical_url = _normalize_youtube_url(info.get("webpage_url") or url)
    index[canonical_url] = mp3_path.name
    _save_url_index(target_dir, index, index_filename=index_name)

    return mp3_path


def search_and_convert_to_mp3(
    music_or_url: str,
    output_folder: str | Path | None = None,
    bitrate: str = "320",
    url_index_filename: str | None = None,
    num_results: int = 10,
) -> Path | None:
    """Find a YouTube track by name (or use a direct URL) and convert it to MP3."""
    query = music_or_url.strip()
    if not query:
        return None

    if query.startswith(("http://", "https://")):
        url = query
        print(f"Using direct URL: {url}")
    else:
        candidates = search_youtube_music(query, num_results=num_results)
        if not candidates:
            print("No matching YouTube videos found.")
            return None
        chosen = choose_video_interactive(candidates, query=query)
        if not chosen or not chosen.get("url"):
            print("Selection cancelled.")
            return None
        url = chosen["url"]
        print(f"Selected: {chosen['title']} ({chosen['uploader']})")
        print(f"URL:      {url}")

    return youtube_to_mp3(
        url=url,
        output_folder=output_folder,
        bitrate=bitrate,
        url_index_filename=url_index_filename,
    )


def _format_size_mb(file_path: Path) -> str:
    """Return human-readable file size in MB."""
    try:
        size_mb = file_path.stat().st_size / (1024 * 1024)
        return f"{size_mb:.2f} MB"
    except OSError:
        return "unknown size"


def _print_loop_banner(
    saved_file: Path | None,
    elapsed_sec: float,
    tracks_processed: int,
    bitrate: str,
) -> None:
    """Print a stylized end-of-loop summary card in the terminal."""
    cyan = "\033[96m"
    green = "\033[92m"
    yellow = "\033[93m"
    dim = "\033[2m"
    bold = "\033[1m"
    reset = "\033[0m"

    width = 56
    border = f"{cyan}{'─' * width}{reset}"

    print(f"\n{border}")
    if saved_file and saved_file.is_file():
        size_str = _format_size_mb(saved_file)
        print(
            f"{green}{bold}  ♫ TRACK READY{reset}  "
            f"{dim}| {bitrate} kbps | {elapsed_sec:.1f}s | Session #{tracks_processed}{reset}"
        )
        print(f"  {bold}File:{reset} {saved_file.name} {dim}({size_str}){reset}")
        print(f"  {bold}Path:{reset} {saved_file.parent}")
    else:
        print(
            f"{yellow}{bold}  ◈ LOOP COMPLETE{reset}  "
            f"{dim}| {elapsed_sec:.1f}s | No new MP3 saved{reset}"
        )
    print(f"{dim}  Next: enter a song name/URL, or type 'q' / 'exit' to quit.{reset}")
    print(f"{border}\n")


if __name__ == "__main__":
    load_dotenv(Path(__file__).resolve().parent / ".env")
    load_dotenv(Path(".env"))

    out_dir = get_output_folder()
    index_name = get_url_index_filename()
    bitrate = "320"
    tracks_processed = 0

    print("\033[96m\033[1m=== YT2MP3 STUDIO ===\033[0m")
    print(f"Output folder : {out_dir.resolve()}")
    print(f"URL index file: {index_name}")
    print("Type 'q' or 'exit' (or press Ctrl+C) to quit.\n")

    try:
        while True:
            user_input = input("Enter music name or YouTube URL: ").strip()
            if user_input.lower() in {"q", "quit", "exit"}:
                print("\nSession ended. Enjoy your tracks!")
                break

            start_ts = time.perf_counter()
            saved_file = search_and_convert_to_mp3(
                music_or_url=user_input,
                output_folder=out_dir,
                bitrate=bitrate,
                url_index_filename=index_name,
                num_results=10,
            )
            elapsed = time.perf_counter() - start_ts

            if saved_file:
                tracks_processed += 1
                print("Saved MP3:", saved_file)

            _print_loop_banner(
                saved_file=saved_file,
                elapsed_sec=elapsed,
                tracks_processed=tracks_processed,
                bitrate=bitrate,
            )
    except KeyboardInterrupt:
        print("\nInterrupted. Enjoy your tracks!")