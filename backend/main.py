import json
import time
import hashlib
import mimetypes
import smtplib
import ssl
import threading
from email.message import EmailMessage
import os
import re
import shutil
import sqlite3
import secrets
import subprocess
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, UploadFile, File, Form, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

try:
    from dotenv import load_dotenv
except ImportError:  # dotenv is optional
    def load_dotenv(*_args, **_kwargs):
        return False

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
THUMB_DIR = UPLOAD_DIR / "thumbs"
SUB_DIR = UPLOAD_DIR / "subs"
STATIC_DIR = BASE_DIR / "static"
UPLOAD_DIR.mkdir(exist_ok=True)
THUMB_DIR.mkdir(exist_ok=True)
STATIC_DIR.mkdir(exist_ok=True)
DB_PATH = BASE_DIR / "media.db"
INDEX_FILE = STATIC_DIR / "index.html"

# Local .env wins over inherited shell variables so the documented password
# always matches what the server actually uses.
load_dotenv(BASE_DIR / ".env", override=True)

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
ALLOWED_ORIGINS = os.getenv("ALLOWED_ORIGINS", "*").split(",")

# Optional e-mail notifications for the contact form (e.g. a Gmail app password).
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587") or 587)
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
NOTIFY_EMAIL = os.getenv("NOTIFY_EMAIL", "")  # where the messages arrive
NOTIFY_FROM = os.getenv("NOTIFY_FROM", SMTP_USER or NOTIFY_EMAIL)

