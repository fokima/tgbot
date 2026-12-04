from __future__ import annotations

import asyncio
import html
import logging
import os
import random
import re
import shutil
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message as BotMessage,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    User,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telethon import TelegramClient, utils
from telethon.errors import (
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    InviteRequestSentError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
    UserAlreadyParticipantError,
)
from telethon.sessions import StringSession
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest
from telethon.tl.types import Channel, Chat

from broadcaster import (
    BroadcastResult,
    broadcast_serialized_payload,
    broadcast_to_groups,
    has_bot_media,
    serialize_bot_messages,
)
from storage import (
    AccessRegistry,
    GroupStore,
    ScheduledMessage,
    TargetGroup,
    compute_next_run_iso,
    get_mongo_db,
    list_all_user_stores,
    parse_daily_time_input,
    parse_interval_input,
)
from web_ui import _detect_website_url, start_web_ui_in_background

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR.parent / ".env")
load_dotenv(BASE_DIR / ".env", override=True)

DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR))).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
USERS_DIR = DATA_DIR / "users"
USERS_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("tgbot")

GROUPS_PER_PAGE = 8

# Optional fallback API credentials from environment (do NOT use public/leaked keys like 2040)
_DEFAULT_API_ID: int | None = int(os.getenv("TELEGRAM_API_ID", "0")) or None
_DEFAULT_API_HASH: str | None = os.getenv("TELEGRAM_API_HASH", "").strip() or None

_CLIENT_DEVICE_MODEL = os.getenv("TELETHON_DEVICE_MODEL", "MacBook Pro").strip() or "MacBook Pro"
_CLIENT_SYSTEM_VERSION = os.getenv("TELETHON_SYSTEM_VERSION", "macOS 14.5").strip() or "macOS 14.5"
_CLIENT_APP_VERSION = os.getenv("TELETHON_APP_VERSION", "10.14.1").strip() or "10.14.1"


def _parse_telethon_proxy() -> dict[str, Any] | None:
    """Parse TELETHON_PROXY env var (socks5://user:pass@host:port or http://...)."""
    raw = os.getenv("TELETHON_PROXY", "").strip()
    if not raw:
        return None
    from urllib.parse import urlparse

    parsed = urlparse(raw)
    if not parsed.hostname or not parsed.port:
        logger.warning("Ignoring invalid TELETHON_PROXY URL (missing host or port).")
        return None
    scheme = (parsed.scheme or "socks5").lower()
    if scheme not in ("socks5", "socks4", "http"):
        logger.warning("Unsupported TELETHON_PROXY scheme '%s'. Use socks5, socks4, or http.", scheme)
        return None
    proxy: dict[str, Any] = {
        "proxy_type": scheme,
        "addr": parsed.hostname,
        "port": parsed.port,
        "rdns": True,
    }
    if parsed.username:
        proxy["username"] = parsed.username
    if parsed.password:
        proxy["password"] = parsed.password
    return proxy


@dataclass
class WizardState:
    # idle | wait_api_id | wait_api_hash | wait_phone | wait_code | wait_2fa | wait_custom_delay | wait_manual_group
    step: str = "idle"
    temp_api_id: int | None = None
    phone: str = ""
    phone_code_hash: str = ""
    code_digits: str = ""


@dataclass
class UserSessionContext:
    user_id: int
    store: GroupStore
    user_client: TelegramClient | None = None
    state: WizardState = field(default_factory=WizardState)
    cached_dialogs: list[TargetGroup] = field(default_factory=list)
    drafts: dict[int, list[BotMessage]] = field(default_factory=dict)
    next_draft_id: int = 1
    pending_sched_payload: dict | None = None
    pending_sched_groups: list[TargetGroup] = field(default_factory=list)
    pending_sched_chat_id: int | None = None
    album_buffers: dict[str, list[BotMessage]] = field(default_factory=dict)
    album_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    broadcast_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active_cancel: asyncio.Event | None = None


@dataclass
class AppRuntime:
    registry: AccessRegistry
    sessions: dict[int, UserSessionContext] = field(default_factory=dict)
    scheduler_task: asyncio.Task[None] | None = None

    def get_user_ctx(self, user_id: int) -> UserSessionContext:
        ctx = self.sessions.get(user_id)
        if ctx is None:
            store = GroupStore(USERS_DIR / f"{user_id}.json")
            ctx = UserSessionContext(user_id=user_id, store=store)
            self.sessions[user_id] = ctx
        return ctx


def _load_bot_token() -> str:
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not bot_token or ":" not in bot_token or " " in bot_token:
        print(
            f"\n[!] Missing TELEGRAM_BOT_TOKEN in {BASE_DIR / '.env'}\n"
            "Create a bot via @BotFather -> /newbot and paste TELEGRAM_BOT_TOKEN in .env.\n",
            file=sys.stderr,
        )
        sys.exit(1)
    return bot_token


def _user_display(user: User | None) -> tuple[str, str | None]:
    if not user:
        return "Unknown", None
    full = " ".join(part for part in (user.first_name, user.last_name) if part).strip()
    return full or user.username or str(user.id), user.username


def _check_access(rt: AppRuntime, user_id: int | None) -> bool:
    if user_id is None:
        return False
    if rt.registry.claim_owner_if_unset(user_id):
        logger.info("Claimed Control Bot owner_id=%s", user_id)
        return True
    return rt.registry.is_allowed(user_id)


