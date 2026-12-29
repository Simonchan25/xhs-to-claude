#!/usr/bin/env python3
"""Fetch xhs / bilibili share links into downloads/<ts>_<platform>/.

Usage: python fetch.py <url>
Output: prints the absolute output dir path on success.
"""
import sys, os, re, json, shutil, socket, subprocess, tempfile, urllib.request
from collections import Counter
from datetime import datetime
from http.client import HTTPException, IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError

WHISPER_MODEL = os.environ.get("SHARE_LINK_WHISPER_MODEL", "mlx-community/whisper-large-v3-turbo")
TRANSCRIBE = os.environ.get("SHARE_LINK_NO_TRANSCRIBE") != "1"

UA_IOS = "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1"
DOWNLOADS = Path(os.environ.get("SHARE_LINK_DOWNLOADS") or (Path.cwd() / "downloads")).resolve()


def http(url, binary=False, referer=None):
    req = urllib.request.Request(url)
    req.add_header("User-Agent", UA_IOS)
    if referer:
        req.add_header("Referer", referer)
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read()
        return (data if binary else data.decode("utf-8", "ignore"), r.geturl())


def request_error(exc):
    # Exception messages can contain signed URLs. Report the failure without them.
    if isinstance(exc, HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, URLError) and isinstance(exc.reason, OSError):
        exc = exc.reason
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "request timed out"
    if isinstance(exc, IncompleteRead):
        return "incomplete response"
    return type(exc).__name__


def unesc(s):
    # field value extracted from embedded JSON: decode \u00xx escapes
    try:
        return json.loads('"' + s + '"')
    except Exception:
        return s


def slugify(s, n=40):
    s = re.sub(r"[\s/\\:*?\"<>|]+", "_", s).strip("_")
    return s[:n] or "note"


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def probe_duration(path):
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)])
    try:
        return float(r.stdout.strip())
    except Exception:
        return 0.0


def extract_frames(video, outdir, duration, n=12):
    outdir.mkdir(exist_ok=True)
    if duration <= 0:
        # Round up so even a short stream of unknown duration yields a frame.
        result = run(["ffmpeg", "-i", str(video), "-vf", "fps=1/10:round=up", "-q:v", "4",
                      str(outdir / "frame_%03d.jpg"), "-y", "-loglevel", "error"])
        if result.returncode:
            return []
        return sorted(p.name for p in outdir.glob("frame_*.jpg") if p.is_file() and p.stat().st_size)
    frames = []
    step = duration / n
    for i in range(n):
        t = min(step * (i + 0.5), max(0.0, duration - 0.2))
        frame = outdir / f"frame_{i:02d}.jpg"
        result = run(["ffmpeg", "-ss", f"{t:.2f}", "-i", str(video),
                      "-frames:v", "1", "-q:v", "4", str(frame), "-y", "-loglevel", "error"])
        if not result.returncode and frame.is_file() and frame.stat().st_size:
            frames.append(frame.name)
    return frames


def dedupe_consecutive(text, max_repeat=2):
    lines = text.splitlines()
    out, last, count = [], None, 0
    for ln in lines:
        key = ln.strip()
        if key == last and key:
            count += 1
            if count <= max_repeat:
                out.append(ln)
        else:
            last, count = key, 1
            out.append(ln)
    return "\n".join(out)


def transcribe(video_path, outdir):
    if not TRANSCRIBE or not shutil.which("mlx_whisper"):
        return None
    r = run(["mlx_whisper", str(video_path),
             "--model", WHISPER_MODEL,
             "--language", "zh",
             "--output-format", "all",
             "--output-dir", str(outdir),
             "--verbose", "False"])
    if r.returncode != 0:
        return {"error": r.stderr[-500:].strip() or f"mlx_whisper exited with status {r.returncode}"}
    stem = video_path.stem
    txt_path = outdir / f"{stem}.txt"
    srt_path = outdir / f"{stem}.srt"
    if not txt_path.is_file() and not srt_path.is_file():
        return {"error": "mlx_whisper produced neither a transcript nor subtitles"}
    if txt_path.is_file():
        cleaned = dedupe_consecutive(txt_path.read_text())
        txt_path.write_text(cleaned)
    return {
        "txt": txt_path.name if txt_path.is_file() else None,
        "srt": srt_path.name if srt_path.is_file() else None,
        "model": WHISPER_MODEL,
    }


