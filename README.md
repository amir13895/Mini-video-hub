# Mini Video Hub — Backend Starter

This package is a working local site: FastAPI serves the frontend **and** the API,
with SQLite metadata, persistent uploads and admin-only management.
- One page, one data source: `backend/static/index.html` renders only what `/api/media` returns.
- Chat and the contact form are stored in SQLite (`messages`, `requests`).
- Admin-only upload / rename / delete + a media manager panel in the UI.
- HTTP byte-range streaming so seeking works in the browser.

## 1. Requirements

Python 3.10 or newer is recommended.

Open PowerShell in this folder:

```powershell
cd backend
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

If PowerShell blocks activation, use:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

## 2. Set an admin password

It already exists in `backend/.env`:

```
ADMIN_PASSWORD=change-me
```

Change it to your own value. The local `.env` deliberately overrides an inherited
shell `ADMIN_PASSWORD`, so page and server never disagree about the password.
Keep it private: never commit `.env` or paste the password into the HTML.

## 3. Run the API (and the site)

```powershell
cd backend
.\\.venv\\Scripts\\python -m uvicorn main:app --reload
```

Then open the **site**: http://127.0.0.1:8000/

Other URLs:
- Sync/health report: http://127.0.0.1:8000/api/health
- Interactive API docs: http://127.0.0.1:8000/docs
- Public media list: http://127.0.0.1:8000/api/media

Do not open `index.html` from disk any more — the page must come from the server
so the API and the page share one origin.

Uploaded files are saved in `backend/uploads/` and metadata in `backend/media.db`.
Files already in `uploads/` that have no DB row are registered automatically at
startup (and `/api/health` lists `orphan_files` / `missing_files` in both directions).

## 7. New in v2 (engagement & discovery)

- **Watch page**: uploaded videos open at `/watch/{id}` — title, view counter,
  like/dislike (per anonymous client id), subscribe button and comments.
- **Comments**: `GET/POST /api/media/{id}/comments`, admin `DELETE /api/admin/comments/{id}`.
- **Votes**: `POST /api/media/{id}/vote {client, value: -1|0|1}`.
- **Views**: `POST /api/media/{id}/view` (increment; the page calls it once per open).
- **Subscribe**: `GET` state via `/api/media/{id}/detail`, `POST /api/subscribe {client, action}`.
- **Categories / tags / search**: `GET /api/media?kind=&q=&category=&tag=`,
  plus `/api/categories` and `/api/tags`. Admin sets them at upload
  (`category`, `tags` form fields) or later via `PATCH /api/admin/media/{id}`.
- **Server-side thumbnails**: on video upload, if `ffmpeg` is on PATH, a cover
  frame is generated automatically (browser-rendered cover remains the fallback).
- **Quality variants**: admin uploads extra video files per media
  (`POST /api/admin/media/{id}/variants`, form `label` + `file`); the watch page
  offers a quality selector that keeps the playhead. Delete via
  `DELETE /api/admin/variants/{id}`; stream at `/api/media/{id}/variant/{vid}`.
- **Subtitles**: upload `.vtt`/`.srt` via `POST /api/admin/media/{id}/subtitles`
  (SRT is converted to WebVTT server-side); rendered as native `<track>` CC menus.
- **Playlists**: public `GET /api/playlists`; admin create/delete
  `/api/admin/playlists`, add/remove items `.../items/{media_id}`.

## 9. User accounts (v2)

- `POST /api/auth/register {username, password}` — username 3-24 chars
  (letters, digits, `_`, Persian letters allowed), password at least 6 chars.
  Passwords are stored as PBKDF2-SHA256 hashes with a per-user salt.
- `POST /api/auth/login {username, password}` → `{token, username}`.
- `GET /api/auth/me` / `POST /api/auth/logout` with `Authorization: Bearer <token>`.
- Signed-in users get their votes, subscriptions, comments and chat messages
  tied to the account (the server resolves the username from the token);
  guests fall back to the anonymous client id.
- The avatar button in the header opens the sign-in/register dialog; clicking
  it while signed in signs out.

## 10. Contact form → e-mail notifications

Fill these in `backend/.env` to get every contact message in your inbox
(and on your phone, if mail sync is on):

```
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=your.address@gmail.com
SMTP_PASSWORD=your-16-char-app-password   # Gmail: myaccount.google.com/apppasswords
NOTIFY_EMAIL=your.address@gmail.com       # where messages arrive
```

Messages are still stored in SQLite (`requests`), the e-mail is sent in a
background thread, and a mail failure never blocks the visitor. If SMTP is
not configured the form keeps working and only saves to the database.
`GET /api/health` → add nothing; the response of `POST /api/requests`
includes `"emailed": true/false` so you can check the wiring.

## 8. API endpoints

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/api/health` | Health check + file/DB sync report |
| GET | `/api/media` | List all public media |
| GET | `/api/media?kind=video` | List videos |
| GET | `/api/media?kind=audio` | List audio |
| GET | `/api/media/{id}/file` | Stream media (supports byte ranges) |
| GET | `/api/messages` | Chat history |
| POST | `/api/messages` | Post a chat message `{author, text}` |
| POST | `/api/requests` | Store a contact request `{name, email, kind, message}` |
| POST | `/api/admin/login` | Admin login; form field `password` |
| GET | `/api/admin/verify` | Check the bearer token |
| POST | `/api/admin/upload` | Admin upload; form fields `title`, `kind`, `file` |
| PATCH | `/api/admin/media/{id}` | Update media title; form field `title` |
| DELETE | `/api/admin/media/{id}` | Delete media (and its file) |
| DELETE | `/api/admin/messages/{id}` | Delete a chat message |
| GET | `/api/admin/requests` | Read contact requests |
| POST | `/api/admin/resync` | Register orphan uploads again |

For upload and delete, send:
`Authorization: Bearer YOUR_ADMIN_PASSWORD`

## 5. Important before public deployment

This is a development starter, not a production deployment yet.

- Use HTTPS.
- Set a strong `ADMIN_PASSWORD` in `.env` (or the server environment).
- Set `ALLOWED_ORIGINS` to your actual website origin instead of `*`.
- Do not commit `media.db`, `uploads/`, `.env`, or passwords to GitHub.
- The local disk on many free hosting services is temporary. For real public use, use persistent disk or object storage (S3-compatible).
- Large video hosting and bandwidth can become expensive. Set upload limits and monitor storage/bandwidth.
- Back up the database and uploaded media.

## 6. How the frontend is connected

`backend/static/index.html` (served at `/`) keeps a single source of truth:

1. `loadBackendMedia()` fetches `GET /api/media` and rebuilds the videos grid, the
   music list, the hero and the top-6 rail. No hard-coded demo entries exist any more.
2. Duration, size and video thumbnails are probed from the real file; gradients are
   only a fallback when a thumbnail cannot be captured.
3. Admin login (`/api/admin/login`) stores the bearer token in `sessionStorage` only.
   The token is verified on load, and the upload / rename / delete panels appear when
   it is valid.
4. Chat polls `GET /api/messages`; the contact form posts to `/api/requests` and the
   admin sees incoming requests on the contact page.

Because the page is served from the same origin, `API_BASE` is empty. Only a page
opened via `file://` falls back to `http://127.0.0.1:8000`.
