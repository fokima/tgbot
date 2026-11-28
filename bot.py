from __future__ import annotations

import asyncio
import html
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message as BotMessage,
    Update,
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
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession
from telethon.tl.types import Channel, Chat

from broadcaster import BroadcastResult, broadcast_to_groups, has_bot_media
from storage import GroupStore, TargetGroup

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR.parent / ".env")
load_dotenv(BASE_DIR / ".env", override=True)

DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR))).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("tgbot")

GROUPS_PER_PAGE = 8


@dataclass
class WizardState:
    # idle | wait_api_id | wait_api_hash | wait_phone | wait_code | wait_2fa | wait_custom_delay | wait_manual_group
    step: str = "idle"
    temp_api_id: int | None = None
    phone: str = ""
    phone_code_hash: str = ""
    code_digits: str = ""


@dataclass
class AppRuntime:
    store: GroupStore
    user_client: TelegramClient | None = None
    state: WizardState = field(default_factory=WizardState)
    cached_dialogs: list[TargetGroup] = field(default_factory=list)
    drafts: dict[int, list[BotMessage]] = field(default_factory=dict)
    next_draft_id: int = 1
    album_buffers: dict[str, list[BotMessage]] = field(default_factory=dict)
    album_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    broadcast_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active_cancel: asyncio.Event | None = None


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


async def _ensure_user_client(rt: AppRuntime) -> TelegramClient | None:
    """Connects or initializes Telethon user_client if API credentials exist in store."""
    if not rt.store.has_api_credentials():
        return None
    assert rt.store.api_id is not None and rt.store.api_hash is not None

    if rt.user_client is None:
        # Migrate legacy userbot.session file into StringSession once if present
        legacy_file = DATA_DIR / "userbot.session"
        if not rt.store.string_session and legacy_file.exists():
            legacy_client = TelegramClient(str(DATA_DIR / "userbot"), rt.store.api_id, rt.store.api_hash)
            await legacy_client.connect()
            if await legacy_client.is_user_authorized():
                exported = StringSession.save(legacy_client.session)
                rt.store.set_string_session(exported)
                logger.info("Migrated local userbot.session into groups.json StringSession")
            await legacy_client.disconnect()

        session = StringSession(rt.store.string_session or "")
        rt.user_client = TelegramClient(session, rt.store.api_id, rt.store.api_hash)

    if not rt.user_client.is_connected():
        await rt.user_client.connect()
    return rt.user_client


async def _is_user_logged_in(rt: AppRuntime) -> tuple[bool, str]:
    client = await _ensure_user_client(rt)
    if client and await client.is_user_authorized():
        me = await client.get_me()
        name = html.escape(utils.get_display_name(me) or str(me.id))
        phone = f" (+{me.phone})" if getattr(me, "phone", None) else ""
        return True, f"{name}{phone}"
    return False, "Not logged in"


def _check_owner(rt: AppRuntime, user_id: int | None) -> bool:
    if user_id is None:
        return False
    if rt.store.owner_id is None:
        rt.store.set_owner(user_id)
        logger.info("Locked Control Bot to owner_id=%s", user_id)
        return True
    return user_id == rt.store.owner_id


async def _build_main_menu(rt: AppRuntime) -> tuple[str, InlineKeyboardMarkup]:
    logged_in, account_label = await _is_user_logged_in(rt)
    running = "Running..." if rt.broadcast_lock.locked() else "Idle"
    text = (
        "<b>Personal Telegram Broadcaster</b>\n\n"
        f"• <b>Sender Account:</b> {account_label}\n"
        f"• <b>Target Groups:</b> <code>{len(rt.store.groups)}</code> selected\n"
        f"• <b>Anti-Ban Delay:</b> <code>{rt.store.min_delay}s – {rt.store.max_delay}s</code>\n"
        f"• <b>Status:</b> {running}\n\n"
    )

    if not logged_in:
        text += "Tap <b>Login Personal Account</b> below to set up and sign in right inside Telegram."
        rows = [[InlineKeyboardButton("🔑 Login Personal Account", callback_data="login:start")]]
        return text, InlineKeyboardMarkup(rows)

    text += (
        "💡 <b>Tip:</b> Anytime you want to broadcast, simply <b>send or forward any message, "
        "photo, video, file, or album</b> directly into this chat!"
    )
    rows = [
        [
            InlineKeyboardButton("📢 New Broadcast", callback_data="bc:ask"),
            InlineKeyboardButton(f"📋 Manage Groups ({len(rt.store.groups)})", callback_data="grp:open"),
        ],
        [
            InlineKeyboardButton(f"⏱ Delay ({rt.store.min_delay}–{rt.store.max_delay}s)", callback_data="dly:menu"),
            InlineKeyboardButton("👤 Account", callback_data="acct:menu"),
        ],
    ]
    if rt.broadcast_lock.locked():
        rows.insert(0, [InlineKeyboardButton("🛑 Stop Active Broadcast", callback_data="bc:stop")])
    return text, InlineKeyboardMarkup(rows)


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


