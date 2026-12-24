"""KK Clips web server (standard library only)."""
import hmac, json, os, queue, re, secrets, shutil, threading, time, traceback, uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote

import pipeline

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("DATA_DIR", os.path.join(ROOT, "data"))
PASSWORD = os.environ.get("APP_PASSWORD", "")
MAX_UPLOAD = int(os.environ.get("MAX_UPLOAD_MB", "2048")) * 1024 * 1024
KEEP_JOBS = int(os.environ.get("KEEP_JOBS", "15"))
# Visitors (no password) get a small free allowance and only ever see their own videos.
PUBLIC = os.environ.get("PUBLIC", "1") == "1"
V_MB = int(os.environ.get("VISITOR_MAX_MB", "150"))
V_MINUTES = int(os.environ.get("VISITOR_MAX_MINUTES", "10"))
V_CLIPS = int(os.environ.get("VISITOR_MAX_CLIPS", "3"))
V_DAILY = int(os.environ.get("VISITOR_DAILY", "2"))
V_TOTAL = int(os.environ.get("VISITOR_DAILY_TOTAL", "25"))
V_QUEUE = int(os.environ.get("VISITOR_QUEUE", "4"))
V_KEEP_HOURS = 24
os.makedirs(DATA, exist_ok=True)
uses = []       # [time, visitor id, ip, job id] for the last 24 hours
uploading = 0   # visitor uploads in progress
PAGES = {"/": ("home.html", "text/html; charset=utf-8"), "/index.html": ("home.html", "text/html; charset=utf-8"),
         "/app": ("app.html", "text/html; charset=utf-8"), "/privacy": ("privacy.html", "text/html; charset=utf-8")}
MEDIA = {f"/home/{n}.{e}": t for n in ("podcast", "dancer", "street", "creator")
         for e, t in (("mp4", "video/mp4"), ("jpg", "image/jpeg"))}

jobs = {}
lock = threading.Lock()
work = queue.Queue()
ID_RE = re.compile(r"^[a-f0-9]{12}$")


class Cancelled(Exception):
    pass


def save(job):
    with open(os.path.join(DATA, job["id"], "job.json"), "w") as f:
        json.dump(job, f)


def load_jobs():
    for d in os.listdir(DATA):
        p = os.path.join(DATA, d, "job.json")
        if os.path.exists(p):
            try:
                j = json.load(open(p))
                if j.get("status") in ("queued", "working"):
                    j.update(status="error", error="Server restarted while working. Please try again.")
                jobs[j["id"]] = j
            except Exception:
                pass


def cleanup():
    old = time.time() - V_KEEP_HOURS * 3600
    done = sorted(jobs.values(), key=lambda j: j["created"], reverse=True)
    mine = [j for j in done if not j.get("visitor")][KEEP_JOBS:]
    theirs = [j for i, j in enumerate([j for j in done if j.get("visitor")]) if i >= 30 or j["created"] < old]
    for j in mine + theirs:
        if j["status"] in ("done", "error"):
            shutil.rmtree(os.path.join(DATA, j["id"]), ignore_errors=True)
            jobs.pop(j["id"], None)


def cleaner():
    while True:
        time.sleep(900)
        with lock:
            cleanup()


def limit_error(vid, ip):
    """Why this visitor can't start a video now, or None. Call with the lock held."""
    uses[:] = [u for u in uses if u[0] > time.time() - 86400]
    if any(j.get("visitor") == vid and j["status"] in ("queued", "working") for j in jobs.values()):
        return "Your video is still being made. You can see it below."
    if sum(1 for u in uses if u[1] == vid or u[2] == ip) >= V_DAILY:
        return f"You've used your {V_DAILY} free videos for today. Come back tomorrow."
    if len(uses) >= V_TOTAL:
        return "All free videos for today are used up. Come back tomorrow."
    if uploading >= 2 or sum(1 for j in jobs.values() if j["status"] in ("queued", "working")) >= V_QUEUE:
        return "KK Clips is busy right now. Please try again in a few minutes."
    return None


