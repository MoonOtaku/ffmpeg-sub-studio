# -*- coding: utf-8 -*-
"""FFmpeg 字幕压制 & 多段裁剪合并本地 Web 工具后端（纯 Python 标准库，零外部依赖）"""
import json
import mimetypes
import os
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = int(os.environ.get("FFSUB_PORT", "8765"))

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
LAST_DIRS: list[Path] = []
UPLOAD_DIR = Path(tempfile.gettempdir()) / "ffsub_uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


def remember_dir(fpath: str):
    try:
        d = Path(fpath).resolve().parent
        if d.is_dir():
            if d in LAST_DIRS:
                LAST_DIRS.remove(d)
            LAST_DIRS.insert(0, d)
            del LAST_DIRS[8:]
    except Exception:
        pass


def resolve_local_file(name: str, size: int) -> str:
    """Fast local lookup by exact filename + byte size to avoid copying multi-GB videos."""
    if not name or size <= 0:
        return ""
    home = Path.home()
    roots = list(LAST_DIRS) + [
        ROOT,
        ROOT.parent,
        home / "Desktop",
        home / "Downloads",
        home / "Videos",
    ]
    seen = set()
    for base in roots:
        try:
            b = base.resolve()
        except Exception:
            continue
        if b in seen or not b.is_dir():
            continue
        seen.add(b)
        cand = b / name
        try:
            if cand.is_file() and cand.stat().st_size == size:
                return str(cand)
        except Exception:
            pass
        # Check 1 level of subdirectories quickly
        try:
            for sub in b.iterdir():
                if sub.is_dir() and not sub.name.startswith("."):
                    c2 = sub / name
                    try:
                        if c2.is_file() and c2.stat().st_size == size:
                            return str(c2)
                    except Exception:
                        pass
        except Exception:
            pass
    return ""


def find_bin(name: str) -> str:
    candidates = [
        ROOT / "bin" / f"{name}.exe",
        ROOT.parent / "jav-sub" / "bin" / f"{name}.exe",
        ROOT.parent / "bin" / f"{name}.exe",
    ]
    for p in candidates:
        if p.is_file():
            return str(p)
    found = shutil.which(name)
    return found or name


FFMPEG = find_bin("ffmpeg")
FFPROBE = find_bin("ffprobe")


def check_nvenc() -> bool:
    try:
        r = subprocess.run(
            [
                FFMPEG, "-hide_banner", "-y",
                "-f", "lavfi", "-i", "testsrc=duration=0.1:size=320x240:rate=24",
                "-pix_fmt", "yuv420p", "-c:v", "h264_nvenc", "-f", "null", "-"
            ],
            capture_output=True, text=True, timeout=6, encoding="utf-8", errors="ignore"
        )
        return r.returncode == 0
    except Exception:
        return False


HAS_NVENC = check_nvenc()


def get_ffmpeg_version() -> str:
    try:
        r = subprocess.run(
            [FFMPEG, "-version"],
            capture_output=True, text=True, timeout=5, encoding="utf-8", errors="ignore"
        )
        return (r.stdout.splitlines() or ["unknown"])[0]
    except Exception as e:
        return f"not found ({e})"


def probe_video(path: str) -> dict:
    info = {"duration": 0.0, "width": 0, "height": 0, "fps": 0.0, "bitrate_kbps": 0}
    try:
        r = subprocess.run(
            [
                FFPROBE, "-v", "error",
                "-show_entries", "format=duration,bit_rate:stream=codec_type,width,height,r_frame_rate,bit_rate",
                "-of", "json", path
            ],
            capture_output=True, text=True, timeout=10, encoding="utf-8", errors="ignore"
        )
        data = json.loads(r.stdout or "{}")
        fmt = data.get("format", {})
        dur = float(fmt.get("duration") or 0)
        info["duration"] = round(dur, 3)
        fmt_br = int(fmt.get("bit_rate") or 0)
        vid_br = 0
        for st in data.get("streams", []):
            if st.get("codec_type") == "video":
                info["width"] = int(st.get("width") or 0)
                info["height"] = int(st.get("height") or 0)
                vid_br = int(st.get("bit_rate") or 0)
                rf = st.get("r_frame_rate", "0/1")
                if "/" in rf:
                    a, b = rf.split("/", 1)
                    if float(b) > 0:
                        info["fps"] = round(float(a) / float(b), 2)
                break
        br = vid_br if vid_br > 0 else max(0, fmt_br - 192000)
        if br > 0:
            info["bitrate_kbps"] = max(200, int(round(br / 1000.0)))
    except Exception:
        pass
    return info


