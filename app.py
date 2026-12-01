"""Video Downloader: YouTube videos and Twitch clips/VODs (yt-dlp, shown in a native window)."""
import os, re, shutil, subprocess, sys, sysconfig, tempfile, threading, time, uuid, webbrowser
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, abort, jsonify, request, send_from_directory
from werkzeug.serving import make_server
from yt_dlp.utils import download_range_func

# A windowed exe has no console, so stdout/stderr can be None. Give them somewhere harmless to go.
for _name in ("stdout", "stderr"):
    if getattr(sys, _name) is None:
        setattr(sys, _name, open(os.devnull, "w"))

FROZEN = getattr(sys, "frozen", False)
RES = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))   # bundled files (index.html, deno)
BASE = Path(sys.executable).parent if FROZEN else Path(__file__).resolve().parent   # user files live next to the .exe
WORK = Path(tempfile.gettempdir()) / "VideoDownloader"    # scratch space while a download runs
WORK.mkdir(exist_ok=True)
SAVE_DIR = Path.home() / "Downloads"                       # finished files end up here
SAVE_DIR.mkdir(exist_ok=True)
KEEP_SECONDS = 12 * 3600                                   # leftover scratch folders are cleared after 12 hours
ALLOWED_HOSTS = ("youtube.com", "youtu.be", "twitch.tv")
ANSI = re.compile(r"\x1b\[[0-9;]*m")

app = Flask(__name__)
jobs, lock, slots = {}, threading.Lock(), threading.Semaphore(2)


def allowed(url):
    p = urlparse(url)
    host = (p.hostname or "").lower()
    return p.scheme in ("http", "https") and any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


def find_ffmpeg():
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def find_js_runtimes():
    """YouTube needs a JS runtime (deno) for yt-dlp. Look on PATH and in Python's Scripts folders."""
    exe = "deno.exe" if os.name == "nt" else "deno"
    dirs = [str(RES), sysconfig.get_path("scripts"), str(Path(sys.executable).parent / "Scripts")]
    if os.name == "nt":
        dirs.append(sysconfig.get_path("scripts", "nt_user"))
    deno = shutil.which("deno") or next((str(Path(d) / exe) for d in dirs if d and (Path(d) / exe).exists()), None)
    if deno:
        return {"deno": {"path": deno}}
    node = shutil.which("node")
    return {"node": {"path": node}} if node else {}


FFMPEG, JS_RUNTIMES = find_ffmpeg(), find_js_runtimes()


def base_opts():
    o = {"quiet": True, "no_warnings": True, "noplaylist": True, "windowsfilenames": True,
         "socket_timeout": 20, "retries": 5, "fragment_retries": 10}
    if FFMPEG:
        o["ffmpeg_location"] = FFMPEG
    if JS_RUNTIMES:
        o["js_runtimes"] = JS_RUNTIMES
    if (BASE / "cookies.txt").exists():
        o["cookiefile"] = str(BASE / "cookies.txt")
    return o


def friendly_error(exc):
    msg = re.sub(r"^ERROR:\s*", "", ANSI.sub("", str(exc)).strip())
    msg = re.sub(r"^\[[^\]]+\]\s*[\w-]+:\s*", "", msg)
    low = msg.lower()
    if "not a bot" in low or "sign in to confirm" in low:
        return "YouTube asks for a login check. Put a cookies.txt exported from your browser next to the app and try again."
    if "subscriber" in low or "subscribe" in low:
        return "This Twitch VOD is subscriber-only. Add a cookies.txt from a browser logged in to an account that can watch it."
    if "javascript runtime" in low or "n challenge" in low:
        return "YouTube needs the deno runtime. Reinstall the latest version of the app."
    return msg[:300] or "Download failed."


def parse_time(s):
    s = (s or "").strip()
    if not s:
        return None
    try:
        parts = [float(x) for x in s.split(":")]
    except ValueError:
        raise ValueError("Times look like 90, 1:30 or 1:02:03.")
    if len(parts) > 3:
        raise ValueError("Times look like 90, 1:30 or 1:02:03.")
    t = 0
    for p in parts:
        t = t * 60 + p
    return t