def is_video(path):
    """Only real video containers: playlist files could make ffmpeg open other files."""
    with open(path, "rb") as f:
        b = f.read(16)
    return b[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip") or b[:4] == b"\x1a\x45\xdf\xa3" \
        or (b[:4] == b"RIFF" and b[8:12] == b"AVI ")


def worker():
    while True:
        jid = work.get()
        job = jobs.get(jid)
        if not job:  # cancelled while waiting
            continue
        jdir = os.path.join(DATA, jid)

        def update(**kw):
            with lock:
                if job.get("cancel"):
                    raise Cancelled()
                job.update(kw)
                save(job)

        update(status="working", stage="Starting", pct=1)
        try:
            pipeline.process(job, jdir, update)
            if job.get("source") and os.path.exists(job["source"]):
                os.remove(job["source"])  # free disk; clips are kept
        except Cancelled:
            with lock:
                jobs.pop(jid, None)
            shutil.rmtree(jdir, ignore_errors=True)
            continue
        except pipeline.PipelineError as e:
            print(f"[kk] job failed: {e}", flush=True)
            msg = str(e)
            if job.get("visitor") and not getattr(e, "public", False):
                msg = "We couldn't make clips from this video. Please try a different one."
            update(status="error", error=msg)
        except Exception as e:
            traceback.print_exc()
            update(status="error", error="Something went wrong. Please try again." if job.get("visitor")
                   else f"Something went wrong: {e}")
        if job["status"] == "error" and job.get("visitor"):
            if job.get("source") and os.path.exists(job["source"]):
                os.remove(job["source"])
            with lock:  # a failed video doesn't use up a free try
                uses[:] = [x for x in uses if x[3] != jid]
        with lock:
            cleanup()


def new_job(name, options, url=None):
    jid = uuid.uuid4().hex[:12]
    os.makedirs(os.path.join(DATA, jid))
    job = {"id": jid, "name": name, "url": url, "source": None, "options": options, "status": "queued",
           "stage": "Waiting in line", "pct": 0, "clips": [], "created": time.time()}
    return job


def parse_options(q):
    g = lambda k, d: (q.get(k) or [d])[0]
    clamp = lambda v, lo, hi: max(lo, min(hi, int(v)))
    min_len = clamp(g("min_len", 20), 5, 170)
    return {"count": clamp(g("count", 5), 1, 15), "min_len": min_len,
            "max_len": clamp(g("max_len", 60), min_len + 5, 180),
            "layout": "crop" if g("layout", "fit") == "crop" else "fit",
            "captions": g("captions", "1") == "1", "hook": g("hook", "1") == "1",
            "language": re.sub(r"[^a-z]", "", g("language", ""))[:3],
            "endcard": g("endcard", "yt") if g("endcard", "yt") in ("yt", "ig", "none") else "yt",
            "handle": re.sub(r"[^@A-Za-z0-9._-]", "", g("handle", ""))[:40],
            "topic": re.sub(r"[{}\\]", "", g("topic", ""))[:200]}


class H(BaseHTTPRequestHandler):
    server_version = "KKClips"

    def log_message(self, *a):
        pass

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        super().end_headers()

    def send_json(self, obj, code=200, headers=None):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    timeout = 90  # drop connections that stall

    def authed(self, q):
        """True for the owner. With no password set, the site is private to whoever runs it (Mac mode)."""
        if not PASSWORD:
            return True
        given = self.headers.get("X-Pass") or (q.get("p") or [""])[0]
        return hmac.compare_digest(given.encode(), PASSWORD.encode())

    def visitor(self):
        m = re.search(r"(?:^|;\s*)kkv=([a-f0-9]{32})(?:;|$)", self.headers.get("Cookie") or "")
        return m.group(1) if m else None

    def ip(self):
        return self.headers.get("CF-Connecting-IP") or (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip() \
            or self.client_address[0]

    def may_see(self, job, owner):
        return bool(job) and (owner or (PUBLIC and bool(job.get("visitor")) and job["visitor"] == self.visitor()))

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in PAGES:
            name, ctype = PAGES[u.path]
            return self.send_file(os.path.join(ROOT, "static", name), ctype)
        if u.path in MEDIA:
            return self.send_file(os.path.join(ROOT, "static", u.path[1:]), MEDIA[u.path], cache=86400)
        if u.path == "/api/health":
            return self.send_json({"ok": True, "ai_key": bool(pipeline.LLM_KEY), "password": bool(PASSWORD)})
        owner = self.authed(q)
        if u.path == "/api/me":
            if not owner and (self.headers.get("X-Pass") or not PUBLIC):
                return self.send_json({"error": "Wrong password"}, 401)
            if owner:
                return self.send_json({"owner": True})
            vid = self.visitor() or secrets.token_hex(16)
            with lock:
                err = limit_error(vid, self.ip())
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
            return self.send_json({"owner": False, "limit": err, "max_mb": V_MB, "max_minutes": V_MINUTES,
                                   "max_clips": V_CLIPS, "daily": V_DAILY},
                                  headers={"Set-Cookie": f"kkv={vid}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax{secure}"})
        if not owner and not PUBLIC:
            return self.send_json({"error": "Wrong password"}, 401)
        if u.path == "/api/jobs":
            with lock:
                lst = sorted((j for j in jobs.values() if self.may_see(j, owner)), key=lambda j: j["created"], reverse=True)
                return self.send_json([{k: j.get(k) for k in ("id", "name", "status", "stage", "pct", "created")}
                                       | {"count": len(j.get("clips") or [])} for j in lst])
        m = re.match(r"^/api/jobs/([a-f0-9]{12})$", u.path)
        if m:
            j = jobs.get(m.group(1))
            return self.send_json({k: v for k, v in j.items() if k not in ("visitor", "source")}) \
                if self.may_see(j, owner) else self.send_json({"error": "Not found"}, 404)
        m = re.match(r"^/files/([a-f0-9]{12})/(clip\d+(?:_cover)?\.(mp4|jpg))$", u.path)
        if m and self.may_see(jobs.get(m.group(1)), owner):
            ctype = "video/mp4" if m.group(3) == "mp4" else "image/jpeg"
            dl = (q.get("dl") or [""])[0]
            return self.send_file(os.path.join(DATA, m.group(1), m.group(2)), ctype, download=dl)
        self.send_json({"error": "Not found"}, 404)

    def do_POST(self):
        global uploading
        self.close_connection = True
        u = urlparse(self.path)
        q = parse_qs(u.query)
        owner, vid = self.authed(q), None
        if not owner:
            vid = self.visitor()
            if not PUBLIC or self.headers.get("X-Pass"):
                return self.send_json({"error": "Wrong password"}, 401)
            if u.path != "/api/upload":  # links use the owner's YouTube login, so they stay private
                return self.send_json({"error": "Please upload a video file"}, 403)
            if not vid:
                return self.send_json({"error": "Please allow cookies for this site and reload the page"}, 400)
        try:
            opts = parse_options(q)
        except ValueError:
            return self.send_json({"error": "Those settings didn't work"}, 400)
        if not owner:
            opts.update(count=min(opts["count"], V_CLIPS), min_len=min(opts["min_len"], 30), max_len=min(opts["max_len"], 60),
                        max_seconds=V_MINUTES * 60, small=True)
            with lock:
                err = limit_error(vid, self.ip())
                if not err:
                    uploading += 1
            if err:
                return self.send_json({"error": err}, 429)
            try:
                return self.take(u, q, opts, vid)
            finally:
                with lock:
                    uploading -= 1
        return self.take(u, q, opts, None)

    def take(self, u, q, opts, vid):
        if u.path == "/api/link":
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            link = (body.get("url") or "").strip()
            if not re.match(r"^https?://", link):
                return self.send_json({"error": "Paste a full video link (https://...)"}, 400)
            job = new_job(link, opts, url=link)
        elif u.path == "/api/upload":
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return self.send_json({"error": "Empty file"}, 400)
            cap = V_MB * 1048576 if vid else MAX_UPLOAD
            if n > cap:
                return self.send_json({"error": f"File too big (max {cap // 1048576} MB)"}, 413)
            name = unquote((q.get("name") or ["video.mp4"])[0])[:120]
            ext = os.path.splitext(name)[1].lower()
            ext = ext if ext in (".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi") else ".mp4"
            job = new_job(os.path.splitext(name)[0], opts)
            path = os.path.join(DATA, job["id"], "source" + ext)
            left = n
            with open(path, "wb") as f:
                while left > 0:
                    try:
                        chunk = self.rfile.read(min(1 << 20, left))
                    except OSError:
                        break
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            if left > 0:
                shutil.rmtree(os.path.join(DATA, job["id"]), ignore_errors=True)
                return self.send_json({"error": "Upload was cut off. Try again."}, 400)
            if not is_video(path):
                shutil.rmtree(os.path.join(DATA, job["id"]), ignore_errors=True)
                return self.send_json({"error": "That isn't a video file we can use. Try an MP4 or MOV."}, 400)
            job["source"] = path
        else:
            return self.send_json({"error": "Not found"}, 404)
        job["visitor"] = vid
        with lock:
            if vid:
                uses.append([time.time(), vid, self.ip(), job["id"]])
            jobs[job["id"]] = job
            save(job)
        work.put(job["id"])
        self.send_json({"id": job["id"]})

    def do_DELETE(self):
        u = urlparse(self.path)
        owner = self.authed(parse_qs(u.query))
        m = re.match(r"^/api/jobs/([a-f0-9]{12})$", u.path)
        j = jobs.get(m.group(1)) if m else None
        if not self.may_see(j, owner):
            return self.send_json({"error": "Not found"}, 404)
        with lock:
            if j["status"] == "working":
                j["cancel"] = True  # the worker stops at its next step
                return self.send_json({"ok": True})
            jobs.pop(j["id"], None)
        shutil.rmtree(os.path.join(DATA, j["id"]), ignore_errors=True)
        self.send_json({"ok": True})

    def send_file(self, path, ctype, download="", cache=0):
        if not os.path.exists(path):
            return self.send_json({"error": "Not found"}, 404)
        size = os.path.getsize(path)
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        m = re.match(r"bytes=(\d*)-(\d*)", rng or "")
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", f"public, max-age={cache}" if cache else "private, no-cache")
        self.send_header("Content-Length", str(end - start + 1))
        if download:
            safe = re.sub(r"[^A-Za-z0-9 _.-]", "", download)[:80] or "clip.mp4"
            self.send_header("Content-Disposition", f'attachment; filename="{safe}"')
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            try:
                while left > 0:
                    chunk = f.read(min(1 << 18, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass


if __name__ == "__main__":
    load_jobs()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=cleaner, daemon=True).start()
    port = int(os.environ.get("PORT", "8000"))
    print(f"KK Clips running on http://0.0.0.0:{port}")
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()
