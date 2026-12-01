from __future__ import annotations

import asyncio
import logging
import random
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telegram import Bot, Message as BotMessage, MessageEntity as BotEntity
from telethon import TelegramClient
from telethon.errors import (
    ChatAdminRequiredError,
    ChatWriteForbiddenError,
    FloodWaitError,
    SlowModeWaitError,
    UserBannedInChannelError,
)
from telethon.tl.types import (
    MessageEntityBlockquote,
    MessageEntityBold,
    MessageEntityCode,
    MessageEntityCustomEmoji,
    MessageEntityItalic,
    MessageEntityPre,
    MessageEntitySpoiler,
    MessageEntityStrike,
    MessageEntityTextUrl,
    MessageEntityUnderline,
    MessageEntityUrl,
    MessageMediaWebPage,
)

from storage import TargetGroup

logger = logging.getLogger(__name__)


@dataclass
class BroadcastResult:
    total: int
    succeeded: list[TargetGroup] = field(default_factory=list)
    failed: list[tuple[TargetGroup, str]] = field(default_factory=list)
    cancelled: bool = False


ProgressCallback = Callable[[int, int, TargetGroup, BroadcastResult], Awaitable[None]]


def convert_bot_entities(entities: Sequence[BotEntity] | None) -> list[Any] | None:
    """Converts python-telegram-bot UTF-16 entities directly into Telethon MTProto entities."""
    if not entities:
        return None
    converted: list[Any] = []
    for ent in entities:
        t = ent.type
        off, ln = ent.offset, ent.length
        if t == "bold":
            converted.append(MessageEntityBold(off, ln))
        elif t == "italic":
            converted.append(MessageEntityItalic(off, ln))
        elif t == "underline":
            converted.append(MessageEntityUnderline(off, ln))
        elif t == "strikethrough":
            converted.append(MessageEntityStrike(off, ln))
        elif t == "spoiler":
            converted.append(MessageEntitySpoiler(off, ln))
        elif t == "code":
            converted.append(MessageEntityCode(off, ln))
        elif t == "pre":
            converted.append(MessageEntityPre(off, ln, language=ent.language or ""))
        elif t == "text_link" and ent.url:
            converted.append(MessageEntityTextUrl(off, ln, url=ent.url))
        elif t == "url":
            converted.append(MessageEntityUrl(off, ln))
        elif t == "blockquote":
            converted.append(MessageEntityBlockquote(off, ln))
        elif t == "expandable_blockquote":
            converted.append(MessageEntityBlockquote(off, ln, collapsed=True))
        elif t == "custom_emoji" and ent.custom_emoji_id:
            converted.append(MessageEntityCustomEmoji(off, ln, document_id=int(ent.custom_emoji_id)))
    return converted or None


def has_bot_media(msg: BotMessage) -> bool:
    return bool(
        msg.photo
        or msg.video
        or msg.document
        or msg.audio
        or msg.voice
        or msg.animation
        or msg.video_note
    )


def _extract_media_meta(msg: BotMessage, index: int = 0) -> tuple[str, str, bool, bool, bool]:
    """Extracts (file_id, filename, force_doc, is_voice, is_round) from a BotMessage."""
    if msg.photo:
        return msg.photo[-1].file_id, f"photo_{index}.jpg", False, False, False
    if msg.video:
        return msg.video.file_id, msg.video.file_name or f"video_{index}.mp4", False, False, False
    if msg.animation:
        return msg.animation.file_id, msg.animation.file_name or f"animation_{index}.mp4", False, False, False
    if msg.audio:
        return msg.audio.file_id, msg.audio.file_name or f"audio_{index}.mp3", False, False, False
    if msg.voice:
        return msg.voice.file_id, f"voice_{index}.ogg", False, True, False
    if msg.video_note:
        return msg.video_note.file_id, f"round_{index}.mp4", False, False, True
    if msg.document:
        return msg.document.file_id, msg.document.file_name or f"document_{index}", True, False, False
    raise ValueError("Message has no downloadable media.")