def parse_srt(path: str) -> list[dict]:
    raw = ""
    for enc in ("utf-8-sig", "utf-8", "gb18030", "shift_jis", "latin-1"):
        try:
            raw = Path(path).read_text(encoding=enc)
            break
        except Exception:
            continue
    cues = []
    blocks = re.split(r"\r?\n\r?\n+", raw.strip())
    ts_re = re.compile(
        r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
    )
    for b in blocks:
        lines = [ln.strip() for ln in b.splitlines() if ln.strip()]
        if not lines:
            continue
        m = None
        idx = 0
        for i, ln in enumerate(lines):
            m = ts_re.search(ln)
            if m:
                idx = i
                break
        if not m:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = m.groups()
        start = int(h1) * 3600 + int(m1) * 60 + int(s1) + int(ms1.ljust(3, "0")) / 1000.0
        end = int(h2) * 3600 + int(m2) * 60 + int(s2) + int(ms2.ljust(3, "0")) / 1000.0
        text = "\n".join(lines[idx + 1:])
        cues.append({"start": round(start, 3), "end": round(end, 3), "text": text})
    return cues


def format_srt_ts(sec: float) -> str:
    sec = max(0.0, sec)
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_cues_to_srt(cues: list[dict], dst_srt: str, offset_s: float = 0.0, max_dur_s: float | None = None) -> int:
    out_lines = []
    idx = 1
    for c in cues:
        st = float(c["start"]) - offset_s
        ed = float(c["end"]) - offset_s
        if ed <= 0.01:
            continue
        if max_dur_s is not None and st >= max_dur_s:
            continue
        st = max(0.0, st)
        if max_dur_s is not None:
            ed = min(ed, max_dur_s)
        txt = (c.get("text") or "").strip()
        if not txt:
            continue
        out_lines.append(f"{idx}\n{format_srt_ts(st)} --> {format_srt_ts(ed)}\n{txt}\n")
        idx += 1
    Path(dst_srt).write_text("\n".join(out_lines), encoding="utf-8")
    return idx - 1


def pick_file_dialog(kind: str) -> str:
    if kind == "srt":
        flt = "字幕文件 (*.srt;*.ass;*.vtt)|*.srt;*.ass;*.vtt|所有文件 (*.*)|*.*"
        title = "选择字幕文件 (.srt)"
    else:
        flt = "视频文件 (*.mp4;*.mkv;*.mov;*.avi;*.ts;*.wmv;*.flv)|*.mp4;*.mkv;*.mov;*.avi;*.ts;*.wmv;*.flv|所有文件 (*.*)|*.*"
        title = "选择视频文件"

    ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$f = New-Object System.Windows.Forms.OpenFileDialog; "
        f"$f.Title = '{title}'; "
        f"$f.Filter = '{flt}'; "
        "$f.Multiselect = $false; "
        "$top = New-Object System.Windows.Forms.Form -Property @{TopMost=$true}; "
        "if ($f.ShowDialog($top) -eq 'OK') { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; Write-Output $f.FileName }; "
        "$top.Dispose()"
    )
    r = subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-Command", ps],
        capture_output=True, text=True, encoding="utf-8", errors="ignore"
    )
    return r.stdout.strip()


def hex_to_ass_color(hex_color: str) -> str:
    h = (hex_color or "#FFFFFF").strip().lstrip("#")
    if len(h) != 6:
        h = "FFFFFF"
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H00{b.upper()}{g.upper()}{r.upper()}"


