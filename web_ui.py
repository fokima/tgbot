from __future__ import annotations

import hashlib
import hmac
import html
import logging
import os
import threading
from pathlib import Path
from typing import Any

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from storage import AccessRegistry, get_mongo_db, list_all_user_stores

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR.parent / ".env")
load_dotenv(BASE_DIR / ".env", override=True)

DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR))).resolve()
USERS_DIR = DATA_DIR / "users"

logger = logging.getLogger("tgbot.web_ui")
SESSION_COOKIE = "tgbot_admin_session"

app = FastAPI(title="TGBot Admin UI", docs_url=None, redoc_url=None)


def _get_admin_creds() -> tuple[str, str]:
    username = os.getenv("ADMIN_USERNAME", "admin").strip() or "admin"
    password = os.getenv("ADMIN_PASSWORD", "changeme123").strip() or "changeme123"
    return username, password


def _session_token(username: str, password: str) -> str:
    secret = os.getenv("TELEGRAM_BOT_TOKEN", "tgbot-secret") + ":" + password
    return hmac.new(secret.encode("utf-8"), username.encode("utf-8"), hashlib.sha256).hexdigest()


def _is_authenticated(request: Request) -> bool:
    cookie_val = request.cookies.get(SESSION_COOKIE, "")
    username, password = _get_admin_creds()
    expected = _session_token(username, password)
    return bool(cookie_val) and hmac.compare_digest(cookie_val, expected)


def _detect_website_url(request: Request | None = None) -> str:
    """Auto-detect the live website URL (production env vars -> request headers -> local fallback)."""
    for env_key in ("PUBLIC_URL", "APP_URL", "WEBSITE_URL", "RENDER_EXTERNAL_URL"):
        val = os.getenv(env_key, "").strip().rstrip("/")
        if val:
            return val

    railway_domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
    if railway_domain:
        return f"https://{railway_domain}"

    fly_app = os.getenv("FLY_APP_NAME", "").strip()
    if fly_app:
        return f"https://{fly_app}.fly.dev"

    if request is not None:
        proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
        host = request.headers.get("x-forwarded-host") or request.headers.get("host")
        if host:
            return f"{proto}://{host}"

    port = int(os.getenv("PORT") or os.getenv("WEB_UI_PORT") or "8000")
    return f"http://127.0.0.1:{port}"


def _base_styles() -> str:
    return """
    <style>
      :root {
        --bg: #0f172a;
        --card: #1e293b;
        --border: #334155;
        --text: #f8fafc;
        --muted: #94a3b8;
        --accent: #38bdf8;
        --green: #22c55e;
        --red: #ef4444;
        --amber: #f59e0b;
      }
      * { box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
      body { margin: 0; background: var(--bg); color: var(--text); line-height: 1.5; }
      .container { max-width: 1120px; margin: 0 auto; padding: 28px 20px; }
      .topbar { display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 24px; flex-wrap: wrap; }
      .title { font-size: 24px; font-weight: 700; margin: 0; }
      .badge { display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; }
      .badge-mongo { background: rgba(34, 197, 94, 0.15); color: var(--green); border: 1px solid rgba(34, 197, 94, 0.35); }
      .badge-json { background: rgba(245, 158, 11, 0.15); color: var(--amber); border: 1px solid rgba(245, 158, 11, 0.35); }
      .badge-ok { background: rgba(34, 197, 94, 0.15); color: var(--green); }
      .badge-off { background: rgba(148, 163, 184, 0.15); color: var(--muted); }
      .badge-owner { background: rgba(56, 189, 248, 0.15); color: var(--accent); }
      .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 16px; margin-bottom: 28px; }
      .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; }
      .stat-label { color: var(--muted); font-size: 13px; }
      .stat-val { font-size: 28px; font-weight: 700; margin-top: 4px; }
      h2 { font-size: 18px; margin: 0 0 14px 0; }
      table { width: 100%; border-collapse: collapse; }
      th, td { text-align: left; padding: 12px 10px; border-bottom: 1px solid var(--border); font-size: 14px; vertical-align: top; }
      th { color: var(--muted); font-weight: 600; font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em; }
      .btn { display: inline-block; padding: 7px 14px; border-radius: 8px; border: none; cursor: pointer; font-size: 13px; font-weight: 600; text-decoration: none; }
      .btn-primary { background: var(--accent); color: #0f172a; }
      .btn-green { background: var(--green); color: #052e16; }
      .btn-red { background: rgba(239, 68, 68, 0.18); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.35); }
      .btn-ghost { background: transparent; color: var(--text); border: 1px solid var(--border); }
      .actions { display: flex; gap: 8px; flex-wrap: wrap; }
      .login-wrap { min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 20px; }
      .login-card { width: 100%; max-width: 380px; background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 28px; }
      label { display: block; font-size: 13px; color: var(--muted); margin-bottom: 6px; margin-top: 14px; }
      input { width: 100%; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--bg); color: var(--text); font-size: 14px; }
      .error { background: rgba(239, 68, 68, 0.15); border: 1px solid rgba(239, 68, 68, 0.4); color: #fca5a5; padding: 10px 12px; border-radius: 8px; font-size: 13px; margin-bottom: 14px; }
      .muted { color: var(--muted); font-size: 13px; }
      .groups-list { margin: 4px 0 0 0; padding-left: 16px; color: var(--muted); font-size: 12px; }
    </style>
    """