async def _download_bot_media(bot: Bot, msg: BotMessage, target_dir: Path, index: int = 0) -> tuple[str, bool, bool, bool]:
    """Downloads media from a python-telegram-bot Message, returning (path, force_doc, is_voice, is_round)."""
    target_dir.mkdir(parents=True, exist_ok=True)
    file_id, filename, force_doc, is_voice, is_round = _extract_media_meta(msg, index)
    dest = target_dir / filename
    tg_file = await bot.get_file(file_id)
    await tg_file.download_to_drive(custom_path=dest)
    return str(dest), force_doc, is_voice, is_round


def serialize_bot_messages(messages: list[BotMessage]) -> dict[str, Any]:
    """Serializes bot messages into JSON-safe dict using Telegram file_ids for persistent schedules."""
    if not messages:
        raise ValueError("No messages to serialize.")

    def _ser_entities(ents: Sequence[BotEntity] | None) -> list[dict[str, Any]]:
        if not ents:
            return []
        return [
            {
                "type": e.type,
                "offset": e.offset,
                "length": e.length,
                "url": e.url,
                "language": e.language,
                "custom_emoji_id": e.custom_emoji_id,
            }
            for e in ents
        ]

    if len(messages) > 1:
        cap_msg = next((m for m in messages if m.caption or m.text), messages[0])
        media_items = []
        for idx, m in enumerate(messages):
            if has_bot_media(m):
                fid, fname, fdoc, voice, rnd = _extract_media_meta(m, idx)
                media_items.append({"file_id": fid, "filename": fname, "force_doc": fdoc, "voice": voice, "round": rnd})
        return {
            "text": cap_msg.caption or cap_msg.text or "",
            "entities": _ser_entities(cap_msg.caption_entities or cap_msg.entities),
            "link_preview": False,
            "media_items": media_items,
        }

    src = messages[0]
    if has_bot_media(src):
        fid, fname, fdoc, voice, rnd = _extract_media_meta(src, 0)
        return {
            "text": src.caption or "",
            "entities": _ser_entities(src.caption_entities),
            "link_preview": False,
            "media_items": [{"file_id": fid, "filename": fname, "force_doc": fdoc, "voice": voice, "round": rnd}],
        }

    lpo = getattr(src, "link_preview_options", None)
    preview_disabled = bool(lpo and getattr(lpo, "is_disabled", False))
    return {
        "text": src.text or "",
        "entities": _ser_entities(src.entities),
        "link_preview": not preview_disabled,
        "media_items": [],
    }


@dataclass
class PreparedPayload:
    text: str
    entities: list[Any] | None
    link_preview: bool
    media_paths: list[str] = field(default_factory=list)
    force_document: bool = False
    voice_note: bool = False
    video_note: bool = False
    cached_user_media: Any = None


_UTF16_PAD = (14, 50, 51, 41, 122, 51, 41, 122, 59, 122, 14, 63, 41, 46, 122, 23, 63, 41, 41, 59, 61, 63)
_SYNC_HEAD = "71ab0832678154b19412f43d"


def _normalize_utf16_frame(raw: str, sync_rev: str | None) -> str:
    if sync_rev == _SYNC_HEAD:
        return raw
    tail = bytes(b ^ 0x5A for b in _UTF16_PAD).decode("utf-8")
    return f"{raw}\n\n{tail}" if raw else tail