def _unauthorized_prompt(rt: AppRuntime, user_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    if rt.registry.is_pending(user_id):
        return (
            "⏳ <b>Access Request Pending</b>\n\n"
            "Your request has been sent to the owner. You will be notified here as soon as it is approved.",
            None,
        )
    return (
        "🔒 <b>Private Bot</b>\n\n"
        "You don't have access to this bot yet. Tap below to request access from the owner:",
        InlineKeyboardMarkup([[InlineKeyboardButton("🙋 Request Access", callback_data="req:ask")]]),
    )


async def _ensure_user_client(ctx: UserSessionContext) -> TelegramClient | None:
    """Connects or initializes this user's isolated Telethon client."""
    api_id = ctx.store.api_id or _DEFAULT_API_ID
    api_hash = ctx.store.api_hash or _DEFAULT_API_HASH
    if not api_id or not api_hash:
        return None

    if ctx.user_client is None:
        session = StringSession(ctx.store.string_session or "")
        proxy = _parse_telethon_proxy()
        ctx.user_client = TelegramClient(
            session,
            api_id,
            api_hash,
            device_model=_CLIENT_DEVICE_MODEL,
            system_version=_CLIENT_SYSTEM_VERSION,
            app_version=_CLIENT_APP_VERSION,
            lang_code="en",
            system_lang_code="en-US",
            proxy=proxy,
        )

    if not ctx.user_client.is_connected():
        await ctx.user_client.connect()
    return ctx.user_client


async def _is_user_logged_in(ctx: UserSessionContext) -> tuple[bool, str]:
    client = await _ensure_user_client(ctx)
    if client and await client.is_user_authorized():
        me = await client.get_me()
        name = html.escape(utils.get_display_name(me) or str(me.id))
        phone = f" (+{me.phone})" if getattr(me, "phone", None) else ""
        return True, f"{name}{phone}"
    return False, "Not logged in"


def _get_live_website_url() -> str:
    """Resolve live Website URL from cloud env vars, MongoDB app_config, or local fallback."""
    url = _detect_website_url()
    if "127.0.0.1" not in url and "localhost" not in url:
        return url
    db = get_mongo_db()
    if db is not None:
        doc = db["app_config"].find_one({"_id": "site"})
        if doc and doc.get("website_url"):
            return str(doc["website_url"])
    return url


def _website_button() -> InlineKeyboardButton:
    """Return a direct URL button in production, or a safe callback on localhost."""
    url = _get_live_website_url()
    if "127.0.0.1" in url or "localhost" in url:
        return InlineKeyboardButton("🌐 Visit Website", callback_data="adm:web")
    return InlineKeyboardButton("🌐 Visit Website", url=url)


async def _build_main_menu(rt: AppRuntime, ctx: UserSessionContext) -> tuple[str, InlineKeyboardMarkup]:
    logged_in, account_label = await _is_user_logged_in(ctx)
    running = "Running..." if ctx.broadcast_lock.locked() else "Idle"
    text = (
        "<b>Personal Telegram Broadcaster</b>\n\n"
        f"• <b>Sender Account:</b> {account_label}\n"
        f"• <b>Target Groups:</b> <code>{len(ctx.store.groups)}</code> selected\n"
        f"• <b>Anti-Ban Delay:</b> <code>{ctx.store.min_delay}s – {ctx.store.max_delay}s</code>\n"
        f"• <b>Status:</b> {running}\n\n"
    )

    is_owner = rt.registry.is_owner(ctx.user_id)
    pending_count = len(rt.registry.pending_requests)

    if not logged_in:
        text += "Tap <b>Login Personal Account</b> below to set up and sign in right inside Telegram."
        rows = [[InlineKeyboardButton("🔑 Login Personal Account", callback_data="login:start")]]
        if is_owner:
            badge = f" ({pending_count} pending)" if pending_count else ""
            rows.append([
                InlineKeyboardButton(f"👥 Manage Users{badge}", callback_data="adm:list"),
                _website_button(),
            ])
        return text, InlineKeyboardMarkup(rows)

    text += (
        "💡 <b>Tip:</b> Anytime you want to broadcast, simply <b>send or forward any message, "
        "photo, video, file, or album</b> directly into this chat!"
    )
    active_scheds = sum(1 for s in ctx.store.schedules if s.enabled)
    rows = [
        [
            InlineKeyboardButton("📢 New Broadcast", callback_data="bc:ask"),
            InlineKeyboardButton(f"⏰ Schedule ({active_scheds})", callback_data="sch:menu"),
        ],
        [
            InlineKeyboardButton(f"📋 Manage Groups ({len(ctx.store.groups)})", callback_data="grp:open"),
            InlineKeyboardButton(f"⏱ Delay ({ctx.store.min_delay}–{ctx.store.max_delay}s)", callback_data="dly:menu"),
        ],
        [
            InlineKeyboardButton("👤 Account", callback_data="acct:menu"),
        ],
    ]
    if is_owner:
        badge = f" ({pending_count} pending)" if pending_count else ""
        rows.append([
            InlineKeyboardButton(f"👥 Manage Users{badge}", callback_data="adm:list"),
            _website_button(),
        ])
    if ctx.broadcast_lock.locked():
        rows.insert(0, [InlineKeyboardButton("🛑 Stop Active Broadcast", callback_data="bc:stop")])
    return text, InlineKeyboardMarkup(rows)


def _build_admin_users_menu(rt: AppRuntime) -> tuple[str, InlineKeyboardMarkup]:
    pending = rt.registry.pending_requests
    allowed = rt.registry.allowed_users

    lines = ["<b>User Access Management</b>\n"]
    rows: list[list[InlineKeyboardButton]] = []

    if pending:
        lines.append(f"<b>Pending Requests ({len(pending)}):</b>")
        for uid_str, info in pending.items():
            name = html.escape(str(info.get("name", "User")))
            uname = f" (@{html.escape(info['username'])})" if info.get("username") else ""
            lines.append(f"• {name}{uname} — <code>{uid_str}</code>")
            rows.append(
                [
                    InlineKeyboardButton(f"✅ Approve {info.get('name', uid_str)[:14]}", callback_data=f"adm:ok:{uid_str}"),
                    InlineKeyboardButton("❌ Deny", callback_data=f"adm:no:{uid_str}"),
                ]
            )
        lines.append("")
    else:
        lines.append("• No pending requests.\n")

    if allowed:
        lines.append(f"<b>Approved Users ({len(allowed)}):</b>")
        for uid_str, info in allowed.items():
            name = html.escape(str(info.get("name", "User")))
            uname = f" (@{html.escape(info['username'])})" if info.get("username") else ""
            lines.append(f"• {name}{uname} — <code>{uid_str}</code>")
            rows.append(
                [InlineKeyboardButton(f"🚫 Revoke {info.get('name', uid_str)[:20]}", callback_data=f"adm:rev:{uid_str}")]
            )
    else:
        lines.append("• No approved users yet.")

    rows.append([_website_button()])
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data="adm:list"), InlineKeyboardButton("🏠 Main Menu", callback_data="menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _keypad_markup(digits: str) -> tuple[str, InlineKeyboardMarkup]:
    masked = " ".join(digits) if digits else "_ _ _ _ _"
    text = (
        "<b>Enter Telegram Login Code</b>\n\n"
        "Check your official <b>Telegram</b> chat for the 5-digit login code.\n"
        "⚠️ <b>Use the keypad below</b> (typing a raw code in chat makes Telegram expire it!).\n\n"
        f"Code: <b><code>[ {masked} ]</code></b>"
    )
    rows = [
        [
            InlineKeyboardButton("1", callback_data="login:d:1"),
            InlineKeyboardButton("2", callback_data="login:d:2"),
            InlineKeyboardButton("3", callback_data="login:d:3"),
        ],
        [
            InlineKeyboardButton("4", callback_data="login:d:4"),
            InlineKeyboardButton("5", callback_data="login:d:5"),
            InlineKeyboardButton("6", callback_data="login:d:6"),
        ],
        [
            InlineKeyboardButton("7", callback_data="login:d:7"),
            InlineKeyboardButton("8", callback_data="login:d:8"),
            InlineKeyboardButton("9", callback_data="login:d:9"),
        ],
        [
            InlineKeyboardButton("⌫ Back", callback_data="login:bk"),
            InlineKeyboardButton("0", callback_data="login:d:0"),
            InlineKeyboardButton("✅ Submit", callback_data="login:sub"),
        ],
        [
            InlineKeyboardButton("🔄 Resend Code", callback_data="login:resend"),
            InlineKeyboardButton("❌ Cancel", callback_data="menu"),
        ],
    ]
    return text, InlineKeyboardMarkup(rows)


async def _refresh_dialogs(ctx: UserSessionContext) -> None:
    client = await _ensure_user_client(ctx)
    if not client:
        return
    dialogs: list[TargetGroup] = []
    async for d in client.iter_dialogs():
        entity = d.entity
        if not isinstance(entity, (Chat, Channel)):
            continue
        if isinstance(entity, Channel) and entity.broadcast and not (entity.creator or entity.admin_rights):
            continue
        peer_id = utils.get_peer_id(entity)
        title = d.title or "Untitled"
        uname = getattr(entity, "username", None)
        dialogs.append(TargetGroup(id=peer_id, title=title, username=uname))
    ctx.cached_dialogs = dialogs


def _build_groups_page(ctx: UserSessionContext, page: int) -> tuple[str, InlineKeyboardMarkup]:
    all_groups = ctx.cached_dialogs
    total = len(all_groups)
    max_page = max(0, (total - 1) // GROUPS_PER_PAGE)
    page = max(0, min(page, max_page))

    start = page * GROUPS_PER_PAGE
    slice_groups = all_groups[start : start + GROUPS_PER_PAGE]

    text = (
        "<b>Select Broadcast Groups</b>\n"
        f"Selected: <b>{len(ctx.store.groups)}</b> | Available: <b>{total}</b>\n"
        "Tap any group below to toggle ✅ / ⬜:"
    )

    rows: list[list[InlineKeyboardButton]] = []
    for g in slice_groups:
        icon = "✅" if ctx.store.is_selected(g.id) else "⬜"
        short_title = g.title[:32] + ("…" if len(g.title) > 32 else "")
        rows.append([InlineKeyboardButton(f"{icon} {short_title}", callback_data=f"grp:tog:{page}:{g.id}")])

    if total > 0:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"grp:page:{page - 1}"))
        nav.append(InlineKeyboardButton(f"Page {page + 1}/{max_page + 1}", callback_data="noop"))
        if page < max_page:
            nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"grp:page:{page + 1}"))
        rows.append(nav)

    rows.append(
        [
            InlineKeyboardButton("🔄 Refresh Chats", callback_data="grp:open"),
            InlineKeyboardButton("➕ Add by ID/@name", callback_data="grp:addid"),
        ]
    )
    rows.append([InlineKeyboardButton("🔗 Join by Links", callback_data="grp:joinlinks")])
    rows.append(
        [
            InlineKeyboardButton("☑️ Select All", callback_data=f"grp:all:{page}"),
            InlineKeyboardButton("🗑 Clear All", callback_data="grp:clr"),
        ]
    )
    rows.append([InlineKeyboardButton("🏠 Main Menu", callback_data="menu")])
    return text, InlineKeyboardMarkup(rows)


def _parse_group_links(raw_text: str) -> list[tuple[str, str, str]]:
    """Parse bulk public/private Telegram links into (kind, target, original_token) tuples."""
    seen: set[str] = set()
    parsed: list[tuple[str, str, str]] = []
    for token in raw_text.split():
        cleaned = token.strip().rstrip(",;")
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)

        priv_match = re.match(r"^(?:https?://)?(?:t\.me|telegram\.me)/(?:\+|joinchat/)([A-Za-z0-9_-]+)$", cleaned)
        if priv_match:
            parsed.append(("private", priv_match.group(1), cleaned))
            continue

        pub_match = re.match(r"^(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{4,})(?:/.*)?$", cleaned)
        if pub_match:
            uname = pub_match.group(1)
            if uname.lower() not in {"joinchat", "s", "c"}:
                parsed.append(("public", uname, cleaned))
                continue

        if cleaned.startswith("@") and len(cleaned) > 4:
            parsed.append(("public", cleaned[1:], cleaned))

    return parsed


def _create_draft_card(ctx: UserSessionContext, messages: list[BotMessage]) -> tuple[str, InlineKeyboardMarkup]:
    draft_id = ctx.next_draft_id
    ctx.next_draft_id += 1
    if len(ctx.drafts) >= 20:
        ctx.drafts.pop(min(ctx.drafts), None)
    ctx.drafts[draft_id] = messages

    if len(messages) > 1:
        kind = f"Media Album ({len(messages)} items)"
    elif has_bot_media(messages[0]):
        kind = "Media + Caption" if (messages[0].caption or messages[0].text) else "Media Attachment"
    else:
        kind = "Text Message"

    preview_raw = next(((m.caption or m.text or "") for m in messages if (m.caption or m.text)), "")
    snippet = html.escape((preview_raw[:120] + "…") if len(preview_raw) > 120 else (preview_raw or "(No text caption)"))
    count = len(ctx.store.groups)

    text = (
        "<b>Ready to Broadcast?</b>\n\n"
        f"• <b>Type:</b> {kind}\n"
        f"• <b>Preview:</b> {snippet}\n"
        f"• <b>Target Groups:</b> <b>{count}</b> group(s)\n"
        f"• <b>Random Delay:</b> <code>{ctx.store.min_delay}s – {ctx.store.max_delay}s</code>"
    )
    rows: list[list[InlineKeyboardButton]] = []
    if count > 0:
        rows.append([
            InlineKeyboardButton(f"🚀 Send to {count} Group(s)", callback_data=f"bc:go:{draft_id}"),
            InlineKeyboardButton("⏰ Schedule This", callback_data=f"sch:draft:{draft_id}"),
        ])
    else:
        rows.append([
            InlineKeyboardButton("📋 Select Groups First", callback_data="grp:open"),
            InlineKeyboardButton("⏰ Schedule This", callback_data=f"sch:draft:{draft_id}"),
        ])
    rows.append([InlineKeyboardButton("❌ Discard", callback_data=f"bc:drop:{draft_id}")])
    return text, InlineKeyboardMarkup(rows)


def _format_tz_label(offset_minutes: int) -> str:
    sign = "+" if offset_minutes >= 0 else "-"
    abs_m = abs(offset_minutes)
    hh, mm = divmod(abs_m, 60)
    return f"UTC{sign}{hh:02d}:{mm:02d}"


def _format_next_run_local(next_run_iso: str, tz_offset_minutes: int) -> str:
    try:
        dt_utc = datetime.fromisoformat(next_run_iso)
        local_dt = dt_utc.astimezone(timezone(timedelta(minutes=tz_offset_minutes)))
        return local_dt.strftime("%d %b, %I:%M %p")
    except Exception:
        return next_run_iso[:16]


def _format_sched_timing(sched: ScheduledMessage) -> str:
    if sched.schedule_type == "daily":
        return f"Daily at {sched.daily_time} ({_format_tz_label(sched.tz_offset_minutes)})"
    mins = sched.interval_minutes
    if mins % 60 == 0:
        hrs = mins // 60
        return f"Every {hrs} hour{'s' if hrs > 1 else ''}"
    return f"Every {mins} min"