def unique_output_path(vp: Path, tag: str) -> str:
    base = vp.with_name(f"{vp.stem}_{tag}.mp4")
    if not base.exists():
        return str(base)
    for i in range(1, 999):
        cand = vp.with_name(f"{vp.stem}_{tag}{i:02d}.mp4")
        if not cand.exists():
            return str(cand)
    return str(vp.with_name(f"{vp.stem}_{tag}_{int(time.time())}.mp4"))


def run_single_ffmpeg(cmd: list[str], cwd: str, job: dict, base_pct: float, span_pct: float, seg_dur: float) -> tuple[int, list[str]]:
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    with JOBS_LOCK:
        job["proc"] = proc

    err_lines: list[str] = []

    def read_stderr():
        assert proc.stderr is not None
        for ln in proc.stderr:
            s = ln.strip()
            if s:
                err_lines.append(s)
                if len(err_lines) > 30:
                    err_lines.pop(0)

    t_err = threading.Thread(target=read_stderr, daemon=True)
    t_err.start()

    assert proc.stdout is not None
    for ln in proc.stdout:
        ln = ln.strip()
        if ln.startswith("out_time_us="):
            try:
                us = int(ln.split("=", 1)[1])
                cur_s = us / 1_000_000.0
                local = min(1.0, cur_s / max(0.05, seg_dur))
                with JOBS_LOCK:
                    job["progress"] = round(min(99.5, base_pct + local * span_pct), 1)
                    job["out_time_s"] = round(cur_s, 1)
            except Exception:
                pass
        elif ln.startswith("speed="):
            with JOBS_LOCK:
                job["speed"] = ln.split("=", 1)[1]

    rc = proc.wait()
    t_err.join(timeout=2)
    return rc, err_lines


