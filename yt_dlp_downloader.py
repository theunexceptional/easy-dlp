#!/usr/bin/env python3
"""
yt-dlp Downloader - a friendly front end for yt-dlp.
Original idea and script by Bhavya Khandelwal.

Requirements:
    pip install rich
    yt-dlp  (yt-dlp.exe next to this script, on PATH, or `pip install yt-dlp`)
    ffmpeg  (needed for merging video+audio, audio conversion, embedding, clips)
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path

try:
    from rich import box
    from rich.console import Console
    from rich.markup import escape
    from rich.panel import Panel
    from rich.progress import (BarColumn, Progress, SpinnerColumn,
                               TaskProgressColumn, TextColumn)
    from rich.prompt import Confirm, Prompt
    from rich.table import Table
except ImportError:
    sys.exit("This app needs the 'rich' package. Install it with:  pip install rich")

APP_NAME = "yt-dlp Downloader"
AUTHOR = "Bhavya Khandelwal"
BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
HISTORY_FILE = BASE_DIR / "history.jsonl"

console = Console()

# --------------------------------------------------------------------------- #
# Choices
# --------------------------------------------------------------------------- #
QUALITIES = [
    ("Best available", None),
    ("4K (2160p)", 2160),
    ("2K (1440p)", 1440),
    ("1080p", 1080),
    ("720p", 720),
    ("480p", 480),
]
CONTAINERS = [
    ("MP4  - most compatible", "mp4"),
    ("MKV  - most flexible (any codec)", "mkv"),
    ("WEBM - open format", "webm"),
]
AUDIO_FORMATS = [
    ("Original (no conversion, fastest)", None),
    ("MP3", "mp3"),
    ("AAC", "aac"),
    ("OPUS", "opus"),
    ("WAV (lossless, large)", "wav"),
    ("FLAC (lossless)", "flac"),
]
SPONSORBLOCK = [
    ("Off", "off"),
    ("Mark sponsor segments as chapters (non-destructive)", "mark"),
    ("Remove sponsors, intros, outros and self-promo", "remove"),
]
SUB_LANGS = [
    ("English (en)", "en"),
    ("Hindi (hi)", "hi"),
    ("English + Hindi", "en,hi"),
    ("Custom...", "custom"),
]
BROWSERS = ["none", "chrome", "firefox", "edge", "brave", "opera", "vivaldi", "safari"]

PROGRESS_MARK = "YTPROG|"
PROGRESS_TEMPLATE = (
    "download:" + PROGRESS_MARK
    + "%(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
    "%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s"
)
POSTPROCESS_TAGS = re.compile(
    r"^\[(Merger|ExtractAudio|Metadata|EmbedThumbnail|EmbedSubtitle|ModifyChapters|"
    r"SponsorBlock|SplitChapters|FixupM4a|FixupM3u8|VideoConvertor|ThumbnailsConvertor)\]"
)
URL_RE = re.compile(r"https?://[^\s,;]+")
TIME_RE = re.compile(r"^(\d+(\.\d+)?|(\d{1,2}:)?\d{1,2}:\d{2}(\.\d+)?)$")


# --------------------------------------------------------------------------- #
# Options & config
# --------------------------------------------------------------------------- #
@dataclass
class Options:
    audio_only: bool = False
    height: int | None = None          # None = best
    container: str = "mp4"
    compat_codecs: bool = True         # prefer H.264/AAC when making MP4
    audio_format: str | None = None    # None = keep original
    subs: bool = False
    sub_langs: str = "en"
    sponsorblock: str = "off"
    embed_metadata: bool = True
    embed_chapters: bool = False
    embed_thumbnail: bool = False
    split_chapters: bool = False
    clip: tuple | None = None          # (start, end) - per session, never saved
    clip_accurate: bool = False

    def quality_label(self) -> str:
        if self.audio_only:
            return "N/A"
        return next(l for l, h in QUALITIES if h == self.height).split(" (")[0]

    def format_label(self) -> str:
        if self.audio_only:
            return (self.audio_format or "original").upper() if self.audio_format else "original"
        return self.container.upper()


@dataclass
class Job:
    url: str
    title: str
    playlist: bool = False
    count: int = 1


DEFAULT_CONFIG = {
    "download_dir": str(Path.home() / "Downloads" / "yt-dlp"),
    "notify_popup": False,
    "cookies_browser": "none",
    "cookies_file": "",          # path to a Netscape-format cookies.txt (takes priority)
    "last": {},
}


def cookie_args(cfg: dict) -> list:
    """yt-dlp arguments for the chosen cookie source (cookies.txt wins over a browser)."""
    cookie_file = cfg.get("cookies_file")
    if cookie_file:
        if Path(cookie_file).is_file():
            return ["--cookies", cookie_file]
        console.print(f"[yellow]cookies file not found: {escape(cookie_file)} - ignoring it.[/]")
    if cfg.get("cookies_browser", "none") != "none":
        return ["--cookies-from-browser", cfg["cookies_browser"]]
    return []


def cookie_label(cfg: dict) -> str:
    if cfg.get("cookies_file"):
        return f"file: {cfg['cookies_file']}"
    if cfg.get("cookies_browser", "none") != "none":
        return f"browser: {cfg['cookies_browser']}"
    return "none"


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg: dict) -> None:
    try:
        CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except OSError as exc:
        console.print(f"[yellow]Could not save settings: {exc}[/]")


def options_from_config(cfg: dict) -> Options:
    known = {f.name for f in fields(Options)} - {"clip", "clip_accurate"}
    return Options(**{k: v for k, v in cfg.get("last", {}).items() if k in known})


def options_to_config(opts: Options) -> dict:
    data = asdict(opts)
    data.pop("clip", None)
    data.pop("clip_accurate", None)
    return data


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def fmt_duration(seconds) -> str:
    try:
        seconds = int(float(seconds))
    except (TypeError, ValueError):
        return "--:--"
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_size(num) -> str:
    try:
        num = float(num)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024:
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def menu(title: str, options: list, current=None, default: int = 1):
    """Numbered menu. `options` is a list of (label, value). Returns the value."""
    if current is not None or any(v is None for _, v in options):
        default = next((i for i, (_, v) in enumerate(options, 1) if v == current), default)
    console.print(f"\n[bold cyan]{title}[/]")
    for i, (label, _) in enumerate(options, 1):
        tag = "  [dim](default)[/]" if i == default else ""
        console.print(f"  [bold]{i}[/]  {label}{tag}")
    choice = Prompt.ask("Choose", choices=[str(i) for i in range(1, len(options) + 1)],
                        default=str(default), show_choices=False)
    return options[int(choice) - 1][1]


def ask_time(label: str) -> str:
    while True:
        value = Prompt.ask(label).strip()
        if TIME_RE.match(value):
            return value
        console.print("[red]Use HH:MM:SS, MM:SS or plain seconds (e.g. 1:23:45, 02:30, 90).[/]")


def notify(cfg: dict, title: str, message: str) -> None:
    console.bell()
    if cfg.get("notify_popup") and sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, message, title, 0)


def open_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.run(["open", str(path)])
    else:
        subprocess.run(["xdg-open", str(path)])


# --------------------------------------------------------------------------- #
# Tool discovery
# --------------------------------------------------------------------------- #
def find_ytdlp() -> list | None:
    for candidate in (BASE_DIR / "yt-dlp.exe", Path.cwd() / "yt-dlp.exe"):
        if candidate.exists():
            return [str(candidate)]
    found = shutil.which("yt-dlp")
    if found:
        return [found]
    if importlib.util.find_spec("yt_dlp"):
        return [sys.executable, "-m", "yt_dlp"]
    return None


def tool_version(cmd: list) -> str:
    try:
        out = subprocess.run([*cmd, "--version"], capture_output=True, text=True, timeout=15)
        return out.stdout.strip().splitlines()[0] if out.stdout.strip() else "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


# --------------------------------------------------------------------------- #
# Screens
# --------------------------------------------------------------------------- #
def show_header(ytdlp: list, cfg: dict) -> None:
    console.clear()
    ffmpeg = "[green]found[/]" if has_ffmpeg() else "[red]missing[/]"
    body = (
        f"[bold]{APP_NAME}[/]  [dim]by {AUTHOR}[/]\n"
        f"[dim]yt-dlp[/] {escape(tool_version(ytdlp))}   [dim]ffmpeg[/] {ffmpeg}\n"
        f"[dim]Saving to[/] {escape(cfg['download_dir'])}"
    )
    console.print(Panel(body, box=box.ROUNDED, border_style="cyan", padding=(1, 2)))
    if not has_ffmpeg():
        console.print("[yellow]ffmpeg wasn't found - merging video+audio, conversion, "
                      "embedding and clips will fail without it.[/]\n")


def collect_urls() -> list:
    console.print(Panel(
        "Paste one or more links (spaces, commas or lines all work).\n"
        "Use [bold]@file.txt[/] to load links from a text file.\n"
        "Press [bold]Enter[/] on an empty line when you're done.",
        title="Step 1 - Links", border_style="blue"))
    urls: list = []
    while True:
        line = Prompt.ask("[bold]Link(s)[/]" if not urls else "[bold]More links?[/] [dim](Enter to continue)[/]",
                          default="", show_default=False).strip()
        if not line:
            if urls:
                break
            console.print("[yellow]Enter at least one link, or press Ctrl+C to go back.[/]")
            continue
        if line.startswith("@"):
            try:
                line = Path(line[1:].strip('"')).read_text(encoding="utf-8")
            except OSError as exc:
                console.print(f"[red]Couldn't read that file: {exc}[/]")
                continue
        found = URL_RE.findall(line)
        if not found:
            console.print("[red]That doesn't look like a link (it should start with http:// or https://).[/]")
            continue
        new = [u for u in found if u not in urls]
        urls.extend(new)
        console.print(f"[green]+{len(new)}[/] added  [dim]({len(urls)} total)[/]")
    return urls


def fetch_info(ytdlp: list, url: str, cfg: dict) -> dict | None:
    cmd = [*ytdlp, "-J", "--flat-playlist", "--no-warnings", *cookie_args(cfg), url]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=120)
        return json.loads(out.stdout) if out.returncode == 0 and out.stdout.strip() else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def build_jobs(ytdlp: list, urls: list, cfg: dict) -> list:
    """Look up each link, confirm playlists, and return the jobs to run."""
    jobs: list = []
    for url in urls:
        with console.status(f"[cyan]Checking[/] {escape(url[:70])}"):
            info = fetch_info(ytdlp, url, cfg)
        if info is None:
            console.print(f"[yellow]![/] Couldn't read details for {escape(url)} - will still try.")
            jobs.append(Job(url, url))
            continue

        title = info.get("title") or url
        if info.get("_type") == "playlist":
            count = info.get("playlist_count") or len(info.get("entries") or [])
            has_single = "v=" in url or "youtu.be/" in url
            if Confirm.ask(f"[bold]{escape(title)}[/] is a playlist with [bold]{count}[/] videos. "
                           f"Download all of it?", default=not has_single):
                jobs.append(Job(url, title, playlist=True, count=count))
            elif has_single:
                jobs.append(Job(url, title, playlist=False))
            else:
                console.print("[dim]Skipped.[/]")
        else:
            channel = info.get("uploader") or info.get("channel") or ""
            console.print(f"[green]OK[/] {escape(title)}  [dim]{escape(channel)}  "
                          f"{fmt_duration(info.get('duration'))}[/]")
            jobs.append(Job(url, title))
    return jobs


def customize(opts: Options, single_video: bool) -> Options:
    console.print(Panel("Choose how to download.", title="Step 2 - Options", border_style="blue"))

    opts.audio_only = Confirm.ask("[bold]Audio only?[/]", default=opts.audio_only)

    if opts.audio_only:
        opts.audio_format = menu("Convert audio to:", AUDIO_FORMATS, current=opts.audio_format)
    else:
        opts.height = menu("Quality (falls back to the next best if unavailable):", QUALITIES,
                           current=opts.height)
        opts.container = menu("Output format:", CONTAINERS, current=opts.container)
        if opts.container == "mp4":
            opts.compat_codecs = Confirm.ask(
                "Prefer H.264/AAC for best device compatibility? [dim](may pick a slightly lower-bitrate stream)[/]",
                default=opts.compat_codecs)
        opts.subs = Confirm.ask("[bold]Embed subtitles?[/]", default=opts.subs)
        if opts.subs:
            lang = menu("Subtitle language:", SUB_LANGS,
                        current=opts.sub_langs if opts.sub_langs in {v for _, v in SUB_LANGS} else None)
            if lang == "custom":
                lang = Prompt.ask("Language codes, comma separated (e.g. en,es,fr)", default="en")
            opts.sub_langs = lang.replace(" ", "")

    opts.sponsorblock = menu("SponsorBlock:", SPONSORBLOCK, current=opts.sponsorblock)

    console.print("\n[bold cyan]Extras[/]")
    opts.embed_metadata = Confirm.ask("  Embed metadata (title, artist, date)?", default=opts.embed_metadata)
    opts.embed_chapters = Confirm.ask("  Embed chapters?", default=opts.embed_chapters)
    if opts.container == "webm" and not opts.audio_only:
        console.print("  [dim]Thumbnail embedding isn't supported for WEBM - skipping.[/]")
        opts.embed_thumbnail = False
    else:
        opts.embed_thumbnail = Confirm.ask("  Embed thumbnail?", default=opts.embed_thumbnail)
    opts.split_chapters = Confirm.ask("  Also split into one file per chapter?", default=opts.split_chapters)

    opts.clip = None
    if single_video and Confirm.ask("[bold]Download only a specific clip?[/]", default=False):
        start = ask_time("  Start time")
        end = ask_time("  End time")
        opts.clip = (start, end)
        opts.clip_accurate = Confirm.ask("  Frame-accurate cuts? [dim](slower, re-encodes edges)[/]",
                                         default=opts.clip_accurate)
    return opts


def options_rows(opts: Options) -> list:
    rows = [("Mode", "Audio only" if opts.audio_only else "Video + Audio")]
    if opts.audio_only:
        rows.append(("Audio format", opts.format_label()))
    else:
        rows += [("Quality", opts.quality_label()), ("Container", opts.container.upper())]
        if opts.subs:
            rows.append(("Subtitles", opts.sub_langs))
    if opts.sponsorblock != "off":
        rows.append(("SponsorBlock", opts.sponsorblock))
    extras = [n for n, on in (("metadata", opts.embed_metadata), ("chapters", opts.embed_chapters),
                              ("thumbnail", opts.embed_thumbnail), ("split chapters", opts.split_chapters)) if on]
    rows.append(("Extras", ", ".join(extras) or "none"))
    if opts.clip:
        rows.append(("Clip", f"{opts.clip[0]} -> {opts.clip[1]}"))
    return rows


def show_summary(jobs: list, opts: Options, cfg: dict) -> None:
    table = Table(box=box.SIMPLE_HEAD, show_header=False, pad_edge=False)
    table.add_column(style="dim")
    table.add_column()
    for key, value in options_rows(opts):
        table.add_row(key, str(value))
    table.add_row("Save to", escape(cfg["download_dir"]))
    items = sum(j.count if j.playlist else 1 for j in jobs)
    table.add_row("Items", f"{items} video(s) from {len(jobs)} link(s)")
    console.print(Panel(table, title="Ready to download", border_style="green"))


# --------------------------------------------------------------------------- #
# Command building & running
# --------------------------------------------------------------------------- #
def build_command(ytdlp: list, job: Job, opts: Options, cfg: dict) -> list:
    cmd = [*ytdlp, "--newline", "--no-colors", "--progress-template", PROGRESS_TEMPLATE,
           "-P", cfg["download_dir"]]

    if job.playlist:
        cmd += ["--yes-playlist", "-o",
                "%(playlist_title)s/%(playlist_index)03d - %(title)s [%(id)s].%(ext)s"]
    else:
        cmd += ["--no-playlist", "-o", "%(title)s [%(id)s].%(ext)s"]

    cmd += cookie_args(cfg)

    if opts.audio_only:
        cmd += ["-f", "ba/b"]
        if opts.audio_format:
            cmd += ["-x", "--audio-format", opts.audio_format, "--audio-quality", "0"]
    else:
        if opts.height:
            h = opts.height
            cmd += ["-f", f"bv*[height<={h}]+ba/b[height<={h}]"]
        else:
            cmd += ["-f", "bv*+ba/b"]
        if opts.container == "mp4" and opts.compat_codecs:
            cmd += ["-S", "res,vcodec:h264,acodec:m4a"]
        cmd += ["--merge-output-format", opts.container]
        if opts.subs:
            cmd += ["--write-subs", "--write-auto-subs", "--sub-langs", opts.sub_langs, "--embed-subs"]

    if opts.sponsorblock == "mark":
        cmd += ["--sponsorblock-mark", "all"]
    elif opts.sponsorblock == "remove":
        cmd += ["--sponsorblock-remove", "sponsor,intro,outro,selfpromo"]

    if opts.embed_metadata:
        cmd.append("--embed-metadata")
    if opts.embed_chapters:
        cmd.append("--embed-chapters")
    if opts.embed_thumbnail:
        cmd.append("--embed-thumbnail")
    if opts.split_chapters:
        cmd.append("--split-chapters")

    if opts.clip:
        cmd += ["--download-sections", f"*{opts.clip[0]}-{opts.clip[1]}"]
        if opts.clip_accurate:
            cmd.append("--force-keyframes-at-cuts")

    cmd.append(job.url)
    return cmd


def run_download(cmd: list) -> tuple:
    """Run yt-dlp with a live progress bar. Returns (status, last_error)."""
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace", env=env)
    except OSError as exc:
        return "failed", str(exc)

    progress = Progress(
        SpinnerColumn(),
        TextColumn("{task.description}", justify="left"),
        BarColumn(bar_width=None),
        TaskProgressColumn(),
        TextColumn("[cyan]{task.fields[speed]}"),
        TextColumn("[dim]{task.fields[eta]}"),
        console=console, transient=True,
    )
    last_error = ""
    try:
        with progress:
            task = progress.add_task("Starting...", total=None, speed="", eta="")
            for raw in proc.stdout:  # type: ignore[union-attr]
                line = raw.strip()
                if not line:
                    continue
                if line.startswith(PROGRESS_MARK):
                    done, total, est, speed, eta = (line[len(PROGRESS_MARK):].split("|") + [""] * 5)[:5]
                    total_v = to_float(total) or to_float(est)
                    if total_v:
                        progress.update(task, total=total_v, completed=to_float(done) or 0)
                    else:
                        progress.update(task, total=None)
                    sp = to_float(speed)
                    progress.update(task, speed=f"{fmt_size(sp)}/s" if sp else "",
                                    eta=f"ETA {fmt_duration(eta)}" if to_float(eta) is not None else "")
                elif line.startswith("[download] Destination:"):
                    name = Path(line.split(":", 1)[1].strip()).name
                    progress.update(task, description=escape(name[:45]), total=None, completed=0)
                elif line.startswith("ERROR"):
                    last_error = line
                    progress.console.print(f"[red]{escape(line)}[/]")
                elif line.startswith("WARNING"):
                    progress.console.print(f"[yellow]{escape(line)}[/]")
                elif POSTPROCESS_TAGS.match(line):
                    progress.update(task, description=escape(line[:45]), total=None, speed="", eta="")
                    progress.console.print(f"[dim]{escape(line)}[/]")
                elif line.startswith("[download]") and "has already been downloaded" in line:
                    progress.console.print(f"[dim]{escape(line)}[/]")
        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        proc.wait()
        return "cancelled", ""

    return ("ok", "") if proc.returncode == 0 else ("failed", last_error or f"exit code {proc.returncode}")


def append_history(job: Job, opts: Options) -> None:
    entry = {
        "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "url": job.url,
        "title": job.title,
        "mode": "Audio Only" if opts.audio_only else "Video + Audio",
        "quality": opts.quality_label(),
        "format": opts.format_label(),
        "playlist": job.playlist,
    }
    try:
        with HISTORY_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        console.print(f"[yellow]Couldn't write history: {exc}[/]")


def run_batch(ytdlp: list, jobs: list, opts: Options, cfg: dict) -> None:
    Path(cfg["download_dir"]).mkdir(parents=True, exist_ok=True)
    results: list = []
    for i, job in enumerate(jobs, 1):
        label = f"[{i}/{len(jobs)}] {job.title}" + (f" (playlist, {job.count} videos)" if job.playlist else "")
        console.rule(escape(label[:90]), style="cyan")
        status, error = run_download(build_command(ytdlp, job, opts, cfg))
        if status == "ok":
            console.print("[green]Done[/]")
            append_history(job, opts)
        elif status == "cancelled":
            console.print("[yellow]Cancelled.[/]")
        else:
            console.print(f"[red]Failed[/] {escape(error)}")
        results.append((job, status, error))
        if status == "cancelled":
            break

    table = Table(title="Summary", box=box.SIMPLE_HEAD)
    table.add_column("", width=3)
    table.add_column("Title")
    table.add_column("Result")
    icons = {"ok": "[green]OK[/]", "failed": "[red]X[/]", "cancelled": "[yellow]-[/]"}
    for job, status, error in results:
        table.add_row(icons[status], escape(job.title[:60]), "done" if status == "ok" else escape(error[:60] or status))
    console.print(table)

    ok = sum(1 for _, s, _ in results if s == "ok")
    notify(cfg, "Download finished", f"{ok} of {len(jobs)} download(s) completed.")
    if ok and Confirm.ask("Open the download folder?", default=False):
        open_folder(Path(cfg["download_dir"]))


# --------------------------------------------------------------------------- #
# Menu actions
# --------------------------------------------------------------------------- #
def action_download(ytdlp: list, cfg: dict) -> None:
    urls = collect_urls()
    console.print()
    jobs = build_jobs(ytdlp, urls, cfg)
    if not jobs:
        console.print("[yellow]Nothing to download.[/]")
        return

    opts = options_from_config(cfg)
    console.print()
    show_rows = Table(box=None, show_header=False, pad_edge=False)
    show_rows.add_column(style="dim")
    show_rows.add_column()
    for k, v in options_rows(opts):
        show_rows.add_row(k, str(v))
    console.print(Panel(show_rows, title="Your last-used settings", border_style="blue"))

    if not Confirm.ask("[bold]Use these settings?[/]", default=True):
        opts = customize(opts, single_video=len(jobs) == 1 and not jobs[0].playlist)

    cfg["last"] = options_to_config(opts)
    save_config(cfg)

    console.print()
    show_summary(jobs, opts, cfg)
    if Confirm.ask("[bold]Start download?[/]", default=True):
        run_batch(ytdlp, jobs, opts, cfg)


def action_history() -> None:
    entries: list = []
    try:
        for line in HISTORY_FILE.read_text(encoding="utf-8").splitlines():
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        pass
    if not entries:
        console.print("[dim]No downloads yet.[/]")
        return

    table = Table(title=f"Recent downloads (latest {min(20, len(entries))} of {len(entries)})", box=box.SIMPLE_HEAD)
    for col in ("Date", "Title", "Mode", "Quality", "Format"):
        table.add_column(col)
    for e in reversed(entries[-20:]):
        title = e.get("title", e.get("url", ""))
        table.add_row(e.get("date", ""), escape(title[:50]), e.get("mode", ""),
                      e.get("quality", ""), e.get("format", ""))
    console.print(table)
    if Confirm.ask("Clear history?", default=False):
        HISTORY_FILE.unlink(missing_ok=True)
        console.print("[green]History cleared.[/]")


def pick_cookies(cfg: dict) -> tuple:
    """Ask for a cookie source. Returns (cookies_file, cookies_browser)."""
    current = ("file" if cfg.get("cookies_file")
               else "browser" if cfg.get("cookies_browser", "none") != "none" else "none")
    mode = menu("Cookie source:", [
        ("None", "none"),
        ("cookies.txt file (works with any browser)", "file"),
        ("Read directly from a supported browser", "browser"),
    ], current=current)

    if mode == "none":
        return "", "none"
    if mode == "browser":
        return "", menu("Read cookies from:", [(b, b) for b in BROWSERS if b != "none"],
                        current=cfg.get("cookies_browser"))

    local = BASE_DIR / "cookies.txt"
    default = cfg.get("cookies_file") or (str(local) if local.exists() else "")
    prompt = "Path to cookies.txt"
    raw = Prompt.ask(prompt, default=default) if default else Prompt.ask(prompt)
    path = Path(raw.strip().strip('"')).expanduser()
    if not path.is_file():
        console.print(f"[red]That file doesn't exist: {escape(str(path))}[/] - cookie setting unchanged.")
        return cfg.get("cookies_file", ""), cfg.get("cookies_browser", "none")
    return str(path), "none"


def action_settings(cfg: dict) -> None:
    while True:
        console.print(Panel(
            f"Download folder : {escape(cfg['download_dir'])}\n"
            f"Cookies         : {escape(cookie_label(cfg))}  [dim](for age-restricted / members-only videos)[/]\n"
            f"Finish popup    : {'on' if cfg['notify_popup'] else 'off'}  [dim](Windows only)[/]",
            title="Settings", border_style="cyan"))
        choice = menu("What would you like to change?", [
            ("Download folder", "dir"),
            ("Cookies (cookies.txt or browser)", "cookies"),
            ("Toggle finish popup", "popup"),
            ("Reset saved download options", "reset"),
            ("Back", "back"),
        ], default=5)
        if choice == "back":
            return
        if choice == "dir":
            new = Prompt.ask("Folder path", default=cfg["download_dir"])
            path = Path(new.strip('"')).expanduser()
            try:
                path.mkdir(parents=True, exist_ok=True)
                cfg["download_dir"] = str(path)
            except OSError as exc:
                console.print(f"[red]Can't use that folder: {exc}[/]")
        elif choice == "cookies":
            cfg["cookies_file"], cfg["cookies_browser"] = pick_cookies(cfg)
        elif choice == "popup":
            cfg["notify_popup"] = not cfg["notify_popup"]
        elif choice == "reset":
            cfg["last"] = {}
            console.print("[green]Download options reset to defaults.[/]")
        save_config(cfg)


def action_update(ytdlp: list) -> None:
    console.print("[cyan]Updating yt-dlp...[/]\n")
    if ytdlp[0] == sys.executable:
        subprocess.run([sys.executable, "-m", "pip", "install", "-U", "yt-dlp"])
    else:
        subprocess.run([*ytdlp, "-U"])


def main() -> None:
    ytdlp = find_ytdlp()
    if not ytdlp:
        console.print(Panel("yt-dlp wasn't found.\nPut [bold]yt-dlp.exe[/] next to this script, add it to PATH, "
                            "or run [bold]pip install yt-dlp[/].", title="Missing dependency", border_style="red"))
        sys.exit(1)

    cfg = load_config()
    try:
        while True:
            show_header(ytdlp, cfg)
            choice = menu("Main menu", [
                ("Download videos", "download"),
                ("Download history", "history"),
                ("Open download folder", "open"),
                ("Settings", "settings"),
                ("Update yt-dlp", "update"),
                ("Quit", "quit"),
            ])
            if choice == "quit":
                break
            try:
                console.print()
                if choice == "download":
                    action_download(ytdlp, cfg)
                elif choice == "history":
                    action_history()
                elif choice == "open":
                    open_folder(Path(cfg["download_dir"]))
                elif choice == "settings":
                    action_settings(cfg)
                elif choice == "update":
                    action_update(ytdlp)
            except KeyboardInterrupt:
                console.print("\n[yellow]Cancelled - back to menu.[/]")
            if choice != "open":
                Prompt.ask("\n[dim]Press Enter to return to the menu[/]", default="", show_default=False)
    except (KeyboardInterrupt, EOFError):
        pass
    console.print("\n[cyan]Goodbye![/]")


if __name__ == "__main__":
    main()