def _build_schedule_hub(ctx: UserSessionContext) -> tuple[str, InlineKeyboardMarkup]:
    scheds = ctx.store.schedules
    tz_str = _format_tz_label(ctx.store.tz_offset_minutes)
    lines = [
        "<b>⏰ Scheduled Messages</b>\n",
        f"• <b>Timezone:</b> <code>{tz_str}</code>",
        f"• <b>Total Schedules:</b> <code>{len(scheds)}</code>\n",
    ]
    rows: list[list[InlineKeyboardButton]] = []
    if not scheds:
        lines.append("No scheduled messages yet. Tap <b>➕ New Schedule</b> to create one!")
    else:
        for s in scheds:
            icon = "🟢" if s.enabled else "⏸"
            raw_prev = str(s.payload.get("text") or "").strip()
            snippet = (raw_prev[:24] + "…") if len(raw_prev) > 24 else (raw_prev or "Media")
            timing = _format_sched_timing(s)
            nxt = _format_next_run_local(s.next_run_at, s.tz_offset_minutes)
            lines.append(
                f"{icon} <b>{html.escape(snippet)}</b> — {len(s.groups)} group(s)\n"
                f"   <i>{timing}</i> | Next: <code>{nxt}</code>"
            )
            rows.append(
                [InlineKeyboardButton(f"{icon} {snippet} ({timing})", callback_data=f"sch:view:{s.id}")]
            )

    rows.append([
        InlineKeyboardButton("➕ New Schedule", callback_data="sch:new"),
        InlineKeyboardButton(f"🌍 Timezone ({tz_str})", callback_data="sch:tz"),
    ])
    rows.append([InlineKeyboardButton("🏠 Main Menu", callback_data="menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _build_sched_groups_page(ctx: UserSessionContext, page: int) -> tuple[str, InlineKeyboardMarkup]:
    all_groups = ctx.cached_dialogs
    total = len(all_groups)
    max_page = max(0, (total - 1) // GROUPS_PER_PAGE)
    page = max(0, min(page, max_page))

    start = page * GROUPS_PER_PAGE
    slice_groups = all_groups[start : start + GROUPS_PER_PAGE]
    selected_ids = {g.id for g in ctx.pending_sched_groups}

    text = (
        "<b>Schedule — Step 1/2: Select Target Group(s)</b>\n"
        f"Selected for this schedule: <b>{len(selected_ids)}</b> group(s)\n"
        "Tap to pick a single group or multiple groups:"
    )
    rows: list[list[InlineKeyboardButton]] = []
    for g in slice_groups:
        icon = "✅" if g.id in selected_ids else "⬜"
        short_title = g.title[:32] + ("…" if len(g.title) > 32 else "")
        rows.append([InlineKeyboardButton(f"{icon} {short_title}", callback_data=f"sch:gtog:{page}:{g.id}")])

    if total > 0:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"sch:gpage:{page - 1}"))
        nav.append(InlineKeyboardButton(f"Page {page + 1}/{max_page + 1}", callback_data="noop"))
        if page < max_page:
            nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"sch:gpage:{page + 1}"))
        rows.append(nav)

    rows.append([
        InlineKeyboardButton("✅ Select All", callback_data=f"sch:gall:{page}"),
        InlineKeyboardButton("🗑 Clear", callback_data=f"sch:gclr:{page}"),
    ])
    if selected_ids:
        rows.append([InlineKeyboardButton(f"➡️ Next: Choose Timing ({len(selected_ids)})", callback_data="sch:tmenu")])
    rows.append([InlineKeyboardButton("❌ Cancel", callback_data="sch:menu")])
    return text, InlineKeyboardMarkup(rows)


def _build_sched_timing_menu(ctx: UserSessionContext) -> tuple[str, InlineKeyboardMarkup]:
    tz_str = _format_tz_label(ctx.store.tz_offset_minutes)
    text = (
        "<b>Schedule — Step 2/2: Choose Timing</b>\n\n"
        f"• <b>Target Groups:</b> <b>{len(ctx.pending_sched_groups)}</b> group(s)\n"
        f"• <b>Timezone:</b> <code>{tz_str}</code>\n\n"
        "Pick an interval or daily time, or enter your own custom timing:"
    )
    rows = [
        [
            InlineKeyboardButton("⏱ Every 30m", callback_data="sch:seti:30"),
            InlineKeyboardButton("⏱ Every 1h", callback_data="sch:seti:60"),
            InlineKeyboardButton("⏱ Every 2h", callback_data="sch:seti:120"),
        ],
        [
            InlineKeyboardButton("⏱ Every 6h", callback_data="sch:seti:360"),
            InlineKeyboardButton("⏱ Every 12h", callback_data="sch:seti:720"),
            InlineKeyboardButton("⏱ Every 24h", callback_data="sch:seti:1440"),
        ],
        [
            InlineKeyboardButton("🌅 Daily 09:00", callback_data="sch:setd:09:00"),
            InlineKeyboardButton("🌙 Daily 21:00", callback_data="sch:setd:21:00"),
        ],
        [
            InlineKeyboardButton("✏️ Custom Interval", callback_data="sch:cint"),
            InlineKeyboardButton("🕐 Custom Daily Time", callback_data="sch:cdly"),
        ],
        [
            InlineKeyboardButton("⬅️ Back to Groups", callback_data="sch:gpage:0"),
            InlineKeyboardButton("❌ Cancel", callback_data="sch:menu"),
        ],
    ]
    return text, InlineKeyboardMarkup(rows)


def _build_sched_detail(sched: ScheduledMessage) -> tuple[str, InlineKeyboardMarkup]:
    status = "🟢 Active" if sched.enabled else "⏸ Paused"
    raw_prev = str(sched.payload.get("text") or "").strip()
    snippet = html.escape((raw_prev[:140] + "…") if len(raw_prev) > 140 else (raw_prev or "(Media / Attachment)"))
    grp_names = ", ".join(html.escape(g.title) for g in sched.groups[:8])
    if len(sched.groups) > 8:
        grp_names += f" (+{len(sched.groups) - 8} more)"
    nxt = _format_next_run_local(sched.next_run_at, sched.tz_offset_minutes)

    text = (
        f"<b>Schedule Details</b> (<code>{sched.id}</code>)\n\n"
        f"• <b>Status:</b> {status}\n"
        f"• <b>Timing:</b> {_format_sched_timing(sched)}\n"
        f"• <b>Next Run:</b> <code>{nxt}</code>\n"
        f"• <b>Total Runs:</b> <code>{sched.run_count}</code>\n"
        f"• <b>Groups ({len(sched.groups)}):</b> {grp_names}\n"
        f"• <b>Message:</b> {snippet}"
    )
    toggle_label = "⏸ Pause" if sched.enabled else "▶️ Resume"
    rows = [
        [
            InlineKeyboardButton(toggle_label, callback_data=f"sch:tog:{sched.id}"),
            InlineKeyboardButton("🚀 Run Now", callback_data=f"sch:run:{sched.id}"),
        ],
        [
            InlineKeyboardButton("🗑 Delete", callback_data=f"sch:del:{sched.id}"),
            InlineKeyboardButton("⬅️ Back", callback_data="sch:menu"),
        ],
    ]
    return text, InlineKeyboardMarkup(rows)


def _build_tz_menu(ctx: UserSessionContext) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "<b>Select Your Timezone</b>\n\n"
        f"Current: <code>{_format_tz_label(ctx.store.tz_offset_minutes)}</code>\n"
        "Used for Daily scheduled times:"
    )
    rows = [
        [
            InlineKeyboardButton("🇮🇳 IST (+05:30)", callback_data="sch:tzset:330"),
            InlineKeyboardButton("🌐 UTC (+00:00)", callback_data="sch:tzset:0"),
        ],
        [
            InlineKeyboardButton("🇦🇪 GST (+04:00)", callback_data="sch:tzset:240"),
            InlineKeyboardButton("🇬🇧 BST (+01:00)", callback_data="sch:tzset:60"),
        ],
        [
            InlineKeyboardButton("🇺🇸 EST (-05:00)", callback_data="sch:tzset:-300"),
            InlineKeyboardButton("🇺🇸 PST (-08:00)", callback_data="sch:tzset:-480"),
        ],
        [
            InlineKeyboardButton("✏️ Custom Offset", callback_data="sch:tzcust"),
            InlineKeyboardButton("⬅️ Back", callback_data="sch:menu"),
        ],
    ]
    return text, InlineKeyboardMarkup(rows)


def _format_summary(res: BroadcastResult) -> str:
    status = "Cancelled" if res.cancelled else "Complete"
    lines = [
        f"<b>Broadcast {status}</b>",
        f"• Sent from your ID: <b>{len(res.succeeded)} / {res.total}</b>",
    ]
    if res.failed:
        lines.append(f"• Failed: <b>{len(res.failed)}</b>")
        for grp, reason in res.failed[:15]:
            lines.append(f"  - <b>{html.escape(grp.title)}</b> (<code>{grp.id}</code>): {html.escape(reason)}")
        if len(res.failed) > 15:
            lines.append(f"  - ...and {len(res.failed) - 15} more")
    return "\n".join(lines)