def process_video(video, meta):
    meta["videoFile"] = video.name
    try:
        duration = meta.get("duration") or probe_duration(video)
        meta["duration"] = round(duration, 2)
        # For long Bilibili videos, sample about once per minute (12–36 frames).
        count = min(max(12, int(duration / 60)), 36) if meta["platform"] == "bilibili" else 12
        meta["frames"] = extract_frames(video, video.parent / "frames", duration, n=count)
    except FileNotFoundError as exc:
        if exc.filename not in ("ffmpeg", "ffprobe"):
            raise
        meta["videoError"] = f"{exc.filename} not found — install FFmpeg"
        return
    if not meta["frames"]:
        meta["videoError"] = "ffmpeg produced no usable video frames"
        return
    transcript = transcribe(video, video.parent)
    if transcript:
        meta["transcript"] = transcript


def note_strings(html, field):
    # Let the JSON decoder find the closing quote, including after escapes.
    decoder = json.JSONDecoder()
    for match in re.finditer(rf'"{field}":(?=")', html):
        try:
            value, _ = decoder.raw_decode(html, match.end())
        except json.JSONDecodeError:
            continue
        yield value


def fetch_xhs(url, outdir, html=None):
    final = url
    if html is None:
        try:
            html, final = http(url)
        except (OSError, HTTPException) as exc:
            return {"platform": "xhs", "url": url,
                    "error": f"Xiaohongshu page: {request_error(exc)}"}
    title = next(note_strings(html, "title"), "")
    desc = next(note_strings(html, "desc"), "")
    type_m = re.search(r'"type":"(video|normal|multi)"', html)
    type_ = type_m.group(1) if type_m else "unknown"

    nicks = Counter(nick for nick in note_strings(html, "nickname") if nick)
    author = nicks.most_common(1)[0][0] if nicks else ""

    note_id_m = re.search(r"/(?:discovery/item|explore)/([a-f0-9]+)", final)
    note_id = note_id_m.group(1) if note_id_m else ""

    meta = {"platform": "xhs", "url": final, "noteId": note_id,
            "type": type_, "title": title, "author": author, "desc": desc}

    covers = re.findall(r'"cover":\{[^}]*"url":"([^"]+)"', html)
    if covers:
        try:
            (outdir / "cover.jpg").write_bytes(
                http(unesc(covers[0]), binary=True, referer="https://www.xiaohongshu.com/")[0])
            meta["cover"] = "cover.jpg"
        except Exception as e:
            meta["coverError"] = str(e)

    if type_ == "video":
        master = re.findall(r'"masterUrl":"([^"]+)"', html)
        uniq = []
        seen = set()
        for u in map(unesc, master):
            if u not in seen:
                seen.add(u); uniq.append(u)
        meta["videoUrls"] = uniq
        if not uniq:
            meta["videoError"] = "no Xiaohongshu video URL found"
        else:
            vp = outdir / "video.mp4"
            try:
                data = http(uniq[0], binary=True, referer="https://www.xiaohongshu.com/")[0]
            except (OSError, HTTPException) as exc:
                meta["videoError"] = f"Xiaohongshu video: {request_error(exc)}"
                return meta
            if not data:
                meta["videoError"] = "empty Xiaohongshu video response"
                return meta
            vp.write_bytes(data)
            del data
            process_video(vp, meta)
    elif type_ in ("normal", "multi"):
        def _fid(u):
            return u.split("?")[0].rsplit("/", 1)[-1].split("!")[0]
        raw = re.findall(r'"url":"(http[^"]*xhscdn[^"]*)"', html)
        raw += re.findall(r'"urlDefault":"([^"]+)"', html)
        decoded = [unesc(u) for u in raw]
        candidates = [u for u in decoded
                      if "sns-avatar" not in u and "emoji" not in u
                      and "!style_" not in u
                      and _fid(u).startswith("1040g")]
        seen = set(); uniq = []
        for u in candidates:
            fid = _fid(u)
            if fid in seen:
                continue
            seen.add(fid); uniq.append(u)
        # fallback: if prefix filter stripped everything (older format), loosen
        if not uniq:
            for u in decoded:
                if "sns-avatar" in u or "emoji" in u: continue
                fid = _fid(u)
                if fid and fid not in seen:
                    seen.add(fid); uniq.append(u)
        idir = outdir / "images"; idir.mkdir(exist_ok=True)
        saved = []
        for i, u in enumerate(uniq[:20]):
            try:
                data = http(u, binary=True, referer="https://www.xiaohongshu.com/")[0]
                if not data:
                    continue
                (idir / f"{i:02d}.jpg").write_bytes(data)
                saved.append(f"images/{i:02d}.jpg")
            except Exception:
                pass
        meta["images"] = saved
        if not saved and not (title or desc):
            meta["error"] = "no note text or images found"
    else:
        meta["error"] = "unrecognized Xiaohongshu note type"
    return meta