@app.get("/")
def index():
    return send_from_directory(RES, "index.html")


@app.post("/api/info")
def api_info():
    url = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    if not allowed(url):
        return jsonify(error="Paste a YouTube video link, or a Twitch clip or VOD link."), 400
    try:
        with yt_dlp.YoutubeDL({**base_opts(), "skip_download": True}) as ydl:
            d = ydl.extract_info(url, download=False)
    except Exception as e:
        return jsonify(error=friendly_error(e)), 400
    if d.get("_type") == "playlist":
        return jsonify(error="That link is a playlist or channel. Paste a single video, clip or VOD."), 400
    if d.get("is_live"):
        return jsonify(error="This stream is live. Download the VOD after the stream ends."), 400
    heights = sorted({f["height"] for f in d.get("formats", []) if f.get("height") and f.get("vcodec") not in (None, "none")}, reverse=True)
    return jsonify(url=url, title=d.get("title") or "Untitled", uploader=d.get("uploader") or d.get("channel"),
                   duration=d.get("duration"), thumbnail=d.get("thumbnail"), heights=heights,
                   platform="twitch" if "twitch" in (d.get("extractor_key") or "").lower() else "youtube")


def run_job(job):
    with slots:
        if job["cancel"]:
            job.update(status="cancelled", finished=time.time())
            return
        job.update(status="downloading", message="Starting")
        folder = WORK / job["id"]
        state = {"done": 0}

        def hook(d):
            if job["cancel"]:
                raise RuntimeError("cancelled")
            n = len((d.get("info_dict") or {}).get("requested_formats") or [1])
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                if total:
                    pct = (d.get("downloaded_bytes") or 0) / total * 100
                elif d.get("fragment_count"):
                    pct = (d.get("fragment_index") or 0) / d["fragment_count"] * 100
                else:
                    pct = None
                job.update(status="downloading", message="Downloading", speed=d.get("speed"), eta=d.get("eta"),
                           percent=None if pct is None else (state["done"] * 100 + pct) / n)
            elif d["status"] == "finished":
                state["done"] += 1

        def pp_hook(d):
            if d["status"] == "started":
                name = d.get("postprocessor", "")
                job.update(status="processing", percent=100, speed=None, eta=None,
                           message="Converting to MP3 320 kbps" if "Audio" in name else "Merging video and audio" if "Merger" in name else "Finishing")

        opts = {**base_opts(), "outtmpl": str(folder / "%(title).100s [%(id)s].%(ext)s"),
                "progress_hooks": [hook], "postprocessor_hooks": [pp_hook]}
        if job["mode"] == "audio":
            opts["format"] = "ba/b"
            opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"}]
        else:
            cap = "" if job["quality"] == "best" else f"[height<={job['quality']}]"
            opts.update(format=f"bv*{cap}+ba/b{cap}/b", format_sort=["res", "vcodec:h264", "acodec:m4a"], merge_output_format="mp4")
        if job["range"]:
            s, e = job["range"]
            opts.update(download_ranges=download_range_func(None, [(s or 0, e if e is not None else float("inf"))]),
                        force_keyframes_at_cuts=True)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(job["url"], download=True)
            path = next((Path(r["filepath"]) for r in info.get("requested_downloads") or [] if r.get("filepath") and Path(r["filepath"]).exists()), None)
            if not path:
                files = [f for f in folder.iterdir() if f.is_file() and f.suffix not in (".part", ".ytdl")]
                path = max(files, key=lambda f: f.stat().st_size)
            job.update(status="processing", percent=100, speed=None, eta=None, message="Saving to Downloads")
            dest = unique_path(SAVE_DIR / path.name)
            shutil.move(str(path), str(dest))
            shutil.rmtree(folder, ignore_errors=True)
            job.update(status="done", percent=100, speed=None, eta=None, message="Saved", path=str(dest),
                       filename=dest.name, size=dest.stat().st_size, finished=time.time())
        except Exception as e:
            if job["cancel"]:
                job.update(status="cancelled", message="Cancelled")
                shutil.rmtree(folder, ignore_errors=True)
            else:
                job.update(status="error", error=friendly_error(e))
            job["finished"] = time.time()


