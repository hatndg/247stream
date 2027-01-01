from flask import Flask, render_template, request, redirect, session, send_from_directory, flash, url_for
import os
import subprocess
import json
import hashlib
import threading
import time
import uuid
import secrets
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
RESTREAM_THREADS = {}
RESTREAM_PROCS = {}
RESTREAM_STATUS = {}
RESTREAM_LOCK = threading.Lock()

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

# === Restream Ingest (Receive RTMP -> Push to multiple destinations, -c copy) ===

def load_restreams():
    if os.path.exists(RESTREAMS_FILE):
        try:
            with open(RESTREAMS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            return []
    return []

def save_restreams(data):
    tmp = RESTREAMS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, RESTREAMS_FILE)

def _clean_dest_list(raw_text: str) -> list:
    return [d.strip() for d in (raw_text or "").splitlines() if d.strip()]

def build_restream_cmd(info: dict) -> list:
    port = int(info.get("port") or DEFAULT_RTMP_PORT)
    app_path = (info.get("app_path") or "live").strip("/") or "live"
    stream_key = (info.get("stream_key") or "").strip()
    ingest_url = f"rtmp://0.0.0.0:{port}/{app_path}/{stream_key}"
    dests = [d.strip() for d in info.get("dests", []) if d.strip()]

    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-progress", "pipe:1",
        "-listen", "1",
        "-i", ingest_url,
        "-c", "copy",
        "-map", "0:v", "-map", "0:a?",
    ]
    if len(dests) == 1:
        d = dests[0]
        if d.lower().startswith("srt://"):
            cmd += ["-f", "mpegts", d]
        else:
            cmd += ["-f", "flv", "-flvflags", "no_duration_filesize", d]
    else:
        slaves = []
        for d in dests:
            if d.lower().startswith("srt://"):
                slaves.append(f"[f=mpegts:onfail=ignore]{d}")
            else:
                slaves.append(f"[f=flv:flvflags=no_duration_filesize:onfail=ignore]{d}")
        cmd += ["-f", "tee", "|".join(slaves)]
    return cmd

def stop_restream_proc(rid: str):
    with RESTREAM_LOCK:
        proc = RESTREAM_PROCS.pop(rid, None)
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()

def restream_loop(rid: str):
    while True:
        items = load_restreams()
        info = next((r for r in items if r["id"] == rid), None)
        if not info or not info.get("enabled", True):
            RESTREAM_STATUS[rid] = {"state": "Stopped", "last_error": "", "bitrate": "", "fps": ""}
            break

        dests = [d.strip() for d in info.get("dests", []) if d.strip()]
        if not dests:
            RESTREAM_STATUS[rid] = {"state": "No destinations", "last_error": "Chưa có URL đích nào", "bitrate": "", "fps": ""}
            time.sleep(2)
            continue

        cmd = build_restream_cmd(info)
        RESTREAM_STATUS[rid] = {"state": "Listening", "last_error": "", "bitrate": "", "fps": ""}
        print(f"[Restream {rid}] Listening on port {info.get('port')} /{info.get('app_path')}/{info.get('stream_key')} -> {len(dests)} dest(s)")

        err_lines = []
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            with RESTREAM_LOCK:
                RESTREAM_PROCS[rid] = proc

            def _read_stderr(pipe):
                try:
                    for line in pipe:
                        txt = line.strip()
                        if txt:
                            err_lines.append(txt)
                            if len(err_lines) > 5:
                                err_lines.pop(0)
                            print(f"[Restream {rid}] {txt}")
                except Exception:
                    pass

            threading.Thread(target=_read_stderr, args=(proc.stderr,), daemon=True).start()

            fps_val = ""
            br_val = ""
            if proc.stdout is not None:
                for line in proc.stdout:
                    line = line.strip()
                    if line.startswith("fps="):
                        fps_val = line.split("=", 1)[1].strip()
                    elif line.startswith("bitrate="):
                        br_val = line.split("=", 1)[1].strip()
                    elif line.startswith("progress="):
                        RESTREAM_STATUS[rid] = {
                            "state": "Live",
                            "last_error": err_lines[-1] if err_lines else "",
                            "bitrate": br_val,
                            "fps": fps_val,
                        }
            proc.wait()
        except Exception as exc:
            err_lines.append(str(exc))
            print(f"[Restream {rid}] Error: {exc}")
        finally:
            with RESTREAM_LOCK:
                RESTREAM_PROCS.pop(rid, None)

        # Re-check if still enabled before auto-restarting listener
        items_after = load_restreams()
        info_after = next((r for r in items_after if r["id"] == rid), None)
        if not info_after or not info_after.get("enabled", True):
            RESTREAM_STATUS[rid] = {"state": "Stopped", "last_error": "", "bitrate": "", "fps": ""}
            break

        RESTREAM_STATUS[rid] = {
            "state": "Waiting (reconnect)",
            "last_error": err_lines[-1] if err_lines else "",
            "bitrate": "",
            "fps": "",
        }
        time.sleep(1)

    with RESTREAM_LOCK:
        RESTREAM_THREADS.pop(rid, None)