def fetch_bilibili(url, outdir):
    if not shutil.which("yt-dlp"):
        return {"platform": "bilibili", "url": url,
                "error": "yt-dlp not installed — run: pip install yt-dlp"}
    probe = run(["yt-dlp", "--dump-single-json", "--no-download", "--no-playlist", url])
    if probe.returncode != 0:
        return {"platform": "bilibili", "url": url,
                "error": probe.stderr[-500:].strip() or f"yt-dlp probe exited with status {probe.returncode}"}
    info = json.loads(probe.stdout)
    meta = {
        "platform": "bilibili",
        "url": url,
        "bvid": info.get("id", ""),
        "title": info.get("title", ""),
        "author": info.get("uploader", ""),
        "desc": info.get("description", "") or "",
        "duration": round(info.get("duration") or 0, 2),
    }
    thumb = info.get("thumbnail")
    if thumb:
        try:
            (outdir / "cover.jpg").write_bytes(http(thumb, binary=True)[0])
            meta["cover"] = "cover.jpg"
        except Exception as e:
            meta["coverError"] = str(e)
    # Prefer H.264 (avc) over AV1 — older ffmpeg installs can't decode av1 for frame extraction
    dl = run(["yt-dlp",
              "-f", "bv*[vcodec^=avc1]+ba/bv*[vcodec^=avc]+ba/b[vcodec^=avc]/bv*+ba/b",
              "--merge-output-format", "mp4",
              "--no-playlist",
              "-o", str(outdir / "video.%(ext)s"),
              "--quiet", "--no-progress",
              url])
    if dl.returncode != 0:
        meta["videoError"] = dl.stderr[-500:].strip() or f"yt-dlp exited with status {dl.returncode}"
        return meta
    vids = [p for p in outdir.glob("video.*")
            if p.suffix.lower() in (".mp4", ".mkv", ".flv", ".webm")
            and p.is_file() and p.stat().st_size > 0]
    if not vids:
        meta["videoError"] = "no video file produced"
        return meta
    process_video(vids[0], meta)
    return meta


def detect(url):
    if "xiaohongshu.com" in url or "xhslink.com" in url: return "xhs"
    if "bilibili.com" in url or "b23.tv" in url: return "bilibili"
    return "unknown"


def main():
    if len(sys.argv) < 2:
        print("usage: fetch.py <url>", file=sys.stderr); sys.exit(1)
    url = sys.argv[1].strip()
    html = None
    if "xhslink.com" in url or "b23.tv" in url:
        try:
            html, url = http(url)
        except (OSError, HTTPException) as exc:
            print(f"Short link failed: {request_error(exc)}", file=sys.stderr)
            sys.exit(1)
    plat = detect(url)
    if plat == "unknown":
        print(f"unsupported url: {url}", file=sys.stderr); sys.exit(2)

    DOWNLOADS.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    slug = slugify(url.split("?")[0].rstrip("/").split("/")[-1])
    outdir = DOWNLOADS / f"{ts}_{plat}_{slug}"
    try:
        outdir.mkdir()
    except FileExistsError:
        # Never mistake a previous run's media for this download.
        outdir = Path(tempfile.mkdtemp(prefix=f"{outdir.name}_", dir=DOWNLOADS))

    meta = fetch_xhs(url, outdir, html) if plat == "xhs" else fetch_bilibili(url, outdir)
    (outdir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2))
    error = meta.get("error") or meta.get("videoError")
    if error:
        print(f"Fetch failed: {error}\nDetails: {outdir / 'meta.json'}", file=sys.stderr)
        sys.exit(1)
    body = f"# {meta.get('title','')}\n\n**作者**：{meta.get('author','')}\n**平台**：{meta.get('platform','')}\n**链接**：{meta.get('url','')}\n"
    if meta.get("duration"):
        body += f"**时长**：{meta['duration']}s\n"
    body += f"\n## 文案\n\n{meta.get('desc','')}\n"
    tr = meta.get("transcript") or {}
    if tr.get("error"):
        print(f"Transcription failed: {tr['error']}", file=sys.stderr)
    if tr.get("txt"):
        transcript_text = (outdir / tr["txt"]).read_text().strip()
        body += f"\n## 音频转录（whisper）\n\n{transcript_text}\n"
    (outdir / "content.md").write_text(body)
    print(str(outdir))


if __name__ == "__main__":
    main()
