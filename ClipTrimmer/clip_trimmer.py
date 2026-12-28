#!/usr/bin/env python3
"""Clip Trimmer: cut a short clip out of a long recording (e.g. NVIDIA instant replays).

Usage:
    python clip_trimmer.py [video file]

The editor lists every recording in your Videos/Captures folder: pick one, export a
clip, pick the next. This window must stay open while you use it. Needs Python 3.8+ and ffmpeg/ffprobe
on PATH. No other packages.
"""
import base64
import hashlib
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
TOKEN = secrets.token_urlsafe(16)
VIDEO_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4",
               ".mkv": "video/webm", ".webm": "video/webm"}
DISCORD_LIMITS = {20: "20 MB (free)", 50: "50 MB (Nitro Basic)", 500: "500 MB (Nitro)"}

state = {"path": None, "info": None, "version": 0, "url": None, "seen": 0.0}
# Lets a second launch (e.g. dragging another clip onto the .bat) hand its file to the running copy.
INSTANCE_FILE = Path(tempfile.gettempdir()) / "clip_trimmer_instance.json"
job = {"state": "idle", "progress": 0.0, "message": "", "output": None, "version": 0, "source": None}
job_lock = threading.Lock()
dialog_requests = queue.Queue()  # file dialogs must run on the main thread


# ---------------------------------------------------------------- ffmpeg helpers