def unique_path(p):
    p, n = Path(p), 1
    while p.exists():
        p = p.with_name(f"{Path(p).stem.rsplit(' (', 1)[0]} ({n}){p.suffix}")
        n += 1
    return p


def public(j):
    return {k: j[k] for k in ("id", "title", "mode", "platform", "status", "percent", "speed", "eta", "message", "error", "filename", "size")}


def cleanup():
    now = time.time()
    for d in WORK.iterdir():
        if d.is_dir() and now - d.stat().st_mtime > KEEP_SECONDS:
            shutil.rmtree(d, ignore_errors=True)
    with lock:
        for jid in [i for i, j in jobs.items() if j["finished"] and now - j["finished"] > KEEP_SECONDS]:
            jobs.pop(jid)


@app.post("/api/download")
def api_download():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not allowed(url):
        return jsonify(error="That link isn't a YouTube or Twitch link."), 400
    q = str(data.get("quality") or "best")
    q = q if q.isdigit() else "best"
    try:
        s, e = parse_time(data.get("start")), parse_time(data.get("end"))
    except ValueError as ex:
        return jsonify(error=str(ex)), 400
    if s is not None and e is not None and e <= s:
        return jsonify(error="The end time has to be after the start time."), 400
    cleanup()
    job = {"id": uuid.uuid4().hex[:12], "url": url, "title": str(data.get("title") or url)[:200],
           "platform": data.get("platform") if data.get("platform") in ("youtube", "twitch") else "youtube",
           "mode": "audio" if data.get("mode") == "audio" else "video", "quality": q,
           "range": (s, e) if (s is not None or e is not None) else None, "status": "queued", "percent": 0,
           "speed": None, "eta": None, "message": "Waiting", "error": None, "filename": None, "size": None,
           "path": None, "cancel": False, "finished": None, "created": time.time()}
    with lock:
        jobs[job["id"]] = job
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    return jsonify(public(job))


@app.get("/api/jobs")
def api_jobs():
    with lock:
        return jsonify([public(j) for j in sorted(jobs.values(), key=lambda j: -j["created"])])


@app.post("/api/jobs/<jid>/cancel")
def api_cancel(jid):
    j = jobs.get(jid) or abort(404)
    j["cancel"] = True
    return jsonify(ok=True)


@app.delete("/api/jobs/<jid>")
def api_remove(jid):
    with lock:
        j = jobs.pop(jid, None)
    if j:
        j["cancel"] = True
        shutil.rmtree(WORK / jid, ignore_errors=True)
    return jsonify(ok=True)


@app.post("/api/reveal/<jid>")
def api_reveal(jid):
    j = jobs.get(jid)
    if not j or j["status"] != "done" or not j["path"] or not Path(j["path"]).exists():
        abort(404)
    if os.name == "nt":
        subprocess.Popen(["explorer", "/select,", str(Path(j["path"]))])
    else:
        webbrowser.open(Path(j["path"]).parent.as_uri())
    return jsonify(ok=True)


def main():
    cleanup()
    server = make_server("127.0.0.1", 0, app, threaded=True)   # this PC only, any free port
    url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"\n  Video Downloader  ({url})")
    print(f"  ffmpeg: {'found' if FFMPEG else 'MISSING'}   JS runtime: {', '.join(JS_RUNTIMES) or 'MISSING (YouTube may fail)'}\n")
    try:
        import webview
    except ImportError:          # running from source without pywebview: use the browser instead
        webbrowser.open(url)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return
    webview.create_window("Video Downloader", url, width=920, height=820, min_size=(520, 520))
    webview.start()


if __name__ == "__main__":
    main()