app = FastAPI(title="Mini Video Hub API", version="1.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[x.strip() for x in ALLOWED_ORIGINS if x.strip()],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

app.mount("/media-files", StaticFiles(directory=UPLOAD_DIR), name="media-files")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

KINDS = ("video", "audio")
MAX_BYTES = 1536 * 1024 * 1024  # 1.5 GB


def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS media (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('video', 'audio')),
                filename TEXT NOT NULL UNIQUE,
                original_name TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                duration REAL,
                thumb TEXT,
                views INTEGER NOT NULL DEFAULT 0,
                category TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Migrate older databases that predate duration/thumb columns.
        existing = {row["name"] for row in con.execute("PRAGMA table_info(media)")}
        for column, ddl in (
            ("duration", "REAL"), ("thumb", "TEXT"),
            ("views", "INTEGER NOT NULL DEFAULT 0"),
            ("category", "TEXT NOT NULL DEFAULT ''"),
            ("tags", "TEXT NOT NULL DEFAULT ''"),
        ):
            if column not in existing:
                con.execute(f"ALTER TABLE media ADD COLUMN {column} {ddl}")
        con.execute("""
            CREATE TABLE IF NOT EXISTS comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
                author TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS votes (
                media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
                client_id TEXT NOT NULL,
                value INTEGER NOT NULL CHECK(value IN (-1, 1)),
                PRIMARY KEY (media_id, client_id)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS subscribers (
                client_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS playlists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS playlist_items (
                playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
                media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
                position INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (playlist_id, media_id)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS variants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
                label TEXT NOT NULL,
                filename TEXT NOT NULL UNIQUE,
                mime_type TEXT NOT NULL,
                size_bytes INTEGER NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS tracks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
                lang TEXT NOT NULL DEFAULT 'en',
                label TEXT NOT NULL,
                filename TEXT NOT NULL UNIQUE
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS view_seen (
                media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
                client_id TEXT NOT NULL,
                seen_at REAL NOT NULL,
                PRIMARY KEY (media_id, client_id)
            )
        """)
        SUB_DIR.mkdir(exist_ok=True)
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                salt TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                author TEXT NOT NULL,
                text TEXT NOT NULL,
                user_id INTEGER,
                from_admin INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        for _col, _ddl in (("user_id", "ALTER TABLE messages ADD COLUMN user_id INTEGER"),
                           ("from_admin", "ALTER TABLE messages ADD COLUMN from_admin INTEGER NOT NULL DEFAULT 0"),
                           ("read_by_admin", "ALTER TABLE messages ADD COLUMN read_by_admin INTEGER NOT NULL DEFAULT 0"),
                           ("reply_to", "ALTER TABLE messages ADD COLUMN reply_to INTEGER")):
            try:
                con.execute(_ddl)
            except Exception:
                pass
        con.execute("""
            CREATE TABLE IF NOT EXISTS requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL,
                kind TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS watch_history (
                media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
                client_id TEXT NOT NULL,
                position REAL NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (media_id, client_id)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                type TEXT NOT NULL DEFAULT 'chat',
                media_id INTEGER,
                text TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                is_read INTEGER NOT NULL DEFAULT 0
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)


FFMPEG = shutil.which("ffmpeg")


def ffmpeg_thumbnail(path: Path, stem: str):
    """Generate a cover frame server-side when ffmpeg is available.

    Falls back silently: the admin's browser thumbnail remains the backup.
    """
    if not FFMPEG:
        return None
    name = f"{stem}.jpg"
    destination = THUMB_DIR / name
    try:
        subprocess.run(
            [FFMPEG, "-y", "-ss", "2", "-i", str(path), "-frames:v", "1",
             "-vf", "scale=640:-2", str(destination)],
            capture_output=True, timeout=120, check=False,
        )
    except Exception:
        return None
    if destination.is_file() and destination.stat().st_size > 0:
        return name
    destination.unlink(missing_ok=True)
    return None



def sync_uploads():
    """Register files that exist on disk but have no row in the DB.

    This is what keeps the page, the database and the uploads folder in step:
    an orphan file becomes visible instead of silently disappearing.
    """
    registered = []
    with db() as con:
        known = {row["filename"] for row in con.execute("SELECT filename FROM media")}
        for path in sorted(UPLOAD_DIR.iterdir()):
            if not path.is_file() or path.name.startswith(".") or path.name in known:
                continue
            mime = mimetypes.guess_type(path.name)[0] or ""
            if mime.startswith("video/"):
                kind = "video"
            elif mime.startswith("audio/"):
                kind = "audio"
            else:
                continue
            cur = con.execute(
                """INSERT OR IGNORE INTO media(title, kind, filename, original_name, mime_type, size_bytes)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (path.stem, kind, path.name, path.name, mime, path.stat().st_size),
            )
            if cur.rowcount:
                registered.append({"id": cur.lastrowid, "title": path.stem, "kind": kind})
    return registered


def file_audit():
    """Compare DB rows with the files on disk (both directions)."""
    with db() as con:
        rows = con.execute("SELECT id, filename FROM media").fetchall()
    on_disk = {p.name for p in UPLOAD_DIR.iterdir() if p.is_file()}
    in_db = {row["filename"] for row in rows}
    return {
        "orphan_files": sorted(name for name in on_disk - in_db if not name.startswith(".")),
        "missing_files": sorted(in_db - on_disk),
    }


@app.on_event("startup")
def startup():
    init_db()
    sync_uploads()


def require_admin(authorization: Optional[str]):
    if not ADMIN_PASSWORD:
        raise HTTPException(503, "Server admin password is not configured.")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Admin login required.")
    token = authorization[len("Bearer "):].strip()
    if not secrets.compare_digest(token, ADMIN_PASSWORD):
        raise HTTPException(403, "Invalid admin token.")


def detect_mime(upload: UploadFile) -> str:
    """Trust the extension first when the browser sends a generic type.

    Browsers frequently send application/octet-stream for .mp3/.mkv, which used
    to make uploads fail with 415 even though the file was perfectly valid.
    """
    guessed, _ = mimetypes.guess_type(upload.filename or "")
    declared = (upload.content_type or "").split(";")[0].strip().lower()
    if declared and declared != "application/octet-stream":
        return declared
    return guessed or "application/octet-stream"


def parse_duration(value):
    if value in (None, "", "null"):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if seconds <= 0 or seconds > 24 * 3600:
        return None
    return round(seconds, 3)


def save_thumb(upload: Optional[UploadFile], stem: str):
    """Store the cover image rendered by the admin's browser."""
    if upload is None or not (upload.content_type or "").startswith("image/"):
        return None
    name = f"{stem}.jpg"
    destination = THUMB_DIR / name
    total = 0
    try:
        with destination.open("wb") as out:
            while chunk := upload.file.read(64 * 1024):
                total += len(chunk)
                if total > 4 * 1024 * 1024:
                    raise ValueError("thumbnail too large")
                out.write(chunk)
    except Exception:
        destination.unlink(missing_ok=True)
        return None
    if total == 0:
        destination.unlink(missing_ok=True)
        return None
    return name


def split_tags(raw):
    return [t.strip() for t in (raw or "").replace("\u060c", ",").split(",") if t.strip()]


def media_payload(row):
    keys = set(row.keys())
    return {
        "id": row["id"],
        "title": row["title"],
        "kind": row["kind"],
        "original_name": row["original_name"],
        "url": f"/api/media/{row['id']}/file",
        "mime_type": row["mime_type"],
        "size_bytes": row["size_bytes"],
        "duration": row["duration"],
        "views": row["views"] if "views" in keys else 0,
        "category": row["category"] if "category" in keys else "",
        "tags": split_tags(row["tags"]) if "tags" in keys else [],
        "thumbnail_url": f"/media-files/thumbs/{row['thumb']}" if row["thumb"] else None,
        "created_at": row["created_at"],
    }


@app.get("/", include_in_schema=False)
def index():
    if not INDEX_FILE.is_file():
        raise HTTPException(404, "Frontend not found. Expected backend/static/index.html")
    return FileResponse(INDEX_FILE, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/admin", include_in_schema=False)
def admin_page():
    if not (STATIC_DIR / "admin.html").is_file():
        raise HTTPException(404, "Admin panel not found. Expected backend/static/admin.html")
    return FileResponse(STATIC_DIR / "admin.html", media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/api/admin/comments")
def list_all_comments(request: Request, limit: int = 200, authorization: Optional[str] = Header(default=None)):
    require_admin(authorization)
    with db() as con:
        rows = con.execute(
            """SELECT c.*, m.title AS media_title FROM comments c
               LEFT JOIN media m ON m.id = c.media_id
               ORDER BY c.id DESC LIMIT ?""",
            (max(1, min(limit, 500)),),
        ).fetchall()
    return [{**comment_payload(r), "media_title": r["media_title"]} for r in rows]


@app.get("/api/health")
def health():
    audit = file_audit()
    with db() as con:
        count = con.execute("SELECT COUNT(*) AS n FROM media").fetchone()["n"]
    return {
        "ok": True,
        "admin_configured": bool(ADMIN_PASSWORD),
        "media_count": count,
        "uploads_dir": str(UPLOAD_DIR),
        "notify_email": NOTIFY_EMAIL if email_configured() else "",
        **audit,
    }


@app.get("/api/media")
def list_media(
    kind: Optional[str] = None,
    q: Optional[str] = None,
    category: Optional[str] = None,
    tag: Optional[str] = None,
):
    if kind and kind not in KINDS:
        raise HTTPException(400, "kind must be video or audio")
    clauses, params = [], []
    if kind:
        clauses.append("kind=?")
        params.append(kind)
    if q:
        clauses.append("(title LIKE ? OR tags LIKE ?)")
        params += [f"%{q}%", f"%{q}%"]
    if category:
        clauses.append("category=?")
        params.append(category)
    if tag:
        clauses.append("tags LIKE ?")
        params.append(f"%{tag}%")
    sql = "SELECT * FROM media"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id DESC"
    with db() as con:
        rows = con.execute(sql, params).fetchall()
    return [media_payload(row) for row in rows]


@app.get("/api/categories")
def list_categories():
    with db() as con:
        rows = con.execute(
            "SELECT DISTINCT category FROM media WHERE category != '' ORDER BY category"
        ).fetchall()
    return [r["category"] for r in rows]


@app.get("/api/tags")
def list_tags():
    with db() as con:
        rows = con.execute("SELECT tags FROM media WHERE tags != ''").fetchall()
    seen = {}
    for r in rows:
        for t in split_tags(r["tags"]):
            seen[t] = seen.get(t, 0) + 1
    return [{"tag": t, "count": c} for t, c in sorted(seen.items(), key=lambda x: (-x[1], x[0]))]


@app.post("/api/admin/login")
def admin_login(password: str = Form(...)):
    if not ADMIN_PASSWORD:
        raise HTTPException(503, "Set ADMIN_PASSWORD on the server first.")
    if not secrets.compare_digest(password, ADMIN_PASSWORD):
        raise HTTPException(401, "Incorrect password.")
    return {"access_token": ADMIN_PASSWORD, "token_type": "bearer"}


@app.get("/api/admin/verify")
def admin_verify(authorization: Optional[str] = Header(default=None)):
    require_admin(authorization)
    return {"ok": True, "role": "admin"}


@app.post("/api/admin/upload")
async def upload_media(
    request: Request,
    title: str = Form(...),
    kind: str = Form(...),
    file: UploadFile = File(...),
    duration: Optional[str] = Form(default=None),
    thumbnail: Optional[UploadFile] = File(default=None),
    category: str = Form(default=""),
    tags: str = Form(default=""),
    authorization: Optional[str] = Header(default=None),
):
    require_admin(authorization)
    if kind not in KINDS:
        raise HTTPException(400, "kind must be video or audio")
    if not title.strip():
        raise HTTPException(400, "Title is required.")

    mime = detect_mime(file)
    if kind == "video" and not mime.startswith("video/"):
        raise HTTPException(415, "Please upload a video file.")
    if kind == "audio" and not mime.startswith("audio/"):
        raise HTTPException(415, "Please upload an audio file.")

    suffix = Path(file.filename or "").suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
        suffix = ".bin"
    safe_name = f"{secrets.token_hex(16)}{suffix}"
    destination = UPLOAD_DIR / safe_name

    total = 0
    try:
        with destination.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_BYTES:
                    raise HTTPException(413, "File is larger than 1.5 GB.")
                out.write(chunk)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    finally:
        await file.close()

    thumb_name = save_thumb(thumbnail, safe_name)
    if not thumb_name and kind == "video":
        thumb_name = ffmpeg_thumbnail(destination, safe_name)  # server-side cover via ffmpeg

    with db() as con:
        cur = con.execute(
            """INSERT INTO media(title, kind, filename, original_name, mime_type, size_bytes, duration, thumb, category, tags)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                title.strip(),
                kind,
                safe_name,
                file.filename or safe_name,
                mime,
                total,
                parse_duration(duration),
                thumb_name,
                category.strip()[:60],
                ",".join(split_tags(tags))[:300],
            ),
        )
        media_id = cur.lastrowid
        row = con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
        # Tell signed-in subscribers about the new upload.
        for sub in con.execute("SELECT client_id FROM subscribers").fetchall():
            cid = sub["client_id"] or ""
            if cid.startswith("user:"):
                u = con.execute("SELECT id FROM users WHERE username=?", (cid[5:],)).fetchone()
                if u:
                    con.execute(
                        "INSERT INTO notifications(user_id, type, media_id, text) VALUES (?, 'new_video', ?, ?)",
                        (u["id"], media_id, title.strip()[:200]),
                    )

    return media_payload(row)


@app.get("/api/media/{media_id}/file")
def stream_media(media_id: int, request: Request):
    with db() as con:
        row = con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Media not found.")

    path = UPLOAD_DIR / row["filename"]
    if not path.is_file():
        raise HTTPException(404, "Media file is missing.")

    return _range_stream(path, row["mime_type"], request)


@app.patch("/api/admin/media/{media_id}")
async def update_media(
    media_id: int,
    title: str = Form(...),
    duration: Optional[str] = Form(default=None),
    thumbnail: Optional[UploadFile] = File(default=None),
    category: Optional[str] = Form(default=None),
    tags: Optional[str] = Form(default=None),
    authorization: Optional[str] = Header(default=None),
):
    require_admin(authorization)
    clean_title = title.strip()
    if not clean_title:
        raise HTTPException(400, "Title is required.")
    with db() as con:
        existing = con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
        if not existing:
            raise HTTPException(404, "Media not found.")
        con.execute("UPDATE media SET title=? WHERE id=?", (clean_title, media_id))
        if category is not None:
            con.execute("UPDATE media SET category=? WHERE id=?", (category.strip()[:60], media_id))
        if tags is not None:
            con.execute("UPDATE media SET tags=? WHERE id=?", (",".join(split_tags(tags))[:300], media_id))
        parsed = parse_duration(duration)
        if parsed is not None and existing["duration"] is None:
            con.execute("UPDATE media SET duration=? WHERE id=?", (parsed, media_id))
    if thumbnail is not None:
        name = save_thumb(thumbnail, Path(existing["filename"]).stem)
        if name:
            with db() as con:
                con.execute("UPDATE media SET thumb=? WHERE id=?", (name, media_id))
    with db() as con:
        row = con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
    return {"updated": True, **media_payload(row)}


@app.delete("/api/admin/media/{media_id}")
def delete_media(media_id: int, authorization: Optional[str] = Header(default=None)):
    require_admin(authorization)
    with db() as con:
        row = con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Media not found.")
        con.execute("DELETE FROM media WHERE id=?", (media_id,))
        frow = con.execute("SELECT value FROM settings WHERE key='featured'").fetchone()
        if frow:
            try:
                fids = [i for i in json.loads(frow["value"]) if i != media_id]
            except Exception:
                fids = []
            con.execute(
                "INSERT INTO settings(key,value) VALUES('featured',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(fids),),
            )
    (UPLOAD_DIR / row["filename"]).unlink(missing_ok=True)
    if row["thumb"]:
        (THUMB_DIR / row["thumb"]).unlink(missing_ok=True)
    return {"deleted": True, "id": media_id}


def get_featured_ids(con):
    row = con.execute("SELECT value FROM settings WHERE key='featured'").fetchone()
    if not row:
        return []
    try:
        ids = json.loads(row["value"])
    except Exception:
        return []
    return [i for i in ids if isinstance(i, int)]


@app.get("/api/featured")
def get_featured():
    """Video ids picked by the admin for the Top-6 rail (public)."""
    with db() as con:
        ids = get_featured_ids(con)
        if not ids:
            return {"ids": []}
        marks = ",".join("?" * len(ids))
        ok = {r["id"] for r in con.execute(f"SELECT id FROM media WHERE id IN ({marks})", ids).fetchall()}
    return {"ids": [i for i in ids if i in ok]}


@app.get("/api/admin/featured")
def admin_get_featured(authorization: Optional[str] = Header(default=None)):
    require_admin(authorization)
    with db() as con:
        return {"ids": get_featured_ids(con)}


@app.post("/api/admin/featured")
async def admin_set_featured(request: Request, authorization: Optional[str] = Header(default=None)):
    """Set the ordered Top-6 video ids (max 6, videos only)."""
    require_admin(authorization)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid JSON body.")
    raw = body.get("ids") or []
    ids = []
    for x in raw[:6]:
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            raise HTTPException(400, "ids must be integers.")
    if len(set(ids)) != len(ids):
        raise HTTPException(400, "Duplicate ids.")
    with db() as con:
        for i in ids:
            r = con.execute("SELECT kind FROM media WHERE id=?", (i,)).fetchone()
            if not r:
                raise HTTPException(404, f"Media {i} not found.")
            if r["kind"] != "video":
                raise HTTPException(400, f"Media {i} is not a video.")
        con.execute(
            "INSERT INTO settings(key,value) VALUES('featured',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(ids),),
        )
    return {"ids": ids}


@app.post("/api/admin/resync")
def resync_media(authorization: Optional[str] = Header(default=None)):
    """Re-register orphan files and report DB rows whose file is gone."""
    require_admin(authorization)
    registered = sync_uploads()
    return {"registered": registered, **file_audit()}


# ------------------------------------------------------- user accounts / auth


def hash_password(password: str, salt: Optional[str] = None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 120_000).hex()
    return salt, digest


def auth_identity(request: Request):
    """Resolve the signed-in account from the Authorization header.

    Returns (client_key, username); client_key is empty for guests.
    """
    auth = request.headers.get("authorization") or ""
    if auth.startswith("Bearer "):
        token = auth[6:].strip()
        with db() as con:
            row = con.execute(
                """SELECT u.username FROM sessions s
                   JOIN users u ON u.id = s.user_id WHERE s.token=?""",
                (token,),
            ).fetchone()
        if row:
            return "user:" + row["username"], row["username"]
    return "", None


@app.post("/api/auth/register")
async def register(request: Request):
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid JSON body.")
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    if not re.fullmatch(r"[A-Za-z0-9_\u0600-\u06FF]{3,24}", username):
        raise HTTPException(400, "Username must be 3-24 letters, digits or _ (Persian letters allowed).")
    if len(password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters.")
    salt, digest = hash_password(password)
    with db() as con:
        if con.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            raise HTTPException(409, "This username is already taken.")
        cur = con.execute(
            "INSERT INTO users(username, salt, password_hash) VALUES (?, ?, ?)",
            (username, salt, digest),
        )
        user_id = cur.lastrowid
        token = secrets.token_hex(32)
        con.execute("INSERT INTO sessions(token, user_id) VALUES (?, ?)", (token, user_id))
    return {"token": token, "username": username}


@app.post("/api/auth/login")
async def login(request: Request):
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid JSON body.")
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    with db() as con:
        row = con.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    if not row:
        raise HTTPException(401, "Wrong username or password.")
    _, digest = hash_password(password, row["salt"])
    if not secrets.compare_digest(digest, row["password_hash"]):
        raise HTTPException(401, "Wrong username or password.")
    token = secrets.token_hex(32)
    with db() as con:
        con.execute("INSERT INTO sessions(token, user_id) VALUES (?, ?)", (token, row["id"]))
    return {"token": token, "username": row["username"]}


@app.get("/api/auth/me")
def me(request: Request):
    _, username = auth_identity(request)
    if not username:
        raise HTTPException(401, "Not signed in.")
    return {"username": username}


@app.post("/api/auth/logout")
def logout(request: Request):
    auth = request.headers.get("authorization") or ""
    if auth.startswith("Bearer "):
        with db() as con:
            con.execute("DELETE FROM sessions WHERE token=?", (auth[6:].strip(),))
    return {"ok": True}


# ------------------------------------------------- watch / engagement features


def _range_stream(path: Path, mime: str, request: Request):
    """Shared byte-range streaming used by media files and quality variants."""
    size = path.stat().st_size
    range_header = request.headers.get("range")
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Disposition": "inline",
        "Cache-Control": "public, max-age=3600",
    }
    if not range_header:
        def full_file():
            with path.open("rb") as f:
                while chunk := f.read(1024 * 1024):
                    yield chunk
        headers["Content-Length"] = str(size)
        return StreamingResponse(full_file(), media_type=mime, headers=headers)

    match = re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
    if not match:
        return JSONResponse(status_code=416, content={"detail": "Invalid byte range."})
    start_s, end_s = match.groups()
    start = int(start_s) if start_s else 0
    end = int(end_s) if end_s else size - 1
    if start >= size or end < start:
        return JSONResponse(status_code=416, content={"detail": "Range not satisfiable."})
    end = min(end, size - 1)
    length = end - start + 1

    def ranged_file():
        with path.open("rb") as f:
            f.seek(start)
            remaining = length
            while remaining:
                chunk = f.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    headers.update({
        "Content-Range": f"bytes {start}-{end}/{size}",
        "Content-Length": str(length),
    })
    return StreamingResponse(
        ranged_file(), status_code=206, media_type=mime, headers=headers
    )


@app.get("/watch/{media_id}", include_in_schema=False)
def watch_page(media_id: int):
    if not INDEX_FILE.is_file():
        raise HTTPException(404, "Frontend not found. Expected backend/static/index.html")
    return FileResponse(INDEX_FILE, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/api/media/{media_id}/detail")
def media_detail(media_id: int, request: Request, client: Optional[str] = None):
    account_client, _ = auth_identity(request)
    client = account_client or client
    with db() as con:
        row = con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Media not found.")
        likes = con.execute(
            "SELECT COUNT(*) AS n FROM votes WHERE media_id=? AND value=1", (media_id,)
        ).fetchone()["n"]
        dislikes = con.execute(
            "SELECT COUNT(*) AS n FROM votes WHERE media_id=? AND value=-1", (media_id,)
        ).fetchone()["n"]
        variants = [
            {"id": v["id"], "label": v["label"], "size_bytes": v["size_bytes"],
             "url": f"/api/media/{media_id}/variant/{v['id']}"}
            for v in con.execute(
                "SELECT * FROM variants WHERE media_id=? ORDER BY size_bytes DESC", (media_id,)
            ).fetchall()
        ]
        subs = [
            {"id": s["id"], "lang": s["lang"], "label": s["label"],
             "url": f"/media-files/subs/{s['filename']}"}
            for s in con.execute(
                "SELECT * FROM tracks WHERE media_id=? ORDER BY id", (media_id,)
            ).fetchall()
        ]
        my_vote = 0
        if client:
            v = con.execute(
                "SELECT value FROM votes WHERE media_id=? AND client_id=?",
                (media_id, client),
            ).fetchone()
            my_vote = v["value"] if v else 0
        subs_count = con.execute("SELECT COUNT(*) AS n FROM subscribers").fetchone()["n"]
        subscribed = bool(client) and bool(con.execute(
            "SELECT 1 FROM subscribers WHERE client_id=?", (client,)
        ).fetchone())
        resume = 0.0
        if client:
            h = con.execute(
                "SELECT position FROM watch_history WHERE media_id=? AND client_id=?",
                (media_id, client),
            ).fetchone()
            if h:
                resume = h["position"]
        tags = split_tags(row["tags"])
        all_rows = con.execute(
            "SELECT * FROM media WHERE id!=? AND kind='video' ORDER BY views DESC, id DESC LIMIT 80", (media_id,)
        ).fetchall()

        def rel_score(r):
            s = 0
            if row["category"] and r["category"] == row["category"]:
                s += 2
            rtags = split_tags(r["tags"])
            s += len(set(rtags) & set(tags))
            return s

        scored = sorted(all_rows, key=rel_score, reverse=True)
        related = [r for r in scored if rel_score(r) > 0][:12]
        if len(related) < 6:
            chosen = {r["id"] for r in related}
            for r in all_rows:
                if r["id"] not in chosen:
                    related.append(r)
                    chosen.add(r["id"])
                if len(related) >= 12:
                    break
    return {
        "resume": resume,
        "related": [media_payload(r) for r in related],
        **media_payload(row),
        "likes": likes,
        "dislikes": dislikes,
        "my_vote": my_vote,
        "variants": variants,
        "subtitles": subs,
        "subscribers": subs_count,
        "subscribed": subscribed,
    }


@app.post("/api/media/{media_id}/view")
def add_view(media_id: int, request: Request, client: Optional[str] = None):
    account_client, _ = auth_identity(request)
    client = account_client or (client or "").strip()[:80] or "anon"
    import time as _time
    now = _time.time()
    with db() as con:
        if not con.execute("SELECT 1 FROM media WHERE id=?", (media_id,)).fetchone():
            raise HTTPException(404, "Media not found.")
        seen = con.execute(
            "SELECT seen_at FROM view_seen WHERE media_id=? AND client_id=?",
            (media_id, client),
        ).fetchone()
        counted = False
        # one view per visitor per 30 minutes, no matter how often the page reloads
        if not seen or now - seen["seen_at"] > 1800:
            con.execute(
                "INSERT INTO view_seen(media_id, client_id, seen_at) VALUES (?, ?, ?) "
                "ON CONFLICT(media_id, client_id) DO UPDATE SET seen_at=excluded.seen_at",
                (media_id, client, now),
            )
            con.execute("UPDATE media SET views=views+1 WHERE id=?", (media_id,))
            counted = True
        views = con.execute("SELECT views FROM media WHERE id=?", (media_id,)).fetchone()["views"]
    return {"views": views, "counted": counted}


# --------------------------------------------------- watch history / continue


@app.post("/api/media/{media_id}/progress")
async def save_progress(media_id: int, request: Request):
    """Store how far the viewer got so 'Continue watching' can resume later."""
    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = {}
    account_client, _ = auth_identity(request)
    client = account_client or str(body.get("client") or "").strip()[:80] or "anon"
    try:
        position = max(0.0, min(float(body.get("position") or 0), 360000.0))
    except (TypeError, ValueError):
        position = 0.0
    with db() as con:
        if not con.execute("SELECT 1 FROM media WHERE id=?", (media_id,)).fetchone():
            raise HTTPException(404, "Media not found.")
        con.execute(
            "INSERT INTO watch_history(media_id, client_id, position, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(media_id, client_id) DO UPDATE SET position=excluded.position, updated_at=excluded.updated_at",
            (media_id, client, position, time.time()),
        )
    return {"ok": True}


@app.get("/api/history")
def watch_history_list(request: Request, client: Optional[str] = None, limit: int = 24):
    """Recently watched items for this account (or this browser's client id)."""
    account_client, _ = auth_identity(request)
    client = account_client or (client or "").strip()[:80]
    if not client:
        return []
    limit = max(1, min(limit, 60))
    with db() as con:
        rows = con.execute(
            """SELECT h.media_id, h.position, h.updated_at, m.title, m.kind, m.thumb, m.duration
               FROM watch_history h JOIN media m ON m.id = h.media_id
               WHERE h.client_id=? AND h.position > 3
               ORDER BY h.updated_at DESC LIMIT ?""",
            (client, limit),
        ).fetchall()
    out = []
    for r in rows:
        dur = r["duration"] or 0
        pct = min(100, round(r["position"] / dur * 100)) if dur else 0
        out.append({
            "media_id": r["media_id"],
            "title": r["title"],
            "kind": r["kind"],
            "thumb": f"/media-files/thumbs/{r['thumb']}" if r["thumb"] else None,
            "duration": dur,
            "position": r["position"],
            "pct": pct,
            "updated_at": r["updated_at"],
        })
    return out


@app.post("/api/media/{media_id}/vote")
async def vote_media(media_id: int, request: Request):
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid JSON body.")
    account_client, _ = auth_identity(request)
    client = account_client or str(body.get("client") or "").strip()[:80]
    if not client:
        raise HTTPException(400, "A client id is required.")
    value = int(body.get("value") or 0)
    with db() as con:
        if not con.execute("SELECT 1 FROM media WHERE id=?", (media_id,)).fetchone():
            raise HTTPException(404, "Media not found.")
        if value not in (-1, 0, 1):
            raise HTTPException(400, "value must be -1, 0 or 1.")
        existing = con.execute(
            "SELECT value FROM votes WHERE media_id=? AND client_id=?", (media_id, client)
        ).fetchone()
        if value == 0:
            con.execute("DELETE FROM votes WHERE media_id=? AND client_id=?", (media_id, client))
        elif existing and existing["value"] == value:
            con.execute("DELETE FROM votes WHERE media_id=? AND client_id=?", (media_id, client))
            value = 0
        else:
            con.execute(
                "INSERT INTO votes(media_id, client_id, value) VALUES (?, ?, ?) "
                "ON CONFLICT(media_id, client_id) DO UPDATE SET value=excluded.value",
                (media_id, client, value),
            )
        likes = con.execute(
            "SELECT COUNT(*) AS n FROM votes WHERE media_id=? AND value=1", (media_id,)
        ).fetchone()["n"]
        dislikes = con.execute(
            "SELECT COUNT(*) AS n FROM votes WHERE media_id=? AND value=-1", (media_id,)
        ).fetchone()["n"]
    return {"likes": likes, "dislikes": dislikes, "my_vote": value}


def comment_payload(row):
    return {
        "id": row["id"],
        "media_id": row["media_id"],
        "author": row["author"],
        "text": row["text"],
        "created_at": row["created_at"],
    }


@app.get("/api/media/{media_id}/comments")
def list_comments(media_id: int):
    with db() as con:
        rows = con.execute(
            "SELECT * FROM comments WHERE media_id=? ORDER BY id DESC LIMIT 200", (media_id,)
        ).fetchall()
    return [comment_payload(r) for r in rows]


@app.post("/api/media/{media_id}/comments")
async def add_comment(media_id: int, request: Request):
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid JSON body.")
    account_client, account_name = auth_identity(request)
    if not account_name:
        raise HTTPException(401, "Sign in to comment.")
    author = account_name
    text = str(body.get("text") or "").strip()[:500]
    if not text:
        raise HTTPException(400, "Comment text is required.")
    with db() as con:
        if not con.execute("SELECT 1 FROM media WHERE id=?", (media_id,)).fetchone():
            raise HTTPException(404, "Media not found.")
        cur = con.execute(
            "INSERT INTO comments(media_id, author, text) VALUES (?, ?, ?)",
            (media_id, author, text),
        )
        row = con.execute("SELECT * FROM comments WHERE id=?", (cur.lastrowid,)).fetchone()
    return comment_payload(row)


@app.delete("/api/admin/comments/{comment_id}")
def delete_comment(comment_id: int, authorization: Optional[str] = Header(default=None)):
    require_admin(authorization)
    with db() as con:
        row = con.execute("SELECT id, media_id, author, text FROM comments WHERE id=?", (comment_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Comment not found.")
        con.execute("DELETE FROM comments WHERE id=?", (comment_id,))
        u = con.execute("SELECT id FROM users WHERE username=?", (row["author"],)).fetchone()
        if u:
            con.execute(
                "INSERT INTO notifications(user_id, type, media_id, text) VALUES (?, 'comment_removed', ?, ?)",
                (u["id"], row["media_id"], row["text"][:200]),
            )
    return {"deleted": True, "id": comment_id}


@app.post("/api/subscribe")
async def subscribe_channel(request: Request):
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid JSON body.")
    account_client, _ = auth_identity(request)
    client = account_client or str(body.get("client") or "").strip()[:80]
    if not client:
        raise HTTPException(400, "A client id is required.")
    action = str(body.get("action") or "toggle")
    with db() as con:
        exists = con.execute(
            "SELECT 1 FROM subscribers WHERE client_id=?", (client,)
        ).fetchone()
        if action == "unsub" or (action == "toggle" and exists):
            con.execute("DELETE FROM subscribers WHERE client_id=?", (client,))
        else:
            con.execute("INSERT OR IGNORE INTO subscribers(client_id) VALUES (?)", (client,))
        count = con.execute("SELECT COUNT(*) AS n FROM subscribers").fetchone()["n"]
        subscribed = bool(con.execute(
            "SELECT 1 FROM subscribers WHERE client_id=?", (client,)
        ).fetchone())
    return {"subscribed": subscribed, "subscribers": count}


# ---------------------------------------------------------------- playlists


def playlist_payload(con, row):
    items = con.execute(
        """SELECT m.* FROM playlist_items pi
           JOIN media m ON m.id = pi.media_id
           WHERE pi.playlist_id=? ORDER BY pi.position, pi.media_id""",
        (row["id"],),
    ).fetchall()
    return {"id": row["id"], "title": row["title"], "items": [media_payload(m) for m in items]}


@app.get("/api/playlists")
def list_playlists():
    with db() as con:
        rows = con.execute("SELECT * FROM playlists ORDER BY id DESC").fetchall()
    return [playlist_payload(con, r) for r in rows]


@app.post("/api/admin/playlists")
async def create_playlist(request: Request, authorization: Optional[str] = Header(default=None)):
    require_admin(authorization)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid JSON body.")
    title = str(body.get("title") or "").strip()[:100]
    if not title:
        raise HTTPException(400, "Playlist title is required.")
    with db() as con:
        cur = con.execute("INSERT INTO playlists(title) VALUES (?)", (title,))
        row = con.execute("SELECT * FROM playlists WHERE id=?", (cur.lastrowid,)).fetchone()
    return playlist_payload(con, row)


@app.delete("/api/admin/playlists/{playlist_id}")
def delete_playlist(playlist_id: int, authorization: Optional[str] = Header(default=None)):
    require_admin(authorization)
    with db() as con:
        cur = con.execute("DELETE FROM playlists WHERE id=?", (playlist_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, "Playlist not found.")
    return {"deleted": True, "id": playlist_id}


@app.post("/api/admin/playlists/{playlist_id}/items")
async def add_playlist_item(
    playlist_id: int, request: Request, authorization: Optional[str] = Header(default=None)
):
    require_admin(authorization)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid JSON body.")
    media_id = int(body.get("media_id") or 0)
    with db() as con:
        if not con.execute("SELECT 1 FROM playlists WHERE id=?", (playlist_id,)).fetchone():
            raise HTTPException(404, "Playlist not found.")
        if not con.execute("SELECT 1 FROM media WHERE id=?", (media_id,)).fetchone():
            raise HTTPException(404, "Media not found.")
        pos = con.execute(
            "SELECT COALESCE(MAX(position),0)+1 FROM playlist_items WHERE playlist_id=?",
            (playlist_id,),
        ).fetchone()[0]
        con.execute(
            "INSERT OR IGNORE INTO playlist_items(playlist_id, media_id, position) VALUES (?, ?, ?)",
            (playlist_id, media_id, pos),
        )
        row = con.execute("SELECT * FROM playlists WHERE id=?", (playlist_id,)).fetchone()
    return playlist_payload(con, row)


@app.delete("/api/admin/playlists/{playlist_id}/items/{media_id}")
def remove_playlist_item(
    playlist_id: int, media_id: int, authorization: Optional[str] = Header(default=None)
):
    require_admin(authorization)
    with db() as con:
        con.execute(
            "DELETE FROM playlist_items WHERE playlist_id=? AND media_id=?",
            (playlist_id, media_id),
        )
        row = con.execute("SELECT * FROM playlists WHERE id=?", (playlist_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Playlist not found.")
    return playlist_payload(con, row)


# --------------------------------------------------- quality variants + subtitles


@app.post("/api/admin/media/{media_id}/variants")
async def add_variant(
    media_id: int,
    request: Request,
    label: str = Form(...),
    file: UploadFile = File(...),
    authorization: Optional[str] = Header(default=None),
):
    require_admin(authorization)
    with db() as con:
        row = con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Media not found.")
    mime = detect_mime(file)
    if not mime.startswith("video/"):
        raise HTTPException(415, "Variants must be video files.")
    suffix = Path(file.filename or "").suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
        suffix = ".bin"
    safe_name = f"{secrets.token_hex(16)}{suffix}"
    destination = UPLOAD_DIR / safe_name
    total = 0
    try:
        with destination.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_BYTES:
                    raise HTTPException(413, "File is larger than 1.5 GB.")
                out.write(chunk)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    finally:
        await file.close()
    with db() as con:
        con.execute(
            "INSERT INTO variants(media_id, label, filename, mime_type, size_bytes) VALUES (?, ?, ?, ?, ?)",
            (media_id, label.strip()[:30] or "variant", safe_name, mime, total),
        )
    return {"added": True, "label": label.strip()[:30], "size_bytes": total}


@app.delete("/api/admin/variants/{variant_id}")
def delete_variant(variant_id: int, authorization: Optional[str] = Header(default=None)):
    require_admin(authorization)
    with db() as con:
        row = con.execute("SELECT * FROM variants WHERE id=?", (variant_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Variant not found.")
        con.execute("DELETE FROM variants WHERE id=?", (variant_id,))
    (UPLOAD_DIR / row["filename"]).unlink(missing_ok=True)
    return {"deleted": True, "id": variant_id}


@app.get("/api/media/{media_id}/variant/{variant_id}")
def stream_variant(media_id: int, variant_id: int, request: Request):
    with db() as con:
        row = con.execute(
            "SELECT * FROM variants WHERE id=? AND media_id=?", (variant_id, media_id)
        ).fetchone()
    if not row:
        raise HTTPException(404, "Variant not found.")
    path = UPLOAD_DIR / row["filename"]
    if not path.is_file():
        raise HTTPException(404, "Variant file is missing.")
    return _range_stream(path, row["mime_type"], request)


@app.post("/api/admin/media/{media_id}/subtitles")
async def add_subtitle(
    media_id: int,
    request: Request,
    lang: str = Form(default="en"),
    label: str = Form(default=""),
    file: UploadFile = File(...),
    authorization: Optional[str] = Header(default=None),
):
    require_admin(authorization)
    with db() as con:
        if not con.execute("SELECT 1 FROM media WHERE id=?", (media_id,)).fetchone():
            raise HTTPException(404, "Media not found.")
    if not (file.filename or "").lower().endswith((".vtt", ".srt")):
        raise HTTPException(415, "Subtitle must be a .vtt or .srt file.")
    SUB_DIR.mkdir(exist_ok=True)
    safe_name = f"{media_id}-{secrets.token_hex(8)}.vtt"
    destination = SUB_DIR / safe_name
    raw = await file.read()
    text = raw.decode("utf-8", errors="replace")
    if file.filename and file.filename.lower().endswith(".srt"):
        text = _srt_to_vtt(text)
    if not text.lstrip().startswith("WEBVTT"):
        text = "WEBVTT\n\n" + text
    destination.write_text(text, encoding="utf-8")
    with db() as con:
        con.execute(
            "INSERT INTO tracks(media_id, lang, label, filename) VALUES (?, ?, ?, ?)",
            (media_id, lang.strip()[:10] or "en", (label.strip() or lang)[:40], safe_name),
        )
    return {"added": True, "lang": lang, "label": label}


def _srt_to_vtt(text: str) -> str:
    text = re.sub(r"^\d+\s*$", "", text, flags=re.M)
    text = text.replace(",", ".")
    return "WEBVTT\n\n" + text.strip() + "\n"


@app.delete("/api/admin/tracks/{track_id}")
def delete_track(track_id: int, authorization: Optional[str] = Header(default=None)):
    require_admin(authorization)
    with db() as con:
        row = con.execute("SELECT * FROM tracks WHERE id=?", (track_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Subtitle not found.")
        con.execute("DELETE FROM tracks WHERE id=?", (track_id,))
    (SUB_DIR / row["filename"]).unlink(missing_ok=True)
    return {"deleted": True, "id": track_id}


# ---------------------------------------------------------------- chat messages

def message_payload(row):
    keys = row.keys()
    return {
        "id": row["id"],
        "author": row["author"],
        "text": row["text"],
        "ts": row["created_at"],
        "username": row["uname"] if "uname" in keys else None,
        "from_admin": bool(row["from_admin"]) if "from_admin" in keys else False,
        "read": bool(row["read_by_admin"]) if "read_by_admin" in keys else True,
        "reply_to": row["reply_to"] if "reply_to" in keys else None,
    }


@app.get("/api/messages")
def list_messages(limit: int = 100, request: Request = None):
    limit = max(1, min(limit, 300))
    _, username = auth_identity(request)
    if not username:
        return []
    with db() as con:
        uid = con.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
        if not uid:
            return []
        rows = con.execute(
            "SELECT m.*, u.username AS uname FROM messages m LEFT JOIN users u ON u.id=m.user_id "
            "WHERE m.user_id=? ORDER BY m.id DESC LIMIT ?", (uid["id"], limit),
        ).fetchall()
    return [message_payload(row) for row in reversed(rows)]


@app.post("/api/messages")
async def create_message(request: Request):
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid JSON body.")
    _, username = auth_identity(request)
    if not username:
        raise HTTPException(401, "Sign in to send messages.")
    text = str(body.get("text") or "").strip()[:300]
    if not text:
        raise HTTPException(400, "Message text is required.")
    reply_to = body.get("reply_to")
    try:
        reply_to = int(reply_to) if reply_to not in (None, "", 0) else None
    except (TypeError, ValueError):
        reply_to = None
    with db() as con:
        uid = con.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
        if reply_to and not con.execute(
            "SELECT 1 FROM messages WHERE id=? AND user_id=?", (reply_to, uid["id"] if uid else -1)
        ).fetchone():
            reply_to = None
        cur = con.execute(
            "INSERT INTO messages(author, text, user_id, from_admin, read_by_admin, reply_to) "
            "VALUES (?, ?, ?, 0, 0, ?)",
            (username, text, uid["id"] if uid else None, reply_to),
        )
        row = con.execute(
            "SELECT m.*, u.username AS uname FROM messages m LEFT JOIN users u ON u.id=m.user_id WHERE m.id=?",
            (cur.lastrowid,),
        ).fetchone()
    return message_payload(row)


@app.get("/api/admin/messages")
def admin_list_messages(authorization: Optional[str] = Header(default=None)):
    require_admin(authorization)
    with db() as con:
        rows = con.execute(
            "SELECT m.*, u.username AS uname FROM messages m LEFT JOIN users u ON u.id=m.user_id "
            "ORDER BY m.id DESC LIMIT 2000"
        ).fetchall()
    return [message_payload(row) for row in reversed(rows)]


@app.post("/api/admin/messages")
async def admin_send_message(request: Request, authorization: Optional[str] = Header(default=None)):
    require_admin(authorization)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid JSON body.")
    username = str(body.get("username") or "").strip()
    text = str(body.get("text") or "").strip()[:500]
    if not username or not text:
        raise HTTPException(400, "Username and text are required.")
    reply_to = body.get("reply_to")
    try:
        reply_to = int(reply_to) if reply_to not in (None, "", 0) else None
    except (TypeError, ValueError):
        reply_to = None
    with db() as con:
        uid = con.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
        if not uid:
            raise HTTPException(404, "User not found.")
        if reply_to and not con.execute(
            "SELECT 1 FROM messages WHERE id=? AND user_id=?", (reply_to, uid["id"])
        ).fetchone():
            reply_to = None
        con.execute(
            "INSERT INTO messages(author, text, user_id, from_admin, read_by_admin, reply_to) "
            "VALUES (?, ?, ?, 1, 1, ?)",
            ("ادمین", text, uid["id"], reply_to),
        )
        con.execute(
            "INSERT INTO notifications(user_id, type, text) VALUES (?, 'chat', ?)",
            (uid["id"], text[:200]),
        )
    return {"ok": True}


@app.post("/api/admin/messages/read")
async def admin_mark_read(request: Request, authorization: Optional[str] = Header(default=None)):
    require_admin(authorization)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid JSON body.")
    username = str(body.get("username") or "").strip()
    with db() as con:
        if username:
            uid = con.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
            if not uid:
                raise HTTPException(404, "User not found.")
            con.execute(
                "UPDATE messages SET read_by_admin=1 WHERE user_id=? AND from_admin=0", (uid["id"],)
            )
        else:
            con.execute("UPDATE messages SET read_by_admin=1 WHERE from_admin=0")
    return {"ok": True}


@app.delete("/api/admin/messages/{message_id}")
def delete_message(message_id: int, authorization: Optional[str] = Header(default=None)):
    require_admin(authorization)
    with db() as con:
        cur = con.execute("DELETE FROM messages WHERE id=?", (message_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, "Message not found.")
    return {"deleted": True, "id": message_id}


# ------------------------------------------------------------- notifications


def _notif_user_id(con, request):
    _, username = auth_identity(request)
    if not username:
        raise HTTPException(401, "Sign in required.")
    uid = con.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
    if not uid:
        raise HTTPException(401, "Sign in required.")
    return uid["id"]


@app.get("/api/notifications")
def list_notifications(request: Request):
    with db() as con:
        uid = _notif_user_id(con, request)
        unread = con.execute(
            "SELECT COUNT(*) AS n FROM notifications WHERE user_id=? AND is_read=0", (uid,)
        ).fetchone()["n"]
        rows = con.execute(
            "SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 30", (uid,)
        ).fetchall()
    return {
        "unread": unread,
        "items": [
            {
                "id": r["id"],
                "type": r["type"],
                "media_id": r["media_id"],
                "text": r["text"],
                "ts": r["created_at"],
                "read": bool(r["is_read"]),
            }
            for r in rows
        ],
    }


@app.post("/api/notifications/read")
def read_notifications(request: Request):
    with db() as con:
        uid = _notif_user_id(con, request)
        con.execute("UPDATE notifications SET is_read=1 WHERE user_id=?", (uid,))
    return {"ok": True}


# ------------------------------------------------------------ contact requests

# ------------------------------------------------------------ contact requests


def email_configured():
    return bool(SMTP_HOST and SMTP_USER and SMTP_PASSWORD and NOTIFY_EMAIL)


def send_notify_email(subject: str, body: str, reply_to: Optional[str] = None):
    """E-mail a contact message to the owner; runs in a thread so the request
    never waits on the mail server. Failures are logged, never raised."""
    if not email_configured():
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = NOTIFY_FROM
    msg["To"] = NOTIFY_EMAIL
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(body)

    def _send():
        try:
            ctx = ssl.create_default_context()
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
                server.starttls(context=ctx)
                server.login(SMTP_USER, SMTP_PASSWORD)
                server.send_message(msg)
            print("[notify] contact email sent to", NOTIFY_EMAIL)
        except Exception as exc:  # never break the visitor's request
            print("[notify] email send failed:", exc)

    threading.Thread(target=_send, daemon=True).start()
    return True


def request_payload(row):
    return {
        "id": row["id"],
        "name": row["name"],
        "email": row["email"],
        "kind": row["kind"],
        "message": row["message"],
        "created_at": row["created_at"],
    }


@app.post("/api/requests")
async def create_request(request: Request):
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid JSON body.")
    name = str(body.get("name") or "").strip()[:60]
    email = str(body.get("email") or "").strip()[:100]
    kind = str(body.get("kind") or "collab").strip()[:30]
    message = str(body.get("message") or "").strip()[:1000]
    if not name:
        raise HTTPException(400, "Name is required.")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(400, "A valid email is required.")
    if len(message) < 10:
        raise HTTPException(400, "Message must be at least 10 characters.")
    with db() as con:
        cur = con.execute(
            "INSERT INTO requests(name, email, kind, message) VALUES (?, ?, ?, ?)",
            (name, email, kind, message),
        )
        row = con.execute("SELECT * FROM requests WHERE id=?", (cur.lastrowid,)).fetchone()
    if email_configured():
        send_notify_email(
            subject=f"Mini Video Hub: {kind} request from {name}",
            body=f"Name: {name}\nEmail: {email}\nType: {kind}\n\n{message}",
            reply_to=email,
        )
    return {"stored": True, "id": row["id"], "created_at": row["created_at"], "emailed": email_configured()}


@app.get("/api/admin/requests")
def list_requests(authorization: Optional[str] = Header(default=None)):
    require_admin(authorization)
    with db() as con:
        rows = con.execute("SELECT * FROM requests ORDER BY id DESC LIMIT 200").fetchall()
    return [request_payload(row) for row in rows]
# env reloaded at Sat Nov 21 22:15:40 IST 2026
# contact redesign 1795287075
# view dedupe 1795376799
# admin panel 1795377326