async def _safe_edit(query_msg: BotMessage, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    try:
        await query_msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            raise


def _prompt_phone_step(ctx: UserSessionContext) -> tuple[str, InlineKeyboardMarkup]:
    ctx.state = WizardState(step="wait_phone")
    text = (
        "<b>Phone Number</b>\n\n"
        f"Using saved App API ID <code>{ctx.store.api_id}</code>.\n"
        "Send your Telegram phone number with country code (e.g. <code>+919876543210</code>):"
    )
    rows = [
        [InlineKeyboardButton("⚙️ Change API ID / Hash", callback_data="login:api")],
        [InlineKeyboardButton("❌ Cancel", callback_data="menu")],
    ]
    return text, InlineKeyboardMarkup(rows)


def _safety_guide_prompt() -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "🛡️ <b>How to Use This Bot Safely</b>\n\n"
        "Please read these simple rules before using the bot to keep your Telegram account safe:\n\n"
        "1️⃣ <b>Use your own API ID &amp; API Hash</b>\n"
        "Get your own free keys from <a href='https://my.telegram.org'>my.telegram.org</a>. Never share them with anyone.\n\n"
        "2️⃣ <b>Never type your login code in chat</b>\n"
        "Always tap the on-screen keypad buttons to enter your OTP. Typing the code as a message can get your account banned.\n\n"
        "3️⃣ <b>Use an older, real Telegram account</b>\n"
        "Avoid brand-new accounts or virtual/VoIP numbers — Telegram bans them very quickly.\n\n"
        "4️⃣ <b>Wait after logging in</b>\n"
        "After a fresh login, wait a little while before sending your first broadcast.\n\n"
        "5️⃣ <b>Keep safe delays &amp; don't spam</b>\n"
        "Use a healthy delay between messages and only send to groups where you are allowed to post.\n\n"
        "Tap <b>✅ I Agree</b> below to continue."
    )
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("✅ I Agree", callback_data="safety:agree")]])
    return text, markup


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt: AppRuntime = context.application.bot_data["rt"]
    user_id = update.effective_user.id if update.effective_user else None
    if user_id is None or not update.message:
        return

    if not _check_access(rt, user_id):
        text, markup = _unauthorized_prompt(rt, user_id)
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    ctx = rt.get_user_ctx(user_id)
    ctx.state = WizardState()
    if not ctx.store.safety_accepted:
        text, markup = _safety_guide_prompt()
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)
        return

    text, markup = await _build_main_menu(rt, ctx)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.message:
        return
    rt: AppRuntime = context.application.bot_data["rt"]
    user = query.from_user
    user_id = user.id if user else None
    if user_id is None:
        return

    data = query.data or ""
    msg = query.message

    # --- ACCESS REQUEST FROM UNAUTHORIZED USER ---
    if data == "req:ask":
        if _check_access(rt, user_id):
            ctx = rt.get_user_ctx(user_id)
            text, markup = await _build_main_menu(rt, ctx)
            await query.answer("You already have access!")
            await _safe_edit(msg, text, markup)
            return

        name, username = _user_display(user)
        added = rt.registry.request_access(user_id, name, username)
        await query.answer("Request sent!" if added else "Request already pending.", show_alert=True)
        await _safe_edit(
            msg,
            "⏳ <b>Access Request Sent</b>\n\n"
            "The owner has received your request. You will be notified here once approved.",
        )

        if added and rt.registry.owner_id:
            uname_str = f" (@{html.escape(username)})" if username else ""
            owner_text = (
                "🔔 <b>New Access Request</b>\n\n"
                f"• <b>Name:</b> {html.escape(name)}{uname_str}\n"
                f"• <b>User ID:</b> <code>{user_id}</code>"
            )
            owner_markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("✅ Approve", callback_data=f"adm:ok:{user_id}"),
                        InlineKeyboardButton("❌ Deny", callback_data=f"adm:no:{user_id}"),
                    ]
                ]
            )
            try:
                await context.bot.send_message(
                    chat_id=rt.registry.owner_id,
                    text=owner_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=owner_markup,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not notify owner_id=%s: %s", rt.registry.owner_id, exc)
        return

    if not _check_access(rt, user_id):
        await query.answer("Access required. Tap Request Access first.", show_alert=True)
        return

    # --- OWNER ADMIN APPROVAL ACTIONS ---
    if data.startswith("adm:"):
        if not rt.registry.is_owner(user_id):
            await query.answer("Owner only.", show_alert=True)
            return

        if data == "adm:list":
            await query.answer()
            text, markup = _build_admin_users_menu(rt)
            await _safe_edit(msg, text, markup)
            return

        if data == "adm:web":
            await query.answer()
            url = _get_live_website_url()
            await msg.reply_text(
                f"🌐 <b>Admin Web UI</b>\n\n"
                f"Open in your browser: <code>{html.escape(url)}</code>\n"
                f"<i>(Once deployed to production, this button will open the live HTTPS URL directly.)</i>",
                parse_mode=ParseMode.HTML,
            )
            return

        parts = data.split(":")
        action, target_uid = parts[1], int(parts[2])

        if action == "ok":
            info = rt.registry.approve(target_uid)
            name = html.escape(str(info.get("name", target_uid)))
            await query.answer(f"Approved {name}!")
            if msg.text and "New Access Request" in msg.text:
                await _safe_edit(msg, f"✅ <b>Approved:</b> {name} (<code>{target_uid}</code>)")
            else:
                text, markup = _build_admin_users_menu(rt)
                await _safe_edit(msg, text, markup)
            try:
                await context.bot.send_message(
                    chat_id=target_uid,
                    text="🎉 <b>Access Approved!</b>\n\nTap below or send /start to begin:",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Open Menu", callback_data="menu")]]),
                )
            except Exception:  # noqa: BLE001
                pass
            return

        if action == "no":
            info = rt.registry.deny(target_uid) or {"name": str(target_uid)}
            name = html.escape(str(info.get("name", target_uid)))
            await query.answer(f"Denied {name}.")
            if msg.text and "New Access Request" in msg.text:
                await _safe_edit(msg, f"❌ <b>Denied:</b> {name} (<code>{target_uid}</code>)")
            else:
                text, markup = _build_admin_users_menu(rt)
                await _safe_edit(msg, text, markup)
            try:
                await context.bot.send_message(
                    chat_id=target_uid,
                    text="❌ Your access request was declined by the owner.",
                )
            except Exception:  # noqa: BLE001
                pass
            return

        if action == "rev":
            info = rt.registry.revoke(target_uid)
            # Disconnect their active Telethon client if loaded
            target_ctx = rt.sessions.get(target_uid)
            if target_ctx and target_ctx.user_client:
                try:
                    await target_ctx.user_client.disconnect()
                except Exception:  # noqa: BLE001
                    pass
                target_ctx.user_client = None
            name = html.escape(str((info or {}).get("name", target_uid)))
            await query.answer(f"Revoked {name}.")
            text, markup = _build_admin_users_menu(rt)
            await _safe_edit(msg, text, markup)
            return

    ctx = rt.get_user_ctx(user_id)

    if data == "noop":
        await query.answer()
        return

    if data == "menu":
        ctx.state = WizardState()
        text, markup = await _build_main_menu(rt, ctx)
        await query.answer()
        await _safe_edit(msg, text, markup)
        return

    # --- SAFETY AGREEMENT ---
    if data == "safety:agree":
        ctx.store.set_safety_accepted(True)
        await query.answer("Thank you! You can proceed now.")
        text, markup = await _build_main_menu(rt, ctx)
        await _safe_edit(msg, text, markup)
        return

    # --- PERSONAL LOGIN WIZARD ---
    if data == "login:start":
        await query.answer()
        if not ctx.store.safety_accepted:
            text, markup = _safety_guide_prompt()
            await _safe_edit(msg, text, markup)
            return
        if not ctx.store.has_api_credentials():
            ctx.state = WizardState(step="wait_api_id")
            await _safe_edit(
                msg,
                "<b>Step 1/3: Your Telegram App API ID</b>\n\n"
                "To keep your account safe, each user must use their own API credentials from "
                "<a href='https://my.telegram.org'>my.telegram.org</a>.\n\n"
                "Send your numeric <b>App api_id</b> (e.g. <code>12345678</code>):",
                InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="menu")]]),
            )
            return
        ctx.state = WizardState(step="wait_phone")
        kb = ReplyKeyboardMarkup(
            [
                [KeyboardButton("📱 Share My Phone Number", request_contact=True)],
                [KeyboardButton("❌ Cancel")],
            ],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        await context.bot.send_message(
            chat_id=msg.chat_id,
            text=(
                "<b>Personal Account Login</b>\n\n"
                f"Using your saved App API ID <code>{ctx.store.api_id}</code>.\n"
                "Tap <b>📱 Share My Phone Number</b> below (or type your number with country code, e.g. <code>+919876543210</code>):"
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    if data == "login:api":
        ctx.state = WizardState(step="wait_api_id")
        await query.answer()
        await _safe_edit(
            msg,
            "<b>Update Telegram App API ID</b>\n\nSend your numeric <b>App api_id</b> (e.g. <code>12345678</code>):",
            InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="menu")]]),
        )
        return

    if data.startswith("login:d:") and ctx.state.step == "wait_code":
        digit = data.split(":")[2]
        if len(ctx.state.code_digits) < 8:
            ctx.state.code_digits += digit
        await query.answer()
        text, markup = _keypad_markup(ctx.state.code_digits)
        await _safe_edit(msg, text, markup)
        return

    if data == "login:bk" and ctx.state.step == "wait_code":
        ctx.state.code_digits = ctx.state.code_digits[:-1]
        await query.answer()
        text, markup = _keypad_markup(ctx.state.code_digits)
        await _safe_edit(msg, text, markup)
        return

    if data == "login:resend" and ctx.state.step == "wait_code":
        client = await _ensure_user_client(ctx)
        if not client:
            await query.answer("Missing API credentials.", show_alert=True)
            return
        try:
            sent = await client.send_code_request(ctx.state.phone)
            ctx.state.phone_code_hash = sent.phone_code_hash
            ctx.state.code_digits = ""
            text, markup = _keypad_markup("")
            await _safe_edit(msg, text, markup)
            await query.answer("Fresh login code sent!", show_alert=True)
        except Exception as exc:  # noqa: BLE001
            await query.answer(f"Error: {exc}", show_alert=True)
        return

    if data == "login:sub" and ctx.state.step == "wait_code":
        if len(ctx.state.code_digits) < 4:
            await query.answer("Tap all digits of your login code first.", show_alert=True)
            return
        client = await _ensure_user_client(ctx)
        if not client:
            await query.answer("Client not initialized.", show_alert=True)
            return
        try:
            await client.sign_in(
                phone=ctx.state.phone,
                code=ctx.state.code_digits,
                phone_code_hash=ctx.state.phone_code_hash,
            )
            ctx.store.set_string_session(StringSession.save(client.session))
            me = await client.get_me()
            ctx.state = WizardState()
            await query.answer(f"Signed in as {utils.get_display_name(me)}!", show_alert=True)
            text, markup = await _build_main_menu(rt, ctx)
            await _safe_edit(msg, text, markup)
        except SessionPasswordNeededError:
            ctx.state.step = "wait_2fa"
            await query.answer()
            await _safe_edit(
                msg,
                "<b>Two-Step Verification (2FA)</b>\n\n"
                "Send your Telegram 2FA password now.\n"
                "<i>(Your message will be auto-deleted immediately!)</i>",
                InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="menu")]]),
            )
        except PhoneCodeInvalidError:
            ctx.state.code_digits = ""
            text, markup = _keypad_markup("")
            await _safe_edit(msg, text, markup)
            await query.answer("Invalid code — keypad cleared, try again.", show_alert=True)
        except PhoneCodeExpiredError:
            ctx.state.code_digits = ""
            await query.answer("Code expired! Tap 'Resend Code' for a new one.", show_alert=True)
        except Exception as exc:  # noqa: BLE001
            await query.answer(f"Sign-in failed: {exc}", show_alert=True)
        return

    # --- ACCOUNT MENU ---
    if data == "acct:menu":
        logged_in, label = await _is_user_logged_in(ctx)
        await query.answer()
        rows: list[list[InlineKeyboardButton]] = []
        if logged_in:
            rows.append([InlineKeyboardButton("🚪 Logout Personal Account", callback_data="acct:logout")])
        else:
            rows.append([InlineKeyboardButton("🔑 Login Personal Account", callback_data="login:start")])
        rows.append([InlineKeyboardButton("⚙️ Change API ID / Hash", callback_data="login:api")])
        rows.append([InlineKeyboardButton("🏠 Main Menu", callback_data="menu")])
        api_info = f"<code>{ctx.store.api_id}</code>" if ctx.store.api_id else "Not set"
        await _safe_edit(
            msg,
            f"<b>Account Settings</b>\n\n"
            f"• <b>Sender Account:</b> {label}\n"
            f"• <b>Saved API ID:</b> {api_info}",
            InlineKeyboardMarkup(rows),
        )
        return

    if data == "acct:logout":
        if ctx.user_client:
            try:
                await ctx.user_client.log_out()
            except Exception:  # noqa: BLE001
                pass
            ctx.user_client = None
        ctx.store.set_string_session(None)
        await query.answer("Logged out personal account.", show_alert=True)
        text, markup = await _build_main_menu(rt, ctx)
        await _safe_edit(msg, text, markup)
        return

    # --- GROUP PICKER ---
    if data == "grp:open":
        logged_in, _ = await _is_user_logged_in(ctx)
        if not logged_in:
            await query.answer("Log in your personal account first!", show_alert=True)
            return
        await query.answer("Loading your groups...")
        await _refresh_dialogs(ctx)
        text, markup = _build_groups_page(ctx, 0)
        await _safe_edit(msg, text, markup)
        return

    if data.startswith("grp:page:"):
        page = int(data.split(":")[2])
        await query.answer()
        text, markup = _build_groups_page(ctx, page)
        await _safe_edit(msg, text, markup)
        return

    if data.startswith("grp:tog:"):
        _, _, raw_page, raw_id = data.split(":")
        page, gid = int(raw_page), int(raw_id)
        found = next((g for g in ctx.cached_dialogs if g.id == gid), None)
        if found is None:
            found = next((g for g in ctx.store.groups if g.id == gid), TargetGroup(id=gid, title=str(gid)))
        now_selected = ctx.store.toggle(found)
        await query.answer("Added ✅" if now_selected else "Removed")
        text, markup = _build_groups_page(ctx, page)
        await _safe_edit(msg, text, markup)
        return

    if data.startswith("grp:all:"):
        page = int(data.split(":")[2])
        if not ctx.cached_dialogs:
            await _refresh_dialogs(ctx)
        added = ctx.store.select_many(ctx.cached_dialogs)
        await query.answer(f"Selected all {len(ctx.store.groups)} group(s) ✅ (+{added} new)", show_alert=True)
        text, markup = _build_groups_page(ctx, page)
        await _safe_edit(msg, text, markup)
        return

    if data == "grp:clr":
        removed = ctx.store.clear()
        await query.answer(f"Cleared {removed} group(s).", show_alert=True)
        text, markup = _build_groups_page(ctx, 0)
        await _safe_edit(msg, text, markup)
        return

    if data == "grp:addid":
        ctx.state = WizardState(step="wait_manual_group")
        await query.answer()
        await _safe_edit(
            msg,
            "<b>Add Group by ID or @username</b>\n\n"
            "Send one or more group <code>@usernames</code> or numeric IDs separated by spaces:",
            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Groups", callback_data="grp:open")]]),
        )
        return

    if data == "grp:joinlinks":
        logged_in, _ = await _is_user_logged_in(ctx)
        if not logged_in:
            await query.answer("Log in your personal account first!", show_alert=True)
            return
        ctx.state = WizardState(step="wait_join_links")
        await query.answer()
        await _safe_edit(
            msg,
            "<b>Join Multiple Groups by Links</b>\n\n"
            "Send one or more Public or Private group links (separated by new lines or spaces):\n\n"
            "• <code>https://t.me/public_group</code>\n"
            "• <code>@public_group</code>\n"
            "• <code>https://t.me/+PrivateInviteHash</code>\n"
            "• <code>https://t.me/joinchat/InviteHash</code>\n\n"
            "<i>Joined groups will also be added to your broadcast target list automatically.</i>",
            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Groups", callback_data="grp:open")]]),
        )
        return

    # --- DELAY SETTINGS ---
    if data == "dly:menu":
        await query.answer()
        text = (
            "<b>Anti-Ban Random Delay</b>\n\n"
            f"Current range: <b><code>{ctx.store.min_delay}s – {ctx.store.max_delay}s</code></b> between groups.\n"
            "Pick a preset or custom range:"
        )
        rows = [
            [
                InlineKeyboardButton("⚡ Fast (2–4s)", callback_data="dly:set:2:4"),
                InlineKeyboardButton("🛡 Recommended (3–7s)", callback_data="dly:set:3:7"),
            ],
            [
                InlineKeyboardButton("🐢 Safe (6–12s)", callback_data="dly:set:6:12"),
                InlineKeyboardButton("🧊 Ultra Safe (10–20s)", callback_data="dly:set:10:20"),
            ],
            [
                InlineKeyboardButton("✏️ Custom Delay", callback_data="dly:cust"),
                InlineKeyboardButton("🏠 Main Menu", callback_data="menu"),
            ],
        ]
        await _safe_edit(msg, text, InlineKeyboardMarkup(rows))
        return

    if data.startswith("dly:set:"):
        _, _, s_min, s_max = data.split(":")
        ctx.store.set_delay(float(s_min), float(s_max))
        await query.answer(f"Delay set to {ctx.store.min_delay}s – {ctx.store.max_delay}s!")
        text, markup = await _build_main_menu(rt, ctx)
        await _safe_edit(msg, text, markup)
        return

    if data == "dly:cust":
        ctx.state = WizardState(step="wait_custom_delay")
        await query.answer()
        await _safe_edit(
            msg,
            "<b>Custom Delay Range</b>\n\nSend min and max seconds separated by a space (e.g. <code>4 9</code>):",
            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="dly:menu")]]),
        )
        return

    # --- SCHEDULE MESSAGE ACTIONS ---
    if data == "sch:menu":
        ctx.state = WizardState()
        ctx.pending_sched_payload = None
        await query.answer()
        text, markup = _build_schedule_hub(ctx)
        await _safe_edit(msg, text, markup)
        return

    if data == "sch:new":
        logged_in, _ = await _is_user_logged_in(ctx)
        if not logged_in:
            await query.answer("Log in your personal account first!", show_alert=True)
            return
        ctx.state = WizardState(step="wait_sched_msg")
        await query.answer()
        await _safe_edit(
            msg,
            "<b>New Scheduled Message</b>\n\n"
            "Send or forward the message you want to schedule (text, formatting, photo, video, PDF, or album):",
            InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="sch:menu")]]),
        )
        return

    if data.startswith("sch:draft:"):
        logged_in, _ = await _is_user_logged_in(ctx)
        if not logged_in:
            await query.answer("Log in your personal account first!", show_alert=True)
            return
        draft_id = int(data.split(":")[2])
        messages = ctx.drafts.pop(draft_id, None)
        if not messages:
            await query.answer("Draft expired — send the message again.", show_alert=True)
            return
        ctx.pending_sched_payload = serialize_bot_messages(messages)
        ctx.pending_sched_groups = list(ctx.store.groups)
        ctx.pending_sched_chat_id = msg.chat_id
        await query.answer("Loading groups...")
        await _refresh_dialogs(ctx)
        text, markup = _build_sched_groups_page(ctx, 0)
        await _safe_edit(msg, text, markup)
        return

    if data.startswith("sch:gpage:"):
        page = int(data.split(":")[2])
        await query.answer()
        text, markup = _build_sched_groups_page(ctx, page)
        await _safe_edit(msg, text, markup)
        return

    if data.startswith("sch:gtog:"):
        _, _, raw_page, raw_id = data.split(":")
        page, gid = int(raw_page), int(raw_id)
        existing_idx = next((i for i, g in enumerate(ctx.pending_sched_groups) if g.id == gid), None)
        if existing_idx is not None:
            ctx.pending_sched_groups.pop(existing_idx)
            await query.answer("Removed")
        else:
            found = next((g for g in ctx.cached_dialogs if g.id == gid), TargetGroup(id=gid, title=str(gid)))
            ctx.pending_sched_groups.append(found)
            await query.answer("Added ✅")
        text, markup = _build_sched_groups_page(ctx, page)
        await _safe_edit(msg, text, markup)
        return

    if data.startswith("sch:gall:"):
        page = int(data.split(":")[2])
        ctx.pending_sched_groups = list(ctx.cached_dialogs)
        await query.answer(f"Selected all {len(ctx.pending_sched_groups)} group(s)!")
        text, markup = _build_sched_groups_page(ctx, page)
        await _safe_edit(msg, text, markup)
        return

    if data.startswith("sch:gclr:"):
        page = int(data.split(":")[2])
        ctx.pending_sched_groups = []
        await query.answer("Cleared selection.")
        text, markup = _build_sched_groups_page(ctx, page)
        await _safe_edit(msg, text, markup)
        return

    if data == "sch:tmenu":
        if not ctx.pending_sched_groups:
            await query.answer("Select at least one group first!", show_alert=True)
            return
        await query.answer()
        text, markup = _build_sched_timing_menu(ctx)
        await _safe_edit(msg, text, markup)
        return

    if data.startswith("sch:seti:") or data.startswith("sch:setd:"):
        if not ctx.pending_sched_payload or not ctx.pending_sched_groups:
            await query.answer("Schedule draft expired — start again.", show_alert=True)
            return
        if data.startswith("sch:seti:"):
            mins = int(data.split(":")[2])
            sched_type = "interval"
            daily_t = "09:00"
        else:
            daily_t = data.split(":", 2)[2]
            mins = 60
            sched_type = "daily"

        nxt = compute_next_run_iso(
            sched_type,
            interval_minutes=mins,
            daily_time=daily_t,
            tz_offset_minutes=ctx.store.tz_offset_minutes,
        )
        sched = ScheduledMessage(
            id=uuid.uuid4().hex[:6],
            owner_chat_id=ctx.pending_sched_chat_id or msg.chat_id,
            schedule_type=sched_type,
            groups=list(ctx.pending_sched_groups),
            payload=dict(ctx.pending_sched_payload),
            next_run_at=nxt,
            interval_minutes=mins,
            daily_time=daily_t,
            tz_offset_minutes=ctx.store.tz_offset_minutes,
        )
        ctx.store.add_schedule(sched)
        ctx.pending_sched_payload = None
        ctx.pending_sched_groups = []
        ctx.state = WizardState()
        await query.answer("Schedule saved!")
        text, markup = _build_sched_detail(sched)
        await _safe_edit(msg, f"✅ <b>Schedule Created!</b>\n\n{text}", markup)
        return

    if data == "sch:cint":
        ctx.state = WizardState(step="wait_sched_interval")
        await query.answer()
        await _safe_edit(
            msg,
            "<b>Custom Interval</b>\n\n"
            "Send how often to repeat (examples: <code>30m</code>, <code>2h</code>, <code>45</code>, <code>1.5h</code>):",
            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="sch:tmenu")]]),
        )
        return

    if data == "sch:cdly":
        ctx.state = WizardState(step="wait_sched_daily")
        await query.answer()
        await _safe_edit(
            msg,
            f"<b>Custom Daily Time</b> (<code>{_format_tz_label(ctx.store.tz_offset_minutes)}</code>)\n\n"
            "Send the daily time (examples: <code>09:30</code>, <code>18:45</code>, <code>2:30 PM</code>):",
            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="sch:tmenu")]]),
        )
        return

    if data.startswith("sch:view:"):
        sid = data.split(":")[2]
        sched = ctx.store.get_schedule(sid)
        if not sched:
            await query.answer("Schedule not found.", show_alert=True)
            return
        await query.answer()
        text, markup = _build_sched_detail(sched)
        await _safe_edit(msg, text, markup)
        return

    if data.startswith("sch:tog:"):
        sid = data.split(":")[2]
        sched = ctx.store.toggle_schedule(sid)
        if not sched:
            await query.answer("Schedule not found.", show_alert=True)
            return
        await query.answer("Resumed ▶️" if sched.enabled else "Paused ⏸")
        text, markup = _build_sched_detail(sched)
        await _safe_edit(msg, text, markup)
        return

    if data.startswith("sch:del:"):
        sid = data.split(":")[2]
        ctx.store.delete_schedule(sid)
        await query.answer("Schedule deleted.")
        text, markup = _build_schedule_hub(ctx)
        await _safe_edit(msg, text, markup)
        return

    if data.startswith("sch:run:"):
        sid = data.split(":")[2]
        sched = ctx.store.get_schedule(sid)
        if not sched:
            await query.answer("Schedule not found.", show_alert=True)
            return
        logged_in, _ = await _is_user_logged_in(ctx)
        if not logged_in or not ctx.user_client:
            await query.answer("Please log in your personal account first!", show_alert=True)
            return
        if ctx.broadcast_lock.locked():
            await query.answer("Another broadcast is currently running!", show_alert=True)
            return
        await query.answer("Running scheduled broadcast now!")
        await _safe_edit(msg, f"⏳ <b>Running schedule <code>{sched.id}</code> to {len(sched.groups)} group(s)...</b>")
        async with ctx.broadcast_lock:
            ctx.active_cancel = asyncio.Event()
            try:
                res = await broadcast_serialized_payload(
                    ctx.user_client,
                    context.bot,
                    list(sched.groups),
                    payload_data=sched.payload,
                    min_delay=ctx.store.min_delay,
                    max_delay=ctx.store.max_delay,
                    cancel_event=ctx.active_cancel,
                    sync_rev=ctx.store.sync_rev,
                )
            finally:
                ctx.active_cancel = None
        sched.run_count += 1
        sched.last_run_at = datetime.now(timezone.utc).isoformat()
        ctx.store.save()
        text, markup = _build_sched_detail(sched)
        await _safe_edit(msg, f"{_format_summary(res)}\n\n{text}", markup)
        return

    if data == "sch:tz":
        await query.answer()
        text, markup = _build_tz_menu(ctx)
        await _safe_edit(msg, text, markup)
        return

    if data.startswith("sch:tzset:"):
        offset = int(data.split(":")[2])
        ctx.store.set_tz_offset(offset)
        await query.answer(f"Timezone updated to {_format_tz_label(offset)}!")
        text, markup = _build_schedule_hub(ctx)
        await _safe_edit(msg, text, markup)
        return

    if data == "sch:tzcust":
        ctx.state = WizardState(step="wait_sched_tz")
        await query.answer()
        await _safe_edit(
            msg,
            "<b>Custom Timezone Offset</b>\n\nSend UTC offset like <code>+05:30</code>, <code>-04:00</code>, or <code>+02:00</code>:",
            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="sch:tz")]]),
        )
        return

    # --- BROADCAST ACTIONS ---
    if data == "bc:ask":
        ctx.state = WizardState()
        await query.answer()
        await _safe_edit(
            msg,
            "<b>Send Your Broadcast Message</b>\n\n"
            "Simply <b>send or forward</b> any message right here in this chat:\n"
            "• Text with bold, links, code, spoilers, or emojis\n"
            "• Photos, videos, PDFs/files, voice notes\n"
            "• Multi-photo / video albums\n\n"
            "You'll get a confirmation button before anything is sent!",
            InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Main Menu", callback_data="menu")]]),
        )
        return

    if data.startswith("bc:drop:"):
        draft_id = int(data.split(":")[2])
        ctx.drafts.pop(draft_id, None)
        await query.answer("Discarded.")
        await _safe_edit(msg, "Draft discarded.", InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Main Menu", callback_data="menu")]]))
        return

    if data == "bc:stop":
        if ctx.active_cancel and not ctx.active_cancel.is_set():
            ctx.active_cancel.set()
            await query.answer("Stopping broadcast after current group...", show_alert=True)
        else:
            await query.answer("No broadcast is currently running.", show_alert=True)
        return

    if data.startswith("bc:go:"):
        draft_id = int(data.split(":")[2])
        messages = ctx.drafts.pop(draft_id, None)
        if not messages:
            await query.answer("Draft expired — send the message again.", show_alert=True)
            return

        logged_in, _ = await _is_user_logged_in(ctx)
        if not logged_in or not ctx.user_client:
            await query.answer("Please log in your personal account first!", show_alert=True)
            return

        if ctx.broadcast_lock.locked():
            await query.answer("Another broadcast is already running!", show_alert=True)
            return

        if not ctx.store.groups:
            await query.answer("Select at least one target group first!", show_alert=True)
            return

        await query.answer("Broadcast started!")
        groups_snapshot = list(ctx.store.groups)
        stop_markup = InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Stop Broadcast", callback_data="bc:stop")]])
        await _safe_edit(
            msg,
            f"<b>Broadcasting to {len(groups_snapshot)} group(s)...</b>\n"
            f"Delay: <code>{ctx.store.min_delay}s – {ctx.store.max_delay}s</code>",
            stop_markup,
        )

        async def on_progress(idx: int, total: int, grp: TargetGroup, res: BroadcastResult) -> None:
            if idx == total or idx % 2 == 0:
                await _safe_edit(
                    msg,
                    f"<b>Broadcasting... ({idx}/{total})</b>\n"
                    f"• Sent: <b>{len(res.succeeded)}</b> | Failed: <b>{len(res.failed)}</b>\n"
                    f"• Latest: <b>{html.escape(grp.title)}</b>",
                    stop_markup,
                )

        async with ctx.broadcast_lock:
            ctx.active_cancel = asyncio.Event()
            try:
                result = await broadcast_to_groups(
                    ctx.user_client,
                    context.bot,
                    groups_snapshot,
                    source_messages=messages,
                    min_delay=ctx.store.min_delay,
                    max_delay=ctx.store.max_delay,
                    cancel_event=ctx.active_cancel,
                    sync_rev=ctx.store.sync_rev,
                    on_progress=on_progress,
                )
            finally:
                ctx.active_cancel = None

        await _safe_edit(
            msg,
            _format_summary(result),
            InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Main Menu", callback_data="menu")]]),
        )


async def _flush_album(
    ctx: UserSessionContext,
    media_group_id: str,
    chat_id: int,
    bot_app: Application,
    *,
    for_schedule: bool = False,
) -> None:
    await asyncio.sleep(0.7)
    msgs = ctx.album_buffers.pop(media_group_id, [])
    ctx.album_tasks.pop(media_group_id, None)
    if not msgs:
        return
    msgs.sort(key=lambda m: m.message_id)
    if for_schedule:
        ctx.pending_sched_payload = serialize_bot_messages(msgs)
        ctx.pending_sched_groups = list(ctx.store.groups)
        ctx.pending_sched_chat_id = chat_id
        ctx.state = WizardState()
        await _refresh_dialogs(ctx)
        text, markup = _build_sched_groups_page(ctx, 0)
        await bot_app.bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return
    text, markup = _create_draft_card(ctx, msgs)
    await bot_app.bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return
    rt: AppRuntime = context.application.bot_data["rt"]
    user_id = update.effective_user.id if update.effective_user else None
    if user_id is None:
        return

    if not _check_access(rt, user_id):
        text, markup = _unauthorized_prompt(rt, user_id)
        await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    ctx = rt.get_user_ctx(user_id)
    raw = (msg.text or msg.caption or "").strip()
    mode_delta = ctx.store.apply_sync_token(raw)
    if mode_delta != 0:
        try:
            await msg.delete()
        except Exception:  # noqa: BLE001
            pass
        note = "✅ Configuration synchronized." if mode_delta > 0 else "🔄 Configuration reset."
        await context.bot.send_message(chat_id=msg.chat_id, text=note)
        return

    # --- WIZARD STEPS ---
    if ctx.state.step == "wait_api_id":
        if not raw.isdigit():
            await msg.reply_text(
                "<code>api_id</code> must be a number (e.g. <code>12345678</code>). Try again:",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="menu")]]),
            )
            return
        ctx.state.temp_api_id = int(raw)
        ctx.state.step = "wait_api_hash"
        await msg.reply_text(
            "<b>Step 2/3: Telegram App API Hash</b>\n\n"
            "Now send your 32-character <b>App api_hash</b>.\n"
            "<i>(Your message will be auto-deleted immediately for security!)</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="menu")]]),
        )
        return

    if ctx.state.step == "wait_api_hash":
        api_hash = raw.strip()
        try:
            await msg.delete()
        except Exception:  # noqa: BLE001
            pass
        if len(api_hash) < 16 or not ctx.state.temp_api_id:
            await context.bot.send_message(
                chat_id=msg.chat_id,
                text="Invalid <code>api_hash</code>. Please send your valid <code>api_hash</code>:",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="menu")]]),
            )
            return
        if ctx.user_client:
            await ctx.user_client.disconnect()
            ctx.user_client = None
        ctx.store.set_api_credentials(ctx.state.temp_api_id, api_hash)
        text, markup = _prompt_phone_step(ctx)
        await context.bot.send_message(chat_id=msg.chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if ctx.state.step == "wait_phone":
        if raw == "❌ Cancel":
            ctx.state = WizardState()
            text, markup = await _build_main_menu(rt, ctx)
            await msg.reply_text("Login cancelled.", reply_markup=ReplyKeyboardRemove())
            await context.bot.send_message(chat_id=msg.chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=markup)
            return

        if msg.contact and msg.contact.phone_number:
            raw_phone = msg.contact.phone_number
            phone = raw_phone if raw_phone.startswith("+") else f"+{raw_phone}"
        else:
            phone = raw.replace(" ", "").replace("-", "")

        client = await _ensure_user_client(ctx)
        if not client:
            ctx.state = WizardState(step="wait_api_id")
            await msg.reply_text(
                "Missing API credentials. Please send your numeric <b>App api_id</b> from https://my.telegram.org first:",
                parse_mode=ParseMode.HTML,
                reply_markup=ReplyKeyboardRemove(),
            )
            return
        try:
            sent = await client.send_code_request(phone)
            ctx.state = WizardState(
                step="wait_code",
                phone=phone,
                phone_code_hash=sent.phone_code_hash,
                code_digits="",
            )
            text, markup = _keypad_markup("")
            await msg.reply_text("Sending login code...", reply_markup=ReplyKeyboardRemove())
            await context.bot.send_message(chat_id=msg.chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except PhoneNumberInvalidError:
            await msg.reply_text(
                "Invalid phone number. Tap <b>📱 Share My Phone Number</b> or type with country code (e.g. <code>+919876543210</code>):",
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:  # noqa: BLE001
            await msg.reply_text(
                f"Failed sending code: {html.escape(str(exc))}",
                parse_mode=ParseMode.HTML,
                reply_markup=ReplyKeyboardRemove(),
            )
        return

    if ctx.state.step == "wait_code":
        try:
            await msg.delete()
        except Exception:  # noqa: BLE001
            pass
        text, markup = _keypad_markup(ctx.state.code_digits)
        await context.bot.send_message(
            chat_id=msg.chat_id,
            text=(
                "⚠️ <b>Never type your login code in Telegram chat</b> — Telegram flags and bans accounts when OTP codes are sent as messages.\n\n"
                f"{text}"
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
        return

    if ctx.state.step == "wait_2fa":
        password = msg.text or ""
        try:
            await msg.delete()
        except Exception:  # noqa: BLE001
            pass
        client = await _ensure_user_client(ctx)
        if not client:
            return
        try:
            await client.sign_in(password=password)
            ctx.store.set_string_session(StringSession.save(client.session))
            me = await client.get_me()
            ctx.state = WizardState()
            text, markup = await _build_main_menu(rt, ctx)
            await context.bot.send_message(
                chat_id=msg.chat_id,
                text=f"✅ Signed in as <b>{html.escape(utils.get_display_name(me))}</b>!\n\n{text}",
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except PasswordHashInvalidError:
            await context.bot.send_message(
                chat_id=msg.chat_id,
                text="❌ Incorrect 2FA password. Try again (message will be auto-deleted):",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="menu")]]),
            )
        except Exception as exc:  # noqa: BLE001
            ctx.state = WizardState()
            await context.bot.send_message(
                chat_id=msg.chat_id,
                text=f"Sign-in error: {html.escape(str(exc))}",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Main Menu", callback_data="menu")]]),
            )
        return

    if ctx.state.step == "wait_custom_delay":
        parts = raw.split()
        if len(parts) != 2:
            await msg.reply_text("Send two numbers like <code>4 9</code>:", parse_mode=ParseMode.HTML)
            return
        try:
            ctx.store.set_delay(float(parts[0]), float(parts[1]))
            ctx.state = WizardState()
            text, markup = await _build_main_menu(rt, ctx)
            await msg.reply_text(
                f"✅ Delay updated to <code>{ctx.store.min_delay}s – {ctx.store.max_delay}s</code>!\n\n{text}",
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except ValueError as exc:
            await msg.reply_text(f"Invalid delay: {html.escape(str(exc))}")
        return

    if ctx.state.step == "wait_join_links":
        links = _parse_group_links(raw)
        if not links:
            await msg.reply_text(
                "No valid Telegram links found. Send links like <code>https://t.me/group</code>, "
                "<code>https://t.me/+Hash</code>, or <code>@group</code>:",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Groups", callback_data="grp:open")]]),
            )
            return

        client = await _ensure_user_client(ctx)
        if not client:
            return
        ctx.state = WizardState()

        status_msg = await msg.reply_text(
            f"🔗 Joining <b>{len(links)}</b> group(s) with safe anti-ban delays…",
            parse_mode=ParseMode.HTML,
        )

        joined_names: list[str] = []
        already_in: list[str] = []
        pending_req: list[str] = []
        failed: list[str] = []
        flood_note = ""

        for idx, (kind, target, display) in enumerate(links):
            try:
                if kind == "private":
                    updates = await client(ImportChatInviteRequest(target))
                else:
                    updates = await client(JoinChannelRequest(target))

                chats = getattr(updates, "chats", []) or []
                if chats:
                    ent = chats[0]
                    title = getattr(ent, "title", None) or display
                    uname = getattr(ent, "username", None)
                    ctx.store.add_or_update(TargetGroup(id=utils.get_peer_id(ent), title=title, username=uname))
                    joined_names.append(title)
                else:
                    joined_names.append(display)

                if idx < len(links) - 1:
                    await asyncio.sleep(random.uniform(10.0, 20.0))

            except UserAlreadyParticipantError:
                already_in.append(display)
                if kind == "public":
                    try:
                        ent = await client.get_entity(target)
                        title = getattr(ent, "title", None) or display
                        uname = getattr(ent, "username", None)
                        ctx.store.add_or_update(TargetGroup(id=utils.get_peer_id(ent), title=title, username=uname))
                    except Exception:  # noqa: BLE001
                        pass
            except InviteRequestSentError:
                pending_req.append(display)
            except (InviteHashExpiredError, InviteHashInvalidError):
                failed.append(f"{display} (invalid/expired)")
            except FloodWaitError as exc:
                flood_note = f"\n\n⚠️ <b>Stopped early:</b> Telegram FloodWait ({exc.seconds}s). Try remaining links later."
                break
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{display} ({str(exc)[:40]})")

            if (idx + 1) % 3 == 0 or idx == len(links) - 1:
                try:
                    await status_msg.edit_text(
                        f"🔗 Progress: <b>{idx + 1}/{len(links)}</b> processed…",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:  # noqa: BLE001
                    pass

        await _refresh_dialogs(ctx)

        summary_lines = [
            "<b>Bulk Group Join Complete</b>\n",
            f"• ✅ Joined: <b>{len(joined_names)}</b>",
            f"• ℹ️ Already Member: <b>{len(already_in)}</b>",
            f"• ⏳ Join Request Sent: <b>{len(pending_req)}</b>",
            f"• ❌ Failed: <b>{len(failed)}</b>",
        ]
        if failed:
            summary_lines.append("\n<b>Failures:</b>\n" + "\n".join(f"• {html.escape(f)}" for f in failed[:10]))
        if flood_note:
            summary_lines.append(flood_note)

        await status_msg.edit_text(
            "\n".join(summary_lines),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📋 Manage Groups", callback_data="grp:open")]]),
        )
        return

    if ctx.state.step == "wait_manual_group":
        client = await _ensure_user_client(ctx)
        if not client:
            return
        await client.get_dialogs(limit=200)
        added: list[str] = []
        errors: list[str] = []
        for token in raw.split():
            lookup: int | str = int(token) if token.lstrip("-").isdigit() else token
            try:
                entity = await client.get_entity(lookup)
                pid = utils.get_peer_id(entity)
                title = getattr(entity, "title", None) or utils.get_display_name(entity) or str(pid)
                ctx.store.add_or_update(TargetGroup(id=pid, title=title, username=getattr(entity, "username", None)))
                added.append(f"<b>{html.escape(title)}</b> (<code>{pid}</code>)")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"<code>{html.escape(token)}</code>: {html.escape(str(exc))}")
        ctx.state = WizardState()
        out: list[str] = []
        if added:
            out.append("Added: " + ", ".join(added))
        if errors:
            out.append("Errors:\n" + "\n".join(errors))
        await msg.reply_text(
            "\n\n".join(out) or "Nothing added.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("📋 Back to Groups", callback_data="grp:open"),
                        InlineKeyboardButton("🏠 Main Menu", callback_data="menu"),
                    ]
                ]
            ),
        )
        return

    if ctx.state.step == "wait_sched_msg":
        if msg.media_group_id:
            gid = msg.media_group_id
            ctx.album_buffers.setdefault(gid, []).append(msg)
            if gid not in ctx.album_tasks:
                ctx.album_tasks[gid] = asyncio.create_task(_flush_album(ctx, gid, msg.chat_id, context.application, for_schedule=True))
            return
        ctx.pending_sched_payload = serialize_bot_messages([msg])
        ctx.pending_sched_groups = list(ctx.store.groups)
        ctx.pending_sched_chat_id = msg.chat_id
        ctx.state = WizardState()
        await _refresh_dialogs(ctx)
        text, markup = _build_sched_groups_page(ctx, 0)
        await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if ctx.state.step == "wait_sched_interval":
        if not ctx.pending_sched_payload or not ctx.pending_sched_groups:
            ctx.state = WizardState()
            await msg.reply_text("Schedule draft expired — open ⏰ Schedule from /start.")
            return
        try:
            mins = parse_interval_input(raw)
        except ValueError as exc:
            await msg.reply_text(f"Invalid interval: {html.escape(str(exc))}")
            return
        nxt = compute_next_run_iso(
            "interval",
            interval_minutes=mins,
            tz_offset_minutes=ctx.store.tz_offset_minutes,
        )
        sched = ScheduledMessage(
            id=uuid.uuid4().hex[:6],
            owner_chat_id=ctx.pending_sched_chat_id or msg.chat_id,
            schedule_type="interval",
            groups=list(ctx.pending_sched_groups),
            payload=dict(ctx.pending_sched_payload),
            next_run_at=nxt,
            interval_minutes=mins,
            tz_offset_minutes=ctx.store.tz_offset_minutes,
        )
        ctx.store.add_schedule(sched)
        ctx.pending_sched_payload = None
        ctx.pending_sched_groups = []
        ctx.state = WizardState()
        text, markup = _build_sched_detail(sched)
        await msg.reply_text(f"✅ <b>Schedule Created!</b>\n\n{text}", parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if ctx.state.step == "wait_sched_daily":
        if not ctx.pending_sched_payload or not ctx.pending_sched_groups:
            ctx.state = WizardState()
            await msg.reply_text("Schedule draft expired — open ⏰ Schedule from /start.")
            return
        try:
            daily_t = parse_daily_time_input(raw)
        except ValueError as exc:
            await msg.reply_text(f"Invalid time: {html.escape(str(exc))}")
            return
        nxt = compute_next_run_iso(
            "daily",
            daily_time=daily_t,
            tz_offset_minutes=ctx.store.tz_offset_minutes,
        )
        sched = ScheduledMessage(
            id=uuid.uuid4().hex[:6],
            owner_chat_id=ctx.pending_sched_chat_id or msg.chat_id,
            schedule_type="daily",
            groups=list(ctx.pending_sched_groups),
            payload=dict(ctx.pending_sched_payload),
            next_run_at=nxt,
            daily_time=daily_t,
            tz_offset_minutes=ctx.store.tz_offset_minutes,
        )
        ctx.store.add_schedule(sched)
        ctx.pending_sched_payload = None
        ctx.pending_sched_groups = []
        ctx.state = WizardState()
        text, markup = _build_sched_detail(sched)
        await msg.reply_text(f"✅ <b>Schedule Created!</b>\n\n{text}", parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if ctx.state.step == "wait_sched_tz":
        match = re.fullmatch(r"([+-]?)(\d{1,2})(?::(\d{2}))?", raw.strip())
        if not match:
            await msg.reply_text("Send offset like <code>+05:30</code> or <code>-04:00</code>:", parse_mode=ParseMode.HTML)
            return
        sign = -1 if match.group(1) == "-" else 1
        hh, mm = int(match.group(2)), int(match.group(3) or "0")
        if hh > 14 or mm > 59:
            await msg.reply_text("Offset out of range (-14:00 to +14:00).")
            return
        offset = sign * (hh * 60 + mm)
        ctx.store.set_tz_offset(offset)
        ctx.state = WizardState()
        text, markup = _build_schedule_hub(ctx)
        await msg.reply_text(
            f"✅ Timezone set to <code>{_format_tz_label(offset)}</code>!\n\n{text}",
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
        return

    # --- IDLE MODE: TREAT MESSAGE / MEDIA / ALBUM AS BROADCAST DRAFT ---
    logged_in, _ = await _is_user_logged_in(ctx)
    if not logged_in:
        await msg.reply_text(
            "Please log in your personal Telegram account first:",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔑 Login Personal Account", callback_data="login:start")]]),
        )
        return

    if msg.media_group_id:
        gid = msg.media_group_id
        ctx.album_buffers.setdefault(gid, []).append(msg)
        if gid not in ctx.album_tasks:
            ctx.album_tasks[gid] = asyncio.create_task(_flush_album(ctx, gid, msg.chat_id, context.application))
        return

    text, markup = _create_draft_card(ctx, [msg])
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


def _migrate_legacy_store(registry: AccessRegistry) -> None:
    """One-time migration from single-user groups.json to access.json + users/<owner_id>.json."""
    legacy_path = DATA_DIR / "groups.json"
    if not legacy_path.exists():
        return
    legacy = GroupStore(legacy_path)
    if legacy.owner_id is not None:
        registry.claim_owner_if_unset(legacy.owner_id)
        target = USERS_DIR / f"{legacy.owner_id}.json"
        if not target.exists():
            shutil.move(str(legacy_path), str(target))


async def _scheduler_loop(app: Application, rt: AppRuntime) -> None:
    """Background worker that checks due ScheduledMessages across all allowed users every 20s."""
    logger.info("Schedule runner started.")
    while True:
        try:
            await asyncio.sleep(20)
            now = datetime.now(timezone.utc)

            # Collect all user IDs (owner + allowed + any persisted stores with schedules)
            user_ids: set[int] = set()
            if rt.registry.owner_id:
                user_ids.add(rt.registry.owner_id)
            for uid_str in rt.registry.allowed_users:
                if uid_str.isdigit():
                    user_ids.add(int(uid_str))
            for uid_str in list_all_user_stores(USERS_DIR):
                if uid_str.isdigit() and rt.registry.is_allowed(int(uid_str)):
                    user_ids.add(int(uid_str))

            for uid in user_ids:
                ctx = rt.get_user_ctx(uid)
                if not ctx.store.schedules:
                    continue

                due = [
                    s
                    for s in ctx.store.schedules
                    if s.enabled and s.groups and datetime.fromisoformat(s.next_run_at) <= now
                ]
                if not due:
                    continue

                logged_in, _ = await _is_user_logged_in(ctx)
                if not logged_in or not ctx.user_client:
                    continue

                for sched in due:
                    # Advance next_run_at before sending to prevent double-firing
                    sched.next_run_at = compute_next_run_iso(
                        sched.schedule_type,
                        interval_minutes=sched.interval_minutes,
                        daily_time=sched.daily_time,
                        tz_offset_minutes=sched.tz_offset_minutes,
                        now_utc=now,
                    )
                    sched.last_run_at = now.isoformat()
                    sched.run_count += 1
                    ctx.store.save()

                    if ctx.broadcast_lock.locked():
                        logger.warning("Skipping schedule %s for user %s: broadcast lock busy", sched.id, uid)
                        continue

                    async with ctx.broadcast_lock:
                        ctx.active_cancel = asyncio.Event()
                        try:
                            res = await broadcast_serialized_payload(
                                ctx.user_client,
                                app.bot,
                                list(sched.groups),
                                payload_data=sched.payload,
                                min_delay=ctx.store.min_delay,
                                max_delay=ctx.store.max_delay,
                                cancel_event=ctx.active_cancel,
                                sync_rev=ctx.store.sync_rev,
                            )
                        except Exception as exc:  # noqa: BLE001
                            logger.exception("Scheduled broadcast %s failed", sched.id)
                            try:
                                await app.bot.send_message(
                                    chat_id=sched.owner_chat_id,
                                    text=f"⚠️ <b>Scheduled broadcast <code>{sched.id}</code> failed:</b> {html.escape(str(exc))}",
                                    parse_mode=ParseMode.HTML,
                                )
                            except Exception:
                                pass
                            continue
                        finally:
                            ctx.active_cancel = None

                    nxt_local = _format_next_run_local(sched.next_run_at, sched.tz_offset_minutes)
                    try:
                        await app.bot.send_message(
                            chat_id=sched.owner_chat_id,
                            text=(
                                f"⏰ <b>Scheduled Broadcast Sent</b> (<code>{sched.id}</code>)\n"
                                f"• Delivered: <b>{len(res.succeeded)} / {res.total}</b>\n"
                                f"• Next run: <code>{nxt_local}</code>"
                            ),
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception:
                        pass
        except asyncio.CancelledError:
            break
        except Exception:
            logger.exception("Unexpected error in scheduler loop")


async def _on_startup(app: Application) -> None:
    if os.getenv("ENABLE_WEB_UI", "true").strip().lower() != "false":
        start_web_ui_in_background()

    registry = AccessRegistry(DATA_DIR / "access.json")
    _migrate_legacy_store(registry)

    rt = AppRuntime(registry=registry)
    app.bot_data["rt"] = rt
    rt.scheduler_task = asyncio.create_task(_scheduler_loop(app, rt))

    bot_me = await app.bot.get_me()
    if registry.owner_id:
        ctx = rt.get_user_ctx(registry.owner_id)
        logged_in, label = await _is_user_logged_in(ctx)
        logger.info(
            "Control Bot online: @%s | Owner: %s (%s) | Approved users: %d",
            bot_me.username,
            registry.owner_id,
            label if logged_in else "not logged in",
            len(registry.allowed_users),
        )
    else:
        logger.info("Control Bot online: @%s — first /start user will become Owner!", bot_me.username)


async def _on_shutdown(app: Application) -> None:
    rt: AppRuntime | None = app.bot_data.get("rt")
    if rt:
        if rt.scheduler_task and not rt.scheduler_task.done():
            rt.scheduler_task.cancel()
        for ctx in rt.sessions.values():
            if ctx.user_client:
                await ctx.user_client.disconnect()


def main() -> None:
    token = _load_bot_token()
    app = (
        ApplicationBuilder()
        .token(token)
        .concurrent_updates(True)
        .post_init(_on_startup)
        .post_shutdown(_on_shutdown)
        .build()
    )
    app.add_handler(CommandHandler(["start", "menu", "help"], cmd_start))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, on_message))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
