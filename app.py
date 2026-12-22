import os
import re
import secrets
import sqlite3
import uuid
from io import BytesIO
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape
from contextlib import contextmanager
from functools import wraps

from flask import Flask, request, jsonify, session, render_template_string, send_file
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="Lax",
    MAX_CONTENT_LENGTH=16 * 1024,
)

DB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "giveaway_v2.db")

@contextmanager
def db():
    conn = sqlite3.connect(DB_FILE, timeout=10)
    conn.row_factory = lambda cur, row: {c[0]: v for c, v in zip(cur.description, row)}
    try:
        with conn:  # commit on success, roll back on error
            yield conn
    finally:
        conn.close()

def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS giveaway_participants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name VARCHAR(80) NOT NULL,
                name_key TEXT NOT NULL UNIQUE,
                phone VARCHAR(30) NOT NULL,
                phone_key TEXT NOT NULL UNIQUE,
                player_id VARCHAR(40) NOT NULL UNIQUE COLLATE NOCASE,
                device_id TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS giveaway_winners (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                participant_id INTEGER NOT NULL UNIQUE
                    REFERENCES giveaway_participants(id),
                draw_id TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("CREATE TABLE IF NOT EXISTS giveaway_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

_db_ready = False

# Create tables on the first API request, so a database problem cannot stop boot.
@app.before_request
def ensure_db():
    global _db_ready
    if _db_ready or not request.path.startswith("/api/"):
        return None
    try:
        init_db()
        _db_ready = True
    except Exception:
        app.logger.exception("Database initialisation failed")
        return jsonify({"error": "Database unavailable. Please try again later."}), 503

def require_admin(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("giveaway_admin"):
            return jsonify({"error": "Admin login required."}), 401
        return fn(*args, **kwargs)
    return wrapped

DEVICE_COOKIE = "gw_device"

def name_key(name):
    return " ".join(name.split()).casefold()

def phone_key(phone):
    # Compare the last 9 digits, so 077... and +94 77... count as the same number.
    return re.sub(r"\D", "", phone)[-9:]

def mask_id(player_id):
    shown = len(player_id) // 2
    return player_id[:shown] + "#" * (len(player_id) - shown)

def registration_open(conn):
    row = conn.execute("SELECT value FROM giveaway_settings WHERE key = 'registration'").fetchone()
    return not row or row["value"] == "open"

def check_fields(name, phone, player_id):
    if not (2 <= len(name) <= 80):
        return "Enter a name between 2 and 80 characters."
    if not (7 <= len(phone) <= 30) or not re.fullmatch(r"[0-9+() .-]+", phone) or len(phone_key(phone)) < 7:
        return "Enter a valid phone number."
    if not (4 <= len(player_id) <= 40) or not re.fullmatch(r"[A-Za-z0-9_-]+", player_id):
        return "Enter a valid Free Fire Player ID."

def duplicate(conn, name, phone, player_id, skip_id=0):
    for column, value, message in (
        ("player_id", player_id, "This Player ID is already registered."),
        ("name_key", name_key(name), "This name is already registered."),
        ("phone_key", phone_key(phone), "This phone number is already registered."),
    ):
        if conn.execute(f"SELECT 1 FROM giveaway_participants WHERE {column} = ? AND id != ?", (value, skip_id)).fetchone():
            return message

@app.get("/")
def home():
    response = app.make_response(render_template_string(PAGE))
    if not request.cookies.get(DEVICE_COOKIE):
        response.set_cookie(DEVICE_COOKIE, secrets.token_hex(16), max_age=365 * 24 * 3600,
                            httponly=True, secure=True, samesite="Lax")
    return response

@app.get("/api/public")
def public_data():
    device = request.cookies.get(DEVICE_COOKIE, "")
    with db() as conn:
        rows = conn.execute("""
            SELECT p.id, p.name, p.player_id, p.device_id, w.id AS win_id
            FROM giveaway_participants p
            LEFT JOIN giveaway_winners w ON w.participant_id = p.id
            ORDER BY p.id
        """).fetchall()
        is_open = registration_open(conn)
    def public(r):
        return {"key": r["id"], "name": r["name"], "player_id": mask_id(r["player_id"])}
    winners = sorted((r for r in rows if r["win_id"]), key=lambda r: r["win_id"], reverse=True)
    return jsonify({
        "participant_count": len(rows),
        "winner_count": len(winners),
        "participants": [public(r) for r in rows if not r["win_id"]],
        "winners": [public(r) for r in winners],
        "open": is_open,
        "registered": any(r["device_id"] == device for r in rows),
    })

@app.post("/api/register")
def register():
    data = request.get_json(silent=True) or {}
    name = " ".join(str(data.get("name", "")).split())
    phone = str(data.get("phone", "")).strip()
    player_id = str(data.get("player_id", "")).strip()
    device = request.cookies.get(DEVICE_COOKIE, "")
    if not device:
        return jsonify({"error": "Please allow cookies and refresh the page."}), 400
    error = check_fields(name, phone, player_id)
    if error:
        return jsonify({"error": error}), 400
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not registration_open(conn):
            return jsonify({"error": "Registration is closed."}), 403
        if conn.execute("SELECT 1 FROM giveaway_participants WHERE device_id = ?", (device,)).fetchone():
            return jsonify({"error": "This device has already registered."}), 409
        error = duplicate(conn, name, phone, player_id)
        if error:
            return jsonify({"error": error}), 409
        conn.execute(
            "INSERT INTO giveaway_participants(name, name_key, phone, phone_key, player_id, device_id) VALUES (?, ?, ?, ?, ?, ?)",
            (name, name_key(name), phone, phone_key(phone), player_id, device)
        )
    return jsonify({"message": "Registration successful. You are on the giveaway wheel."}), 201

@app.post("/api/check")
def check_winner():
    data = request.get_json(silent=True) or {}
    with db() as conn:
        row = conn.execute("""
            SELECT w.id AS win_id FROM giveaway_participants p
            LEFT JOIN giveaway_winners w ON w.participant_id = p.id
            WHERE p.name_key = ? AND p.player_id = ?
        """, (name_key(str(data.get("name", ""))), str(data.get("player_id", "")).strip())).fetchone()
    if not row:
        return jsonify({"message": "No registration matches that name and Player ID."})
    if row["win_id"]:
        return jsonify({"message": "Congratulations! You are a winner!"})
    return jsonify({"message": "You are registered, but you have not won yet."})

@app.post("/api/admin/login")
def admin_login():
    data = request.get_json(silent=True) or {}
    username = "ShadowXcheatZz"
    password = "6969"
    supplied_user = str(data.get("username", ""))
    supplied_pass = str(data.get("password", ""))
    if not secrets.compare_digest(supplied_user, username) or not secrets.compare_digest(supplied_pass, password):
        return jsonify({"error": "Incorrect admin username or password."}), 401
    session.clear()
    session["giveaway_admin"] = True
    return jsonify({"message": "Admin login successful."})

@app.post("/api/admin/logout")
@require_admin
def admin_logout():
    session.clear()
    return jsonify({"message": "Logged out."})

@app.get("/api/admin/participants")
@require_admin
def admin_participants():
    with db() as conn:
        rows = conn.execute("""
            SELECT id, name, phone, player_id, created_at,
                   device_id NOT LIKE 'free-%' AS locked
            FROM giveaway_participants ORDER BY id DESC
        """).fetchall()
        is_open = registration_open(conn)
    return jsonify({"participants": rows, "winners": winner_details(), "open": is_open})

@app.post("/api/admin/registration")
@require_admin
def set_registration():
    value = "open" if (request.get_json(silent=True) or {}).get("open") else "closed"
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO giveaway_settings(key, value) VALUES ('registration', ?)", (value,))
    return jsonify({"message": f"Registration is now {value}."})

@app.post("/api/admin/participant")
@require_admin
def change_participant():
    data = request.get_json(silent=True) or {}
    pid, action = data.get("id"), data.get("action")
    if not isinstance(pid, int):
        return jsonify({"error": "Registration not found."}), 404
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM giveaway_participants WHERE id = ?", (pid,)).fetchone():
            return jsonify({"error": "Registration not found."}), 404
        if action == "remove":
            conn.execute("DELETE FROM giveaway_winners WHERE participant_id = ?", (pid,))
            conn.execute("DELETE FROM giveaway_participants WHERE id = ?", (pid,))
            return jsonify({"message": "Registration removed."})
        if action == "reset":
            conn.execute("UPDATE giveaway_participants SET device_id = ? WHERE id = ?",
                         ("free-" + secrets.token_hex(16), pid))
            return jsonify({"message": "Device reset. That device can register again."})
        if action == "edit":
            name = " ".join(str(data.get("name", "")).split())
            phone = str(data.get("phone", "")).strip()
            player_id = str(data.get("player_id", "")).strip()
            error = check_fields(name, phone, player_id) or duplicate(conn, name, phone, player_id, pid)
            if error:
                return jsonify({"error": error}), 400
            conn.execute("""UPDATE giveaway_participants
                SET name = ?, name_key = ?, phone = ?, phone_key = ?, player_id = ? WHERE id = ?""",
                (name, name_key(name), phone, phone_key(phone), player_id, pid))
            return jsonify({"message": "Registration updated."})
    return jsonify({"error": "Unknown action."}), 400

BACKUP_LINE = re.compile(r"^(.+?)\s*[·|,]\s*([0-9+() .-]+?)\s*[·|,]\s*(?:ID\s*:?\s*)?([A-Za-z0-9_-]+)$", re.IGNORECASE)

@app.post("/api/admin/import")
@require_admin
def import_backup():
    text = str((request.get_json(silent=True) or {}).get("text", ""))
    added, skipped = 0, []
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for number, line in enumerate(text.splitlines(), 1):
            line = line.strip().lstrip("\ufeff")
            if not line:
                continue
            match = BACKUP_LINE.match(line)
            if not match:
                skipped.append(f"Line {number}: wrong format")
                continue
            name, phone, player_id = " ".join(match[1].split()), match[2].strip(), match[3]
            error = check_fields(name, phone, player_id) or duplicate(conn, name, phone, player_id)
            if error:
                skipped.append(f"Line {number} ({name}): {error}")
                continue
            conn.execute(
                "INSERT INTO giveaway_participants(name, name_key, phone, phone_key, player_id, device_id) VALUES (?, ?, ?, ?, ?, ?)",
                (name, name_key(name), phone, phone_key(phone), player_id, "free-" + secrets.token_hex(16)))
            added += 1
    return jsonify({"added": added, "skipped": skipped})

@app.get("/api/admin/backup.txt")
@require_admin
def download_backup():
    with db() as conn:
        rows = conn.execute("SELECT name, phone, player_id FROM giveaway_participants ORDER BY id").fetchall()
    text = "".join(f"{r['name']} · {r['phone']} · ID {r['player_id']}\n" for r in rows)
    return send_file(BytesIO(text.encode("utf-8")), mimetype="text/plain; charset=utf-8",
                     as_attachment=True, download_name="backup.txt")

def winner_details():
    with db() as conn:
        return conn.execute("""
            SELECT p.name, p.player_id, p.phone, w.created_at
            FROM giveaway_winners w
            JOIN giveaway_participants p ON p.id = w.participant_id
            ORDER BY w.id
        """).fetchall()

def local_time(value):
    # Database times are UTC; show Sri Lanka time.
    utc = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return utc.astimezone(timezone(timedelta(hours=5, minutes=30))).strftime("%d %b %Y, %I:%M %p")

@app.get("/api/admin/winners.pdf")
@require_admin
def winners_pdf():
    winners = winner_details()
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), title="Giveaway Winners")
    styles = getSampleStyleSheet()
    red = colors.HexColor("#b81735")
    title = styles["Title"].clone("t", textColor=red, fontSize=26, leading=32)
    centre = styles["Normal"].clone("c", alignment=1)
    header = styles["Normal"].clone("h", textColor=colors.white, fontName="Helvetica-Bold")
    cell = styles["Normal"].clone("x", leading=14)
    data = [[Paragraph(h, header) for h in ("No.", "Name", "Player ID", "Phone", "Won at (Sri Lanka)")]]
    for i, w in enumerate(winners, 1):
        data.append([Paragraph(escape(str(v)), cell) for v in
                     (i, w["name"], w["player_id"], w["phone"], local_time(w["created_at"]))])
    table = Table(data, colWidths=[40, 210, 200, 130, 160], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), red),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#fdecef")]),
        ("LINEBELOW", (0, 0), (-1, -1), 0.5, colors.HexColor("#e5b6c0")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    doc.build([Paragraph("ShadowXcheatZz", title),
               Paragraph(f"Giveaway Winners &bull; Total: {len(winners)}", centre),
               Spacer(1, 20), table])
    buffer.seek(0)
    return send_file(buffer, mimetype="application/pdf", as_attachment=True, download_name="winners.pdf")

@app.post("/api/admin/draw")
@require_admin
def admin_draw():
    data = request.get_json(silent=True) or {}
    try:
        count = int(data.get("count", 0))
    except (TypeError, ValueError, OverflowError):
        count = 0
    if not 1 <= count <= 1000:
        return jsonify({"error": "Enter a winner count from 1 to 1000."}), 400
    with db() as conn:
        # Block other writers while selecting and recording this draw.
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("""
            SELECT p.id, p.name, p.player_id
            FROM giveaway_participants p
            WHERE NOT EXISTS (
                SELECT 1 FROM giveaway_winners w WHERE w.participant_id = p.id
            )
            ORDER BY random()
            LIMIT ?
        """, (count,)).fetchall()
        if not rows:
            return jsonify({"error": "There are no eligible participants left on the wheel."}), 400
        draw_id = str(uuid.uuid4())
        for row in rows:
            conn.execute(
                "INSERT INTO giveaway_winners(participant_id, draw_id) VALUES (?, ?)",
                (row["id"], draw_id)
            )
    return jsonify({
        "winners": [{"key": r["id"], "name": r["name"], "player_id": mask_id(r["player_id"])} for r in rows],
        "draw_id": str(draw_id)
    })

@app.get("/health")
def health():
    try:
        with db() as conn:
            conn.execute("SELECT 1")
        return "ok", 200
    except Exception:
        return "database unavailable", 503

PAGE = r"""
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#100609">
<title>ShadowXcheatZz | Free Likes Giveaway</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=Barlow+Condensed:wght@600;700;800;900&family=Inter:wght@400;500;600;700;800&display=swap');
:root{--bg:#100609;--panel:#1b0b10;--red:#ff3b5c;--red2:#b81735;--line:#612033;--muted:#c3a9b0;--white:#fff7f8}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 50% -10%,#651326 0,transparent 43%),var(--bg);color:var(--white);font-family:Inter,Arial,sans-serif;min-height:100vh}
header{max-width:760px;margin:auto;padding:18px 20px;display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid #ffffff16}
.logo{font:900 27px 'Barlow Condensed';letter-spacing:1px;color:#fff}.logo span{color:var(--red)}
.live{font-size:10px;letter-spacing:1.3px;border:1px solid #9e2944;color:#ff9eae;padding:8px 11px;border-radius:30px}.dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:#ff3b5c;margin-right:6px;box-shadow:0 0 10px #ff3b5c}
main{max-width:690px;margin:auto;padding:24px 16px 54px}.hero{text-align:center;padding:25px 8px 20px}.eyebrow{font-size:10px;letter-spacing:3px;color:#ff9aab;font-weight:800}
h1{font:900 clamp(55px,13vw,86px)/.85 'Barlow Condensed';margin:17px 0 12px;letter-spacing:1px}h1 em{font-style:normal;color:var(--red);text-shadow:0 0 28px #ff3b5c55}
.hero p{color:var(--muted);font-size:13px}.stats{display:flex;justify-content:center;gap:10px;margin-top:22px}.stat{background:#210d14;border:1px solid var(--line);border-radius:11px;padding:12px 20px;min-width:120px}.stat b{display:block;font:800 28px 'Barlow Condensed';color:#ff536f}.stat small{font-size:9px;letter-spacing:1.3px;color:#c6a9b1}
.panel{background:linear-gradient(145deg,#210e15,#16090d);border:1px solid var(--line);border-radius:16px;padding:21px;margin:15px 0;box-shadow:0 14px 40px #0005}
.heading{display:flex;gap:12px;align-items:center;margin-bottom:19px}.num{font:800 23px 'Barlow Condensed';color:var(--red);padding-right:13px;border-right:1px solid var(--line)}h2{font:800 23px 'Barlow Condensed';letter-spacing:1px;margin:0}.sub{font-size:11px;color:var(--muted);margin-top:3px}
form{display:grid;gap:13px}label{display:grid;gap:7px;color:#f0d6dc;font-size:10px;font-weight:800;letter-spacing:1px}input{width:100%;background:#10070a;border:1px solid #5c2636;border-radius:9px;padding:14px;color:white;font:500 13px Inter;outline:none}input:focus{border-color:var(--red);box-shadow:0 0 0 3px #ff3b5c20}
button{cursor:pointer;border:0;border-radius:9px;padding:14px 17px;font-weight:800;letter-spacing:1px;font-size:11px}.primary{color:white;background:linear-gradient(100deg,#ff3b5c,#b81735);box-shadow:0 8px 22px #e51c3533}.secondary{width:100%;margin-top:12px;background:#30111b;border:1px solid #8d2c45;color:#ff9eae}.msg{font-size:12px;min-height:17px;color:#ff9eae}.private{font-size:10px;line-height:1.5;color:#9e858d;margin-top:10px}
.wheel-wrap{position:relative;width:min(100%,390px);aspect-ratio:1;margin:7px auto 13px}.wheel-wrap canvas{width:100%;height:100%;display:block;filter:drop-shadow(0 12px 24px #0009)}.pointer{position:absolute;z-index:2;top:-2px;left:50%;transform:translateX(-50%);width:0;height:0;border-left:15px solid transparent;border-right:15px solid transparent;border-top:31px solid #fff;filter:drop-shadow(0 3px 5px #000)}
.wheel-status{text-align:center;min-height:20px;color:#ff9eae;font-size:12px;font-weight:700}.entries{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;max-height:210px;overflow:auto;margin-top:12px}.entry{background:#10070a;border:1px solid #512130;border-radius:8px;padding:9px;min-width:0}.entry b{display:block;font-size:11px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.entry span{display:block;color:#ff9eae;font-size:10px;margin-top:4px;overflow-wrap:anywhere}
.winner{display:flex;justify-content:space-between;align-items:center;background:#10070a;border:1px solid #512130;border-radius:9px;padding:12px;margin:7px 0}.winner b{font-size:12px}.winner small{font-size:10px;color:#ff9eae}.empty{text-align:center;color:#a98e96;font-size:12px;padding:12px}
details summary{cursor:pointer;color:#d9b8c1;font:800 17px 'Barlow Condensed';letter-spacing:1px}.adminbox{padding-top:16px;display:grid;gap:12px}.admin-list{max-height:250px;overflow:auto;font-size:11px;color:#e3cbd1}.admin-row{padding:8px;border-bottom:1px solid #ffffff12}
footer{text-align:center;color:#8c737c;font-size:9px;letter-spacing:2px;padding:24px}#toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:#35111d;border:1px solid #a82a45;color:white;padding:12px 16px;border-radius:10px;font-size:12px;opacity:0;transition:.2s;pointer-events:none}#toast.show{opacity:1}
@media(min-width:650px){main{padding-top:32px}.panel{padding:25px}}
</style>
</head>
<body>
<header><div class="logo">ShadowXcheatZz</div><div class="live"><i class="dot"></i>GIVEAWAY LIVE</div></header>
<main>
<section class="hero"><div class="eyebrow">FREE FIRE COMMUNITY EVENT</div><h1>FREE <em>LIKES</em><br>GIVEAWAY</h1><p>Register your details and join the live random draw.</p>
<div class="stats"><div class="stat"><b id="participantCount">0</b><small>REGISTERED</small></div><div class="stat"><b id="winnerCount">0</b><small>WINNERS</small></div></div></section>
<section class="panel"><div class="heading"><span class="num">01</span><div><h2>JOIN GIVEAWAY</h2><div class="sub">Register your Free Fire details.</div></div></div>
<form id="registerForm"><label>YOUR NAME<input name="name" maxlength="80" placeholder="Enter your name" required></label><label>PHONE NUMBER<input name="phone" maxlength="30" inputmode="tel" placeholder="Enter phone number" required></label><label>FREE FIRE PLAYER ID<input name="player_id" maxlength="40" placeholder="Enter Player ID" required></label><button class="primary" type="submit">REGISTER NOW　↗</button><div id="registerMsg" class="msg" aria-live="polite"></div></form>
<div class="private">Your phone number is kept private. Your name and Player ID appear on the public giveaway wheel.</div></section>
<section class="panel"><div class="heading"><span class="num">02</span><div><h2>LIVE SPIN WHEEL</h2><div class="sub">Every registered eligible player appears here.</div></div></div>
<div class="wheel-wrap"><div class="pointer"></div><canvas id="wheel" width="700" height="700"></canvas></div><div id="wheelStatus" class="wheel-status">Waiting for registrations...</div><button class="secondary" id="refreshWheel">REFRESH PARTICIPANTS ↻</button>
<div class="sub" style="margin-top:17px">PLAYERS ON THE WHEEL</div><div id="entries" class="entries"><div class="empty">No participants yet.</div></div></section>
<section class="panel"><div class="heading"><span class="num">03</span><div><h2>GIVEAWAY WINNERS</h2><div class="sub">All selected winners are shown equally.</div></div></div><div id="winners"><div class="empty">No winners announced yet.</div></div><button class="secondary" id="refreshWinners">SEE WINNERS ↻</button></section>
<section class="panel"><div class="heading"><span class="num">04</span><div><h2>DID I WIN?</h2><div class="sub">Enter the name and Player ID you registered with.</div></div></div>
<form id="checkForm"><label>YOUR NAME<input name="name" maxlength="80" required></label><label>FREE FIRE PLAYER ID<input name="player_id" maxlength="40" required></label><button class="primary" type="submit">CHECK</button><div id="checkMsg" class="msg" aria-live="polite"></div></form></section>
<section class="panel"><details><summary>ADMIN ACCESS</summary><div class="adminbox">
<label>ADMIN USERNAME<input id="adminUser" autocomplete="username" placeholder="Admin username"></label><label>ADMIN PASSWORD<input id="adminPass" type="password" autocomplete="current-password" placeholder="Admin password"></label><button class="primary" id="loginBtn">ADMIN LOGIN</button><div id="adminMsg" class="msg"></div>
<div id="adminControls" hidden><label>NUMBER OF WINNERS<input id="winnerInput" type="number" min="1" max="1000" value="5"></label><button class="primary" id="spinBtn">SPIN & SELECT WINNERS</button><button class="secondary" id="logoutBtn">LOG OUT</button><div class="sub">Only you can start the draw. Each participant can win only once.</div><button class="secondary" id="regBtn">STOP REGISTRATION</button><h2 style="margin-top:15px">BACKUP</h2><button class="secondary" id="backupBtn">DOWNLOAD BACKUP ↓</button><label>CHOOSE BACKUP FILE<input type="file" id="backupFile" accept=".txt,text/plain"></label><textarea id="backupText" rows="6" style="width:100%" placeholder="Name · phone · ID 12345678"></textarea><button class="secondary" id="importBtn">ADD BACKUP</button><div id="importMsg" class="sub" style="white-space:pre-line"></div><h2 style="margin-top:15px">WINNERS LIST</h2><div id="adminWinners" class="admin-list"></div><button class="secondary" id="pdfBtn">DOWNLOAD WINNERS PDF ↓</button><h2 style="margin-top:15px">REGISTERED MEMBERS</h2><div id="adminParticipants" class="admin-list"></div></div>
</div></details></section>
</main><footer>ShadowXcheatZz • FAIR RANDOM GIVEAWAY</footer><div id="toast"></div>
<script>
const $=s=>document.querySelector(s);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(url,body){const r=await fetch(url,{method:body?'POST':'GET',headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined});const d=await r.json();if(!r.ok)throw Error(d.error||'Request failed');return d}
function toast(s){const t=$('#toast');t.textContent=s;t.classList.add('show');setTimeout(()=>t.classList.remove('show'),2600)}
let people=[],angle=0,busy=false;
const canvas=$('#wheel'),ctx=canvas.getContext('2d');
const colors=['#a81735','#3b0d1b','#ef294d','#671329','#c51c3e','#260a13','#f04460','#501020'];
function draw(){
 const cx=350,cy=350,r=330,n=people.length;ctx.clearRect(0,0,700,700);
 ctx.beginPath();ctx.arc(cx,cy,r+10,0,Math.PI*2);ctx.fillStyle='#f4cbd3';ctx.fill();
 if(!n){
  const step=Math.PI*2/colors.length;
  colors.forEach((c,i)=>{const start=angle+i*step;ctx.beginPath();ctx.moveTo(cx,cy);ctx.arc(cx,cy,r,start,start+step);ctx.closePath();ctx.fillStyle=c;ctx.fill();ctx.strokeStyle='#f4aab8';ctx.lineWidth=2;ctx.stroke()});
  ctx.beginPath();ctx.arc(cx,cy,51,0,Math.PI*2);ctx.fillStyle='#fff2f4';ctx.fill();ctx.lineWidth=8;ctx.strokeStyle='#8e1832';ctx.stroke();return}
 const step=Math.PI*2/n;
 people.forEach((p,i)=>{const start=angle+i*step-Math.PI/2;ctx.beginPath();ctx.moveTo(cx,cy);ctx.arc(cx,cy,r,start,start+step);ctx.closePath();ctx.fillStyle=colors[i%colors.length];ctx.fill();ctx.strokeStyle='#f4aab8';ctx.lineWidth=2;ctx.stroke();
 ctx.save();ctx.translate(cx,cy);ctx.rotate(start+step/2);ctx.textAlign='right';ctx.fillStyle='#fff';ctx.font=`bold ${Math.max(10,Math.min(18,220/n))}px Arial`;let nm=p.name.length>16?p.name.slice(0,15)+'…':p.name;ctx.fillText(nm,r-24,-4);ctx.fillStyle='#ffd6de';ctx.font=`${Math.max(8,Math.min(13,150/n))}px Arial`;ctx.fillText('ID '+p.player_id,r-24,15);ctx.restore()});
 ctx.beginPath();ctx.arc(cx,cy,51,0,Math.PI*2);ctx.fillStyle='#fff2f4';ctx.fill();ctx.lineWidth=8;ctx.strokeStyle='#8e1832';ctx.stroke();
}
function idle(){if(!busy){angle=(angle+0.01)%(Math.PI*2);draw()}requestAnimationFrame(idle)}
idle();
async function refresh(){
 const d=await api('/api/public');people=d.participants;$('#participantCount').textContent=d.participant_count;$('#winnerCount').textContent=d.winner_count;
 $('#entries').innerHTML=people.length?people.map(p=>`<div class="entry"><b>${esc(p.name)}</b><span>ID: ${esc(p.player_id)}</span></div>`).join(''):'<div class="empty">No participants yet.</div>';
 $('#winners').innerHTML=d.winners.length?d.winners.map(w=>`<div class="winner"><div><b>${esc(w.name)}</b><br><small>Player ID: ${esc(w.player_id)}</small></div><small>WINNER</small></div>`).join(''):'<div class="empty">No winners announced yet.</div>';
 const rb=$('#registerForm button');rb.disabled=d.registered||!d.open;const note=!d.open?'Registration is closed.':d.registered?'This device has already registered.':'';if(note){$('#registerMsg').textContent=note;rb.dataset.note='1'}else if(rb.dataset.note){$('#registerMsg').textContent='';delete rb.dataset.note}
 if(!busy)draw();
}
function spinTo(winner,quick){
 return new Promise(resolve=>{
  const idx=people.findIndex(p=>p.key===winner.key);if(idx<0){resolve();return}
  const n=people.length,step=Math.PI*2/n,current=angle;
  // Pointer at the top; selected segment center is aligned to it.
  const target=-idx*step-step/2,delta=(Math.PI*2*(5+Math.floor(Math.random()*3)))+target-current;
  const start=performance.now(),duration=quick?900:4100;
  function frame(now){const t=Math.min(1,(now-start)/duration),ease=1-Math.pow(1-t,4);angle=current+delta*ease;draw();if(t<1)requestAnimationFrame(frame);else{angle=((angle%(Math.PI*2))+Math.PI*2)%(Math.PI*2);draw();resolve()}}
  requestAnimationFrame(frame);
 });
}
$('#registerForm').addEventListener('submit',async e=>{e.preventDefault();const form=e.currentTarget,f=new FormData(form);$('#registerMsg').textContent='Registering...';try{const d=await api('/api/register',{name:f.get('name'),phone:f.get('phone'),player_id:f.get('player_id')});$('#registerMsg').textContent=d.message;form.reset();await refresh()}catch(err){$('#registerMsg').textContent=err.message}});
$('#checkForm').addEventListener('submit',async e=>{e.preventDefault();const f=new FormData(e.currentTarget);try{const d=await api('/api/check',{name:f.get('name'),player_id:f.get('player_id')});$('#checkMsg').textContent=d.message}catch(err){$('#checkMsg').textContent=err.message}});
$('#refreshWheel').onclick=()=>refresh().catch(e=>toast(e.message));$('#refreshWinners').onclick=()=>refresh().catch(e=>toast(e.message));
$('#loginBtn').onclick=async()=>{try{const d=await api('/api/admin/login',{username:$('#adminUser').value,password:$('#adminPass').value});$('#adminMsg').textContent=d.message;$('#adminControls').hidden=false;await loadAdmin()}catch(e){$('#adminMsg').textContent=e.message}};
async function loadAdmin(){const d=await api('/api/admin/participants');adminData=d;$('#regBtn').textContent=d.open?'STOP REGISTRATION':'START REGISTRATION';$('#adminParticipants').innerHTML=d.participants.map(p=>`<div class="admin-row">${esc(p.name)} · ${esc(p.phone)} · ID ${esc(p.player_id)}<br><button data-id="${p.id}" data-act="edit">Edit</button> <button data-id="${p.id}" data-act="reset" ${p.locked?'':'disabled'}>Reset device</button> <button data-id="${p.id}" data-act="remove">Remove</button></div>`).join('')||'No registrations yet.';$('#adminWinners').innerHTML=d.winners.map((w,i)=>`<div class="admin-row">${i+1}. ${esc(w.name)} · ID ${esc(w.player_id)} · ${esc(w.phone)}</div>`).join('')||'No winners yet.'}
let adminData={participants:[],open:true};
async function adminDo(fn){try{await fn();await loadAdmin();await refresh()}catch(e){$('#adminMsg').textContent=e.message;toast(e.message)}}
$('#regBtn').onclick=()=>adminDo(async()=>{$('#adminMsg').textContent=(await api('/api/admin/registration',{open:!adminData.open})).message});
$('#adminParticipants').onclick=e=>{const b=e.target.closest('button[data-act]');if(!b||busy)return;const p=adminData.participants.find(x=>x.id===Number(b.dataset.id));const body={id:p.id,action:b.dataset.act};
 if(body.action==='remove'&&!confirm('Remove '+p.name+'?'))return;
 if(body.action==='edit'){body.name=prompt('Name',p.name);if(body.name===null)return;body.phone=prompt('Phone',p.phone);if(body.phone===null)return;body.player_id=prompt('Player ID',p.player_id);if(body.player_id===null)return}
 adminDo(async()=>{const m=(await api('/api/admin/participant',body)).message;$('#adminMsg').textContent=m;toast(m)})};
$('#backupBtn').onclick=()=>{location.href='/api/admin/backup.txt'};
$('#backupFile').onchange=async e=>{const f=e.target.files[0];if(f)$('#backupText').value=await f.text()};
$('#importBtn').onclick=()=>adminDo(async()=>{const d=await api('/api/admin/import',{text:$('#backupText').value});$('#importMsg').textContent=[`Added ${d.added}. Skipped ${d.skipped.length}.`,...d.skipped].join('\n')});
$('#pdfBtn').onclick=()=>{location.href='/api/admin/winners.pdf'};
$('#spinBtn').onclick=async()=>{
 if(busy)return;busy=true;$('#spinBtn').disabled=true;$('#spinBtn').textContent='SPINNING...';
 try{
  await refresh();if(!people.length)throw Error('No eligible members are on the wheel.');
  const d=await api('/api/admin/draw',{count:Number($('#winnerInput').value)});
  for(let i=0;i<d.winners.length;i++){
   $('#wheelStatus').textContent='The wheel is spinning...';
   await spinTo(d.winners[i],d.winners.length>10);
   $('#wheelStatus').textContent=`SELECTED: ${d.winners[i].name} · ID ${d.winners[i].player_id}`;
   people=people.filter(p=>p.key!==d.winners[i].key);draw();
   await new Promise(r=>setTimeout(r,650));
  }
  await refresh();await loadAdmin();$('#adminMsg').textContent='Draw completed. Winners are now public.';toast('Giveaway winners published!');
 }catch(e){$('#adminMsg').textContent=e.message;$('#wheelStatus').textContent=e.message}
 finally{busy=false;$('#spinBtn').disabled=false;$('#spinBtn').textContent='SPIN & SELECT WINNERS'}
};
$('#logoutBtn').onclick=async()=>{try{await api('/api/admin/logout',{});$('#adminControls').hidden=true;$('#adminMsg').textContent='Logged out.'}catch(e){$('#adminMsg').textContent=e.message}};
refresh().catch(e=>$('#wheelStatus').textContent=e.message);setInterval(()=>{if(!busy)refresh().catch(()=>{})},5000);
</script></body></html>
"""

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