def start_restream_thread(rid: str):
    with RESTREAM_LOCK:
        t = RESTREAM_THREADS.get(rid)
        if t and t.is_alive():
            return
        t = threading.Thread(target=restream_loop, args=(rid,), daemon=True)
        RESTREAM_THREADS[rid] = t
        t.start()

@app.route("/restream", methods=["GET", "POST"])
def restream_page():
    if not session.get("logged"):
        return redirect("/login")

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        port_raw = request.form.get("port", str(DEFAULT_RTMP_PORT)).strip()
        app_path = (request.form.get("app_path", "live").strip().strip("/") or "live")
        stream_key = request.form.get("stream_key", "").strip() or secrets.token_urlsafe(12)
        dests = _clean_dest_list(request.form.get("destinations", ""))

        try:
            port = int(port_raw)
            if not (1 <= port <= 65535):
                raise ValueError()
        except ValueError:
            flash("Invalid RTMP port (1-65535).", "danger")
            return redirect(url_for("restream_page"))

        if not name or not dests:
            flash("Name and at least 1 destination URL are required.", "danger")
            return redirect(url_for("restream_page"))

        items = load_restreams()
        # Warn if same port already has an active listener
        if any(int(r.get("port", 0)) == port and r.get("enabled", True) for r in items):
            flash(f"Warning: port {port} is already used by another enabled restream. Use a different port for each simultaneous channel.", "warning")

        rid = str(uuid.uuid4())
        info = {
            "id": rid,
            "name": name,
            "port": port,
            "app_path": app_path,
            "stream_key": stream_key,
            "dests": dests,
            "enabled": True,
        }
        items.append(info)
        save_restreams(items)
        start_restream_thread(rid)
        flash(f"Restream '{name}' created and listening on port {port}!", "success")
        return redirect(url_for("restream_page"))

    host = request.host.split(":")[0]
    rows = []
    for r in load_restreams():
        st = RESTREAM_STATUS.get(r["id"], {"state": "Stopped" if not r.get("enabled", True) else "Starting", "last_error": "", "bitrate": "", "fps": ""})
        app_path = (r.get("app_path") or "live").strip("/") or "live"
        r_view = dict(r)
        r_view["status"] = st["state"]
        r_view["last_error"] = st.get("last_error", "")
        r_view["bitrate"] = st.get("bitrate", "")
        r_view["fps"] = st.get("fps", "")
        r_view["server_url"] = f"rtmp://{host}:{r.get('port', DEFAULT_RTMP_PORT)}/{app_path}"
        r_view["full_url"] = f"rtmp://{host}:{r.get('port', DEFAULT_RTMP_PORT)}/{app_path}/{r.get('stream_key', '')}"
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

    dests = _clean_dest_list(request.form.get("destinations", ""))
    if not dests:
        flash("At least 1 destination URL is required.", "danger")
        return redirect(url_for("restream_page"))
    item["dests"] = dests
    new_key = request.form.get("stream_key", "").strip()
    if new_key:
        item["stream_key"] = new_key
    port_raw = request.form.get("port", "").strip()
    if port_raw.isdigit() and 1 <= int(port_raw) <= 65535:
        item["port"] = int(port_raw)
    save_restreams(items)
    stop_restream_proc(rid)
    if item.get("enabled", True):
        start_restream_thread(rid)
    flash(f"Updated '{item['name']}' and restarted listener.", "success")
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
            start_restream_thread(rid)
            flash(f"Started restream '{item['name']}'.", "success")
        else:
            stop_restream_proc(rid)
            flash(f"Paused restream '{item['name']}'.", "info")
    return redirect(url_for("restream_page"))

@app.route("/restream/restart/<rid>")
def restream_restart(rid):
    if not session.get("logged"):
        return redirect("/login")
    stop_restream_proc(rid)
    start_restream_thread(rid)
    flash("Restream listener restarted.", "info")
    return redirect(url_for("restream_page"))

@app.route("/restream/delete/<rid>")
def restream_delete(rid):
    if not session.get("logged"):
        return redirect("/login")
    items = [r for r in load_restreams() if r["id"] != rid]
    save_restreams(items)
    stop_restream_proc(rid)
    RESTREAM_STATUS.pop(rid, None)
    flash("Restream deleted.", "info")
    return redirect(url_for("restream_page"))

def restore_restreams_on_startup():
    for r in load_restreams():
        if r.get("enabled", True):
            start_restream_thread(r["id"])

restore_restreams_on_startup()

if __name__ == "__main__":
    if not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        automatic_restore_on_startup()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