def run_ffmpeg_job(job_id: str, params: dict):
    with JOBS_LOCK:
        job = JOBS[job_id]
        job["started_at"] = time.time()

    video_path = params["video_path"]
    vp = Path(video_path)
    action = params.get("action", "clip")  # clip | full | merge
    sub_mode = (params.get("sub_mode") or "").strip().lower()
    if sub_mode not in ("hard", "soft", "none"):
        sub_mode = "hard" if bool(params.get("burn_sub", True)) else "none"
    cues = params.get("cues") or []
    srt_path = (params.get("srt_path") or "").strip()
    if sub_mode != "none" and not cues and srt_path and os.path.isfile(srt_path):
        cues = parse_srt(srt_path)

    total_dur = float(params.get("video_duration") or 0.0)
    fontsize = int(params.get("fontsize") or 20)
    font_name = (params.get("font_name") or "Microsoft YaHei").strip()
    primary_color = hex_to_ass_color(params.get("primary_color", "#FFFFFF"))
    outline_color = hex_to_ass_color(params.get("outline_color", "#000000"))
    outline = float(params.get("outline") if params.get("outline") is not None else 1.5)
    margin_v = int(params.get("margin_v") if params.get("margin_v") is not None else 20)
    encoder = params.get("encoder", "nvenc" if HAS_NVENC else "x264")
    quality = (params.get("quality") or "match").strip().lower()  # match | small | high
    src_kbps = int(params.get("video_bitrate_kbps") or 0)
    if src_kbps <= 0:
        src_kbps = int(probe_video(video_path).get("bitrate_kbps") or 0)

    style = (
        f"FontName={font_name},Fontsize={fontsize},"
        f"PrimaryColour={primary_color},OutlineColour={outline_color},"
        f"Outline={outline},Shadow=0.5,MarginV={margin_v}"
    )

    def enc_args() -> list[str]:
        if quality == "high":
            crf, cq, cap_ratio = "20", "20", 0.0
        elif quality == "small":
            crf, cq, cap_ratio = "26", "28", 0.75
        else:  # match: 贴近原片体积，自动按原片码率封顶防膨胀
            crf, cq, cap_ratio = "23", "24", 1.05

        cap_args: list[str] = []
        if cap_ratio > 0 and src_kbps > 300:
            max_k = max(400, int(round(src_kbps * cap_ratio)))
            cap_args = ["-maxrate", f"{max_k}k", "-bufsize", f"{max_k * 2}k"]

        if encoder == "nvenc" and HAS_NVENC:
            return ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", cq, "-b:v", "0"] + cap_args + [
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"
            ]
        return ["-c:v", "libx264", "-preset", "fast", "-crf", crf] + cap_args + [
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"
        ]

    out_path = (params.get("output_path") or "").strip()
    if not out_path:
        if sub_mode == "soft":
            tag = {"clip": "softsub", "full": "softsub", "merge": "merged_softsub"}.get(action, "softsub")
        else:
            tag = {"clip": "clip", "full": "sub", "merge": "merged"}.get(action, "out")
        out_path = unique_output_path(vp, tag)

    tmp_dir = tempfile.mkdtemp(prefix="ffsub_")
    try:
        with JOBS_LOCK:
            job["output_path"] = out_path

        if action == "merge":
            clips = params.get("clips") or []
            if not clips:
                raise RuntimeError("合并列表为空，请先添加至少 1 个片段")
            total_span = sum(max(0.1, float(c["end"]) - float(c["start"])) for c in clips)
            seg_files = []
            merged_cues: list[dict] = []
            cum_offset = 0.0
            acc_pct = 0.0

            for idx, clip in enumerate(clips):
                with JOBS_LOCK:
                    if job.get("cancelled"):
                        break
                    job["stage"] = f"正在处理第 {idx + 1}/{len(clips)} 段…"

                st = max(0.0, float(clip["start"]))
                ed = max(st + 0.1, float(clip["end"]))
                dur = ed - st
                span_pct = (dur / max(0.1, total_span)) * 94.0

                seg_out = os.path.join(tmp_dir, f"seg_{idx:03d}.mp4")
                cmd = [FFMPEG, "-hide_banner", "-y", "-ss", f"{st:.3f}", "-i", video_path, "-t", f"{dur:.3f}"]

                if sub_mode == "hard" and cues:
                    srt_name = f"seg_{idx:03d}.srt"
                    cnt = write_cues_to_srt(cues, os.path.join(tmp_dir, srt_name), offset_s=st, max_dur_s=dur)
                    if cnt > 0:
                        cmd += ["-vf", f"subtitles={srt_name}:force_style='{style}'"]
                elif sub_mode == "soft" and cues:
                    for c in cues:
                        cs = float(c["start"]) - st
                        ce = float(c["end"]) - st
                        if ce <= 0.01 or cs >= dur:
                            continue
                        merged_cues.append({
                            "start": round(cum_offset + max(0.0, cs), 3),
                            "end": round(cum_offset + min(dur, ce), 3),
                            "text": c.get("text", ""),
                        })

                cmd += enc_args() + ["-progress", "pipe:1", "-nostats", seg_out]
                rc, err_lines = run_single_ffmpeg(cmd, tmp_dir, job, acc_pct, span_pct, dur)
                if rc != 0:
                    raise RuntimeError("\n".join(err_lines[-8:]) or f"第 {idx + 1} 段处理失败 (code {rc})")
                seg_files.append(seg_out)
                cum_offset += dur
                acc_pct += span_pct

            with JOBS_LOCK:
                if job.get("cancelled"):
                    job["status"] = "cancelled"
                    return
                job["stage"] = "正在无损拼接并封装字幕…" if (sub_mode == "soft" and merged_cues) else "正在无损拼接所有片段…"

            concat_txt = os.path.join(tmp_dir, "concat.txt")
            Path(concat_txt).write_text(
                "\n".join(f"file '{Path(f).name}'" for f in seg_files), encoding="utf-8"
            )
            if sub_mode == "soft" and merged_cues:
                merged_srt = os.path.join(tmp_dir, "merged.srt")
                write_cues_to_srt(merged_cues, merged_srt)
                cmd_cat = [
                    FFMPEG, "-hide_banner", "-y",
                    "-f", "concat", "-safe", "0", "-i", "concat.txt",
                    "-i", "merged.srt",
                    "-map", "0:v", "-map", "0:a?", "-map", "1:0",
                    "-c:v", "copy", "-c:a", "copy", "-c:s", "mov_text",
                    "-metadata:s:s:0", "language=chi", "-disposition:s:0", "default",
                    "-movflags", "+faststart",
                    "-progress", "pipe:1", "-nostats", out_path
                ]
            else:
                cmd_cat = [
                    FFMPEG, "-hide_banner", "-y", "-f", "concat", "-safe", "0",
                    "-i", "concat.txt", "-c", "copy", "-movflags", "+faststart",
                    "-progress", "pipe:1", "-nostats", out_path
                ]
            rc, err_lines = run_single_ffmpeg(cmd_cat, tmp_dir, job, 94.0, 6.0, total_span)
            if rc != 0:
                raise RuntimeError("\n".join(err_lines[-8:]) or f"合并拼接失败 (code {rc})")
        else:
            st = max(0.0, float(params.get("start_s") or 0.0)) if action == "clip" else 0.0
            ed = float(params.get("end_s") or total_dur) if action == "clip" else total_dur
            dur = max(0.1, ed - st) if ed > st else max(0.1, total_dur)
            use_trim = action == "clip" and (st > 0.01 or (ed > st and ed < total_dur - 0.05))

            if sub_mode == "soft":
                with JOBS_LOCK:
                    job["stage"] = "正在无损封装软字幕…"
                cmd = [FFMPEG, "-hide_banner", "-y"]
                if use_trim and st > 0.01:
                    cmd += ["-ss", f"{st:.3f}"]
                cmd += ["-i", video_path]
                if use_trim and ed > st:
                    cmd += ["-t", f"{dur:.3f}"]

                has_sub_file = False
                if cues:
                    cnt = write_cues_to_srt(
                        cues, os.path.join(tmp_dir, "sub.srt"),
                        offset_s=st if use_trim else 0.0,
                        max_dur_s=dur if use_trim else None,
                    )
                    if cnt > 0:
                        has_sub_file = True
                        cmd += ["-i", "sub.srt"]

                if has_sub_file:
                    cmd += [
                        "-map", "0:v", "-map", "0:a?", "-map", "1:0",
                        "-c:v", "copy", "-c:a", "copy", "-c:s", "mov_text",
                        "-metadata:s:s:0", "language=chi", "-disposition:s:0", "default",
                    ]
                else:
                    cmd += ["-c", "copy"]
                cmd += ["-avoid_negative_ts", "make_zero", "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", out_path]
            else:
                with JOBS_LOCK:
                    job["stage"] = "正在压制导出…"
                cmd = [FFMPEG, "-hide_banner", "-y"]
                if use_trim and st > 0.01:
                    cmd += ["-ss", f"{st:.3f}"]
                cmd += ["-i", video_path]
                if use_trim and ed > st:
                    cmd += ["-t", f"{dur:.3f}"]

                if sub_mode == "hard" and cues:
                    cnt = write_cues_to_srt(
                        cues, os.path.join(tmp_dir, "sub.srt"),
                        offset_s=st if use_trim else 0.0,
                        max_dur_s=dur if use_trim else None,
                    )
                    if cnt > 0:
                        cmd += ["-vf", f"subtitles=sub.srt:force_style='{style}'"]

                cmd += enc_args() + ["-movflags", "+faststart", "-progress", "pipe:1", "-nostats", out_path]

            rc, err_lines = run_single_ffmpeg(cmd, tmp_dir, job, 0.0, 100.0, dur)
            if rc != 0:
                with JOBS_LOCK:
                    if job.get("cancelled"):
                        job["status"] = "cancelled"
                        return
                raise RuntimeError("\n".join(err_lines[-8:]) or f"FFmpeg 退出码 {rc}")

        with JOBS_LOCK:
            job["proc"] = None
            job["elapsed"] = round(time.time() - job["started_at"], 1)
            if job.get("cancelled"):
                job["status"] = "cancelled"
            elif os.path.isfile(out_path):
                job["status"] = "done"
                job["progress"] = 100.0
                job["output_size_mb"] = round(os.path.getsize(out_path) / (1024 * 1024), 2)
            else:
                job["status"] = "error"
                job["error"] = "未生成输出文件"
    except Exception as e:
        with JOBS_LOCK:
            job["proc"] = None
            job["elapsed"] = round(time.time() - job["started_at"], 1)
            job["status"] = "cancelled" if job.get("cancelled") else "error"
            job["error"] = str(e)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, data: dict, status: int = 200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        n = int(self.headers.get("Content-Length", "0") or 0)
        if n <= 0:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path in ("/", "/index.html"):
            html = (ROOT / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if parsed.path == "/api/env":
            self._json({
                "ffmpeg": FFMPEG,
                "ffmpeg_version": get_ffmpeg_version(),
                "has_nvenc": HAS_NVENC,
            })
            return

        if parsed.path == "/api/status":
            jid = (qs.get("id") or [""])[0]
            with JOBS_LOCK:
                job = JOBS.get(jid)
                if not job:
                    self._json({"error": "job not found"}, 404)
                    return
                safe = {k: v for k, v in job.items() if k != "proc"}
            self._json(safe)
            return

        if parsed.path == "/api/media":
            fpath = (qs.get("path") or [""])[0]
            if not fpath or not os.path.isfile(fpath):
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            size = os.path.getsize(fpath)
            ctype = mimetypes.guess_type(fpath)[0] or "video/mp4"
            rng = self.headers.get("Range")
            if rng:
                m = re.match(r"bytes=(\d+)-(\d*)", rng)
                if m:
                    s = int(m.group(1))
                    e = int(m.group(2)) if m.group(2) else size - 1
                    e = min(e, size - 1)
                    length = e - s + 1
                    self.send_response(206)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {s}-{e}/{size}")
                    self.send_header("Content-Length", str(length))
                    self.end_headers()
                    with open(fpath, "rb") as f:
                        f.seek(s)
                        rem = length
                        while rem > 0:
                            chunk = f.read(min(262144, rem))
                            if not chunk:
                                break
                            try:
                                self.wfile.write(chunk)
                            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                                break
                            rem -= len(chunk)
                    return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            with open(fpath, "rb") as f:
                while True:
                    chunk = f.read(262144)
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        break
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/api/upload-video":
            raw_name = urllib.parse.unquote((qs.get("name") or ["video.mp4"])[0])
            safe_name = re.sub(r'[<>:"/\\|?*]', "_", Path(raw_name).name) or "video.mp4"
            dst = UPLOAD_DIR / safe_name
            total = int(self.headers.get("Content-Length", "0") or 0)
            rem = total
            with open(dst, "wb") as f:
                while rem > 0:
                    chunk = self.rfile.read(min(1048576, rem))
                    if not chunk:
                        break
                    f.write(chunk)
                    rem -= len(chunk)
            meta = probe_video(str(dst))
            self._json({
                "ok": True,
                "path": str(dst),
                "name": safe_name,
                "size_mb": round(dst.stat().st_size / (1024 * 1024), 2),
                **meta,
            })
            return

        body = self._read_json()

        if parsed.path == "/api/resolve-video":
            name = (body.get("name") or "").strip()
            size = int(body.get("size") or 0)
            found = resolve_local_file(name, size)
            if not found:
                self._json({"ok": False})
                return
            p = Path(found)
            remember_dir(found)
            meta = probe_video(found)
            self._json({
                "ok": True,
                "path": found,
                "name": p.name,
                "size_mb": round(p.stat().st_size / (1024 * 1024), 2),
                **meta,
            })
            return

        if parsed.path == "/api/upload-srt":
            raw_name = (body.get("name") or "subtitle.srt").strip()
            text = body.get("text") or ""
            safe_name = re.sub(r'[<>:"/\\|?*]', "_", Path(raw_name).name) or "subtitle.srt"
            dst = UPLOAD_DIR / safe_name
            dst.write_text(text, encoding="utf-8")
            cues = parse_srt(str(dst))
            self._json({
                "ok": True,
                "path": str(dst),
                "name": safe_name,
                "cue_count": len(cues),
                "cues": cues,
            })
            return

        if parsed.path == "/api/pick-file":
            kind = body.get("kind", "video")
            fpath = (body.get("path") or "").strip() or pick_file_dialog(kind)
            if not fpath or not os.path.isfile(fpath):
                self._json({"ok": False, "cancelled": not bool(fpath)})
                return
            p = Path(fpath)
            remember_dir(fpath)
            if kind == "srt":
                cues = parse_srt(fpath)
                self._json({
                    "ok": True,
                    "path": fpath,
                    "name": p.name,
                    "cue_count": len(cues),
                    "cues": cues,
                })
            else:
                meta = probe_video(fpath)
                self._json({
                    "ok": True,
                    "path": fpath,
                    "name": p.name,
                    "size_mb": round(p.stat().st_size / (1024 * 1024), 2),
                    **meta,
                })
            return

        if parsed.path == "/api/save-srt":
            srt_path = (body.get("srt_path") or "").strip()
            cues = body.get("cues") or []
            if not srt_path or not cues:
                self._json({"ok": False, "error": "缺少字幕路径或内容"}, 400)
                return
            p = Path(srt_path)
            out_srt = str(p.with_name(f"{p.stem}_edited.srt"))
            write_cues_to_srt(cues, out_srt)
            self._json({"ok": True, "path": out_srt})
            return

        if parsed.path == "/api/start":
            if not body.get("video_path") or not os.path.isfile(body["video_path"]):
                self._json({"ok": False, "error": "请先选择有效的视频文件"}, 400)
                return
            jid = uuid.uuid4().hex[:10]
            with JOBS_LOCK:
                JOBS[jid] = {
                    "id": jid,
                    "status": "running",
                    "stage": "准备中…",
                    "progress": 0.0,
                    "speed": "",
                    "out_time_s": 0.0,
                    "output_path": "",
                    "error": "",
                    "proc": None,
                }
            threading.Thread(target=run_ffmpeg_job, args=(jid, body), daemon=True).start()
            self._json({"ok": True, "id": jid})
            return

        if parsed.path == "/api/cancel":
            jid = body.get("id", "")
            with JOBS_LOCK:
                job = JOBS.get(jid)
                if job and job.get("proc"):
                    job["cancelled"] = True
                    try:
                        job["proc"].terminate()
                    except Exception:
                        pass
            self._json({"ok": True})
            return

        if parsed.path == "/api/open-folder":
            fpath = (body.get("path") or "").strip()
            if fpath and os.path.exists(fpath):
                subprocess.Popen(["explorer", "/select,", os.path.normpath(fpath)])
                self._json({"ok": True})
            else:
                self._json({"ok": False}, 400)
            return

        self.send_error(HTTPStatus.NOT_FOUND)


class ThreadingHTTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    url = f"http://{HOST}:{PORT}"
    print("============================================================")
    print("  FFmpeg 字幕剪辑 & 合并工坊  |  by 月下的otaku")
    print("  [声明] 本软件完全免费！如果你是花钱买的，请立刻找对方退款！")
    print("  [交流群] QQ讨论组: 1125438244")
    print("  [合作/定制] 接商单 / 私人工具定制 / 视频制作")
    print("              微信: yongxinjiaoai  |  QQ: 1900785416")
    print("============================================================")
    print(f"[已启动] {url}")
    print(f"[FFmpeg] {FFMPEG} (NVENC={'可用' if HAS_NVENC else '不可用'})")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    with ThreadingHTTPServer((HOST, PORT), Handler) as srv:
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print("\n已停止。")


if __name__ == "__main__":
    main()