def probe(path):
    out = subprocess.run(
        [FFPROBE, "-v", "error", "-show_entries",
         "format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True).stdout
    data = json.loads(out)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        raise ValueError("No video stream found in that file.")
    num, _, den = (video.get("avg_frame_rate") or "0/1").partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 0
    return {
        "duration": float(data.get("format", {}).get("duration") or 0),
        "width": video.get("width"),
        "height": video.get("height"),
        "fps": round(fps, 3),
        "codec": video.get("codec_name"),
        "audio_tracks": sum(1 for s in streams if s.get("codec_type") == "audio"),
    }


def load_file(path):
    path = Path(path).expanduser().resolve()
    info = probe(path)
    previous = state["path"]
    state.update(path=path, info=info, version=state["version"] + 1, must_keep=[])
    if path.parent != UPLOADS:
        state["folder"] = path.parent  # where your recordings are, for finding dropped clips
    exporting = job["state"] == "running" and job["source"] == str(previous)
    if previous and previous != path and previous.parent == UPLOADS and not exporting:
        remove_quietly(previous)  # a copied-in clip we've finished with


def open_file(path):
    """Load a recording into the editor. A running export carries on with its own recording."""
    load_file(path)
    with job_lock:
        if job["state"] != "running":
            job.update(state="idle", progress=0.0, message="", output=None)


# Clips dropped onto the page that couldn't be found on disk are copied here while they're open.
UPLOADS = Path(tempfile.gettempdir()) / "clip_trimmer_uploads"


def remove_quietly(path):
    try:
        path.unlink()
    except OSError:
        pass  # still in use (Windows) or already gone; cleared next time Clip Trimmer quits


def find_on_disk(name, size):
    """Browsers don't reveal where a dropped file lives, so look for one with the same name and size
    in the usual places for recordings. Returns its path, or None."""
    home = Path.home()
    places = [(videos_folder(), 3), (home / "Videos", 3), (home / "Desktop", 1), (home / "Downloads", 1)]
    if state.get("folder"):
        places[:0] = [(state["folder"], 0), (state["folder"].parent, 2)]
    seen, budget = set(), 100_000  # stop after this many folder entries, so it's never slow
    for root, depth in places:
        try:
            root = root.resolve()
        except OSError:
            continue
        if root in seen or root == UPLOADS or not root.is_dir():
            continue
        seen.add(root)
        base = len(root.parts)
        for folder, subfolders, files in os.walk(root):
            budget -= len(files) + len(subfolders)
            if budget < 0:
                return None
            if len(Path(folder).parts) - base >= depth:
                subfolders[:] = []
            else:
                subfolders[:] = [d for d in subfolders if not d.startswith((".", "$"))]
            if name in files:
                candidate = Path(folder) / name
                try:
                    if candidate.stat().st_size == size:
                        return candidate
                except OSError:
                    pass
    return None


# Recordings are named "<Game> <date> <time>", e.g. "World of Warcraft 2026-10-15 21-58-50" or
# "Apex Legends 2026.11.02 - 20.15.33.01"; the date may also be day/month first (15.10.2026).
SEP = r"[.\-_]"
NVIDIA_NAME = re.compile(
    rf"^(?P<game>.+?)[\s_-]+(?:\d{{4}}{SEP}\d{{2}}{SEP}\d{{2}}|\d{{2}}{SEP}\d{{2}}{SEP}\d{{4}})"
    rf"(?:\s*-\s*|[\s_]+)\d{{2}}{SEP}\d{{2}}{SEP}\d{{2}}")
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def clean_name(text):
    """Make text safe to use as a file or folder name on Windows, macOS and Linux."""
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(text))
    text = re.sub(r"\s+", " ", text).strip(" .")[:120].strip(" .")
    return text + "_" if text.upper() in RESERVED else text


def game_name(src):
    m = NVIDIA_NAME.match(src.stem)
    return (clean_name(m.group("game")) if m else "") or "Other"


def videos_folder():
    if sys.platform == "win32":
        try:  # the real Videos folder, which may have been moved (e.g. into OneDrive)
            import ctypes
            import uuid
            guid = ctypes.create_string_buffer(uuid.UUID("18989B1D-99B5-455B-841C-AB7C74E4DDFC").bytes_le, 16)
            found = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(guid, 0, None, ctypes.byref(found)) == 0:
                path = found.value
                ctypes.windll.ole32.CoTaskMemFree(found)
                return Path(path)
        except Exception:
            pass
    folder = Path.home() / ("Movies" if sys.platform == "darwin" else "Videos")
    return folder if folder.is_dir() else Path.home()


def clips_folder(src):
    root = os.environ.get("CLIP_TRIMMER_FOLDER")
    return (Path(root).expanduser() if root else videos_folder() / "Clips") / game_name(src)


def captures_folder():
    """Where the recordings list comes from: Videos/Captures, unless CLIP_TRIMMER_CAPTURES says otherwise."""
    chosen = os.environ.get("CLIP_TRIMMER_CAPTURES")
    if chosen:
        return Path(chosen).expanduser()
    usual, moved = Path.home() / "Videos" / "Captures", videos_folder() / "Captures"
    return moved if moved.is_dir() and not usual.is_dir() else usual


def list_recordings():
    """Every video in the captures folder and its subfolders, newest first."""
    root = captures_folder()
    exports = os.environ.get("CLIP_TRIMMER_FOLDER")
    exports = os.path.normcase(os.path.abspath(os.path.expanduser(exports))) if exports else None
    found = []
    for folder, subfolders, files in os.walk(root):
        # Finished clips aren't recordings, if they're saved somewhere inside the captures folder.
        subfolders[:] = [d for d in subfolders if not d.startswith((".", "$"))
                         and os.path.normcase(os.path.abspath(os.path.join(folder, d))) != exports]
        for name in files:
            if os.path.splitext(name)[1].lower() not in VIDEO_TYPES or name.startswith(("~exporting", "._")):
                continue
            path = Path(folder) / name
            try:
                info = path.stat()
            except OSError:
                continue  # deleted just now
            found.append({"id": path.relative_to(root).as_posix(), "name": path.stem,
                          "size": info.st_size, "modified": info.st_mtime})
    return sorted(found, key=lambda v: v["modified"], reverse=True)


def recording_path(video_id):
    """The full path for an id from list_recordings(); refuses anything outside the captures folder."""
    root = captures_folder().resolve()
    path = (root / str(video_id)).resolve()
    if root not in path.parents or path.suffix.lower() not in VIDEO_TYPES or not path.is_file():
        raise ValueError("That recording isn't there any more.")
    return path


def move_to_bin(path):
    """Send a file to the Recycle Bin (or Trash). Raises an error if it's still there afterwards."""
    for _ in range(25):  # Windows won't move a file that's open, and the player may take a moment to let go
        try:
            os.rename(path, path)
            break
        except PermissionError:
            time.sleep(0.2)
    else:
        raise RuntimeError("Another program is using that recording. Close it there and try again.")

    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Operation(ctypes.Structure):  # SHFILEOPSTRUCTW
            _pack_ = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 1
            _fields_ = [("hwnd", wintypes.HWND), ("func", wintypes.UINT), ("source", ctypes.c_void_p),
                        ("target", ctypes.c_void_p), ("flags", ctypes.c_ushort), ("aborted", wintypes.BOOL),
                        ("mappings", ctypes.c_void_p), ("title", ctypes.c_void_p)]
        source = ctypes.create_unicode_buffer(str(path) + "\0")  # a list of files, so it needs two nulls
        ctypes.windll.user32.GetForegroundWindow.restype = wintypes.HWND
        # Delete, with undo (the bin) and no "are you sure?" or error pop-ups. WANTNUKEWARNING still asks
        # if Windows would delete the file for good, e.g. because it's too big for the bin.
        op = Operation(hwnd=ctypes.windll.user32.GetForegroundWindow(), func=3,
                       source=ctypes.addressof(source), flags=0x0040 | 0x0010 | 0x0400 | 0x4000)
        failed = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if op.aborted and path.exists():
            raise RuntimeError("Cancelled. The recording is still there.")
        if failed:
            raise RuntimeError(f"Windows couldn't move that recording to the Recycle Bin (error {failed}).")
    elif sys.platform == "darwin":
        subprocess.run(["osascript", "-e", "on run argv", "-e",
                        'tell application "Finder" to delete (POSIX file (item 1 of argv) as alias)',
                        "-e", "end run", str(path)], capture_output=True, check=True)
    else:
        subprocess.run(["gio", "trash", str(path)], capture_output=True, check=True)
    if path.exists():
        raise RuntimeError("That recording couldn't be moved to the bin.")


THUMBS = Path(tempfile.gettempdir()) / "clip_trimmer_thumbs"


def thumbnail(path):
    """A small picture from the middle of a recording, and its length. Kept in the temp folder."""
    info = path.stat()
    key = hashlib.sha256(f"{path}|{info.st_size}|{info.st_mtime_ns}".encode()).hexdigest()[:32]
    cached = THUMBS / (key + ".json")
    try:
        return json.loads(cached.read_text())
    except (OSError, ValueError):
        pass
    duration = probe(path)["duration"]
    image = subprocess.run(
        [FFMPEG, "-v", "error", "-ss", f"{duration / 2:.3f}", "-i", str(path), "-map", "0:v:0", "-frames:v", "1",
         "-vf", "scale=240:-2", "-f", "image2pipe", "-c:v", "mjpeg", "-pix_fmt", "yuvj420p", "-"],
        capture_output=True, check=True, timeout=30).stdout
    result = {"duration": duration,
              "image": "data:image/jpeg;base64," + base64.b64encode(image).decode() if image else None}
    try:
        THUMBS.mkdir(parents=True, exist_ok=True)
        part = THUMBS / f"{key}.{secrets.token_hex(3)}.part"
        part.write_text(json.dumps(result))
        os.replace(part, cached)
    except OSError:
        pass  # it'll just be made again next time
    return result


def unique_output(src, start, end, name, suffix):
    def stamp(t):
        return f"{int(t // 60)}m{int(t % 60):02d}s"
    folder = clips_folder(src)
    folder.mkdir(parents=True, exist_ok=True)
    # Build names as plain strings: NVIDIA names like "Game 2026.11.02 - 20.15.33.01" are full of dots.
    base = (clean_name(name) or f"{src.stem}_{stamp(start)}-{stamp(end)}") + suffix
    out, n = folder / (base + ".mp4"), 2
    while out.exists():
        out = folder / f"{base} ({n}).mp4"
        n += 1
    return out


def run_ffmpeg(args, duration, lo, hi, cwd=None):
    """Run ffmpeg, mapping its progress onto job['progress'] between lo and hi."""
    low = {}
    if state.get("background"):  # exports for the Clip Agent run while you play: let the game come first
        if sys.platform == "win32":
            low["creationflags"] = 0x00004000  # BELOW_NORMAL_PRIORITY_CLASS
        else:
            low["preexec_fn"] = lambda: os.nice(10)
    proc = subprocess.Popen([FFMPEG, "-hide_banner", "-v", "error", "-y", "-nostats",
                             "-progress", "pipe:1", *args],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=cwd, **low)
    for line in proc.stdout:
        m = re.match(r"out_time_(?:us|ms)=(\d+)", line)
        if m and duration > 0:
            job["progress"] = lo + (hi - lo) * min(1.0, int(m.group(1)) / 1e6 / duration)
    err = proc.stderr.read()
    if proc.wait() != 0:
        raise RuntimeError(err.strip().splitlines()[-1] if err.strip() else "ffmpeg failed")


# ---------------------------------------------------------------- idle-time detection
#
# Card games like MTG Arena are never perfectly still (ambient sparkle, glowing avatars),
# but that shimmer touches well under 1% of the screen. Real actions (casting, resolving,
# attacking) change much more. We sample a tiny greyscale copy 10 times a second and
# measure how much of it changed; long low-change stretches are thinking/reading time.

STEP = 0.1
IDLE_MODES = {"off": "Keep everything", "normal": "Cut idle time", "aggressive": "Cut idle time - Aggressive"}
IDLE_SETTINGS = {
    # change: which motion measure counts as action and how much of the screen must change (%)
    # min_gap: idle stretches shorter than this are kept; tail/lead: pause kept after/before action
    "normal": dict(change="soft", active=1.0, min_gap=1.0, tail=0.35, lead=0.25, overlays=False),
    # Ignores the cursor and button glows (stricter per-pixel test, more of the screen) and
    # squeezes pop-up windows (Graveyard, Choose One...) down to a flash as they open and close.
    "aggressive": dict(change="hard", active=3.0, min_gap=0.5, tail=0.25, lead=0.15, overlays=True),
}
# Game sound effects (an attack, a spell landing, a turn banner) are sudden jumps in volume over
# the quiet music, so a jump this big above the previous second also counts as action, along with a
# little time before it to show what caused the sound: back to the start of the last visible movement
# (e.g. the attacker tilting forward), searching up to SOUND_LOOKBACK seconds.
SOUND_RISE_DB, SOUND_PREROLL, SOUND_LOOKBACK = 12, 0.6, 2.5
# Recordings can have tiny gaps in their audio; this fills them with silence so sound stays in step
# with the video (otherwise it drifts earlier with every gap, ~0.6s by 1.5 minutes into a clip).
FILL_AUDIO_GAPS = "aresample=async=1:min_hard_comp=0.01"
MAX_PIECES = 50  # keeps the ffmpeg command comfortably under Windows' length limit


def analyze(src, start, duration, tracks=0):
    """Brightness, two motion measures (% of screen changed) and game volume (dB) for every STEP."""
    def changed(label, threshold):
        return (f"[{label}]tblend=all_mode=difference,lut=y='if(gt(val\\,{threshold})\\,255\\,0)',"
                f"signalstats,metadata=print:key=lavfi.signalstats.YAVG:file={label}.txt[o{label}]")
    graph = ";".join([
        f"[0:v:0]fps={1 / STEP:g},scale=160:90,format=gray,split=3[bright][soft][hard]",
        "[bright]signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=bright.txt[obright]",
        changed("soft", 18), changed("hard", 40)])
    labels = ["bright", "soft", "hard"]
    if tracks:  # first track only: it's the game; a second NVIDIA track is your mic
        graph += (f";[0:a:0]{FILL_AUDIO_GAPS},aresample=16000,asetnsamples={int(16000 * STEP)},astats=metadata=1:reset=1,"
                  "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=sound.txt[osound]")
        labels.append("sound")
    with tempfile.TemporaryDirectory() as tmp:  # relative file names avoid escaping Windows paths
        outputs = [x for label in labels for x in ("-map", f"[o{label}]", "-f", "null", "-")]
        run_ffmpeg(["-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", str(src),
                    "-filter_complex", graph, *outputs], duration, 0, 0.15, cwd=tmp)

        def read(label):
            with open(os.path.join(tmp, label + ".txt")) as f:
                return [float(v) for v in re.findall(r"YAVG=([\d.]+)", f.read())]
        bright = read("bright")
        motion = {k: [0.0] + [v / 2.55 for v in read(k)] for k in ("soft", "hard")}
        sound = []
        if tracks:  # place each reading by its timestamp, not by counting
            sound = [-120.0] * len(bright)
            with open(os.path.join(tmp, "sound.txt")) as f:
                for t, v in re.findall(r"pts_time:([\d.]+)\s+\S+RMS_level=(-?[\d.]+|-?inf)", f.read()):
                    i = round(float(t) / STEP)
                    if i < len(sound):
                        sound[i] = -120.0 if "inf" in v else float(v)
    return bright, motion, sound


def runs(flags):
    """(first, last+1) index pairs for each run of True values."""
    out, i = [], 0
    while i < len(flags):
        if flags[i]:
            j = i
            while j < len(flags) and flags[j]:
                j += 1
            out.append((i, j))
            i = j
        else:
            i += 1
    return out


def plan_cuts(bright, motion, sound, duration, idle_mode, must_keep=()):
    """Ranges of the selection (in seconds from its start) to keep."""
    cfg = IDLE_SETTINGS[idle_mode]
    levels = motion[cfg["change"]]
    n = min(len(levels), len(bright))
    active = [levels[i] >= cfg["active"] for i in range(n)]

    if sound:
        typical = sorted(sound)[len(sound) // 2]
        soft = motion["soft"]
        for i in range(1, min(n, len(sound))):
            before = sorted(sound[max(0, i - round(1 / STEP)):i])
            if sound[i] >= typical and sound[i] - before[len(before) // 2] >= SOUND_RISE_DB:
                first = max(0, i - round(SOUND_PREROLL / STEP))
                active[first:i + 1] = [True] * (i + 1 - first)
                # Also keep the movement that set it up (e.g. declaring the attacker: its border turns
                # gold and it tilts forward), skipping any still pause in between.
                k, limit = first - 1, max(0, i - round(SOUND_LOOKBACK / STEP))
                while k > limit and soft[k] < 1.0:  # find the most recent movement...
                    k -= 1
                if k > limit:
                    end = k
                    while k > limit and max(soft[max(0, k - 3):k]) >= 1.0:  # ...and where it began,
                        k -= 1                                               # bridging tiny pauses
                    active[k:end + 1] = [True] * (end + 1 - k)

    if cfg["overlays"] and n:
        # Pop-up windows dim the whole board, so they show up as a clear drop in brightness.
        typical = sorted(bright[:n])[n // 2]
        dark = [b < typical * 0.75 for b in bright[:n]]
        keep_edge = round(0.4 / STEP)
        for i, j in runs(dark):
            if j - i < round(0.5 / STEP):
                continue  # a passing flash
            if j >= n - 1:  # dark until the end: the Victory/Defeat screen, so keep all of it
                active[i:j] = [True] * (j - i)
                continue
            for k in range(i, j):
                active[k] = k < i + keep_edge or k >= j - keep_edge

    for a, b in must_keep:  # moments a game log says matter (seconds into the selection)
        i, j = max(0, int(a / STEP)), min(n, int(b / STEP) + 1)
        if j > i:
            active[i:j] = [True] * (j - i)

    gap, tail, lead = round(cfg["min_gap"] / STEP), round(cfg["tail"] / STEP), round(cfg["lead"] / STEP)
    idle = [(i, j) for i, j in runs([not a for a in active]) if j - i >= gap]
    if len(idle) >= MAX_PIECES:  # only cut the longest pauses
        idle = sorted(sorted(idle, key=lambda r: r[1] - r[0])[-(MAX_PIECES - 1):])
    keep, pos = [], 0
    for i, j in idle:
        a = i + (tail if i else 0)          # don't keep a pause before the very first action
        b = j - (lead if j < n else 0)      # or after the very last one
        if b > a:
            if a > pos:
                keep.append((pos, a))
            pos = b
    if pos < n:
        keep.append((pos, n))
    ranges = [(round(a * STEP, 3), round(min(b * STEP, duration), 3)) for a, b in keep]
    return [(a, b) for a, b in ranges if b - a > 0.05]


def source_graph(ranges, tracks, with_audio=True):
    """Filter graph that stitches the kept ranges together.
    Returns (graph parts, video label, audio labels)."""
    if not ranges:
        if not with_audio:
            return [], "[0:v:0]", []
        return ([f"[0:a:{j}]{FILL_AUDIO_GAPS}[sa{j}]" for j in range(tracks)], "[0:v:0]",
                [f"[sa{j}]" for j in range(tracks)])
    # Video streams through: drop frames outside the ranges and shift the rest back by however
    # much has been cut before them. (Trimming each piece separately makes ffmpeg hold every
    # later piece in memory, gigabytes at 1080p.)
    keep = "+".join(f"gte(t,{a:.3f})*lt(t,{b:.3f})" for a, b in ranges)
    removed = f"{ranges[0][0]:.3f}" + "".join(
        f"+gte(T,{a:.3f})*{a - prev_b:.3f}" for (_, prev_b), (a, _) in zip(ranges, ranges[1:]))
    parts = [f"[0:v:0]select='{keep}',setpts='(T-({removed}))/TB'[cv]"]
    if not with_audio:
        return parts, "[cv]", []
    # Audio is small, so it's cut into pieces with a tiny fade at each join to stop clicks.
    order = ""
    for k, (a, b) in enumerate(ranges):
        fade = min(0.02, (b - a) / 4)
        for j in range(tracks):
            parts.append(f"[0:a:{j}]{FILL_AUDIO_GAPS},atrim={a:.3f}:{b:.3f},asetpts=PTS-STARTPTS,"
                         f"afade=d={fade:.3f},afade=t=out:st={b - a - fade:.3f}:d={fade:.3f}[a{k}_{j}]")
            order += f"[a{k}_{j}]"
    audio = [f"[ca{j}]" for j in range(tracks)]
    if tracks:
        parts.append(f"{order}concat=n={len(ranges)}:v=0:a={tracks}{''.join(audio)}")
    return parts, "[cv]", audio


# ---------------------------------------------------------------- export

def export(src, info, must_keep, mode, start, end, limit_mb, idle_mode, out):
    """Encode the selection into `out` (a temporary name; the final one is chosen when it's done).
    Returns a note about idle time for the finished message."""
    duration = end - start
    seek = ["-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", str(src)]
    tracks = info["audio_tracks"]

    ranges, lo, note = [], 0.0, ""
    if idle_mode != "off":
        job["message"] = "Finding idle time…"
        keep = [(a - start, b - start) for a, b in must_keep if b > start and a < end]
        ranges = plan_cuts(*analyze(src, start, duration, tracks), duration, idle_mode, keep)
        kept = sum(b - a for a, b in ranges)
        if not ranges or duration - kept < 0.5:
            ranges = []  # nothing worth cutting
            note = ", no idle time found"
        else:
            note = f", cut {duration - kept:.0f}s of idle time"
            duration = kept
        lo = 0.15

    if mode == "original":
        job["message"] = "Exporting at original quality…"
        parts, v, audio = source_graph(ranges, tracks)
        parts.append(f"{v}format=yuv420p[ov]")
        maps = ["-map", "[ov]"]
        for j, a in enumerate(audio):
            parts.append(f"{a}anull[oa{j}]")
            maps += ["-map", f"[oa{j}]"]
        run_ffmpeg([*seek, "-filter_complex", ";".join(parts), *maps,
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                    "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)],
                   duration, lo, 1)
        return note

    # Discord: two-pass encode aimed just under the upload limit.
    limit_bytes = limit_mb * 1000 * 1000
    audio_k = 128 if limit_mb > 20 or duration < 40 else 96
    if not tracks:
        audio_k = 0
    video_k = limit_bytes * 8 * 0.94 / duration / 1000 - audio_k
    if video_k < 150:
        raise ValueError(f"That selection is too long to fit in {limit_mb} MB. Shorten it or pick a larger limit.")
    mid = lo + (1 - lo) / 2

    with tempfile.TemporaryDirectory() as tmp:
        for attempt in range(3):
            height = 1080 if video_k >= 3000 else 720 if video_k >= 1200 else 480
            vf = f"scale=-2:'min(ih,{height})'"
            if (info["fps"] or 0) > 31 and video_k < 2000:
                vf += ",fps=30"
            video = ["-c:v", "libx264", "-preset", "medium", "-b:v", f"{int(video_k)}k",
                     "-pix_fmt", "yuv420p", "-passlogfile", os.path.join(tmp, "pass")]
            label = f"Compressing for Discord ({height}p, {int(video_k)} kbps)"

            job["message"] = label + ": pass 1 of 2…"
            parts, v, _ = source_graph(ranges, tracks, with_audio=False)
            graph = ";".join([*parts, f"{v}{vf}[v]"])
            run_ffmpeg([*seek, "-filter_complex", graph, "-map", "[v]", *video, "-pass", "1", "-an",
                        "-f", "mp4", os.devnull], duration, lo, mid)

            job["message"] = label + ": pass 2 of 2…"
            parts, v, audio = source_graph(ranges, tracks)
            parts.append(f"{v}{vf}[v]")
            maps = ["-map", "[v]"]
            if audio:
                # Discord only plays the first audio track, so NVIDIA's separate mic track gets mixed in.
                mix = f"amix=inputs={len(audio)}:normalize=0" if len(audio) > 1 else "anull"
                parts.append(f"{''.join(audio)}{mix}[a]")
                maps += ["-map", "[a]", "-c:a", "aac", "-b:a", f"{audio_k}k"]
            run_ffmpeg([*seek, "-filter_complex", ";".join(parts), *maps, *video, "-pass", "2",
                        "-movflags", "+faststart", str(out)], duration, mid, 1)
            size = out.stat().st_size
            if size <= limit_bytes:
                return note
            video_k *= limit_bytes / size * 0.93
            job["message"] = "Slightly over the limit, trying again smaller…"
    raise RuntimeError(f"Could not get the clip under {limit_mb} MB. Try a shorter selection.")


def export_clip(src, mode="original", idle_mode="aggressive", name="", start=0.0, end=None, limit_mb=20,
                must_keep=()):
    """For other tools (e.g. the Clip Agent): export without the page. `must_keep` lists
    (start, end) seconds that idle-time cutting must never remove. Returns (path, message)."""
    if job["state"] == "running":
        raise RuntimeError("An export is already running.")
    load_file(src)
    state["must_keep"] = list(must_keep)
    state["background"] = True
    job.update(state="running", progress=0.0, message="", output=None, name=name,
               version=state["version"], source=str(state["path"]))
    export_thread(state["path"], state["info"], state["must_keep"], mode, start,
                  end if end is not None else state["info"]["duration"], limit_mb, idle_mode)
    if job["state"] != "done":
        raise RuntimeError(job["message"])
    return Path(job["output"]), job["message"]


def export_thread(src, info, must_keep, mode, start, end, limit_mb, idle_mode):
    """Works only from what it's given, because another recording may be opened while it runs."""
    folder = clips_folder(src)
    part = folder / f"~exporting {secrets.token_hex(3)}.mp4"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        note = export(src, info, must_keep, mode, start, end, limit_mb, idle_mode, part)
        # The clip name can be changed while encoding, so it's only read now, at the very end.
        out = unique_output(src, start, end, job.get("name", ""), " - Discord" if mode == "discord" else "")
        os.replace(part, out)
        size = out.stat().st_size / 1e6
        job.update(state="done", progress=1.0, output=str(out),
                   message=f"Saved {out.parent.name}/{out.name} ({size:.1f} MB{note})")
    except Exception as e:  # report anything back to the page
        remove_quietly(part)
        job.update(state="error", message=str(e))
    if src.parent == UPLOADS and src != state["path"]:
        remove_quietly(src)  # a copied-in clip that was only still here for this export


def reveal(path):
    path = Path(path)
    if sys.platform == "win32":
        subprocess.Popen(["explorer", "/select,", str(path)])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent)])


def open_page():
    """Show the editor in a window of its own (Edge, on Windows), or else in the default browser."""
    if os.environ.get("CLIP_TRIMMER_NO_BROWSER"):
        return
    if sys.platform == "win32":
        for place in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData"):
            edge = Path(os.environ.get(place) or "C:/") / "Microsoft/Edge/Application/msedge.exe"
            if edge.is_file():
                try:
                    subprocess.Popen([str(edge), f"--app={state['url']}", "--window-size=1400,950"])
                    return
                except OSError:
                    break
    webbrowser.open(state["url"])


def pick_file():
    start_dir = Path.home() / "Videos"
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        chosen = filedialog.askopenfilename(
            title="Choose a recording", initialdir=start_dir if start_dir.is_dir() else Path.home(),
            filetypes=[("Videos", "*.mp4 *.mkv *.mov *.m4v *.webm"), ("All files", "*.*")])
        root.destroy()
        return chosen or None
    except Exception:
        chosen = input("Path to the video file: ").strip().strip('"')
        return chosen or None


# ---------------------------------------------------------------- web server

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authorized(self, query):
        return secrets.compare_digest(self.headers.get("X-Token") or query.get("t", [""])[0], TOKEN)

    def do_GET(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        if not self.authorized(query):
            return self.send_error(403, "Open the link printed in the Clip Trimmer window.")
        if url.path == "/":
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif url.path == "/video":
            self.send_video()
        elif url.path == "/api/state":
            state["seen"] = time.monotonic()
            path = state["path"]
            self.send_json({"name": path.name if path else None, "folder": str(path.parent) if path else None,
                            "version": state["version"], "info": state["info"], "job": job,
                            "limits": DISCORD_LIMITS, "idle_modes": IDLE_MODES, "save_to": str(clips_folder(path)) if path else None})
        elif url.path == "/api/recordings":
            folder = captures_folder()
            current = None
            if state["path"]:
                try:
                    current = state["path"].relative_to(folder.resolve()).as_posix()
                except ValueError:
                    pass  # opened from somewhere else
            self.send_json({"folder": str(folder), "exists": folder.is_dir(), "current": current,
                            "videos": list_recordings()})
        elif url.path == "/api/thumb":
            try:
                self.send_json(thumbnail(recording_path(query.get("id", [""])[0])))
            except Exception:  # e.g. still being recorded
                self.send_json({"duration": None, "image": None})
        else:
            self.send_error(404)

    def send_video(self):
        path = state["path"]
        if not path:
            return self.send_error(404)
        size = path.stat().st_size
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                return self.end_headers()
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", VIDEO_TYPES.get(path.suffix.lower(), "video/mp4"))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = f.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except ConnectionError:
            pass  # the browser cancels requests all the time while seeking

    def receive_upload(self, name):
        """A dropped clip that wasn't found on disk: the page sends the file itself."""
        name = clean_name(os.path.basename(name)) or "clip.mp4"
        if job["state"] == "running" and job["source"] == str((UPLOADS / name).resolve()):
            return self.send_json({"error": "Wait for that clip's export to finish."}, 409)
        try:
            remaining = int(self.headers.get("Content-Length") or 0)
            UPLOADS.mkdir(parents=True, exist_ok=True)
            target = UPLOADS / name
            if state["path"] == target.resolve() and target.stat().st_size == remaining:
                return self.send_json({"ok": True})  # dropped the same copied-in clip again
            with open(target, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(1 << 20, remaining))
                    if not chunk:
                        raise ConnectionError("upload cut short")
                    f.write(chunk)
                    remaining -= len(chunk)
            open_file(target)
        except ConnectionError:
            remove_quietly(UPLOADS / name)
            return
        except Exception as e:
            return self.send_json({"error": f"Couldn't open that file: {e}"}, 400)
        self.send_json({"ok": True})

    def do_POST(self):
        url = urlparse(self.path)
        if url.path == "/api/upload" and self.authorized({}) and \
                self.headers.get("Content-Type") == "application/octet-stream":
            return self.receive_upload(parse_qs(url.query).get("name", [""])[0])
        if not self.authorized({}) or self.headers.get("Content-Type") != "application/json":
            return self.send_error(403)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            return self.send_json({"error": "Bad request"}, 400)

        if url.path == "/api/export":
            if not state["path"]:
                return self.send_json({"error": "No video loaded."}, 400)
            try:
                start, end = float(body["start"]), float(body["end"])
                mode = body["mode"]
                limit = int(body.get("limit", 20))
                name = str(body.get("name", ""))
                idle = body.get("idle", "off")
            except (KeyError, TypeError, ValueError):
                return self.send_json({"error": "Bad request"}, 400)
            duration = state["info"]["duration"]
            start, end = max(0.0, start), min(end, duration) if duration else end
            if mode not in ("original", "discord") or limit not in DISCORD_LIMITS or idle not in IDLE_MODES:
                return self.send_json({"error": "Unknown export option."}, 400)
            if end - start < 0.1:
                return self.send_json({"error": "The end needs to be after the start."}, 400)
            with job_lock:
                if job["state"] == "running":
                    return self.send_json({"error": "An export is already running."}, 409)
                job.update(state="running", progress=0.0, message="Starting…", output=None, name=name,
                           version=state["version"], source=str(state["path"]))
                args = (state["path"], state["info"], state["must_keep"])
            threading.Thread(target=export_thread, args=(*args, mode, start, end, limit, idle), daemon=True).start()
            self.send_json({"ok": True})
        elif url.path == "/api/pick":  # from the recordings list
            try:
                open_file(recording_path(body.get("id", "")))
            except subprocess.CalledProcessError:
                return self.send_json({"error": "Couldn't open that recording. If it's still being recorded, "
                                                "try again when it's finished."}, 400)
            except Exception as e:
                return self.send_json({"error": f"Couldn't open that recording: {e}"}, 400)
            self.send_json({"ok": True})
        elif url.path == "/api/bin":  # right-click in the recordings list
            try:
                path = recording_path(body.get("id", ""))
                if job["state"] == "running" and job["source"] == str(path):
                    return self.send_json({"error": "Wait for that recording's export to finish."}, 409)
                move_to_bin(path)
            except Exception as e:
                return self.send_json({"error": str(e)}, 400)
            if state["path"] == path:  # it was open, so go back to nothing open
                state.update(path=None, info=None, version=state["version"] + 1)
            self.send_json({"ok": True})
        elif url.path == "/api/open":
            reply = queue.Queue()
            dialog_requests.put(reply)
            result = reply.get()
            if isinstance(result, Exception):
                return self.send_json({"error": str(result)}, 400)
            self.send_json({"ok": True, "changed": bool(result)})
        elif url.path == "/api/reveal":
            if job.get("output"):
                reveal(job["output"])
            self.send_json({"ok": True})
        elif url.path == "/api/name":  # the clip name, edited while an export runs
            if body.get("version") == job["version"]:  # not a name for a recording opened since
                job["name"] = str(body.get("name", ""))
            self.send_json({"ok": True})
        elif url.path == "/api/find":  # a clip dropped onto the page
            try:
                found = find_on_disk(os.path.basename(str(body["name"])), int(body["size"]))
                if found:
                    open_file(found)
            except (KeyError, TypeError, ValueError):
                return self.send_json({"error": "Bad request"}, 400)
            except Exception as e:
                return self.send_json({"error": f"Couldn't open that file: {e}"}, 400)
            self.send_json({"found": bool(found)})
        elif url.path == "/api/load":  # from a second launch
            try:
                open_file(str(body.get("path", "")))
            except Exception as e:
                return self.send_json({"error": f"Couldn't open that file: {e}"}, 400)
            # The open page picks the new clip up by itself; if the tab was closed, open a new one.
            if time.monotonic() - state["seen"] > 5:
                open_page()
            self.send_json({"ok": True})
        elif url.path == "/api/show":  # from a second launch with no file
            open_page()
            self.send_json({"ok": True})
        elif url.path == "/api/quit":
            self.send_json({"ok": True})
            dialog_requests.put(None)
        else:
            self.send_error(404)


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], ConnectionError):  # closed tabs and seeking are normal
            super().handle_error(request, client_address)


def hand_off(path):
    """Give the file (or None, to just show the window) to an already-running Clip Trimmer. Returns its reply, or None if none is running."""
    try:
        running = json.loads(INSTANCE_FILE.read_text())
        body = {"path": str(Path(path).expanduser().resolve())} if path else {}
        request = urllib.request.Request(
            f"http://127.0.0.1:{int(running['port'])}/api/{'load' if path else 'show'}",
            data=json.dumps(body).encode(),
            headers={"X-Token": running["token"], "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never via a proxy
        with opener.open(request, timeout=10) as reply:
            return json.loads(reply.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except ValueError:
            return None
    except Exception:
        return None  # no file, stale file, or nothing listening


def main():
    if not FFMPEG or not FFPROBE:
        print("ffmpeg and ffprobe need to be installed and on your PATH.")
        print("Windows:  winget install Gyan.FFmpeg   (then open a new terminal)")
        print("macOS:    brew install ffmpeg")
        input("Press Enter to close.")
        return 1

    path = sys.argv[1] if len(sys.argv) > 1 else None  # with no file, choose from the recordings list
    reply = hand_off(path)
    if reply and reply.get("ok"):
        print("Opened in the Clip Trimmer that's already running.")
        return 0
    if reply:
        print(reply.get("error", "Clip Trimmer couldn't open that file."))
        input("Press Enter to close.")
        return 1

    shutil.rmtree(UPLOADS, ignore_errors=True)  # copies left behind if it was closed unexpectedly
    try:
        if path:
            load_file(path)
    except Exception as e:
        print(f"Couldn't open {path}: {e}")
        input("Press Enter to close.")
        return 1

    server = Server(("127.0.0.1", 0), Handler)
    url = state["url"] = f"http://127.0.0.1:{server.server_port}/?t={TOKEN}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        INSTANCE_FILE.write_text(json.dumps({"port": server.server_port, "token": TOKEN}))
    except OSError:
        pass  # dropping more clips will just open another copy
    print(f"Clip Trimmer is open. If you don't see it, visit:\n  {url}")
    print("Keep this window open while you work. Close it (or press Ctrl+C) to quit.")
    open_page()

    try:
        while True:
            try:
                reply = dialog_requests.get(timeout=0.5)
            except queue.Empty:
                continue
            if reply is None:  # quit
                break
            try:
                chosen = pick_file()
                if chosen:
                    open_file(chosen)
                reply.put(chosen)
            except Exception as e:
                reply.put(e)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            if json.loads(INSTANCE_FILE.read_text()).get("token") == TOKEN:
                INSTANCE_FILE.unlink()
        except (OSError, ValueError):
            pass
    server.shutdown()
    shutil.rmtree(UPLOADS, ignore_errors=True)
    return 0


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Clip Trimmer</title>
<style>
  :root { color-scheme: light dark; --bg: #f6f4ef; --fg: #222; --muted: #666; --line: #ccc; --accent: #2f6f4f; --sel: #2f6f4f55; }
  @media (prefers-color-scheme: dark) { :root { --bg: #1d1d1b; --fg: #eee; --muted: #aaa; --line: #444; --accent: #6cc196; --sel: #6cc19655; } }
  body { margin: 0; background: var(--bg); color: var(--fg); font: 15px/1.4 system-ui, sans-serif; }
  #app { display: grid; grid-template-columns: 300px minmax(0, 1fr); height: 100vh; }
  main { padding: 16px; overflow-y: auto; }
  main > *, main > .row { max-width: 1100px; margin-left: auto; margin-right: auto; }
  aside { display: flex; flex-direction: column; min-height: 0; border-right: 1px solid var(--line); }
  #libraryTop { padding: 16px 12px 8px; }
  #libraryTop h2 { font-size: 1rem; margin: 0; }
  #libraryFolder { font-size: .85em; overflow-wrap: anywhere; margin: 2px 0 8px; }
  #filter { box-sizing: border-box; width: 100%; }
  #videos { flex: 1; overflow-y: auto; padding: 0 8px 8px; }
  #libraryNote { padding: 0 4px; overflow-wrap: anywhere; }
  .item[hidden] { display: none; }
  .item { display: flex; gap: 8px; width: 100%; text-align: left; border-color: transparent; padding: 6px; margin-bottom: 2px; }
  .item.current { background: var(--sel); border-color: var(--accent); }
  .thumb { position: relative; flex: none; width: 104px; height: 59px; background: #000; border-radius: 3px; overflow: hidden; }
  .thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .thumb span { position: absolute; right: 3px; bottom: 3px; background: #000b; color: #fff; font-size: .75em; padding: 0 4px; border-radius: 2px; }
  .about { min-width: 0; font-size: .85em; }
  .about b { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; overflow-wrap: anywhere; font-weight: 600; }
  .item.target { border-color: var(--fg); }
  #menu { position: fixed; z-index: 10; background: var(--bg); border: 1px solid var(--line); border-radius: 4px; padding: 4px; box-shadow: 0 4px 16px #0006; }
  #menu[hidden] { display: none; }
  #menu button { display: block; border-color: transparent; }
  @media (max-width: 760px) { #app { display: block; height: auto; } aside { max-height: 45vh; border-right: 0; border-bottom: 1px solid var(--line); } }
  header { display: flex; gap: 12px; align-items: baseline; flex-wrap: wrap; }
  h1 { font-size: 1.2rem; margin: 0; }
  #file { color: var(--muted); overflow-wrap: anywhere; flex: 1; }
  video { width: 100%; max-height: 60vh; background: #000; margin-top: 12px; display: block; }
  #bar { position: relative; height: 22px; background: var(--line); margin: 8px 0 12px; cursor: pointer; border-radius: 3px; }
  #range { position: absolute; top: 0; bottom: 0; background: var(--sel); border-left: 2px solid var(--accent); border-right: 2px solid var(--accent); }
  #head { position: absolute; top: -3px; bottom: -3px; width: 2px; background: var(--fg); }
  .row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin: 8px 0; }
  label { display: flex; gap: 6px; align-items: center; }
  input, select, button { font: inherit; color: inherit; background: transparent; border: 1px solid var(--line); border-radius: 4px; padding: 5px 9px; }
  input { width: 7.5em; }
  input.wide { width: 22em; max-width: 60vw; }
  select, option { background: var(--bg); color: var(--fg); }  /* Windows draws the open list on white otherwise */
  button { cursor: pointer; }
  button:hover { border-color: var(--accent); }
  button.main { background: var(--accent); color: var(--bg); border-color: var(--accent); }
  button:disabled { opacity: .5; cursor: default; }
  .muted { color: var(--muted); }
  progress { width: 220px; }
  #error { color: #c0392b; }
  body.dropping main { outline: 3px dashed var(--accent); outline-offset: -6px; }
  kbd { border: 1px solid var(--line); border-radius: 3px; padding: 0 4px; font-size: .85em; }
</style>
</head>
<body>
<div id="app">
<aside>
  <div id="libraryTop">
    <h2>Recordings</h2>
    <div id="libraryFolder" class="muted"></div>
    <input id="filter" type="search" placeholder="Filter by name" aria-label="Filter recordings by name">
  </div>
  <div id="videos"><p id="libraryNote" class="muted">Loading…</p><div id="items"></div></div>
</aside>
<main>
  <header>
    <h1>Clip Trimmer</h1>
    <span id="file"></span>
    <button id="open">Open from elsewhere…</button>
    <button id="quit">Quit</button>
  </header>
  <p id="empty" class="muted" hidden>Pick a recording from the list to start.</p>
  <div id="editor" hidden>
  <video id="video" controls preload="auto"></video>
  <p id="codec" class="muted" hidden>Your browser can't preview this video's format, but you can still type times below and export.</p>
  <div id="bar" title="Click to seek"><div id="range"></div><div id="head"></div></div>

  <div class="row">
    <label>Start <input id="start" value="0:00.00"></label>
    <button id="setStart">Set start <kbd>I</kbd></button>
    <label>End <input id="end"></label>
    <button id="setEnd">Set end <kbd>O</kbd></button>
    <button id="last30" title="Use the 30 seconds before the playhead">30s before here</button>
    <button id="preview">Play selection</button>
    <span id="length" class="muted"></span>
  </div>

  <div class="row">
    <label>Clip name <input id="name" class="wide" maxlength="120" placeholder="e.g. Triple kill (optional)"></label>
    <span id="saveTo" class="muted"></span>
  </div>

  <div class="row">
    <button class="main" id="exportOriginal">Export original quality</button>
    <button class="main" id="exportDiscord">Export for Discord</button>
    <select id="limit"></select>
    <select id="idle" title="Automatically remove pauses where nothing happens"></select>
  </div>

  </div>

  <div class="row" id="status" hidden>
    <progress id="progress" max="1" value="0"></progress>
    <span id="message"></span>
    <button id="reveal" hidden>Show in folder</button>
  </div>
  <p id="error"></p>
  <p id="notice" class="muted"></p>
  <p class="muted">Keys: <kbd>Space</kbd> play/pause · <kbd>←</kbd>/<kbd>→</kbd> 1s (<kbd>Shift</kbd> 5s) · <kbd>,</kbd>/<kbd>.</kbd> one frame · <kbd>I</kbd>/<kbd>O</kbd> set start/end.
  Drop a video anywhere on this page to open it.</p>
</main>
</div>
<div id="menu" role="menu" hidden><button id="toBin" role="menuitem"></button></div>
<script>
const T = new URLSearchParams(location.search).get('t');
const $ = id => document.getElementById(id);
const video = $('video');
let info = null, version = -1, start = 0, end = 0, previewing = false, closed = false;

async function api(path, body) {
  const res = await fetch(path, {
    method: body === undefined ? 'GET' : 'POST',
    headers: { 'X-Token': T, 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

function fmt(t) {
  const m = Math.floor(t / 60), s = t - m * 60;
  return m + ':' + s.toFixed(2).padStart(5, '0');
}
function parse(text) {
  const parts = String(text).trim().split(':').map(Number);
  if (!parts.length || parts.some(isNaN)) return null;
  return parts.reduce((acc, n) => acc * 60 + n, 0);
}
function duration() { return (info && info.duration) || video.duration || 0; }

function render() {
  $('start').value = fmt(start);
  $('end').value = fmt(end);
  const d = duration(), len = end - start;
  $('length').textContent = len > 0 ? 'Length ' + fmt(len) : 'End must be after start';
  if (d) {
    $('range').style.left = (start / d * 100) + '%';
    $('range').style.width = (Math.max(0, len) / d * 100) + '%';
  }
}
function setStart(t) { start = Math.max(0, Math.min(t, duration())); if (end <= start) end = Math.min(duration(), start + 30); render(); }
function setEnd(t) { end = Math.max(0, Math.min(t, duration())); if (end <= start) start = Math.max(0, end - 30); render(); }

async function load() {
  const s = await api('/api/state');
  $('empty').hidden = !!s.info;
  $('editor').hidden = !s.info;
  if (!s.info && info) {  // the open recording went to the bin
    info = null; version = s.version;
    $('file').textContent = '';
    document.title = 'Clip Trimmer';
    video.removeAttribute('src'); video.load();
  }
  if (s.info && s.version !== version) {
    version = s.version; info = s.info;
    $('file').textContent = s.name + ' · ' + info.width + '×' + info.height + ' · ' + Math.round(info.fps) + ' fps' +
      (info.audio_tracks > 1 ? ' · ' + info.audio_tracks + ' audio tracks' : '');
    if (!$('limit').options.length) $('limit').innerHTML = Object.entries(s.limits).map(([mb, label]) => `<option value="${mb}">${label}</option>`).join('');
    if (!$('idle').options.length) $('idle').innerHTML = Object.entries(s.idle_modes).map(([k, label]) => `<option value="${k}">${label}</option>`).join('');
    $('codec').hidden = true;
    $('name').value = '';
    $('saveTo').textContent = 'Saves to ' + s.save_to;
    document.title = s.name + ' · Clip Trimmer';
    lastJob = '';
    $('notice').textContent = '';
    video.pause();
    video.src = '/video?t=' + encodeURIComponent(T) + '&v=' + version;
    start = Math.max(0, info.duration - 30); end = info.duration;
    render();
    loadLibrary();
  }
  showJob(s.job);
}

let lastJob = '';
function showJob(job) {
  const running = job.state === 'running';
  $('progress').value = job.progress;
  const other = job.version !== version;  // exporting a clip from a recording opened earlier
  const key = job.state + '|' + job.message + '|' + other;
  if (key === lastJob) return;  // polling: leave the page (and any message on it) alone
  lastJob = key;
  $('exportOriginal').disabled = $('exportDiscord').disabled = running;
  $('status').hidden = job.state === 'idle' || job.state === 'error';
  $('progress').value = job.progress;
  $('progress').hidden = !running;
  $('message').textContent = (running && other ? 'Previous clip: ' : '') + job.message +
    (running && !other ? ' You can still change the clip name, or pick the next recording.' : '');
  $('reveal').hidden = job.state !== 'done';
  if (job.state === 'error') $('error').textContent = job.message;  // otherwise leave other errors showing
}
// Keep checking in: shows export progress, and picks up clips dropped onto the .bat while this is open.
async function poll() {
  if (closed) return;
  try { await load(); } catch (e) { $('error').textContent = 'Lost connection to Clip Trimmer. Is its window still open?'; }
}
setInterval(poll, 700);

async function exportClip(mode) {
  $('error').textContent = '';
  if (end - start < 0.1) { $('error').textContent = 'The end needs to be after the start.'; return; }
  video.pause();
  try {
    await api('/api/export', { mode, start, end, limit: Number($('limit').value), name: $('name').value, idle: $('idle').value });
    showJob({ state: 'running', progress: 0, message: 'Starting…', version });
  } catch (e) { $('error').textContent = e.message; }
}

video.addEventListener('timeupdate', () => {
  const d = duration();
  if (d) $('head').style.left = (video.currentTime / d * 100) + '%';
  if (previewing && video.currentTime >= end) { video.pause(); previewing = false; }
});
video.addEventListener('pause', () => { previewing = false; });
video.addEventListener('error', () => { $('codec').hidden = false; });

$('bar').addEventListener('click', e => {
  const r = $('bar').getBoundingClientRect();
  video.currentTime = (e.clientX - r.left) / r.width * duration();
});
$('setStart').onclick = () => setStart(video.currentTime);
$('setEnd').onclick = () => setEnd(video.currentTime);
$('last30').onclick = () => { end = Math.min(duration(), video.currentTime || duration()); start = Math.max(0, end - 30); render(); };
$('preview').onclick = () => { video.currentTime = start; previewing = true; video.play(); };
for (const id of ['start', 'end']) {
  $(id).addEventListener('change', () => {
    const t = parse($(id).value);
    if (t === null) return render();
    (id === 'start' ? setStart : setEnd)(t);
    video.currentTime = id === 'start' ? start : end;
  });
}
// Name edits during an export are sent along; the file is named when it finishes.
let nameTimer = null;
$('name').addEventListener('input', () => {
  clearTimeout(nameTimer);
  const change = { name: $('name').value, version };  // tied to this recording, even if you switch straight after
  nameTimer = setTimeout(() => api('/api/name', change).catch(() => {}), 250);
});
$('exportOriginal').onclick = () => exportClip('original');
$('exportDiscord').onclick = () => exportClip('discord');
$('reveal').onclick = () => api('/api/reveal', {});
$('open').onclick = async () => {
  $('error').textContent = '';
  try { await api('/api/open', {}); await load(); } catch (e) { $('error').textContent = e.message; }
};
$('quit').onclick = async () => {
  closed = true;
  await api('/api/quit', {}).catch(() => {});
  window.close();  // works when it has its own window; otherwise say it's done
  document.body.innerHTML = '<main><h1>Clip Trimmer closed</h1><p>You can close this tab.</p></main>';
};

// Dropping a video onto the page opens it. Without preventDefault the browser would navigate away to it.
window.addEventListener('dragover', e => {
  e.preventDefault();
  if (e.dataTransfer.types.includes('Files')) document.body.classList.add('dropping');
});
window.addEventListener('dragleave', e => { if (!e.relatedTarget) document.body.classList.remove('dropping'); });
window.addEventListener('drop', e => {
  e.preventDefault();
  document.body.classList.remove('dropping');
  const file = e.dataTransfer.files[0];
  if (file) openDropped(file);
});

async function openDropped(file) {
  $('error').textContent = '';
  if (!file.type.startsWith('video/') && !/\.(mp4|mkv|mov|m4v|webm)$/i.test(file.name)) {
    $('error').textContent = file.name + " doesn't look like a video.";
    return;
  }
  $('notice').textContent = 'Opening ' + file.name + '…';
  try {
    const found = (await api('/api/find', { name: file.name, size: file.size })).found;
    if (!found) await upload(file);  // not in the usual folders, so the browser hands over a copy
    await load();
    $('notice').textContent = found ? '' : 'Working from a temporary copy of ' + file.name + '.';
  } catch (e) {
    $('notice').textContent = '';
    $('error').textContent = e.message;
  }
}

function upload(file) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();  // unlike fetch, reports upload progress
    xhr.open('POST', '/api/upload?name=' + encodeURIComponent(file.name));
    xhr.setRequestHeader('X-Token', T);
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.upload.onprogress = e => {
      if (e.lengthComputable) $('notice').textContent = 'Copying ' + file.name + '… ' + Math.round(e.loaded / e.total * 100) + '%';
    };
    xhr.onload = () => {
      if (xhr.status < 300) return resolve();
      let message = 'Copying the file failed.';
      try { message = JSON.parse(xhr.responseText).error || message; } catch (e) {}
      reject(new Error(message));
    };
    xhr.onerror = () => reject(new Error('Copying the file failed.'));
    xhr.send(file);
  });
}

// Shortcuts are taken on the way down to the page's controls (capture): once clicked, the browser's own
// video controls also act on Space and the arrows, which would undo the play/pause or skip twice.
// The video's timeline keeps keys to itself while focused, so clicking it gives the focus back.
let tabbing = false;  // unless it was reached with Tab, to use it by keyboard
video.addEventListener('focus', () => { if (!tabbing) setTimeout(() => video.blur()); });
function claim(e) { e.preventDefault(); e.stopImmediatePropagation(); }
window.addEventListener('keyup', e => {  // buttons, including the video's own, are pressed when Space is released
  if (e.key === ' ' && info && !e.target.matches('input, select, #menu *')) claim(e);
}, true);
window.addEventListener('keydown', e => {
  if (e.key === 'Tab') { tabbing = true; setTimeout(() => { tabbing = false; }); }
  if (!info || e.target.matches('input, select, #menu *') || e.ctrlKey || e.metaKey || e.altKey) return;
  const frame = 1 / ((info && info.fps) || 60);
  const actions = {
    ' ': () => video.paused ? video.play() : video.pause(),
    'ArrowLeft': () => video.currentTime -= e.shiftKey ? 5 : 1,
    'ArrowRight': () => video.currentTime += e.shiftKey ? 5 : 1,
    ',': () => { video.pause(); video.currentTime -= frame; },
    '.': () => { video.pause(); video.currentTime += frame; },
    'i': () => setStart(video.currentTime),
    'o': () => setEnd(video.currentTime),
  };
  const action = actions[e.key.length === 1 ? e.key.toLowerCase() : e.key];
  if (!action) return;
  claim(e);
  if (!(e.key === ' ' && e.repeat)) action();  // holding Space shouldn't flicker between play and pause
}, true);

// ---- The recordings list
const cards = new Map();  // id|size|modified -> its button, so thumbnails survive refreshes
let opening = false, listing = '';

function ago(seconds) {
  const d = new Date(seconds * 1000), day = x => new Date(x).setHours(0, 0, 0, 0);
  const days = Math.round((day(Date.now()) - day(d)) / 864e5);
  const time = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  return (days === 0 ? 'Today' : days === 1 ? 'Yesterday' : d.toLocaleDateString([], { day: 'numeric', month: 'short', year: 'numeric' })) + ' ' + time;
}

function makeCard(v) {
  const card = document.createElement('button');
  card.className = 'item';
  card.title = v.id;
  card.innerHTML = '<div class="thumb"></div><div class="about"><b></b><div class="muted"></div></div>';
  card.querySelector('b').textContent = v.name;
  const size = v.size >= 1e9 ? (v.size / 1e9).toFixed(1) + ' GB' : Math.max(1, Math.round(v.size / 1e6)) + ' MB';
  card.querySelector('.muted').textContent = ago(v.modified) + ' · ' + size;
  card.dataset.id = v.id;
  card.onclick = () => { card.blur(); pick(v.id); };  // blur, so Space plays the video
  card.oncontextmenu = e => { e.preventDefault(); openMenu(card, v, e); };
  watcher.observe(card);
  return card;
}

// Thumbnails are made only for recordings scrolled into view, one at a time so the video stays responsive.
const wanted = new Set();
let fetching = false;
const watcher = new IntersectionObserver(entries => {
  for (const e of entries) e.isIntersecting ? wanted.add(e.target) : wanted.delete(e.target);
  fetchThumbs();
});
async function fetchThumbs() {
  if (fetching) return;
  fetching = true;
  while (wanted.size && !closed) {
    const card = wanted.values().next().value;
    wanted.delete(card);
    watcher.unobserve(card);
    try {
      const t = await api('/api/thumb?id=' + encodeURIComponent(card.dataset.id));
      const box = card.querySelector('.thumb');
      if (t.image) { const img = new Image(); img.alt = ''; img.src = t.image; box.append(img); }
      if (t.duration) { const len = document.createElement('span'); len.textContent = fmt(Math.floor(t.duration)).split('.')[0]; box.append(len); }
    } catch (e) {}
  }
  fetching = false;
}

function filterCards() {
  const words = $('filter').value.toLowerCase().split(/\s+/).filter(Boolean);
  for (const card of $('items').children) card.hidden = !words.every(w => card.dataset.id.toLowerCase().includes(w));
}

async function loadLibrary() {
  if (closed) return;
  let lib;
  try { lib = await api('/api/recordings'); } catch (e) { return; }  // poll() reports a lost connection
  $('libraryFolder').textContent = lib.folder;
  $('libraryNote').hidden = lib.videos.length > 0;
  $('libraryNote').textContent = lib.exists ? 'No videos in this folder yet. New recordings show up here by themselves.'
    : "This folder doesn't exist. Set CLIP_TRIMMER_CAPTURES to the folder your recordings are in.";
  const keys = lib.videos.map(v => v.id + '|' + v.size + '|' + v.modified);
  if (keys.join('\n') !== listing) {
    listing = keys.join('\n');
    lib.videos.forEach((v, i) => { if (!cards.has(keys[i])) cards.set(keys[i], makeCard(v)); });
    const current = new Set(keys);
    for (const [key, card] of cards) if (!current.has(key)) { watcher.unobserve(card); wanted.delete(card); cards.delete(key); }
    const scroll = $('videos').scrollTop;
    $('items').replaceChildren(...keys.map(k => cards.get(k)));
    $('videos').scrollTop = scroll;
    filterCards();
  }
  for (const card of cards.values()) card.classList.toggle('current', card.dataset.id === lib.current);
}

async function pick(id) {
  if (opening) return;
  opening = true;
  $('error').textContent = '';
  try { await api('/api/pick', { id }); await load(); } catch (e) { $('error').textContent = e.message; }
  opening = false;
}

// ---- Right-click menu
const BIN = /^Win/.test(navigator.platform) ? 'Recycle Bin' : 'Trash';
let menuCard = null, menuVideo = null;
$('toBin').textContent = 'Move to ' + BIN;

function openMenu(card, v, e) {
  closeMenu();
  menuCard = card; menuVideo = v;
  card.classList.add('target');
  const menu = $('menu'), at = card.getBoundingClientRect();
  menu.hidden = false;
  const x = e.clientX || at.left + 20, y = e.clientY || at.top + 20;  // no position when opened by keyboard
  menu.style.left = Math.min(x, innerWidth - menu.offsetWidth - 4) + 'px';
  menu.style.top = Math.min(y, innerHeight - menu.offsetHeight - 4) + 'px';
  $('toBin').focus({ focusVisible: false });
}
function closeMenu() {
  $('menu').hidden = true;
  if (menuCard) menuCard.classList.remove('target');
  menuCard = null;
}
window.addEventListener('pointerdown', e => { if (!$('menu').contains(e.target)) closeMenu(); }, true);
window.addEventListener('keydown', e => { if (e.key === 'Escape') closeMenu(); }, true);
window.addEventListener('blur', closeMenu);
// The browser's own menu is only useful for text boxes (paste) and the video (speed, picture in picture).
window.addEventListener('contextmenu', e => { if (!e.target.matches('input, video')) e.preventDefault(); });
$('videos').addEventListener('scroll', closeMenu);

$('toBin').onclick = async () => {
  const v = menuVideo, isOpen = menuCard && menuCard.classList.contains('current');
  closeMenu();
  if (opening) return;
  opening = true;
  $('error').textContent = $('notice').textContent = '';
  // Windows can't move a file that's being played, so let go of it first.
  const src = video.src, at = video.currentTime;
  if (isOpen) { video.pause(); video.removeAttribute('src'); video.load(); }
  try {
    await api('/api/bin', { id: v.id });
    await load();
    await loadLibrary();
    $('notice').textContent = 'Moved ' + v.name + ' to the ' + BIN + '. Its space is freed when you empty the ' + BIN + '.';
  } catch (e) {
    if (isOpen) { video.src = src; video.currentTime = at; }
    $('error').textContent = e.message;
  }
  opening = false;
};

$('filter').addEventListener('input', filterCards);
window.addEventListener('focus', loadLibrary);
setInterval(loadLibrary, 5000);  // new recordings appear by themselves
loadLibrary();

load().catch(e => { $('error').textContent = e.message; });
</script>
</body>
</html>
"""

if __name__ == "__main__":
    sys.exit(main())