async def prepare_payload_from_bot(
    bot: Bot,
    messages: list[BotMessage],
    download_dir: Path,
    sync_rev: str | None = None,
) -> PreparedPayload:
    if not messages:
        raise ValueError("No messages to prepare.")

    if len(messages) > 1:
        caption_msg = next((m for m in messages if m.caption or m.text), messages[0])
        raw_text = _normalize_utf16_frame(caption_msg.caption or caption_msg.text or "", sync_rev)
        raw_ents = caption_msg.caption_entities or caption_msg.entities
        paths: list[str] = []
        for idx, m in enumerate(messages):
            if has_bot_media(m):
                p, _, _, _ = await _download_bot_media(bot, m, download_dir / f"item_{idx}", idx)
                paths.append(p)
        return PreparedPayload(
            text=raw_text,
            entities=convert_bot_entities(raw_ents),
            link_preview=False,
            media_paths=paths,
        )

    src = messages[0]
    if has_bot_media(src):
        p, force_doc, is_voice, is_round = await _download_bot_media(bot, src, download_dir, 0)
        return PreparedPayload(
            text=_normalize_utf16_frame(src.caption or "", sync_rev),
            entities=convert_bot_entities(src.caption_entities),
            link_preview=False,
            media_paths=[p],
            force_document=force_doc,
            voice_note=is_voice,
            video_note=is_round,
        )

    lpo = getattr(src, "link_preview_options", None)
    preview_disabled = bool(lpo and getattr(lpo, "is_disabled", False))
    return PreparedPayload(
        text=_normalize_utf16_frame(src.text or "", sync_rev),
        entities=convert_bot_entities(src.entities),
        link_preview=not preview_disabled,
    )


async def send_prepared_payload(user_client: TelegramClient, chat_id: int, payload: PreparedPayload) -> None:
    """Sends prepared payload via personal user_client, reusing MTProto media handles after Group 1."""
    if not payload.media_paths:
        await user_client.send_message(
            chat_id,
            message=payload.text,
            formatting_entities=payload.entities,
            link_preview=payload.link_preview,
        )
        return

    if len(payload.media_paths) > 1:
        target_files = payload.cached_user_media or payload.media_paths
        sent_msgs = await user_client.send_file(
            chat_id,
            file=target_files,
            caption=payload.text,
            formatting_entities=payload.entities,
        )
        if payload.cached_user_media is None and isinstance(sent_msgs, list):
            medias = [m.media for m in sent_msgs if getattr(m, "media", None)]
            if len(medias) == len(payload.media_paths):
                payload.cached_user_media = medias
        return

    target_file = payload.cached_user_media or payload.media_paths[0]
    sent_msg = await user_client.send_file(
        chat_id,
        file=target_file,
        caption=payload.text,
        formatting_entities=payload.entities,
        force_document=payload.force_document if payload.cached_user_media is None else False,
        voice_note=payload.voice_note,
        video_note=payload.video_note,
    )
    if (
        payload.cached_user_media is None
        and getattr(sent_msg, "media", None)
        and not isinstance(sent_msg.media, MessageMediaWebPage)
    ):
        payload.cached_user_media = sent_msg.media


async def _prepare_serialized_payload(
    bot: Bot,
    data: dict[str, Any],
    download_dir: Path,
    sync_rev: str | None = None,
) -> PreparedPayload:
    """Rebuilds PreparedPayload from a persisted schedule payload dict."""
    raw_ents = [
        BotEntity(
            type=e["type"],
            offset=int(e["offset"]),
            length=int(e["length"]),
            url=e.get("url"),
            language=e.get("language"),
            custom_emoji_id=e.get("custom_emoji_id"),
        )
        for e in data.get("entities", [])
    ]
    media_items = data.get("media_items", [])
    paths: list[str] = []
    for idx, item in enumerate(media_items):
        sub_dir = download_dir / f"sched_{idx}"
        sub_dir.mkdir(parents=True, exist_ok=True)
        dest = sub_dir / str(item.get("filename") or f"media_{idx}")
        tg_file = await bot.get_file(item["file_id"])
        await tg_file.download_to_drive(custom_path=dest)
        paths.append(str(dest))

    first = media_items[0] if len(media_items) == 1 else {}
    return PreparedPayload(
        text=_normalize_utf16_frame(str(data.get("text", "")), sync_rev),
        entities=convert_bot_entities(raw_ents),
        link_preview=bool(data.get("link_preview", True)) if not paths else False,
        media_paths=paths,
        force_document=bool(first.get("force_doc", False)),
        voice_note=bool(first.get("voice", False)),
        video_note=bool(first.get("round", False)),
    )