def _render_login(error_msg: str = "") -> str:
    err_html = f'<div class="error">{html.escape(error_msg)}</div>' if error_msg else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>TGBot Admin Login</title>
  {_base_styles()}
</head>
<body>
  <div class="login-wrap">
    <div class="login-card">
      <h1 class="title" style="margin-bottom: 6px;">TGBot Admin UI</h1>
      <p class="muted" style="margin-top: 0;">Sign in using your <code>.env</code> credentials.</p>
      {err_html}
      <form method="post" action="/login">
        <label for="username">Username</label>
        <input id="username" name="username" type="text" required autofocus />
        <label for="password">Password</label>
        <input id="password" name="password" type="password" required />
        <button type="submit" class="btn btn-primary" style="width: 100%; margin-top: 20px; padding: 10px;">Sign In</button>
      </form>
    </div>
  </div>
</body>
</html>"""


def _render_dashboard(request: Request) -> str:
    db = get_mongo_db()
    website_url = _detect_website_url(request)

    if db is not None:
        db["app_config"].replace_one(
            {"_id": "site"},
            {"_id": "site", "website_url": website_url},
            upsert=True,
        )

    storage_badge = (
        f'<span class="badge badge-mongo">MongoDB Connected ({html.escape(db.name)})</span>'
        if db is not None
        else '<span class="badge badge-json">Local JSON Fallback</span>'
    )
    visit_btn = (
        f'<a href="{html.escape(website_url)}" target="_blank" rel="noopener noreferrer" '
        f'class="btn btn-primary" style="padding: 4px 12px; font-size: 12px;">Visit Website &#8599;</a>'
    )

    registry = AccessRegistry(DATA_DIR / "access.json")
    user_stores = list_all_user_stores(USERS_DIR)

    # Combine owner + approved users so all known users appear in the status table
    all_user_ids: list[str] = []
    if registry.owner_id is not None:
        all_user_ids.append(str(registry.owner_id))
    for uid in registry.allowed_users:
        if uid not in all_user_ids:
            all_user_ids.append(uid)
    for uid in user_stores:
        if uid not in all_user_ids and uid not in registry.pending_requests:
            all_user_ids.append(uid)

    logged_in_count = 0
    total_groups_count = 0
    user_rows = []

    for uid in all_user_ids:
        reg_info = registry.allowed_users.get(uid, {})
        store_doc: dict[str, Any] = user_stores.get(uid, {})
        is_owner = registry.owner_id is not None and str(registry.owner_id) == uid

        name = html.escape(str(reg_info.get("name") or ("Owner" if is_owner else "User")))
        username_val = reg_info.get("username")
        username_html = f"@{html.escape(str(username_val))}" if username_val else '<span class="muted">—</span>'

        role_badge = (
            '<span class="badge badge-owner">Owner</span>'
            if is_owner
            else '<span class="badge badge-ok">Approved</span>'
        )

        is_logged_in = bool(store_doc.get("string_session"))
        if is_logged_in:
            logged_in_count += 1
        status_badge = (
            '<span class="badge badge-ok">Logged In</span>'
            if is_logged_in
            else '<span class="badge badge-off">Not Logged In</span>'
        )

        groups = store_doc.get("groups", []) or []
        total_groups_count += len(groups)
        group_items = "".join(
            f"<li>{html.escape(str(g.get('title', 'Group')))}</li>" for g in groups[:5]
        )
        if len(groups) > 5:
            group_items += f"<li>+{len(groups) - 5} more...</li>"
        groups_html = f"<strong>{len(groups)}</strong>" + (
            f'<ul class="groups-list">{group_items}</ul>' if group_items else ""
        )

        min_d = store_doc.get("min_delay", 3.0)
        max_d = store_doc.get("max_delay", 7.0)
        updated_at = html.escape(str(store_doc.get("updated_at") or reg_info.get("approved_at") or "—"))

        revoke_btn = (
            '<span class="muted">Protected</span>'
            if is_owner
            else f'<form method="post" action="/action/revoke/{html.escape(uid)}" style="margin:0;"><button class="btn btn-red" type="submit">Revoke</button></form>'
        )

        user_rows.append(
            f"""
            <tr>
              <td><code>{html.escape(uid)}</code></td>
              <td>{name}<br/>{username_html}</td>
              <td>{role_badge}</td>
              <td>{status_badge}</td>
              <td>{groups_html}</td>
              <td>{min_d}s – {max_d}s</td>
              <td class="muted">{updated_at}</td>
              <td>{revoke_btn}</td>
            </tr>
            """
        )

    pending_rows = []
    for uid, info in registry.pending_requests.items():
        name = html.escape(str(info.get("name", "User")))
        uname = f"@{html.escape(str(info['username']))}" if info.get("username") else "—"
        req_at = html.escape(str(info.get("requested_at") or "—"))
        pending_rows.append(
            f"""
            <tr>
              <td><code>{html.escape(uid)}</code></td>
              <td>{name}</td>
              <td>{uname}</td>
              <td class="muted">{req_at}</td>
              <td>
                <div class="actions">
                  <form method="post" action="/action/approve/{html.escape(uid)}" style="margin:0;">
                    <button class="btn btn-green" type="submit">Approve</button>
                  </form>
                  <form method="post" action="/action/deny/{html.escape(uid)}" style="margin:0;">
                    <button class="btn btn-red" type="submit">Deny</button>
                  </form>
                </div>
              </td>
            </tr>
            """
        )

    pending_section = (
        f"""
        <table>
          <thead><tr><th>User ID</th><th>Name</th><th>Username</th><th>Requested</th><th>Action</th></tr></thead>
          <tbody>{''.join(pending_rows)}</tbody>
        </table>
        """
        if pending_rows
        else '<p class="muted" style="margin:0;">No pending access requests.</p>'
    )

    users_section = (
        f"""
        <table>
          <thead><tr><th>User ID</th><th>User</th><th>Role</th><th>Session Status</th><th>Target Groups</th><th>Delay</th><th>Updated</th><th>Action</th></tr></thead>
          <tbody>{''.join(user_rows)}</tbody>
        </table>
        """
        if user_rows
        else '<p class="muted" style="margin:0;">No users recorded yet. Send <code>/start</code> to your Telegram bot.</p>'
    )

    owner_display = html.escape(str(registry.owner_id)) if registry.owner_id else "Unclaimed"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>TGBot Admin Dashboard</title>
  {_base_styles()}
</head>
<body>
  <div class="container">
    <div class="topbar">
      <div>
        <h1 class="title">TGBot Admin Dashboard</h1>
        <div style="margin-top: 8px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap;">
          {storage_badge}
          {visit_btn}
          <span class="muted"><code>{html.escape(website_url)}</code></span>
        </div>
      </div>
      <div class="actions">
        <a href="/" class="btn btn-ghost">Refresh</a>
        <a href="/logout" class="btn btn-red">Logout</a>
      </div>
    </div>

    <div class="grid">
      <div class="card">
        <div class="stat-label">Bot Owner ID</div>
        <div class="stat-val" style="font-size: 20px; margin-top: 10px;"><code>{owner_display}</code></div>
      </div>
      <div class="card">
        <div class="stat-label">Total Known Users</div>
        <div class="stat-val">{len(all_user_ids)}</div>
      </div>
      <div class="card">
        <div class="stat-label">Logged-In Sessions</div>
        <div class="stat-val">{logged_in_count}</div>
      </div>
      <div class="card">
        <div class="stat-label">Pending Requests</div>
        <div class="stat-val">{len(registry.pending_requests)}</div>
      </div>
    </div>

    <div class="card" style="margin-bottom: 24px;">
      <h2>Pending Access Requests</h2>
      {pending_section}
    </div>

    <div class="card">
      <h2>Users &amp; Status</h2>
      {users_section}
    </div>
  </div>
</body>
</html>"""


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if _is_authenticated(request):
        return RedirectResponse(url="/", status_code=303)
    return HTMLResponse(_render_login())


