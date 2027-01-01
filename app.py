from flask import Flask, render_template, request, redirect, session, send_from_directory, flash, url_for
import os
import subprocess
import json
import hashlib
import threading
import time
import uuid
import secrets
import queue
import select
from urllib.parse import urlparse
import psutil
# Thư viện cho mã hóa
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.backends import default_backend
import base64

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "supersecretkey_for_flask_session")

# --- Constants ---
UPLOAD_FOLDER = "uploads"
PASS_FILE = "password.txt"
STREAMS_FILE = "streams.json"
RESTREAMS_FILE = "restreams.json"
BACKUP_FILE = "streams_backup.json" # File backup được mã hóa
DEFAULT_PASS = "Admin@123"
DEFAULT_RTMP_PORT = int(os.environ.get("RTMP_PORT", 1935))
PROCESSES = {}
RESTREAM_HUBS = {}
RESTREAM_LOCK = threading.Lock()
RESTREAM_FILE_LOCK = threading.Lock()

# --- Setup ---
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# === Encryption Helper Functions ===

def derive_key(password: str, salt: bytes) -> bytes:
    """Tạo key an toàn từ password và salt."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=100000,
        backend=default_backend()
    )
    return base64.urlsafe_b64encode(kdf.derive(password.encode()))

def encrypt_data(data_dict: dict, password: str) -> dict:
    """Mã hóa một dictionary và trả về salt + data đã mã hóa."""
    salt = os.urandom(16)
    key = derive_key(password, salt)
    f = Fernet(key)
    
    json_data = json.dumps(data_dict).encode()
    encrypted_data = f.encrypt(json_data)
    
    return {
        "salt": base64.b64encode(salt).decode('utf-8'),
        "data": base64.b64encode(encrypted_data).decode('utf-8')
    }

def decrypt_data(encrypted_bundle: dict, password: str) -> dict | None:
    """Giải mã dữ liệu từ bundle và password."""
    try:
        salt = base64.b64decode(encrypted_bundle['salt'])
        encrypted_data = base64.b64decode(encrypted_bundle['data'])
        key = derive_key(password, salt)
        f = Fernet(key)
        
        decrypted_json = f.decrypt(encrypted_data)
        return json.loads(decrypted_json)
    except (InvalidToken, KeyError, TypeError):
        return None

# === Core App Logic ===

def hash_pass(p): return hashlib.sha256(p.encode()).hexdigest()

if not os.path.exists(PASS_FILE):
    with open(PASS_FILE, "w") as f: f.write(hash_pass(DEFAULT_PASS))

def load_streams():
    if os.path.exists(STREAMS_FILE):
        try:
            with open(STREAMS_FILE) as f: return json.load(f)
        except json.JSONDecodeError:
            return []
    return []

def save_streams(data):
    with open(STREAMS_FILE, "w") as f: json.dump(data, f, indent=2)

def create_encrypted_backup(password: str):
    """Tạo file backup được mã hóa từ streams.json hiện tại."""
    streams = load_streams()
    encrypted_bundle = encrypt_data(streams, password)
    with open(BACKUP_FILE, 'w') as f:
        json.dump(encrypted_bundle, f)
    print("Encrypted backup created successfully.")

def start_stream_thread(stream_info):
    """Bọc logic khởi động thread để tái sử dụng."""
    stream_id = stream_info['id']
    if stream_id in PROCESSES and PROCESSES[stream_id].is_alive():
        print(f"Stream {stream_id} is already running.")
        return
    
    p = threading.Thread(target=stream_loop, args=(
        stream_id, 
        stream_info['src'], 
        stream_info['dests'], 
        stream_info['loop']
    ), daemon=True)
    PROCESSES[stream_id] = p
    p.start()
    print(f"Started stream thread for {stream_id}")

# === Routes ===

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        pw = request.form["password"]
        with open(PASS_FILE) as f:
            real_hash = f.read()
        if hash_pass(pw) == real_hash:
            session["logged"] = True
            session["first"] = (pw == DEFAULT_PASS)
            session["user_pass"] = pw 
            flash("Login successful!", "success")
            return redirect("/change" if session["first"] else "/")
        flash("Wrong password", "danger")
        return redirect(url_for('login'))
    return render_template("login.html")

@app.route("/change", methods=["GET", "POST"])
def change():
    if not session.get("logged"): return redirect("/login")
    if request.method == "POST":
        new_pass = request.form["newpass"]
        with open(PASS_FILE, "w") as f: f.write(hash_pass(new_pass))
        session["first"] = False
        session["user_pass"] = new_pass
        create_encrypted_backup(new_pass)
        flash("Password changed successfully. A new encrypted backup has been created.", "success")
        return redirect("/")
    return render_template("change.html")

@app.route("/ping.js")
def fake_js():
    return 'console.log("Live247 initialized");', 200, {"Content-Type": "application/javascript"}


@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")

@app.route("/", methods=["GET", "POST"])
def index():
    if not session.get("logged"): return redirect("/login")
    
    if request.method == "POST":
        streams = load_streams()
        name = request.form["name"]
        source = request.form["source"]
        loop = request.form.get("loop") == "on"
        dests = [d.strip() for d in request.form["destinations"].splitlines() if d.strip()]

        filename = ""
        if "video" in request.files and request.files["video"].filename:
            f = request.files["video"]
            filename = os.path.join(UPLOAD_FOLDER, f.filename)
            f.save(filename)
        elif source.startswith(("http", "rtmp", "rtsp")):
            filename = source

        if not filename:
            flash("You must provide either a video file or a source URL.", "danger")
            return redirect(url_for('index'))

        stream_id = str(uuid.uuid4())
        info = {"id": stream_id, "name": name, "src": filename, "loop": loop, "dests": dests}
        streams.append(info)
        save_streams(streams)
        start_stream_thread(info)
        
        flash(f"Stream '{name}' started!", "success")
        return redirect("/")

    streams_with_status = []
    for s in load_streams():
        s['status'] = 'Running' if s['id'] in PROCESSES and PROCESSES[s['id']].is_alive() else 'Stopped'
        streams_with_status.append(s)
    return render_template("index.html", streams=streams_with_status)

# *** HÀM STOP ĐÃ ĐƯỢC CẢI TIẾN ***
@app.route("/stop/<sid>")
def stop(sid):
    if not session.get("logged"): return redirect("/login")
    
    streams = load_streams()
    stream_to_stop = next((s for s in streams if s["id"] == sid), None)

    if stream_to_stop:
        source_path = stream_to_stop['src']
        for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
            # Kiểm tra cả tên tiến trình và dòng lệnh để chắc chắn
            if proc.info['name'].lower().startswith('ffmpeg'):
                try:
                    # Kiểm tra xem đường dẫn nguồn có trong dòng lệnh của tiến trình không
                    if source_path in " ".join(proc.info['cmdline']):
                        print(f"Stopping process {proc.pid} for stream {sid} with source {source_path}")
                        proc.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue

    # Xóa khỏi danh sách streams trong file JSON
    streams_to_keep = [s for s in streams if s["id"] != sid]
    save_streams(streams_to_keep)
    
    # Xóa khỏi danh sách tiến trình đang chạy trong bộ nhớ
    if sid in PROCESSES:
        del PROCESSES[sid]
        
    flash(f"Stream has been stopped and removed.", "info")
    return redirect("/")

@app.route("/manage_backup", methods=["GET"])
def manage_backup_page():
    if not session.get("logged"): return redirect("/login")
    backup_exists = os.path.exists(BACKUP_FILE)
    return render_template("backup.html", backup_exists=backup_exists)

@app.route("/backup/download")
def download_backup():
    if not session.get("logged"): return redirect("/login")
    password = session.get("user_pass")
    if not password:
        flash("Session expired. Please login again to create a backup.", "warning")
        return redirect(url_for('login'))
    
    create_encrypted_backup(password)
    return send_from_directory(".", BACKUP_FILE, as_attachment=True)
    
@app.route("/backup/restore", methods=["POST"])
def restore_from_backup():
    if not session.get("logged"): return redirect("/login")
    
    password = request.form.get("password")
    backup_file = request.files.get("backup_file")

    if not password or not backup_file or not backup_file.filename:
        flash("Password and backup file are required.", "danger")
        return redirect(url_for('manage_backup_page'))

    try:
        encrypted_bundle = json.load(backup_file)
    except json.JSONDecodeError:
        flash("Invalid backup file format.", "danger")
        return redirect(url_for('manage_backup_page'))

    decrypted_streams = decrypt_data(encrypted_bundle, password)
    
    if decrypted_streams is None:
        flash("Failed to decrypt backup. Incorrect password or corrupted file.", "danger")
        return redirect(url_for('manage_backup_page'))
    
    current_sids = [s['id'] for s in load_streams()]
    for current_sid in current_sids:
        # Tái sử dụng hàm stop để dọn dẹp triệt để
        stop_stream_internally(current_sid)
        
    save_streams(decrypted_streams)
    for stream_info in decrypted_streams:
        start_stream_thread(stream_info)
        
    flash("Successfully restored streams from backup. All streams are restarting.", "success")
    return redirect(url_for('index'))

def stop_stream_internally(sid):
    """Hàm phụ để route restore sử dụng, không redirect"""
    stream_to_stop = next((s for s in load_streams() if s["id"] == sid), None)
    if stream_to_stop:
        source_path = stream_to_stop['src']
        for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
            if proc.info['name'].lower().startswith('ffmpeg'):
                try:
                    if source_path in " ".join(proc.info['cmdline']):
                        proc.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
    if sid in PROCESSES:
        del PROCESSES[sid]
    
@app.route("/healthz")
def health(): return "<p>OK</p>", 200

@app.route("/uploads/<path:filename>")
def uploaded_file(filename): return send_from_directory(UPLOAD_FOLDER, filename)

# *** HÀM STREAM_LOOP ĐÃ ĐƯỢC SỬA LỖI ***
def stream_loop(sid, src, dests, loop):
    if not src:
        print(f"[{sid}] Source not specified.")
        return
    if not src.startswith(("http", "rtmp", "rtsp")) and not os.path.exists(src):
        print(f"[{sid}] File does not exist: {src}")
        return

    cmd_base = [
        "ffmpeg", "-re",
        "-i", src,
        "-c", "copy",
        "-map", "0",
        "-f", "flv",
        # THAY ĐỔI QUAN TRỌNG: Báo cho ffmpeg không cần ghi metadata cuối file
        "-flvflags", "no_duration_filesize"
    ]
    
    active_processes = []
    
    def cleanup():
        print(f"[{sid}] Cleaning up processes for stream.")
        for p in active_processes:
            if p.poll() is None:
                p.kill()
        if sid in PROCESSES:
            del PROCESSES[sid]

    while True:
        streams_now = load_streams()
        if not any(s['id'] == sid for s in streams_now):
            print(f"[{sid}] Stream was removed from config. Stopping loop.")
            break

        print(f"[{sid}] Starting FFmpeg stream (in copy mode)...")
        
        for d in dests:
            cmd = cmd_base + [d]
            print(f"[{sid}] Running: {' '.join(cmd)}")
            p = subprocess.Popen(cmd)
            active_processes.append(p)
        
        for p in active_processes:
            p.wait()
        
        active_processes.clear()

        if not loop:
            print(f"[{sid}] Stream finished and loop is disabled.")
            break

        print(f"[{sid}] FFmpeg exited, restarting due to loop=True")
        time.sleep(1)

    cleanup()
    final_streams = [s for s in load_streams() if s['id'] != sid]
    save_streams(final_streams)
    print(f"[{sid}] Stream loop and cleanup finished.")

def automatic_restore_on_startup():
    if not os.path.exists(BACKUP_FILE):
        print("No backup file found, skipping automatic restore.")
        return
    if not os.path.exists(PASS_FILE):
        print("Password file not found, cannot decrypt backup.")
        return

    print("Attempting to restore streams from backup...")
    try:
        with open(BACKUP_FILE, 'r') as f:
            encrypted_bundle = json.load(f)
        
        # Thử giải mã bằng mật khẩu mặc định
        decrypted_streams = decrypt_data(encrypted_bundle, DEFAULT_PASS)
        
        if decrypted_streams:
            with open(PASS_FILE, 'r') as pf:
                if hash_pass(DEFAULT_PASS) == pf.read():
                    print("Default password detected. Restoring streams from backup.")
                    save_streams(decrypted_streams)
                    for stream_info in decrypted_streams:
                        start_stream_thread(stream_info)
                else:
                    print("Backup was encrypted with default password, but current password has changed. Please restore manually.")
        else:
            print("Could not decrypt backup with default password. Please restore manually after login.")
    except Exception as e:
        print(f"Error during automatic restore: {e}")

# === Restream Ingest (Hot-swappable MPEG-TS Packet Hub, -c copy) ===

TS_PACKET_SIZE = 188
TS_READ_SIZE = TS_PACKET_SIZE * 32  # 6016 bytes per read
DEST_QUEUE_MAX = 500                # ~3MB max buffer per destination (~2-4s at 6-10Mbps)
_STREAM_EOF = object()

def _guess_dest_name(url: str, fallback_idx: int = 1) -> str:
    low = (url or "").lower()
    if "youtube.com" in low or "youtu.be" in low:
        return "YouTube"
    if "facebook.com" in low or "fbcdn" in low:
        return "Facebook"
    if "twitch.tv" in low:
        return "Twitch"
    if "tiktok" in low:
        return "TikTok"
    if "kick.com" in low or "live-video.net" in low:
        return "Kick"
    try:
        host = urlparse(url).hostname
        if host:
            return host
    except Exception:
        pass
    return f"Dest {fallback_idx}"

def _normalize_restream_item(r: dict) -> dict:
    item = dict(r)
    rid = str(item.get("id") or uuid.uuid4())
    item["id"] = rid
    item["name"] = (item.get("name") or "Restream").strip()
    try:
        item["port"] = int(item.get("port") or DEFAULT_RTMP_PORT)
    except (TypeError, ValueError):
        item["port"] = DEFAULT_RTMP_PORT
    item["app_path"] = (item.get("app_path") or "live").strip("/") or "live"
    item["stream_key"] = (item.get("stream_key") or "").strip()
    item["enabled"] = bool(item.get("enabled", True))

    norm_dests = []
    if isinstance(item.get("destinations"), list):
        for idx, d in enumerate(item["destinations"], start=1):
            if isinstance(d, str):
                url = d.strip()
                if not url:
                    continue
                did = hashlib.md5(f"{rid}:{idx}:{url}".encode()).hexdigest()[:12]
                norm_dests.append({
                    "id": did,
                    "name": _guess_dest_name(url, idx),
                    "url": url,
                    "enabled": True,
                })
            elif isinstance(d, dict):
                url = str(d.get("url") or "").strip()
                if not url:
                    continue
                did = str(d.get("id") or hashlib.md5(f"{rid}:{idx}:{url}".encode()).hexdigest()[:12])
                name = str(d.get("name") or "").strip() or _guess_dest_name(url, idx)
                norm_dests.append({
                    "id": did,
                    "name": name,
                    "url": url,
                    "enabled": bool(d.get("enabled", True)),
                })
    elif isinstance(item.get("dests"), list):
        # Legacy v1 restreams.json migration (dests: list[str])
        for idx, d in enumerate(item["dests"], start=1):
            url = str(d or "").strip()
            if not url:
                continue
            did = hashlib.md5(f"{rid}:{idx}:{url}".encode()).hexdigest()[:12]
            norm_dests.append({
                "id": did,
                "name": _guess_dest_name(url, idx),
                "url": url,
                "enabled": True,
            })

    item["destinations"] = norm_dests
    item.pop("dests", None)
    return item

def load_restreams():
    with RESTREAM_FILE_LOCK:
        if os.path.exists(RESTREAMS_FILE):
            try:
                with open(RESTREAMS_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        return [_normalize_restream_item(r) for r in data if isinstance(r, dict)]
            except (json.JSONDecodeError, OSError):
                return []
        return []

def save_restreams(data):
    normalized = [_normalize_restream_item(r) for r in data]
    with RESTREAM_FILE_LOCK:
        tmp = RESTREAMS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(normalized, f, indent=2, ensure_ascii=False)
        os.replace(tmp, RESTREAMS_FILE)

def _parse_initial_dests(raw_text: str, rid: str) -> list:
    result = []
    for idx, line in enumerate((raw_text or "").splitlines(), start=1):
        txt = line.strip()
        if not txt:
            continue
        if "|" in txt and not txt.lower().startswith(("rtmp://", "rtmps://", "srt://", "/")):
            parts = txt.split("|", 1)
            name = parts[0].strip() or _guess_dest_name(parts[1].strip(), idx)
            url = parts[1].strip()
        else:
            url = txt
            name = _guess_dest_name(url, idx)
        if not url:
            continue
        result.append({
            "id": str(uuid.uuid4())[:12],
            "name": name,
            "url": url,
            "enabled": True,
        })
    return result

def _terminate_proc(proc, timeout: float = 2.0, close_stdin: bool = False):
    if not proc:
        return
    if close_stdin and proc.stdin is not None:
        try:
            proc.stdin.close()
        except Exception:
            pass
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=1)
            except Exception:
                pass
        except Exception:
            pass

INGEST_TIMEOUT_SEC = max(2, int(os.environ.get("INGEST_TIMEOUT", 5)))
INGEST_STALL_SEC = max(INGEST_TIMEOUT_SEC + 2, 7)

def build_ingest_cmd(info: dict) -> list:
    port = int(info.get("port") or DEFAULT_RTMP_PORT)
    app_path = (info.get("app_path") or "live").strip("/") or "live"
    stream_key = (info.get("stream_key") or "").strip()
    ingest_url = f"rtmp://0.0.0.0:{port}/{app_path}/{stream_key}"
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-rw_timeout", str(INGEST_TIMEOUT_SEC * 1_000_000),
        "-listen", "1",
        "-i", ingest_url,
        "-c", "copy",
        "-map", "0:v", "-map", "0:a?",
        "-f", "mpegts",
        "-mpegts_flags", "+resend_headers",
        "pipe:1",
    ]

def build_dest_cmd(url: str) -> list:
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-progress", "pipe:1",
        "-fflags", "+genpts+discardcorrupt",
        "-probesize", "500000",
        "-analyzeduration", "1500000",
        "-i", "pipe:0",
        "-c", "copy",
        "-map", "0:v", "-map", "0:a?",
    ]
    if url.lower().startswith("srt://"):
        cmd += ["-f", "mpegts", url]
    else:
        cmd += ["-f", "flv", "-flvflags", "no_duration_filesize", url]
    return cmd


class DestWorker:
    """Independent per-destination FFmpeg writer reading from a bounded non-blocking queue."""

    def __init__(self, hub: "RestreamHub", dest_info: dict):
        self.hub = hub
        self.id = dest_info["id"]
        self.name = dest_info["name"]
        self.url = dest_info["url"]
        self.enabled = bool(dest_info.get("enabled", True))
        self.queue = queue.Queue(maxsize=DEST_QUEUE_MAX)
        self.stop_event = threading.Event()
        self.restart_event = threading.Event()
        self._proc_lock = threading.Lock()
        self.proc = None
        self.dropped_chunks = 0
        self.status = {
            "state": "Waiting for stream" if self.enabled else "Paused",
            "last_error": "",
            "bitrate": "",
            "fps": "",
            "retries": 0,
            "dropped": 0,
        }
        self.thread = threading.Thread(target=self._run, daemon=True)
        if self.enabled:
            self.thread.start()

    def push(self, item):
        if not self.enabled or self.stop_event.is_set():
            return
        if item is _STREAM_EOF:
            try:
                self.queue.put_nowait(_STREAM_EOF)
            except queue.Full:
                try:
                    self.queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self.queue.put_nowait(_STREAM_EOF)
                except queue.Full:
                    pass
            return
        try:
            self.queue.put_nowait(item)
        except queue.Full:
            # Drop oldest chunk so slow/dead destination never stalls ingest or siblings
            try:
                self.queue.get_nowait()
                self.dropped_chunks += 1
            except queue.Empty:
                pass
            try:
                self.queue.put_nowait(item)
            except queue.Full:
                pass

    def _drain_queue(self):
        while True:
            try:
                self.queue.get_nowait()
            except queue.Empty:
                break

    def _set_status(self, **kwargs):
        st = dict(self.status)
        st.update(kwargs)
        st["dropped"] = self.dropped_chunks
        self.status = st

    def request_restart(self):
        self.restart_event.set()
        with self._proc_lock:
            proc = self.proc
        if proc:
            _terminate_proc(proc, timeout=1.5, close_stdin=False)

    def stop(self, pause: bool = False):
        self.stop_event.set()
        with self._proc_lock:
            proc = self.proc
            self.proc = None
        if proc:
            # Gently close stdin first so output container flushes cleanly when pausing/deleting live
            _terminate_proc(proc, timeout=2.0, close_stdin=True)
        try:
            self.queue.put_nowait(_STREAM_EOF)
        except Exception:
            pass
        if self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout=3.0)
        self._set_status(state="Paused" if pause else "Stopped", bitrate="", fps="")

    def _run(self):
        backoff = 2.0
        retries = 0
        while not self.stop_event.is_set():
            if not self.hub.live:
                self._set_status(state="Waiting for stream", bitrate="", fps="", retries=retries)
                self.hub.live_event.wait(timeout=0.5)
                continue

            self.restart_event.clear()
            if retries > 0:
                self._drain_queue()
            cmd = build_dest_cmd(self.url)
            self._set_status(state="Connecting", bitrate="", fps="", retries=retries)
            print(f"[Restream {self.hub.rid} -> {self.name}] Starting push to {self.url}")

            err_lines = []
            proc = None
            stream_ended = False
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                )
                with self._proc_lock:
                    if self.stop_event.is_set():
                        _terminate_proc(proc, timeout=1.0, close_stdin=True)
                        break
                    self.proc = proc

                def _read_stderr(pipe):
                    try:
                        for raw in pipe:
                            txt = raw.decode("utf-8", errors="replace").strip()
                            if txt:
                                err_lines.append(txt)
                                if len(err_lines) > 5:
                                    err_lines.pop(0)
                                print(f"[Restream {self.hub.rid} -> {self.name}] {txt}")
                    except Exception:
                        pass

                def _read_progress(pipe):
                    fps_val = ""
                    br_val = ""
                    try:
                        for raw in pipe:
                            line = raw.decode("utf-8", errors="replace").strip()
                            if line.startswith("fps="):
                                fps_val = line.split("=", 1)[1].strip()
                            elif line.startswith("bitrate="):
                                br_val = line.split("=", 1)[1].strip()
                            elif line.startswith("progress="):
                                nonlocal backoff, retries
                                backoff = 2.0
                                retries = 0
                                self._set_status(
                                    state="Live",
                                    last_error=err_lines[-1] if err_lines else "",
                                    bitrate=br_val,
                                    fps=fps_val,
                                    retries=0,
                                )
                    except Exception:
                        pass

                threading.Thread(target=_read_stderr, args=(proc.stderr,), daemon=True).start()
                threading.Thread(target=_read_progress, args=(proc.stdout,), daemon=True).start()

                while not self.stop_event.is_set() and not self.restart_event.is_set():
                    if proc.poll() is not None:
                        break
                    try:
                        chunk = self.queue.get(timeout=0.5)
                    except queue.Empty:
                        if not self.hub.live:
                            stream_ended = True
                            break
                        continue
                    if chunk is _STREAM_EOF:
                        stream_ended = True
                        break
                    try:
                        proc.stdin.write(chunk)
                    except (BrokenPipeError, OSError, ValueError) as exc:
                        err_lines.append(str(exc))
                        break
            except Exception as exc:
                err_lines.append(str(exc))
                print(f"[Restream {self.hub.rid} -> {self.name}] Error: {exc}")
            finally:
                with self._proc_lock:
                    if self.proc is proc:
                        self.proc = None
                if proc:
                    _terminate_proc(proc, timeout=2.0, close_stdin=stream_ended or self.stop_event.is_set())

            if self.stop_event.is_set():
                break
            if stream_ended or not self.hub.live:
                self._set_status(state="Waiting for stream", bitrate="", fps="")
                continue
            if self.restart_event.is_set():
                backoff = 2.0
                continue

            retries += 1
            last_err = err_lines[-1] if err_lines else "Connection lost"
            self._set_status(state="Reconnecting", last_error=last_err, bitrate="", fps="", retries=retries)
            # Sleep in small slices so stop/restart reacts immediately
            end_sleep = time.monotonic() + backoff
            while time.monotonic() < end_sleep and not self.stop_event.is_set() and not self.restart_event.is_set() and self.hub.live:
                time.sleep(0.2)
            backoff = min(backoff * 2.0, 15.0)


class RestreamHub:
    """Single RTMP listener fanning out packet-aligned MPEG-TS to hot-swappable DestWorkers."""

    def __init__(self, info: dict):
        self.rid = info["id"]
        self.info = info
        self.lock = threading.Lock()
        self.dests = {}
        self.stop_event = threading.Event()
        self.live_event = threading.Event()
        self.live = False
        self._proc_lock = threading.Lock()
        self.ingest_proc = None
        self.status = {"state": "Starting", "last_error": "", "bitrate": "", "fps": ""}
        self._sync_destinations(info.get("destinations", []))
        self.thread = threading.Thread(target=self._ingest_loop, daemon=True)
        self.thread.start()

    def _sync_destinations(self, dest_list: list):
        with self.lock:
            for d in dest_list:
                self.dests[d["id"]] = DestWorker(self, d)

    def add_or_replace_dest(self, dest_info: dict):
        did = dest_info["id"]
        with self.lock:
            old = self.dests.pop(did, None)
        if old:
            old.stop(pause=not dest_info.get("enabled", True))
        worker = DestWorker(self, dest_info)
        with self.lock:
            self.dests[did] = worker

    def toggle_dest(self, dest_info: dict):
        self.add_or_replace_dest(dest_info)

    def restart_dest(self, did: str):
        with self.lock:
            worker = self.dests.get(did)
        if worker and worker.enabled:
            worker.request_restart()

    def remove_dest(self, did: str):
        with self.lock:
            worker = self.dests.pop(did, None)
        if worker:
            worker.stop(pause=False)

    def get_dest_statuses(self) -> dict:
        with self.lock:
            return {did: dict(w.status) for did, w in self.dests.items()}

    def _broadcast(self, chunk):
        with self.lock:
            workers = list(self.dests.values())
        for w in workers:
            w.push(chunk)

    def restart_ingest_only(self, new_info: dict):
        self.info = new_info
        with self._proc_lock:
            proc = self.ingest_proc
        if proc:
            _terminate_proc(proc, timeout=2.0, close_stdin=False)

    def stop(self):
        self.stop_event.set()
        self.live = False
        self.live_event.clear()
        with self._proc_lock:
            proc = self.ingest_proc
            self.ingest_proc = None
        if proc:
            _terminate_proc(proc, timeout=2.0, close_stdin=False)
        if self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout=3.0)
        with self.lock:
            workers = list(self.dests.values())
            self.dests.clear()
        for w in workers:
            w.stop(pause=True)
        self.status = {"state": "Stopped", "last_error": "", "bitrate": "", "fps": ""}

    def _ingest_loop(self):
        while not self.stop_event.is_set():
            items = load_restreams()
            info = next((r for r in items if r["id"] == self.rid), None)
            if not info or not info.get("enabled", True):
                self.status = {"state": "Stopped", "last_error": "", "bitrate": "", "fps": ""}
                break
            self.info = info

            cmd = build_ingest_cmd(info)
            self.live = False
            self.live_event.clear()
            self.status = {"state": "Listening", "last_error": "", "bitrate": "", "fps": ""}
            print(f"[Restream {self.rid}] Listening on port {info['port']} /{info['app_path']}/{info['stream_key']}")

            err_lines = []
            proc = None
            was_live = False
            session_started = time.monotonic()
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                )
                with self._proc_lock:
                    if self.stop_event.is_set():
                        _terminate_proc(proc, timeout=1.0)
                        break
                    self.ingest_proc = proc

                def _read_stderr(pipe):
                    try:
                        for raw in pipe:
                            txt = raw.decode("utf-8", errors="replace").strip()
                            if txt:
                                err_lines.append(txt)
                                if len(err_lines) > 5:
                                    err_lines.pop(0)
                                print(f"[Restream {self.rid}] {txt}")
                    except Exception:
                        pass

                threading.Thread(target=_read_stderr, args=(proc.stderr,), daemon=True).start()

                fd = proc.stdout.fileno()
                carry = bytearray()
                win_bytes = 0
                win_start = time.monotonic()
                last_data_ts = time.monotonic()
                session_started = time.monotonic()

                while not self.stop_event.is_set():
                    try:
                        readable, _, _ = select.select([fd], [], [], 1.0)
                    except (OSError, ValueError):
                        break
                    if not readable:
                        if self.live and (time.monotonic() - last_data_ts) >= INGEST_STALL_SEC:
                            msg = f"Ingest stalled for {INGEST_STALL_SEC}s; resetting listener for reconnect"
                            err_lines.append(msg)
                            print(f"[Restream {self.rid}] {msg}")
                            _terminate_proc(proc, timeout=1.5)
                            break
                        if proc.poll() is not None:
                            break
                        continue
                    try:
                        data = os.read(fd, TS_READ_SIZE)
                    except OSError:
                        break
                    if not data:
                        break

                    now = time.monotonic()
                    last_data_ts = now
                    if not self.live:
                        self.live = True
                        self.live_event.set()
                        win_start = now
                        win_bytes = 0
                        self.status = {
                            "state": "Live",
                            "last_error": err_lines[-1] if err_lines else "",
                            "bitrate": "",
                            "fps": "",
                        }

                    win_bytes += len(data)
                    carry.extend(data)

                    # Align strictly to 188-byte MPEG-TS packet sync byte (0x47)
                    if carry and carry[0] != 0x47:
                        sync_pos = carry.find(b"\x47")
                        if sync_pos == -1:
                            carry.clear()
                        else:
                            del carry[:sync_pos]

                    aligned_len = (len(carry) // TS_PACKET_SIZE) * TS_PACKET_SIZE
                    if aligned_len > 0:
                        chunk = bytes(carry[:aligned_len])
                        del carry[:aligned_len]
                        self._broadcast(chunk)

                    dt = now - win_start
                    if dt >= 1.0:
                        kbps = (win_bytes * 8.0) / dt / 1000.0
                        self.status = {
                            "state": "Live",
                            "last_error": err_lines[-1] if err_lines else "",
                            "bitrate": f"{kbps:.0f} kbps",
                            "fps": "",
                        }
                        win_bytes = 0
                        win_start = now

                if proc.poll() is None:
                    proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                if proc:
                    _terminate_proc(proc, timeout=1.0)
            except Exception as exc:
                err_lines.append(str(exc))
                print(f"[Restream {self.rid}] Ingest error: {exc}")
            finally:
                was_live = self.live
                self.live = False
                self.live_event.clear()
                self._broadcast(_STREAM_EOF)
                with self._proc_lock:
                    if self.ingest_proc is proc:
                        self.ingest_proc = None
                if proc:
                    _terminate_proc(proc, timeout=1.5)
                    for pipe in (proc.stdout, proc.stderr):
                        if pipe is not None:
                            try:
                                pipe.close()
                            except Exception:
                                pass

            if self.stop_event.is_set():
                break

            items_after = load_restreams()
            info_after = next((r for r in items_after if r["id"] == self.rid), None)
            if not info_after or not info_after.get("enabled", True):
                self.status = {"state": "Stopped", "last_error": "", "bitrate": "", "fps": ""}
                break

            self.status = {
                "state": "Waiting (reconnect)",
                "last_error": err_lines[-1] if err_lines else "",
                "bitrate": "",
                "fps": "",
            }
            # Fast re-listen after normal live drop/disconnect; avoid tight spin on rapid bind failures
            err_joined = " ".join(err_lines).lower()
            fast_fail = (not was_live) and ((time.monotonic() - session_started) < 0.8 or "already in use" in err_joined)
            time.sleep(1.0 if fast_fail else 0.2)

        with RESTREAM_LOCK:
            if RESTREAM_HUBS.get(self.rid) is self:
                RESTREAM_HUBS.pop(self.rid, None)

def ensure_restream_hub(rid: str):
    items = load_restreams()
    info = next((r for r in items if r["id"] == rid), None)
    if not info or not info.get("enabled", True):
        return None
    with RESTREAM_LOCK:
        hub = RESTREAM_HUBS.get(rid)
        if hub and hub.thread.is_alive() and not hub.stop_event.is_set():
            return hub
        hub = RestreamHub(info)
        RESTREAM_HUBS[rid] = hub
        return hub

def stop_restream_hub(rid: str):
    with RESTREAM_LOCK:
        hub = RESTREAM_HUBS.pop(rid, None)
    if hub:
        hub.stop()

@app.route("/restream", methods=["GET", "POST"])
def restream_page():
    if not session.get("logged"):
        return redirect("/login")

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        port_raw = request.form.get("port", str(DEFAULT_RTMP_PORT)).strip()
        app_path = (request.form.get("app_path", "live").strip().strip("/") or "live")
        stream_key = request.form.get("stream_key", "").strip() or secrets.token_urlsafe(12)

        try:
            port = int(port_raw)
            if not (1 <= port <= 65535):
                raise ValueError()
        except ValueError:
            flash("Invalid RTMP port (1-65535).", "danger")
            return redirect(url_for("restream_page"))

        if not name:
            flash("Channel name is required.", "danger")
            return redirect(url_for("restream_page"))

        items = load_restreams()
        if any(int(r.get("port", 0)) == port and r.get("enabled", True) for r in items):
            flash(f"Warning: port {port} is already used by another enabled restream. Use a different port for each simultaneous channel.", "warning")

        rid = str(uuid.uuid4())
        destinations = _parse_initial_dests(request.form.get("destinations", ""), rid)
        info = {
            "id": rid,
            "name": name,
            "port": port,
            "app_path": app_path,
            "stream_key": stream_key,
            "destinations": destinations,
            "enabled": True,
        }
        items.append(info)
        save_restreams(items)
        ensure_restream_hub(rid)
        flash(f"Restream '{name}' created and listening on port {port} with {len(destinations)} destination(s)!", "success")
        return redirect(url_for("restream_page"))

    host = request.host.split(":")[0]
    rows = []
    for r in load_restreams():
        with RESTREAM_LOCK:
            hub = RESTREAM_HUBS.get(r["id"])
        if hub:
            st = hub.status
            dest_statuses = hub.get_dest_statuses()
        else:
            st = {"state": "Stopped" if not r.get("enabled", True) else "Starting", "last_error": "", "bitrate": "", "fps": ""}
            dest_statuses = {}

        app_path = (r.get("app_path") or "live").strip("/") or "live"
        r_view = dict(r)
        r_view["status"] = st["state"]
        r_view["last_error"] = st.get("last_error", "")
        r_view["bitrate"] = st.get("bitrate", "")
        r_view["fps"] = st.get("fps", "")
        r_view["server_url"] = f"rtmp://{host}:{r.get('port', DEFAULT_RTMP_PORT)}/{app_path}"
        r_view["full_url"] = f"rtmp://{host}:{r.get('port', DEFAULT_RTMP_PORT)}/{app_path}/{r.get('stream_key', '')}"

        dest_views = []
        for d in r.get("destinations", []):
            dv = dict(d)
            dst = dest_statuses.get(d["id"])
            if dst:
                dv["status"] = dst["state"]
                dv["last_error"] = dst.get("last_error", "")
                dv["bitrate"] = dst.get("bitrate", "")
                dv["fps"] = dst.get("fps", "")
                dv["retries"] = dst.get("retries", 0)
                dv["dropped"] = dst.get("dropped", 0)
            else:
                dv["status"] = "Paused" if not d.get("enabled", True) else "Waiting for stream"
                dv["last_error"] = ""
                dv["bitrate"] = ""
                dv["fps"] = ""
                dv["retries"] = 0
                dv["dropped"] = 0
            dest_views.append(dv)
        r_view["destinations"] = dest_views
        rows.append(r_view)

    return render_template("restream.html", restreams=rows, default_port=DEFAULT_RTMP_PORT)

@app.route("/restream/update/<rid>", methods=["POST"])
def restream_update(rid):
    if not session.get("logged"):
        return redirect("/login")
    items = load_restreams()
    item = next((r for r in items if r["id"] == rid), None)
    if not item:
        flash("Restream not found.", "danger")
        return redirect(url_for("restream_page"))

    old_cfg = (item["port"], item["app_path"], item["stream_key"])
    new_name = request.form.get("name", "").strip()
    if new_name:
        item["name"] = new_name
    new_key = request.form.get("stream_key", "").strip()
    if new_key:
        item["stream_key"] = new_key
    new_app = request.form.get("app_path", "").strip().strip("/")
    if new_app:
        item["app_path"] = new_app
    port_raw = request.form.get("port", "").strip()
    if port_raw.isdigit() and 1 <= int(port_raw) <= 65535:
        item["port"] = int(port_raw)

    save_restreams(items)
    new_cfg = (item["port"], item["app_path"], item["stream_key"])
    if item.get("enabled", True):
        with RESTREAM_LOCK:
            hub = RESTREAM_HUBS.get(rid)
        if not hub:
            ensure_restream_hub(rid)
        elif new_cfg != old_cfg:
            hub.restart_ingest_only(item)
            flash(f"Updated ingest settings for '{item['name']}' (listener restarted).", "warning")
            return redirect(url_for("restream_page"))
    flash(f"Updated '{item['name']}' without disconnecting live stream.", "success")
    return redirect(url_for("restream_page"))

@app.route("/restream/<rid>/dest/add", methods=["POST"])
def restream_dest_add(rid):
    if not session.get("logged"):
        return redirect("/login")
    items = load_restreams()
    item = next((r for r in items if r["id"] == rid), None)
    if not item:
        flash("Restream not found.", "danger")
        return redirect(url_for("restream_page"))

    url = request.form.get("url", "").strip()
    if not url:
        flash("Destination URL is required.", "danger")
        return redirect(url_for("restream_page"))
    name = request.form.get("name", "").strip() or _guess_dest_name(url, len(item["destinations"]) + 1)
    dest_info = {
        "id": str(uuid.uuid4())[:12],
        "name": name,
        "url": url,
        "enabled": True,
    }
    item["destinations"].append(dest_info)
    save_restreams(items)

    with RESTREAM_LOCK:
        hub = RESTREAM_HUBS.get(rid)
    if hub:
        hub.add_or_replace_dest(dest_info)
    elif item.get("enabled", True):
        ensure_restream_hub(rid)

    flash(f"Added destination '{name}' live (OBS not disconnected).", "success")
    return redirect(url_for("restream_page"))

@app.route("/restream/<rid>/dest/<did>/update", methods=["POST"])
def restream_dest_update(rid, did):
    if not session.get("logged"):
        return redirect("/login")
    items = load_restreams()
    item = next((r for r in items if r["id"] == rid), None)
    if not item:
        flash("Restream not found.", "danger")
        return redirect(url_for("restream_page"))
    dest = next((d for d in item["destinations"] if d["id"] == did), None)
    if not dest:
        flash("Destination not found.", "danger")
        return redirect(url_for("restream_page"))

    old_url = dest["url"]
    url = request.form.get("url", "").strip()
    if not url:
        flash("Destination URL is required.", "danger")
        return redirect(url_for("restream_page"))
    dest["name"] = request.form.get("name", "").strip() or _guess_dest_name(url)
    dest["url"] = url
    save_restreams(items)

    with RESTREAM_LOCK:
        hub = RESTREAM_HUBS.get(rid)
    if hub:
        if url != old_url:
            hub.add_or_replace_dest(dest)
            flash(f"Updated destination '{dest['name']}' live (only this destination restarted).", "success")
            return redirect(url_for("restream_page"))
        else:
            with hub.lock:
                worker = hub.dests.get(did)
                if worker:
                    worker.name = dest["name"]
    flash(f"Renamed destination '{dest['name']}' without interrupting live push.", "success")
    return redirect(url_for("restream_page"))

@app.route("/restream/<rid>/dest/<did>/toggle")
def restream_dest_toggle(rid, did):
    if not session.get("logged"):
        return redirect("/login")
    items = load_restreams()
    item = next((r for r in items if r["id"] == rid), None)
    if not item:
        return redirect(url_for("restream_page"))
    dest = next((d for d in item["destinations"] if d["id"] == did), None)
    if not dest:
        return redirect(url_for("restream_page"))

    dest["enabled"] = not dest.get("enabled", True)
    save_restreams(items)
    with RESTREAM_LOCK:
        hub = RESTREAM_HUBS.get(rid)
    if hub:
        hub.toggle_dest(dest)
    state_txt = "Started" if dest["enabled"] else "Paused"
    flash(f"{state_txt} destination '{dest['name']}' (OBS & other destinations uninterrupted).", "info")
    return redirect(url_for("restream_page"))

@app.route("/restream/<rid>/dest/<did>/restart")
def restream_dest_restart(rid, did):
    if not session.get("logged"):
        return redirect("/login")
    with RESTREAM_LOCK:
        hub = RESTREAM_HUBS.get(rid)
    if hub:
        hub.restart_dest(did)
    flash("Destination restarted (OBS & other destinations uninterrupted).", "info")
    return redirect(url_for("restream_page"))

@app.route("/restream/<rid>/dest/<did>/delete")
def restream_dest_delete(rid, did):
    if not session.get("logged"):
        return redirect("/login")
    items = load_restreams()
    item = next((r for r in items if r["id"] == rid), None)
    if item:
        item["destinations"] = [d for d in item["destinations"] if d["id"] != did]
        save_restreams(items)
    with RESTREAM_LOCK:
        hub = RESTREAM_HUBS.get(rid)
    if hub:
        hub.remove_dest(did)
    flash("Destination removed live (OBS & other destinations uninterrupted).", "info")
    return redirect(url_for("restream_page"))

@app.route("/restream/toggle/<rid>")
def restream_toggle(rid):
    if not session.get("logged"):
        return redirect("/login")
    items = load_restreams()
    item = next((r for r in items if r["id"] == rid), None)
    if item:
        item["enabled"] = not item.get("enabled", True)
        save_restreams(items)
        if item["enabled"]:
            ensure_restream_hub(rid)
            flash(f"Started restream '{item['name']}'.", "success")
        else:
            stop_restream_hub(rid)
            flash(f"Paused restream '{item['name']}'.", "info")
    return redirect(url_for("restream_page"))

@app.route("/restream/restart/<rid>")
def restream_restart(rid):
    if not session.get("logged"):
        return redirect("/login")
    stop_restream_hub(rid)
    ensure_restream_hub(rid)
    flash("Restream listener restarted.", "info")
    return redirect(url_for("restream_page"))

@app.route("/restream/delete/<rid>")
def restream_delete(rid):
    if not session.get("logged"):
        return redirect("/login")
    items = [r for r in load_restreams() if r["id"] != rid]
    save_restreams(items)
    stop_restream_hub(rid)
    flash("Restream deleted.", "info")
    return redirect(url_for("restream_page"))

def restore_restreams_on_startup():
    for r in load_restreams():
        if r.get("enabled", True):
            ensure_restream_hub(r["id"])

restore_restreams_on_startup()

if __name__ == "__main__":
    if not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        automatic_restore_on_startup()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