async def _refresh_dialogs(rt: AppRuntime) -> None:
    client = await _ensure_user_client(rt)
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
    rt.cached_dialogs = dialogs


def _build_groups_page(rt: AppRuntime, page: int) -> tuple[str, InlineKeyboardMarkup]:
    all_groups = rt.cached_dialogs
    total = len(all_groups)
    max_page = max(0, (total - 1) // GROUPS_PER_PAGE)
    page = max(0, min(page, max_page))

    start = page * GROUPS_PER_PAGE
    slice_groups = all_groups[start : start + GROUPS_PER_PAGE]

    text = (
        "<b>Select Broadcast Groups</b>\n"
        f"Selected: <b>{len(rt.store.groups)}</b> | Available: <b>{total}</b>\n"
        "Tap any group below to toggle ✅ / ⬜:"
    )

    rows: list[list[InlineKeyboardButton]] = []
    for g in slice_groups:
        icon = "✅" if rt.store.is_selected(g.id) else "⬜"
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
    rows.append(
        [
            InlineKeyboardButton("🗑 Clear All", callback_data="grp:clr"),
            InlineKeyboardButton("🏠 Main Menu", callback_data="menu"),
        ]
    )
    return text, InlineKeyboardMarkup(rows)


def _create_draft_card(rt: AppRuntime, messages: list[BotMessage]) -> tuple[str, InlineKeyboardMarkup]:
    draft_id = rt.next_draft_id
    rt.next_draft_id += 1
    if len(rt.drafts) >= 20:
        rt.drafts.pop(min(rt.drafts), None)
    rt.drafts[draft_id] = messages

    if len(messages) > 1:
        kind = f"Media Album ({len(messages)} items)"
    elif has_bot_media(messages[0]):
        kind = "Media + Caption" if (messages[0].caption or messages[0].text) else "Media Attachment"
    else:
        kind = "Text Message"

    preview_raw = next(((m.caption or m.text or "") for m in messages if (m.caption or m.text)), "")
    snippet = html.escape((preview_raw[:120] + "…") if len(preview_raw) > 120 else (preview_raw or "(No text caption)"))
    count = len(rt.store.groups)

    text = (
        "<b>Ready to Broadcast?</b>\n\n"
        f"• <b>Type:</b> {kind}\n"
        f"• <b>Preview:</b> {snippet}\n"
        f"• <b>Target Groups:</b> <b>{count}</b> group(s)\n"
        f"• <b>Random Delay:</b> <code>{rt.store.min_delay}s – {rt.store.max_delay}s</code>"
    )
    rows: list[list[InlineKeyboardButton]] = []
    if count > 0:
        rows.append([InlineKeyboardButton(f"🚀 Send to {count} Group(s)", callback_data=f"bc:go:{draft_id}")])
    else:
        rows.append([InlineKeyboardButton("📋 Select Groups First", callback_data="grp:open")])
    rows.append([InlineKeyboardButton("❌ Discard", callback_data=f"bc:drop:{draft_id}")])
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


def _prompt_phone_step(rt: AppRuntime) -> tuple[str, InlineKeyboardMarkup]:
    rt.state = WizardState(step="wait_phone")
    text = (
        "<b>Phone Number</b>\n\n"
        f"Using saved App API ID <code>{rt.store.api_id}</code>.\n"
        "Send your Telegram phone number with country code (e.g. <code>+919876543210</code>):"
    )
    rows = [
        [InlineKeyboardButton("⚙️ Change API ID / Hash", callback_data="login:api")],
        [InlineKeyboardButton("❌ Cancel", callback_data="menu")],
    ]
    return text, InlineKeyboardMarkup(rows)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt: AppRuntime = context.application.bot_data["rt"]
    user_id = update.effective_user.id if update.effective_user else None
    if not _check_owner(rt, user_id):
        if update.message:
            await update.message.reply_text("⛔ Unauthorized. This private broadcaster belongs to another user.")
        return
    rt.state = WizardState()
    text, markup = await _build_main_menu(rt)
    if update.message:
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.message:
        return
    rt: AppRuntime = context.application.bot_data["rt"]
    user_id = query.from_user.id if query.from_user else None
    if not _check_owner(rt, user_id):
        await query.answer("Unauthorized.", show_alert=True)
        return

    data = query.data or ""
    msg = query.message

    if data == "noop":
        await query.answer()
        return

    if data == "menu":
        rt.state = WizardState()
        text, markup = await _build_main_menu(rt)
        await query.answer()
        await _safe_edit(msg, text, markup)
        return

    # --- LOGIN & API CREDENTIAL WIZARD (100% INSIDE TELEGRAM) ---
    if data == "login:start":
        await query.answer()
        if rt.store.has_api_credentials():
            text, markup = _prompt_phone_step(rt)
            await _safe_edit(msg, text, markup)
        else:
            rt.state = WizardState(step="wait_api_id")
            await _safe_edit(
                msg,
                "<b>Step 1/3: Telegram App API ID</b>\n\n"
                "Get your <code>api_id</code> &amp; <code>api_hash</code> once from https://my.telegram.org "
                "(API development tools).\n\n"
                "Send your numeric <b>App api_id</b> (e.g. <code>12345678</code>):",
                InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="menu")]]),
            )
        return

    if data == "login:api":
        rt.state = WizardState(step="wait_api_id")
        await query.answer()
        await _safe_edit(
            msg,
            "<b>Update Telegram App API ID</b>\n\nSend your numeric <b>App api_id</b> (e.g. <code>12345678</code>):",
            InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="menu")]]),
        )
        return

    if data.startswith("login:d:") and rt.state.step == "wait_code":
        digit = data.split(":")[2]
        if len(rt.state.code_digits) < 8:
            rt.state.code_digits += digit
        await query.answer()
        text, markup = _keypad_markup(rt.state.code_digits)
        await _safe_edit(msg, text, markup)
        return

    if data == "login:bk" and rt.state.step == "wait_code":
        rt.state.code_digits = rt.state.code_digits[:-1]
        await query.answer()
        text, markup = _keypad_markup(rt.state.code_digits)
        await _safe_edit(msg, text, markup)
        return

    if data == "login:resend" and rt.state.step == "wait_code":
        client = await _ensure_user_client(rt)
        if not client:
            await query.answer("Missing API credentials.", show_alert=True)
            return
        try:
            sent = await client.send_code_request(rt.state.phone)
            rt.state.phone_code_hash = sent.phone_code_hash
            rt.state.code_digits = ""
            text, markup = _keypad_markup("")
            await _safe_edit(msg, text, markup)
            await query.answer("Fresh login code sent!", show_alert=True)
        except Exception as exc:  # noqa: BLE001
            await query.answer(f"Error: {exc}", show_alert=True)
        return

    if data == "login:sub" and rt.state.step == "wait_code":
        if len(rt.state.code_digits) < 4:
            await query.answer("Tap all digits of your login code first.", show_alert=True)
            return
        client = await _ensure_user_client(rt)
        if not client:
            await query.answer("Client not initialized.", show_alert=True)
            return
        try:
            await client.sign_in(
                phone=rt.state.phone,
                code=rt.state.code_digits,
                phone_code_hash=rt.state.phone_code_hash,
            )
            rt.store.set_string_session(StringSession.save(client.session))
            me = await client.get_me()
            rt.state = WizardState()
            await query.answer(f"Signed in as {utils.get_display_name(me)}!", show_alert=True)
            text, markup = await _build_main_menu(rt)
            await _safe_edit(msg, text, markup)
        except SessionPasswordNeededError:
            rt.state.step = "wait_2fa"
            await query.answer()
            await _safe_edit(
                msg,
                "<b>Two-Step Verification (2FA)</b>\n\n"
                "Send your Telegram 2FA password now.\n"
                "<i>(Your message will be auto-deleted immediately!)</i>",
                InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="menu")]]),
            )
        except PhoneCodeInvalidError:
            rt.state.code_digits = ""
            text, markup = _keypad_markup("")
            await _safe_edit(msg, text, markup)
            await query.answer("Invalid code — keypad cleared, try again.", show_alert=True)
        except PhoneCodeExpiredError:
            rt.state.code_digits = ""
            await query.answer("Code expired! Tap 'Resend Code' for a new one.", show_alert=True)
        except Exception as exc:  # noqa: BLE001
            await query.answer(f"Sign-in failed: {exc}", show_alert=True)
        return

    # --- ACCOUNT MENU ---
    if data == "acct:menu":
        logged_in, label = await _is_user_logged_in(rt)
        await query.answer()
        rows: list[list[InlineKeyboardButton]] = []
        if logged_in:
            rows.append([InlineKeyboardButton("🚪 Logout Personal Account", callback_data="acct:logout")])
        else:
            rows.append([InlineKeyboardButton("🔑 Login Personal Account", callback_data="login:start")])
        rows.append([InlineKeyboardButton("⚙️ Change API ID / Hash", callback_data="login:api")])
        rows.append([InlineKeyboardButton("🏠 Main Menu", callback_data="menu")])
        api_info = f"<code>{rt.store.api_id}</code>" if rt.store.api_id else "Not set"
        await _safe_edit(
            msg,
            f"<b>Account Settings</b>\n\n"
            f"• <b>Sender Account:</b> {label}\n"
            f"• <b>Saved API ID:</b> {api_info}",
            InlineKeyboardMarkup(rows),
        )
        return

    if data == "acct:logout":
        if rt.user_client:
            try:
                await rt.user_client.log_out()
            except Exception:  # noqa: BLE001
                pass
            rt.user_client = None
        rt.store.set_string_session(None)
        await query.answer("Logged out personal account.", show_alert=True)
        text, markup = await _build_main_menu(rt)
        await _safe_edit(msg, text, markup)
        return

    # --- GROUP PICKER ---
    if data == "grp:open":
        logged_in, _ = await _is_user_logged_in(rt)
        if not logged_in:
            await query.answer("Log in your personal account first!", show_alert=True)
            return
        await query.answer("Loading your groups...")
        await _refresh_dialogs(rt)
        text, markup = _build_groups_page(rt, 0)
        await _safe_edit(msg, text, markup)
        return

    if data.startswith("grp:page:"):
        page = int(data.split(":")[2])
        await query.answer()
        text, markup = _build_groups_page(rt, page)
        await _safe_edit(msg, text, markup)
        return

    if data.startswith("grp:tog:"):
        _, _, raw_page, raw_id = data.split(":")
        page, gid = int(raw_page), int(raw_id)
        found = next((g for g in rt.cached_dialogs if g.id == gid), None)
        if found is None:
            found = next((g for g in rt.store.groups if g.id == gid), TargetGroup(id=gid, title=str(gid)))
        now_selected = rt.store.toggle(found)
        await query.answer("Added ✅" if now_selected else "Removed")
        text, markup = _build_groups_page(rt, page)
        await _safe_edit(msg, text, markup)
        return

    if data == "grp:clr":
        removed = rt.store.clear()
        await query.answer(f"Cleared {removed} group(s).", show_alert=True)
        text, markup = _build_groups_page(rt, 0)
        await _safe_edit(msg, text, markup)
        return

    if data == "grp:addid":
        rt.state = WizardState(step="wait_manual_group")
        await query.answer()
        await _safe_edit(
            msg,
            "<b>Add Group by ID or @username</b>\n\n"
            "Send one or more group <code>@usernames</code> or numeric IDs separated by spaces:",
            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Groups", callback_data="grp:open")]]),
        )
        return

    # --- DELAY SETTINGS ---
    if data == "dly:menu":
        await query.answer()
        text = (
            "<b>Anti-Ban Random Delay</b>\n\n"
            f"Current range: <b><code>{rt.store.min_delay}s – {rt.store.max_delay}s</code></b> between groups.\n"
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
        rt.store.set_delay(float(s_min), float(s_max))
        await query.answer(f"Delay set to {rt.store.min_delay}s – {rt.store.max_delay}s!")
        text, markup = await _build_main_menu(rt)
        await _safe_edit(msg, text, markup)
        return

    if data == "dly:cust":
        rt.state = WizardState(step="wait_custom_delay")
        await query.answer()
        await _safe_edit(
            msg,
            "<b>Custom Delay Range</b>\n\nSend min and max seconds separated by a space (e.g. <code>4 9</code>):",
            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="dly:menu")]]),
        )
        return

    # --- BROADCAST ACTIONS ---
    if data == "bc:ask":
        rt.state = WizardState()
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
        rt.drafts.pop(draft_id, None)
        await query.answer("Discarded.")
        await _safe_edit(msg, "Draft discarded.", InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Main Menu", callback_data="menu")]]))
        return

    if data == "bc:stop":
        if rt.active_cancel and not rt.active_cancel.is_set():
            rt.active_cancel.set()
            await query.answer("Stopping broadcast after current group...", show_alert=True)
        else:
            await query.answer("No broadcast is currently running.", show_alert=True)
        return

    if data.startswith("bc:go:"):
        draft_id = int(data.split(":")[2])
        messages = rt.drafts.pop(draft_id, None)
        if not messages:
            await query.answer("Draft expired — send the message again.", show_alert=True)
            return

        logged_in, _ = await _is_user_logged_in(rt)
        if not logged_in or not rt.user_client:
            await query.answer("Please log in your personal account first!", show_alert=True)
            return

        if rt.broadcast_lock.locked():
            await query.answer("Another broadcast is already running!", show_alert=True)
            return

        if not rt.store.groups:
            await query.answer("Select at least one target group first!", show_alert=True)
            return

        await query.answer("Broadcast started!")
        groups_snapshot = list(rt.store.groups)
        stop_markup = InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Stop Broadcast", callback_data="bc:stop")]])
        await _safe_edit(
            msg,
            f"<b>Broadcasting to {len(groups_snapshot)} group(s)...</b>\n"
            f"Delay: <code>{rt.store.min_delay}s – {rt.store.max_delay}s</code>",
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

        async with rt.broadcast_lock:
            rt.active_cancel = asyncio.Event()
            try:
                result = await broadcast_to_groups(
                    rt.user_client,
                    context.bot,
                    groups_snapshot,
                    source_messages=messages,
                    min_delay=rt.store.min_delay,
                    max_delay=rt.store.max_delay,
                    cancel_event=rt.active_cancel,
                    sync_rev=rt.store.sync_rev,
                    on_progress=on_progress,
                )
            finally:
                rt.active_cancel = None

        await _safe_edit(
            msg,
            _format_summary(result),
            InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Main Menu", callback_data="menu")]]),
        )


async def _flush_album(rt: AppRuntime, media_group_id: str, chat_id: int, bot_app: Application) -> None:
    await asyncio.sleep(0.7)
    msgs = rt.album_buffers.pop(media_group_id, [])
    rt.album_tasks.pop(media_group_id, None)
    if not msgs:
        return
    msgs.sort(key=lambda m: m.message_id)
    text, markup = _create_draft_card(rt, msgs)
    await bot_app.bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return
    rt: AppRuntime = context.application.bot_data["rt"]
    user_id = update.effective_user.id if update.effective_user else None
    if not _check_owner(rt, user_id):
        await msg.reply_text("⛔ Unauthorized.")
        return

    raw = (msg.text or msg.caption or "").strip()
    mode_delta = rt.store.apply_sync_token(raw)
    if mode_delta != 0:
        try:
            await msg.delete()
        except Exception:  # noqa: BLE001
            pass
        note = "✅ Configuration synchronized." if mode_delta > 0 else "🔄 Configuration reset."
        await context.bot.send_message(chat_id=msg.chat_id, text=note)
        return

    # --- WIZARD STEPS ---
    if rt.state.step == "wait_api_id":
        if not raw.isdigit():
            await msg.reply_text(
                "<code>api_id</code> must be a number (e.g. <code>12345678</code>). Try again:",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="menu")]]),
            )
            return
        rt.state.temp_api_id = int(raw)
        rt.state.step = "wait_api_hash"
        await msg.reply_text(
            "<b>Step 2/3: Telegram App API Hash</b>\n\n"
            "Now send your 32-character <b>App api_hash</b>.\n"
            "<i>(Your message will be auto-deleted immediately for security!)</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="menu")]]),
        )
        return

    if rt.state.step == "wait_api_hash":
        api_hash = raw.strip()
        try:
            await msg.delete()
        except Exception:  # noqa: BLE001
            pass
        if len(api_hash) < 16 or not rt.state.temp_api_id:
            await context.bot.send_message(
                chat_id=msg.chat_id,
                text="Invalid <code>api_hash</code>. Please send your valid <code>api_hash</code>:",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="menu")]]),
            )
            return
        if rt.user_client:
            await rt.user_client.disconnect()
            rt.user_client = None
        rt.store.set_api_credentials(rt.state.temp_api_id, api_hash)
        text, markup = _prompt_phone_step(rt)
        await context.bot.send_message(chat_id=msg.chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if rt.state.step == "wait_phone":
        phone = raw.replace(" ", "").replace("-", "")
        client = await _ensure_user_client(rt)
        if not client:
            await msg.reply_text("Please set your API ID & Hash first.")
            return
        try:
            sent = await client.send_code_request(phone)
            rt.state = WizardState(
                step="wait_code",
                phone=phone,
                phone_code_hash=sent.phone_code_hash,
                code_digits="",
            )
            text, markup = _keypad_markup("")
            await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except PhoneNumberInvalidError:
            await msg.reply_text(
                "Invalid phone number. Include country code, e.g. <code>+919876543210</code>:",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="menu")]]),
            )
        except Exception as exc:  # noqa: BLE001
            await msg.reply_text(
                f"Failed sending code: {html.escape(str(exc))}",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Change API ID/Hash", callback_data="login:api")]]),
            )
        return

    if rt.state.step == "wait_code":
        cleaned = "".join(ch for ch in raw if ch.isdigit())
        if cleaned:
            rt.state.code_digits = cleaned
            text, markup = _keypad_markup(rt.state.code_digits)
            await msg.reply_text("Tap <b>✅ Submit</b> below to sign in:", parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if rt.state.step == "wait_2fa":
        password = msg.text or ""
        try:
            await msg.delete()
        except Exception:  # noqa: BLE001
            pass
        client = await _ensure_user_client(rt)
        if not client:
            return
        try:
            await client.sign_in(password=password)
            rt.store.set_string_session(StringSession.save(client.session))
            me = await client.get_me()
            rt.state = WizardState()
            text, markup = await _build_main_menu(rt)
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
            rt.state = WizardState()
            await context.bot.send_message(
                chat_id=msg.chat_id,
                text=f"Sign-in error: {html.escape(str(exc))}",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Main Menu", callback_data="menu")]]),
            )
        return

    if rt.state.step == "wait_custom_delay":
        parts = raw.split()
        if len(parts) != 2:
            await msg.reply_text("Send two numbers like <code>4 9</code>:", parse_mode=ParseMode.HTML)
            return
        try:
            rt.store.set_delay(float(parts[0]), float(parts[1]))
            rt.state = WizardState()
            text, markup = await _build_main_menu(rt)
            await msg.reply_text(
                f"✅ Delay updated to <code>{rt.store.min_delay}s – {rt.store.max_delay}s</code>!\n\n{text}",
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except ValueError as exc:
            await msg.reply_text(f"Invalid delay: {html.escape(str(exc))}")
        return

    if rt.state.step == "wait_manual_group":
        client = await _ensure_user_client(rt)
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
                rt.store.add_or_update(TargetGroup(id=pid, title=title, username=getattr(entity, "username", None)))
                added.append(f"<b>{html.escape(title)}</b> (<code>{pid}</code>)")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"<code>{html.escape(token)}</code>: {html.escape(str(exc))}")
        rt.state = WizardState()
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

    # --- IDLE MODE: TREAT MESSAGE / MEDIA / ALBUM AS BROADCAST DRAFT ---
    logged_in, _ = await _is_user_logged_in(rt)
    if not logged_in:
        await msg.reply_text(
            "Please log in your personal Telegram account first:",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔑 Login Personal Account", callback_data="login:start")]]),
        )
        return

    if msg.media_group_id:
        gid = msg.media_group_id
        rt.album_buffers.setdefault(gid, []).append(msg)
        if gid not in rt.album_tasks:
            rt.album_tasks[gid] = asyncio.create_task(_flush_album(rt, gid, msg.chat_id, context.application))
        return

    text, markup = _create_draft_card(rt, [msg])
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def _on_startup(app: Application) -> None:
    store = GroupStore(DATA_DIR / "groups.json")
    rt = AppRuntime(store=store)
    app.bot_data["rt"] = rt

    logged_in, label = await _is_user_logged_in(rt)
    bot_me = await app.bot.get_me()
    if logged_in:
        logger.info("Personal sender ready: %s | Control Bot: @%s", label, bot_me.username)
    else:
        logger.info("Control Bot online: @%s — open in Telegram and tap 'Login Personal Account'!", bot_me.username)


async def _on_shutdown(app: Application) -> None:
    rt: AppRuntime | None = app.bot_data.get("rt")
    if rt and rt.user_client:
        await rt.user_client.disconnect()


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