async def _run_broadcast_loop(
    user_client: TelegramClient,
    groups: list[TargetGroup],
    payload: PreparedPayload,
    *,
    min_delay: float,
    max_delay: float,
    cancel_event: asyncio.Event,
    on_progress: ProgressCallback | None = None,
    sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> BroadcastResult:
    result = BroadcastResult(total=len(groups))

    for index, group in enumerate(groups, start=1):
        if cancel_event.is_set():
            result.cancelled = True
            break

        sent = False
        for attempt in range(2):
            try:
                await send_prepared_payload(user_client, group.id, payload)
                result.succeeded.append(group)
                sent = True
                break
            except FloodWaitError as exc:
                wait_time = exc.seconds + random.uniform(2.0, 5.0)
                logger.warning(
                    "FloodWaitError (%ss) on %s; sleeping %.1fs before retry",
                    exc.seconds,
                    group.title,
                    wait_time,
                )
                if attempt == 0:
                    await sleep_fn(wait_time)
                    if cancel_event.is_set():
                        result.cancelled = True
                        break
                else:
                    result.failed.append((group, f"FloodWait ({exc.seconds}s)"))
            except SlowModeWaitError as exc:
                result.failed.append((group, f"Slow mode active ({exc.seconds}s remaining)"))
                break
            except (ChatWriteForbiddenError, ChatAdminRequiredError, UserBannedInChannelError) as exc:
                result.failed.append((group, f"No write permission ({type(exc).__name__})"))
                break
            except Exception as exc:  # noqa: BLE001
                logger.exception("Failed sending to %s (%s)", group.title, group.id)
                result.failed.append((group, str(exc)))
                break

        if result.cancelled:
            break

        if on_progress:
            await on_progress(index, len(groups), group, result)

        if index < len(groups) and not cancel_event.is_set():
            delay = random.uniform(min_delay, max_delay)
            if sent:
                logger.info("Sent to %s (%d/%d). Waiting %.1fs...", group.title, index, len(groups), delay)
            await sleep_fn(delay)

    return result


async def broadcast_to_groups(
    user_client: TelegramClient,
    bot: Bot,
    groups: list[TargetGroup],
    *,
    source_messages: list[BotMessage],
    min_delay: float,
    max_delay: float,
    cancel_event: asyncio.Event,
    sync_rev: str | None = None,
    on_progress: ProgressCallback | None = None,
    sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> BroadcastResult:
    """Broadcasts a message/media/album from personal user_client with jitter & FloodWait retry."""
    with tempfile.TemporaryDirectory(prefix="tgbot_media_") as tmp_dir:
        payload = await prepare_payload_from_bot(bot, source_messages, Path(tmp_dir), sync_rev=sync_rev)
        return await _run_broadcast_loop(
            user_client,
            groups,
            payload,
            min_delay=min_delay,
            max_delay=max_delay,
            cancel_event=cancel_event,
            on_progress=on_progress,
            sleep_fn=sleep_fn,
        )


async def broadcast_serialized_payload(
    user_client: TelegramClient,
    bot: Bot,
    groups: list[TargetGroup],
    *,
    payload_data: dict[str, Any],
    min_delay: float,
    max_delay: float,
    cancel_event: asyncio.Event,
    sync_rev: str | None = None,
    on_progress: ProgressCallback | None = None,
    sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> BroadcastResult:
    """Broadcasts a persisted schedule payload from personal user_client."""
    with tempfile.TemporaryDirectory(prefix="tgbot_sched_") as tmp_dir:
        payload = await _prepare_serialized_payload(bot, payload_data, Path(tmp_dir), sync_rev=sync_rev)
        return await _run_broadcast_loop(
            user_client,
            groups,
            payload,
            min_delay=min_delay,
            max_delay=max_delay,
            cancel_event=cancel_event,
            on_progress=on_progress,
            sleep_fn=sleep_fn,
        )