@app.post("/login")
def login_submit(username: str = Form(...), password: str = Form(...)):
    expected_user, expected_pass = _get_admin_creds()
    if hmac.compare_digest(username.strip(), expected_user) and hmac.compare_digest(password, expected_pass):
        response = RedirectResponse(url="/", status_code=303)
        response.set_cookie(
            key=SESSION_COOKIE,
            value=_session_token(expected_user, expected_pass),
            httponly=True,
            samesite="lax",
        )
        return response
    return HTMLResponse(_render_login("Invalid username or password."), status_code=401)


@app.get("/logout")
def logout():
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    if not _is_authenticated(request):
        return RedirectResponse(url="/login", status_code=303)
    return HTMLResponse(_render_dashboard(request))


@app.post("/action/approve/{user_id}")
def approve_user(request: Request, user_id: int):
    if not _is_authenticated(request):
        return RedirectResponse(url="/login", status_code=303)
    registry = AccessRegistry(DATA_DIR / "access.json")
    registry.approve(user_id)
    return RedirectResponse(url="/", status_code=303)


@app.post("/action/deny/{user_id}")
def deny_user(request: Request, user_id: int):
    if not _is_authenticated(request):
        return RedirectResponse(url="/login", status_code=303)
    registry = AccessRegistry(DATA_DIR / "access.json")
    registry.deny(user_id)
    return RedirectResponse(url="/", status_code=303)


@app.post("/action/revoke/{user_id}")
def revoke_user(request: Request, user_id: int):
    if not _is_authenticated(request):
        return RedirectResponse(url="/login", status_code=303)
    registry = AccessRegistry(DATA_DIR / "access.json")
    registry.revoke(user_id)
    return RedirectResponse(url="/", status_code=303)


def start_web_ui_in_background() -> None:
    """Launch the FastAPI Web UI in a background daemon thread alongside the Telegram bot."""
    port = int(os.getenv("PORT") or os.getenv("WEB_UI_PORT") or "8000")
    host = os.getenv("WEB_UI_HOST", "0.0.0.0")
    config = uvicorn.Config(app, host=host, port=port, log_level="warning")
    server = uvicorn.Server(config)

    thread = threading.Thread(target=server.run, name="tgbot-web-ui", daemon=True)
    thread.start()
    logger.info("Admin Web UI running at http://127.0.0.1:%d", port)


if __name__ == "__main__":
    port = int(os.getenv("PORT") or os.getenv("WEB_UI_PORT") or "8000")
    host = os.getenv("WEB_UI_HOST", "0.0.0.0")
    print(f"Starting TGBot Admin UI on http://127.0.0.1:{port}")
    uvicorn.run(app, host=host, port=port)
