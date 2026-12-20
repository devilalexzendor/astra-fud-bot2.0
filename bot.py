"""Telegram file-intake bot with manual admin modification workflow."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import html
import logging
import os
import re
import sys
import threading
import time
from dataclasses import dataclass

from dotenv import load_dotenv
import httpx
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ChatMemberStatus
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from storage import RequestStore, extract_user_id_from_text

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BotConfig:
    """Runtime configuration loaded from environment variables."""

    token: str
    admin_chat_id: int
    process_time_minutes: int = 10
    store_path: str = "pending_requests.json"
    required_channel: str = ""
    required_channel_link: str = ""
    storage_channel: str = ""
    owner_username: str = "@ASTRAFUDBOT"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"

    @classmethod
    def from_env(cls) -> BotConfig:
        load_dotenv()
        token = os.getenv("BOT_TOKEN", "").strip()
        if not token:
            raise ValueError("BOT_TOKEN is required in .env or environment.")

        raw_admin_id = os.getenv("ADMIN_CHAT_ID", "").strip()
        if not raw_admin_id:
            raise ValueError("ADMIN_CHAT_ID is required in .env or environment.")
        try:
            admin_chat_id = int(raw_admin_id)
        except ValueError as exc:
            raise ValueError("ADMIN_CHAT_ID must be a numeric Telegram chat ID.") from exc

        raw_minutes = os.getenv("PROCESS_TIME_MINUTES", "10").strip()
        process_time_minutes = int(raw_minutes) if raw_minutes.isdigit() else 10

        store_path = os.getenv("STORE_PATH", "pending_requests.json").strip()
        required_channel = os.getenv("REQUIRED_CHANNEL", "").strip()
        required_channel_link = os.getenv("REQUIRED_CHANNEL_LINK", "").strip()
        if not required_channel_link and required_channel.startswith("@"):
            required_channel_link = f"https://t.me/{required_channel.lstrip('@')}"
        storage_channel = os.getenv("STORAGE_CHANNEL", "").strip()
        owner_username = os.getenv("OWNER_USERNAME", "@ASTRAFUDBOT").strip() or "@ASTRAFUDBOT"
        gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
        gemini_model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
        openai_api_key = os.getenv("OPENAI_API_KEY", "").strip()
        openai_base_url = (
            os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/")
            or "https://api.openai.com/v1"
        )
        openai_model = os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"

        return cls(
            token=token,
            admin_chat_id=admin_chat_id,
            process_time_minutes=process_time_minutes,
            store_path=store_path or "pending_requests.json",
            required_channel=required_channel,
            required_channel_link=required_channel_link,
            storage_channel=storage_channel,
            owner_username=owner_username,
            gemini_api_key=gemini_api_key,
            gemini_model=gemini_model,
            openai_api_key=openai_api_key,
            openai_base_url=openai_base_url,
            openai_model=openai_model,
        )


ALLOWED_MEMBER_STATUSES = {
    ChatMemberStatus.MEMBER,
    ChatMemberStatus.ADMINISTRATOR,
    ChatMemberStatus.OWNER,
    "member",
    "administrator",
    "creator",
}


async def is_user_in_channel(
    bot,
    required_channel: str,
    user_id: int,
    store: RequestStore | None = None,
) -> bool:
    """Return True if force-join is disabled, user is a member, or user requested to join."""
    if not required_channel:
        return True
    if store and store.has_join_requested(user_id):
        return True
    try:
        member = await bot.get_chat_member(chat_id=required_channel, user_id=user_id)
        return member.status in ALLOWED_MEMBER_STATUSES
    except TelegramError as exc:
        logger.warning("Channel membership check failed for user %s: %s", user_id, exc)
        return False


async def resolve_channel_invite_link(
    bot,
    config: BotConfig,
    bot_data: dict,
) -> str:
    """Return configured invite link or fetch/cache one from the required channel."""
    if config.required_channel_link:
        return config.required_channel_link
    cached = bot_data.get("cached_invite_link")
    if cached:
        return cached
    if not config.required_channel:
        return ""
    try:
        chat = await bot.get_chat(chat_id=config.required_channel)
        link = chat.invite_link or await bot.export_chat_invite_link(
            chat_id=config.required_channel
        )
        if link:
            bot_data["cached_invite_link"] = link
            return link
    except TelegramError as exc:
        logger.warning("Could not fetch invite link for %s: %s", config.required_channel, exc)
    return ""


def _build_join_keyboard(invite_link: str) -> InlineKeyboardMarkup:
    buttons = []
    if invite_link:
        buttons.append(
            [InlineKeyboardButton("Join / Request Channel", url=invite_link)]
        )
    buttons.append(
        [InlineKeyboardButton("I Joined / Verify", callback_data="verify_join")]
    )
    return InlineKeyboardMarkup(buttons)


async def ensure_channel_joined(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Check membership/join-request and send the join prompt if not yet verified."""
    message = update.message
    user = update.effective_user
    if not message or not user:
        return False

    config: BotConfig = context.bot_data["config"]
    store: RequestStore | None = context.bot_data.get("store")
    if is_admin_user(user.id, config, store) or not config.required_channel:
        return True

    verified_cache: dict[int, float] = context.bot_data.setdefault("verified_users", {})
    cached_at = verified_cache.get(user.id)
    if cached_at and (time.monotonic() - cached_at) < VERIFIED_CACHE_TTL:
        return True

    if await is_user_in_channel(context.bot, config.required_channel, user.id, store):
        verified_cache[user.id] = time.monotonic()
        return True

    invite_link = await resolve_channel_invite_link(context.bot, config, context.bot_data)
    await message.reply_text(
        "Please join (or send a join request to) our channel first to use this bot.",
        reply_markup=_build_join_keyboard(invite_link),
    )
    return False


async def handle_chat_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Record join requests to the force-join channel so users pass verification."""
    join_req = update.chat_join_request
    if not join_req or not join_req.from_user:
        return

    config: BotConfig = context.bot_data["config"]
    store: RequestStore | None = context.bot_data.get("store")
    if not config.required_channel or not store:
        return

    if str(join_req.chat.id) == str(config.required_channel):
        store.mark_join_requested(join_req.from_user.id)
        logger.info("Recorded join request from user %s", join_req.from_user.id)


async def verify_join_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the 'I Joined / Verify' inline button."""
    query = update.callback_query
    if not query or not query.from_user:
        return

    config: BotConfig = context.bot_data["config"]
    store: RequestStore | None = context.bot_data.get("store")
    joined = await is_user_in_channel(
        context.bot, config.required_channel, query.from_user.id, store
    )
    if joined:
        context.bot_data.setdefault("verified_users", {})[query.from_user.id] = time.monotonic()
        await query.answer("Verified!")
        if store:
            store.record_user(
                user_id=query.from_user.id,
                full_name=getattr(query.from_user, "full_name", "") or "User",
                username=getattr(query.from_user, "username", "") or "",
            )
        newly_claimed, credits = await _complete_onboarding(query.from_user, context)
        await query.edit_message_text(
            format_welcome_message(query.from_user, credits, newly_claimed)
        )
    else:
        await query.answer(
            "You have not joined or requested the channel yet. Please do that first!",
            show_alert=True,
        )


ADMIN_TARGET_PATTERN = re.compile(
    r"^\s*(?:/(?:send|reply)(?:@\w+)?\s+)?(\d{5,15})(?:\s+([\s\S]*))?$",
    re.IGNORECASE,
)


def parse_admin_target(text: str | None) -> tuple[int | None, str]:
    """Extract a target user_id and remaining message/caption from admin text."""
    if not text:
        return None, ""
    match = ADMIN_TARGET_PATTERN.match(text)
    if not match:
        return None, ""
    return int(match.group(1)), (match.group(2) or "").strip()


def _describe_file(message: Message) -> str:
    """Return a readable description of the uploaded file or media."""
    doc = getattr(message, "document", None)
    if doc:
        name = getattr(doc, "file_name", None) or "Document"
        return f"Document: {name}"
    if getattr(message, "photo", None):
        return "Photo"
    if getattr(message, "video", None):
        return "Video"
    if getattr(message, "audio", None):
        return "Audio"
    if getattr(message, "voice", None):
        return "Voice message"
    return "File"


async def _deliver_to_user(
    message: Message,
    context: ContextTypes.DEFAULT_TYPE,
    user_chat_id: int,
    *,
    text_override: str | None = None,
    caption_override: str | None = None,
    reply_to_user_msg_id: int | None = None,
) -> None:
    """Send text or a copied media/file message to the target user."""
    store: RequestStore | None = context.bot_data.get("store")
    try:
        if text_override is not None:
            await context.bot.send_message(
                chat_id=user_chat_id,
                text=text_override,
                reply_to_message_id=reply_to_user_msg_id,
            )
            if store:
                store.add_user_history(user_chat_id, "admin_chat", text_override)
            await message.reply_text(f"Sent back to user {user_chat_id}.")
        else:
            anim_tasks: dict[int, asyncio.Task] = context.bot_data.get("anim_tasks", {})
            old_task = anim_tasks.pop(user_chat_id, None)
            if old_task and not old_task.done():
                old_task.cancel()

            await message.copy(
                chat_id=user_chat_id,
                caption=caption_override or "Your modified file is ready!",
                reply_to_message_id=reply_to_user_msg_id,
            )
            if store:
                store.add_user_history(
                    user_chat_id,
                    "admin_file",
                    f"{_describe_file(message)}"
                    + (f" ({caption_override})" if caption_override else ""),
                )
                remaining = store.add_credits(user_chat_id, -1)
                await message.reply_text(
                    f"Sent back to user {user_chat_id}. (-1 credit, remaining: {remaining})"
                )
            else:
                await message.reply_text(f"Sent back to user {user_chat_id}.")
    except TelegramError as exc:
        await message.reply_text(f"Failed to send to user {user_chat_id}: {exc}")


def is_admin_user(
    user_id: int, config: BotConfig, store: RequestStore | None = None
) -> bool:
    """Return True if user_id is the owner or a promoted admin."""
    return user_id == config.admin_chat_id or (
        store is not None and store.is_admin(user_id)
    )


def get_all_admins(
    config: BotConfig, store: RequestStore | None = None
) -> list[int]:
    """Return all admin chat IDs (owner first, then promoted admins)."""
    admins = [config.admin_chat_id]
    if store:
        for uid in store.list_admins():
            if uid not in admins:
                admins.append(uid)
    return admins


def _record_sender(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Record a non-admin user in the store for /users listing."""
    user = update.effective_user
    config: BotConfig | None = context.bot_data.get("config")
    store: RequestStore | None = context.bot_data.get("store")
    if not user or not config or not store:
        return
    if is_admin_user(user.id, config, store):
        return
    store.record_user(
        user_id=user.id,
        full_name=getattr(user, "full_name", "") or "User",
        username=getattr(user, "username", "") or "",
    )


def _build_main_reply_keyboard(is_admin: bool) -> ReplyKeyboardMarkup:
    """Build the persistent bottom keyboard with quick command buttons."""
    if is_admin:
        rows = [
            [KeyboardButton("👥 Users List"), KeyboardButton("🚪 Exit Chat")],
            [KeyboardButton("🎟 Create Redeem Code"), KeyboardButton("💎 Plans & Pricing")],
            [KeyboardButton("💳 Credits"), KeyboardButton("🎁 Referral")],
            [KeyboardButton("📢 Broadcast All"), KeyboardButton("🤖 AI Auto-Reply")],
            [KeyboardButton("❓ Help")],
        ]
    else:
        rows = [
            [KeyboardButton("📁 Send APK"), KeyboardButton("💳 Credits")],
            [KeyboardButton("🎟 Redeem Code"), KeyboardButton("🎁 Referral")],
            [KeyboardButton("💎 Plans & Pricing"), KeyboardButton("❓ Help")],
            [KeyboardButton("📞 Contact Owner")],
        ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


VERIFIED_CACHE_TTL = 15

PROCESSING_FRAMES = [
    (
        "<b>🌌 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃\n"
        "✅ File Received Successfully!\n"
        "⏳ Processing Time: ~ 5-10 Minutes\n"
        "⚡ Please Wait.\n"
        "💎 Stay Tuned!\n"
        "✦ 𝐓𝐇𝐀𝐍𝐊 𝐘𝐎𝐔 𝐅𝐎𝐑 𝐂𝐇𝐎𝐎𝐒𝐈𝐍𝐆 𝐔𝐒</b>"
    ),
    (
        "<b>✨ 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃\n"
        "☑️ File Received Successfully!\n"
        "⌛ Processing Time: ~ 5-10 Minutes\n"
        "⚡ Please Wait..\n"
        "💠 Stay Tuned!\n"
        "✦ 𝐓𝐇𝐀𝐍𝐊 𝐘𝐎𝐔 𝐅𝐎𝐑 𝐂𝐇𝐎𝐎𝐒𝐈𝐍𝐆 𝐔𝐒</b>"
    ),
    (
        "<b>🚀 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃\n"
        "✅ File Received Successfully!\n"
        "⏳ Processing Time: ~ 5-10 Minutes\n"
        "⚡ Please Wait...\n"
        "💎 Stay Tuned!\n"
        "✦ 𝐓𝐇𝐀𝐍𝐊 𝐘𝐎𝐔 𝐅𝐎𝐑 𝐂𝐇𝐎𝐎𝐒𝐈𝐍𝐆 𝐔𝐒</b>"
    ),
]


async def _animate_processing_message(
    status_msg,
    user_chat_id: int,
    active_animations: dict[int, asyncio.Task],
    cycles: int = 4,
    interval: float = 1.5,
) -> None:
    """Cycle emojis in the status message so it animates live in Telegram."""
    try:
        for step in range(1, cycles + 1):
            await asyncio.sleep(interval)
            frame = PROCESSING_FRAMES[step % len(PROCESSING_FRAMES)]
            await status_msg.edit_text(frame, parse_mode="HTML")
    except asyncio.CancelledError:
        pass
    except TelegramError:
        pass
    finally:
        if active_animations.get(user_chat_id) is asyncio.current_task():
            active_animations.pop(user_chat_id, None)


def _format_user_label(message: Message) -> str:
    user = message.from_user
    if not user:
        return "Unknown user"
    full_name = user.full_name or "User"
    username = f"@{user.username}" if user.username else "no username"
    return f"{full_name} ({username})"


def format_welcome_message(
    user,
    credits: int,
    newly_claimed: bool = False,
) -> str:
    """Build the ASTRA FUD welcome message with user details and credit info."""
    first_name = (
        getattr(user, "first_name", None)
        or getattr(user, "full_name", None)
        or "User"
    )
    full_name = getattr(user, "full_name", None) or first_name
    username = getattr(user, "username", None)
    username_line = f"@{username}" if username else "No username"
    user_id = getattr(user, "id", "N/A")

    credit_banner = (
        "🎁 YOU GOT 1 CREDIT FREE!\n"
        if newly_claimed
        else f"💳 Available Credits: {credits}\n"
    )

    return (
        "🌌 ✦ 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃 ✦ 🌌\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "💎 𝐏𝐑𝐈𝐕𝐀𝐂𝐘 • 𝐒𝐄𝐂𝐔𝐑𝐈𝐓𝐘 • 𝐏𝐄𝐑𝐅𝐎𝐑𝐌𝐀𝐍𝐂𝐄\n"
        f"👋 Welcome, {first_name}!\n"
        f"{credit_banner}"
        "🚀 You're now connected to ASTRA FUD —\n"
        "✨ A smarter experience built around privacy and simplicity.\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "👤 𝐘𝐎𝐔𝐑 𝐃𝐄𝐓𝐀𝐈𝐋𝐒\n"
        f"├ 🪪 Name: {full_name}\n"
        f"├ 🔗 Username: {username_line}\n"
        f"├ 🆔 User ID: {user_id}\n"
        f"└ 💰 Credits: {credits}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "💠 ◈ 𝐄𝐗𝐂𝐋𝐔𝐒𝐈𝐕𝐄 𝐅𝐄𝐀𝐓𝐔𝐑𝐄𝐒\n"
        "🎁 𝐑𝐄𝐅𝐄𝐑𝐑𝐀𝐋 𝐏𝐑𝐎𝐆𝐑𝐀𝐌\n"
        "├ 🎯 Invite 1 User\n"
        "└ 💰 Earn 1 Credit\n"
        "🔐 𝐏𝐑𝐈𝐕𝐀𝐂𝐘 𝐏𝐑𝐎𝐓𝐄𝐂𝐓𝐈𝐎𝐍\n"
        "├ 🛡 Your Messages Stay Private\n"
        "└ 🔒 End-to-End Encryption*\n"
        "👑 𝐏𝐑𝐄𝐌𝐈𝐔𝐌 𝐀𝐒𝐒𝐔𝐑𝐀𝐍𝐂𝐄\n"
        "├ ⚡️ Fast & Seamless Experience\n"
        "└ 🏆 10-Day Warranty\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "🚀 ◈ 𝐘𝐎𝐔𝐑 𝐍𝐄𝐗𝐓 𝐌𝐎𝐕𝐄\n"
        "🎯 Start Exploring\n"
        "🎁 Invite Your Friends\n"
        "💎 Experience ASTRA\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "      ✨ 𝐁𝐔𝐈𝐋𝐓 𝐅𝐎𝐑 𝐄𝐗𝐂𝐄𝐋𝐋𝐄𝐍𝐂𝐄 ✨\n\n"
        "         © 2026 • 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃\n\n"
        "💬 Send a message to chat, or use /apk to submit a file!"
    )


async def _complete_onboarding(user, context: ContextTypes.DEFAULT_TYPE) -> tuple[bool, int]:
    """Grant welcome credit and finalize any pending referral once user is verified."""
    store: RequestStore | None = context.bot_data.get("store")
    if not store:
        return True, 1

    newly_claimed, credits = store.claim_welcome_credit(user.id)
    referrer_id, ref_credits = store.finalize_referral(user.id)
    if referrer_id:
        try:
            await context.bot.send_message(
                chat_id=referrer_id,
                text=(
                    "🎉 Someone joined using your referral link!\n"
                    f"🎁 You earned +1 credit!\n"
                    f"💳 Total Credits: {ref_credits}"
                ),
            )
        except TelegramError as exc:
            logger.warning("Failed to notify referrer %s: %s", referrer_id, exc)
    return newly_claimed, credits


async def _get_referral_link(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> str:
    username = getattr(context.bot, "username", None)
    if not username and hasattr(context.bot, "get_me"):
        try:
            me = await context.bot.get_me()
            username = getattr(me, "username", None)
        except TelegramError:
            username = None
    if username:
        return f"https://t.me/{username}?start=ref_{user_id}"
    return f"ref_{user_id}"


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start by tracking referrals, checking channel join, and welcoming user."""
    if not update.message or not update.effective_user:
        return
    _record_sender(update, context)

    store: RequestStore | None = context.bot_data.get("store")
    args = getattr(context, "args", None) or []
    if store and args and args[0].startswith("ref_"):
        raw_ref = args[0][4:]
        if raw_ref.isdigit():
            store.set_pending_referrer(update.effective_user.id, int(raw_ref))

    if not await ensure_channel_joined(update, context):
        return

    newly_claimed, credits = await _complete_onboarding(update.effective_user, context)
    config: BotConfig = context.bot_data["config"]
    store = context.bot_data.get("store")
    is_admin = is_admin_user(update.effective_user.id, config, store)
    await update.message.reply_text(
        format_welcome_message(update.effective_user, credits, newly_claimed),
        reply_markup=_build_main_reply_keyboard(is_admin),
    )


async def apk_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Unlock file/APK upload mode for the user via `/apk`."""
    if not update.message or not update.effective_user or not update.effective_chat:
        return
    _record_sender(update, context)
    if not await ensure_channel_joined(update, context):
        return

    store: RequestStore = context.bot_data["store"]
    if store.get_credits(update.effective_chat.id) < 1:
        await update.message.reply_text(
            "❌ You have 0 credits left!\n"
            "Invite a friend with /referral to earn +1 credit, or check /credits."
        )
        return

    store.set_awaiting_apk(update.effective_chat.id, True)
    await update.message.reply_text(
        "📁 <b>Ready! Send your APK/file now.</b>\n"
        "<i>(1 credit will be deducted when your modified file is delivered.)</i>",
        parse_mode="HTML",
    )


async def myid_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Return the sender's Telegram chat ID to help configure ADMIN_CHAT_ID."""
    if not update.message or not update.effective_chat:
        return
    await update.message.reply_text(f"Your Chat ID is: {update.effective_chat.id}")


async def handle_user_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Acknowledge a user's file with 10-minute ETA and forward it to the admin."""
    message = update.message
    if not message or not update.effective_chat:
        return

    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]

    if is_admin_user(update.effective_chat.id, config, store):
        if context.user_data.pop("awaiting_broadcast", None):
            await _broadcast_to_all_users(message, context, source_message=message)
            return
        if message.reply_to_message:
            await handle_admin_reply(update, context)
            return
        target_id, remainder = parse_admin_target(message.caption)
        if target_id:
            await _deliver_to_user(
                message,
                context,
                target_id,
                caption_override=remainder or "Your modified file is ready!",
            )
            return
        active_id = store.get_active_chat(update.effective_chat.id)
        if active_id:
            await _deliver_to_user(
                message,
                context,
                active_id,
                caption_override=message.caption or "Your modified file is ready!",
            )
            return
        await message.reply_text(
            "To send a modified file back to a user, use /users to pick a user, "
            "reply to their forwarded message, or put their User ID in the caption."
        )
        return

    _record_sender(update, context)
    if not await ensure_channel_joined(update, context):
        return

    if not store.is_awaiting_apk(update.effective_chat.id):
        await message.reply_text(
            "📁 To submit an APK/file for modification, please send /apk first!"
        )
        return

    if store.get_credits(update.effective_chat.id) < 1:
        await message.reply_text(
            "❌ You have 0 credits left!\n"
            "Invite a friend with /referral to earn +1 credit, or check /credits."
        )
        return

    store.set_awaiting_apk(update.effective_chat.id, False)
    status_msg = await message.reply_text(PROCESSING_FRAMES[0], parse_mode="HTML")
    if status_msg is not None and hasattr(status_msg, "edit_text"):
        anim_tasks: dict[int, asyncio.Task] = context.bot_data.setdefault("anim_tasks", {})
        old_task = anim_tasks.pop(update.effective_chat.id, None)
        if old_task and not old_task.done():
            old_task.cancel()
        anim_tasks[update.effective_chat.id] = asyncio.create_task(
            _animate_processing_message(
                status_msg, update.effective_chat.id, anim_tasks
            )
        )

    user_label = _format_user_label(message)
    username = message.from_user.username if message.from_user and message.from_user.username else ""
    admin_caption = (
        f"New file received\n"
        f"From: {user_label}\n"
        f"User ID: {update.effective_chat.id}\n\n"
        f"Reply to this message with the modified file to send it back."
    )
    for admin_id in get_all_admins(config, store):
        admin_active = store.get_active_chat(admin_id)
        if admin_active is not None and admin_active != update.effective_chat.id:
            continue
        try:
            forwarded = await message.copy(
                chat_id=admin_id,
                caption=admin_caption,
            )
            store.save_mapping(
                admin_message_id=forwarded.message_id,
                user_chat_id=update.effective_chat.id,
                user_message_id=message.message_id,
                username=username,
            )
        except TelegramError as exc:
            logger.warning("Failed to forward file to admin %s: %s", admin_id, exc)

    storage_msg_id: int | None = None
    if config.storage_channel:
        storage_caption = (
            f"Stored file\n"
            f"From: {user_label}\n"
            f"User ID: {update.effective_chat.id}"
        )
        try:
            stored_msg = await message.copy(
                chat_id=config.storage_channel,
                caption=storage_caption,
            )
            storage_msg_id = getattr(stored_msg, "message_id", None)
        except TelegramError as exc:
            logger.warning("Failed to copy file to STORAGE_CHANNEL %s: %s", config.storage_channel, exc)

    store.add_user_history(
        update.effective_chat.id,
        "user_file",
        _describe_file(message),
        storage_message_id=storage_msg_id,
    )


async def handle_admin_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route the admin's reply (modified file or text) back to the original user."""
    message = update.message
    if not message or not update.effective_chat or not message.reply_to_message:
        return

    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]

    if not is_admin_user(update.effective_chat.id, config, store):
        await message.reply_text("Please send /apk first if you want to submit a file.")
        return

    replied_id = message.reply_to_message.message_id
    record = store.get_mapping(replied_id)
    user_chat_id = (
        record["user_chat_id"]
        if record
        else extract_user_id_from_text(
            message.reply_to_message.caption or message.reply_to_message.text
        )
    )

    if not user_chat_id:
        await message.reply_text(
            "Could not find the original user for this message. "
            "Please reply directly to a forwarded file notification."
        )
        return

    reply_to_user_msg_id = record["user_message_id"] if record else None

    if message.text and not (
        message.document or message.photo or message.video or message.audio or message.voice
    ):
        await _deliver_to_user(
            message,
            context,
            user_chat_id,
            text_override=message.text,
            reply_to_user_msg_id=reply_to_user_msg_id,
        )
    else:
        await _deliver_to_user(
            message,
            context,
            user_chat_id,
            caption_override=message.caption or "Your modified file is ready!",
            reply_to_user_msg_id=reply_to_user_msg_id,
        )


async def _generate_ai_reply(
    user_id: int,
    user_message: str,
    config: BotConfig,
    store: RequestStore,
) -> str | None:
    """Generate a concise AI assistant reply for a user when admin is away."""
    if not config.gemini_api_key and not config.openai_api_key:
        return None

    credits = store.get_credits(user_id)
    history = store.get_user_history(user_id)[-6:]
    history_lines = []
    for entry in history:
        role = "User" if entry["direction"].startswith("user_") else "Admin"
        history_lines.append(f"{role}: {entry['content']}")
    history_context = "\n".join(history_lines) if history_lines else "No prior messages."

    system_prompt = (
        f"You are the real human owner/admin of 🌌 ASTRA FUD (handle: {config.owner_username}), replying directly to a customer on Telegram. "
        "IMPORTANT: Sound 100% like a real, friendly human admin — NEVER sound like an AI, chatbot, or customer-care script. "
        "Do NOT use robotic phrases like 'I am here to help', 'How may I assist you', or numbered corporate lists. "
        "Match the user's language (casual Hinglish, Hindi, or English — e.g. 'Haan bhai', 'Bilkul', 'Bhej do', 'Sure bro'). "
        "Keep replies short (1-3 lines), natural, and use pretty emojis tastefully (✨🚀💎🔥😎👍). "
        "Do not use HTML or markdown tags in your text.\n"
        "Facts you know:\n"
        "- /start gives 1 free welcome credit.\n"
        f"- /apk submits an APK/file for modification (1 credit, takes ~{config.process_time_minutes} min).\n"
        "- /plans shows pricing, /credits checks balance, /redeem <code> claims a code, /referral gives +1 credit per invite.\n"
        f"- For custom deals/payments, tell them to message {config.owner_username} or use /contact.\n"
        f"- This user currently has {credits} credit(s)."
    )

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            if config.gemini_api_key:
                url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{config.gemini_model}:generateContent?key={config.gemini_api_key}"
                )
                payload = {
                    "system_instruction": {"parts": [{"text": system_prompt}]},
                    "contents": [
                        {
                            "role": "user",
                            "parts": [
                                {
                                    "text": (
                                        f"Recent conversation:\n{history_context}\n\n"
                                        f"Latest user message:\n{user_message}"
                                    )
                                }
                            ],
                        }
                    ],
                    "generationConfig": {"temperature": 0.6, "maxOutputTokens": 250},
                }
                resp = await client.post(url, json=payload)
                resp.raise_for_status()
                data = resp.json()
                candidates = data.get("candidates") or []
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts") or []
                    text = "".join(p.get("text", "") for p in parts).strip()
                    if text:
                        return text
                return None

            if config.openai_api_key:
                url = f"{config.openai_base_url}/chat/completions"
                headers = {"Authorization": f"Bearer {config.openai_api_key}"}
                payload = {
                    "model": config.openai_model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {
                            "role": "user",
                            "content": (
                                f"Recent conversation:\n{history_context}\n\n"
                                f"Latest user message:\n{user_message}"
                            ),
                        },
                    ],
                    "temperature": 0.6,
                    "max_tokens": 250,
                }
                resp = await client.post(url, headers=headers, json=payload)
                resp.raise_for_status()
                data = resp.json()
                choices = data.get("choices") or []
                if choices:
                    text = (choices[0].get("message", {}).get("content") or "").strip()
                    if text:
                        return text
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        logger.warning("AI reply generation failed: %s", exc)
    return None


def _ai_status_keyboard(enabled: bool) -> InlineKeyboardMarkup:
    label = "🔴 Turn AI OFF" if enabled else "🟢 Turn AI ON"
    action = "ai_toggle:off" if enabled else "ai_toggle:on"
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=action)]])


async def ai_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command `/ai [on|off]` to toggle AI auto-reply when admin is away."""
    message = update.message
    if not message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    if not is_admin_user(update.effective_chat.id, config, store):
        await ensure_channel_joined(update, context)
        return

    args = getattr(context, "args", None) or []
    arg = args[0].strip().lower() if args else ""
    has_key = bool(config.gemini_api_key or config.openai_api_key)

    if arg in {"on", "enable", "start"}:
        if not has_key:
            await message.reply_text(
                "🌌 ✦ 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃 — 𝐀𝐈 𝐒𝐄𝐓𝐔𝐏 ✦ 🌌\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "⚠️ 𝐀𝐏𝐈 𝐊𝐞𝐲 𝐌𝐢𝐬𝐬𝐢𝐧𝐠!\n"
                "🔑 Set `GEMINI_API_KEY` (or `OPENAI_API_KEY`) in `.env` / Render Environment Variables first."
            )
            return
        store.set_ai_enabled(True)
        await message.reply_text(
            "🌌 ✦ 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃 — 𝐀𝐈 𝐌𝐎𝐃𝐄 ✦ 🌌\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🤖 𝐀𝐈 𝐀𝐮𝐭𝐨-𝐑𝐞𝐩𝐥𝐲: 𝐎𝐍 🟢\n"
            "✨ Jab aap 1-on-1 chat me nahi honge, AI khud users se pyaar se baat karega!"
        )
        return

    if arg in {"off", "disable", "stop"}:
        store.set_ai_enabled(False)
        await message.reply_text(
            "🌌 ✦ 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃 — 𝐀𝐈 𝐌𝐎𝐃𝐄 ✦ 🌌\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🔴 𝐀𝐈 𝐀𝐮𝐭𝐨-𝐑𝐞𝐩𝐥𝐲: 𝐎𝐅𝐅\n"
            "💬 Ab sirf aap manually reply karenge."
        )
        return

    enabled = store.is_ai_enabled()
    key_note = "✅ 𝐀𝐏𝐈 𝐊𝐞𝐲 𝐂𝐨𝐧𝐧𝐞𝐜𝐭𝐞𝐝" if has_key else "⚠️ 𝐌𝐢𝐬𝐬𝐢𝐧𝐠 GEMINI_API_KEY / OPENAI_API_KEY"
    await message.reply_text(
        "🌌 ✦ 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃 — 𝐀𝐈 𝐌𝐎𝐃𝐄 ✦ 🌌\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🤖 𝐒𝐭𝐚𝐭𝐮𝐬: {'𝐎𝐍 🟢' if enabled else '𝐎𝐅𝐅 🔴'}\n"
        f"🔑 {key_note}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "💡 𝐍𝐨𝐭𝐞: Agar aap `/users` se 1-on-1 chat start karte hain, to us user ke liye AI chup rahega.",
        reply_markup=_ai_status_keyboard(enabled),
    )


async def ai_toggle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline button clicks to toggle AI auto-reply."""
    query = update.callback_query
    if not query or not query.from_user or not query.data:
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    if not is_admin_user(query.from_user.id, config, store):
        await query.answer("Admin only.", show_alert=True)
        return

    turn_on = query.data == "ai_toggle:on"
    if turn_on and not (config.gemini_api_key or config.openai_api_key):
        await query.answer("Set GEMINI_API_KEY or OPENAI_API_KEY first!", show_alert=True)
        return

    store.set_ai_enabled(turn_on)
    await query.answer(f"AI Auto-Reply {'ON 🟢' if turn_on else 'OFF 🔴'}")
    await query.edit_message_text(
        "🌌 ✦ 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃 — 𝐀𝐈 𝐌𝐎𝐃𝐄 ✦ 🌌\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🤖 𝐀𝐈 𝐀𝐮𝐭𝐨-𝐑𝐞𝐩𝐥𝐲: {'𝐎𝐍 🟢' if turn_on else '𝐎𝐅𝐅 🔴'}",
        reply_markup=_ai_status_keyboard(turn_on),
    )


async def _broadcast_to_all_users(
    reply_target: Message,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    text_override: str | None = None,
    source_message: Message | None = None,
) -> None:
    """Broadcast a text or media/file message to all recorded non-admin users."""
    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    recipients = [
        u["user_id"]
        for u in store.list_users()
        if not is_admin_user(u["user_id"], config, store)
    ]
    if not recipients:
        await reply_target.reply_text(
            "🌌 ✦ 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃 — 𝐁𝐑𝐎𝐀𝐃𝐂𝐀𝐒𝐓 ✦ 🌌\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "😕 Abhi koi user nahi mila broadcast karne ke liye."
        )
        return

    sent_count = 0
    failed_count = 0
    for uid in recipients:
        try:
            if text_override is not None:
                await context.bot.send_message(chat_id=uid, text=text_override)
                store.add_user_history(uid, "admin_chat", text_override)
            elif source_message is not None:
                await source_message.copy(chat_id=uid)
                history_label = (
                    source_message.text
                    or f"{_describe_file(source_message)}"
                    + (f" ({source_message.caption})" if getattr(source_message, "caption", None) else "")
                )
                store.add_user_history(uid, "admin_chat", history_label)
            sent_count += 1
        except TelegramError as exc:
            failed_count += 1
            logger.warning("Broadcast failed for user %s: %s", uid, exc)

    summary = (
        "🌌 ✦ 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃 — 𝐁𝐑𝐎𝐀𝐃𝐂𝐀𝐒𝐓 𝐃𝐎𝐍𝐄 ✦ 🌌\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"✅ Sent: {sent_count}/{len(recipients)}"
    )
    if failed_count:
        summary += f"\n❌ Failed: {failed_count}"
    summary += "\n━━━━━━━━━━━━━━━━━━━━\n🚀 𝐒𝐚𝐛𝐤𝐨 𝐦𝐞𝐬𝐬𝐚𝐠𝐞 𝐩𝐚𝐡𝐮𝐧𝐜𝐡 𝐠𝐚𝐲𝐚!"
    await reply_target.reply_text(summary)


async def all_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command `/all [message]` to broadcast a message or file to all users."""
    message = update.message
    if not message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore | None = context.bot_data.get("store")
    if not is_admin_user(update.effective_chat.id, config, store):
        await ensure_channel_joined(update, context)
        return

    raw_text = message.text or ""
    parts = raw_text.split(None, 1)
    body = parts[1].strip() if len(parts) > 1 else ""

    if body:
        context.user_data.pop("awaiting_broadcast", None)
        await _broadcast_to_all_users(message, context, text_override=body)
        return

    if message.reply_to_message:
        context.user_data.pop("awaiting_broadcast", None)
        replied = message.reply_to_message
        if getattr(replied, "text", None) and not any(
            getattr(replied, attr, None)
            for attr in ("document", "photo", "video", "audio", "voice")
        ):
            await _broadcast_to_all_users(message, context, text_override=replied.text)
        else:
            await _broadcast_to_all_users(message, context, source_message=replied)
        return

    context.user_data.pop("awaiting_redeem_credits", None)
    context.user_data["awaiting_broadcast"] = True
    await message.reply_text(
        "🌌 ✦ 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃 — 𝐁𝐑𝐎𝐀𝐃𝐂𝐀𝐒𝐓 𝐌𝐎𝐃𝐄 ✦ 🌌\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "📢 𝐁𝐫𝐨𝐚𝐝𝐜𝐚𝐬𝐭 𝐌𝐨𝐝𝐞 𝐀𝐜𝐭𝐢𝐯𝐞!\n"
        "✨ Ab jo bhi text, photo, ya APK/file bhejoge wo sabhi users ko ek saath jayega.\n"
        "❌ Rokne ke liye /cancel bhejo."
    )


async def send_to_user_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Allow the admin to message a user directly via `/send <user_id> <message>`."""
    message = update.message
    if not message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore | None = context.bot_data.get("store")
    if not is_admin_user(update.effective_chat.id, config, store):
        await ensure_channel_joined(update, context)
        return

    target_id, body = parse_admin_target(message.text)
    if not target_id or not body:
        await message.reply_text(
            "Usage: /send <user_id> <message>\n"
            "Or send a file with <user_id> in the caption."
        )
        return

    await _deliver_to_user(message, context, target_id, text_override=body)


async def handle_other_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Prompt users to send a file if they send plain text, or route admin replies."""
    message = update.message
    if not message or not update.effective_chat:
        return

    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    text_cmd = (message.text or "").strip()

    if is_admin_user(update.effective_chat.id, config, store):
        if text_cmd == "👥 Users List":
            context.user_data.pop("awaiting_redeem_credits", None)
            context.user_data.pop("awaiting_broadcast", None)
            await users_command(update, context)
            return
        if text_cmd == "🚪 Exit Chat":
            context.user_data.pop("awaiting_redeem_credits", None)
            context.user_data.pop("awaiting_broadcast", None)
            await exit_chat_command(update, context)
            return
        if text_cmd == "🎟 Create Redeem Code":
            context.user_data.pop("awaiting_broadcast", None)
            await makecode_command(update, context)
            return
        if text_cmd == "📢 Broadcast All":
            context.user_data.pop("awaiting_redeem_credits", None)
            context.user_data["awaiting_broadcast"] = True
            await message.reply_text(
                "🌌 ✦ 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃 — 𝐁𝐑𝐎𝐀𝐃𝐂𝐀𝐒𝐓 𝐌𝐎𝐃𝐄 ✦ 🌌\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "📢 𝐁𝐫𝐨𝐚𝐝𝐜𝐚𝐬𝐭 𝐌𝐨𝐝𝐞 𝐀𝐜𝐭𝐢𝐯𝐞!\n"
                "✨ Ab jo bhi text, photo, ya APK/file bhejoge wo sabhi users ko ek saath jayega.\n"
                "❌ Rokne ke liye /cancel bhejo."
            )
            return
        if text_cmd == "🤖 AI Auto-Reply":
            context.user_data.pop("awaiting_redeem_credits", None)
            context.user_data.pop("awaiting_broadcast", None)
            await ai_command(update, context)
            return
        if text_cmd == "💎 Plans & Pricing":
            context.user_data.pop("awaiting_redeem_credits", None)
            context.user_data.pop("awaiting_broadcast", None)
            await plans_command(update, context)
            return
        if text_cmd == "❓ Help":
            context.user_data.pop("awaiting_redeem_credits", None)
            context.user_data.pop("awaiting_broadcast", None)
            await help_command(update, context)
            return
        if text_cmd == "💳 Credits":
            context.user_data.pop("awaiting_redeem_credits", None)
            context.user_data.pop("awaiting_broadcast", None)
            await credits_command(update, context)
            return
        if text_cmd == "🎁 Referral":
            context.user_data.pop("awaiting_redeem_credits", None)
            context.user_data.pop("awaiting_broadcast", None)
            await referral_command(update, context)
            return
        if context.user_data.pop("awaiting_broadcast", None):
            await _broadcast_to_all_users(message, context, text_override=message.text)
            return
        if context.user_data.get("awaiting_redeem_credits"):
            await _process_makecode_input(message, context, store, text_cmd)
            return
        if message.reply_to_message:
            await handle_admin_reply(update, context)
            return
        target_id, body = parse_admin_target(message.text)
        if target_id and body:
            await _deliver_to_user(message, context, target_id, text_override=body)
            return
        active_id = store.get_active_chat(update.effective_chat.id)
        if active_id:
            await _deliver_to_user(
                message,
                context,
                active_id,
                text_override=message.text,
            )
            return
        await message.reply_text(
            "No active 1-on-1 chat. Use /users to select a user, "
            "send `<user_id> <message>`, or reply to a forwarded message."
        )
        return

    _record_sender(update, context)
    if not await ensure_channel_joined(update, context):
        return

    if text_cmd == "💳 Credits":
        context.user_data.pop("awaiting_redeem_code", None)
        await credits_command(update, context)
        return
    if text_cmd == "🎟 Redeem Code":
        await redeem_command(update, context)
        return
    if text_cmd == "🎁 Referral":
        context.user_data.pop("awaiting_redeem_code", None)
        await referral_command(update, context)
        return
    if text_cmd == "💎 Plans & Pricing":
        context.user_data.pop("awaiting_redeem_code", None)
        await plans_command(update, context)
        return
    if text_cmd == "❓ Help":
        context.user_data.pop("awaiting_redeem_code", None)
        await help_command(update, context)
        return
    if text_cmd == "🆔 My ID":
        context.user_data.pop("awaiting_redeem_code", None)
        await myid_command(update, context)
        return
    if text_cmd == "📞 Contact Owner":
        context.user_data.pop("awaiting_redeem_code", None)
        await contact_command(update, context)
        return
    if text_cmd in {"📁 Send APK", "📁 Send File"}:
        context.user_data.pop("awaiting_redeem_code", None)
        await apk_command(update, context)
        return
    if context.user_data.get("awaiting_redeem_code"):
        await _process_redeem_attempt(message, context, store, text_cmd)
        return

    store.add_user_history(update.effective_chat.id, "user_chat", message.text or "")

    user_label = _format_user_label(message)
    username = message.from_user.username if message.from_user and message.from_user.username else ""
    for admin_id in get_all_admins(config, store):
        admin_active = store.get_active_chat(admin_id)
        if admin_active is not None and admin_active != update.effective_chat.id:
            continue
        try:
            prefix = "" if admin_active == update.effective_chat.id else f"💬 Chat from {user_label} (ID: {update.effective_chat.id}):\n"
            sent = await context.bot.send_message(
                chat_id=admin_id,
                text=f"{prefix}{message.text}",
            )
            if sent and hasattr(sent, "message_id") and isinstance(sent.message_id, int):
                store.save_mapping(
                    admin_message_id=sent.message_id,
                    user_chat_id=update.effective_chat.id,
                    user_message_id=getattr(message, "message_id", 0),
                    username=username,
                )
        except TelegramError as exc:
            logger.warning("Failed to forward chat to admin %s: %s", admin_id, exc)

    if store.is_ai_enabled() and not store.has_any_active_chat_for(update.effective_chat.id):
        ai_reply = await _generate_ai_reply(
            update.effective_chat.id,
            message.text or "",
            config,
            store,
        )
        if ai_reply:
            try:
                await message.reply_text(
                    f"<b>{html.escape(ai_reply)}</b>",
                    parse_mode="HTML",
                )
                store.add_user_history(update.effective_chat.id, "admin_chat", f"[AI] {ai_reply}")
                for admin_id in get_all_admins(config, store):
                    admin_active = store.get_active_chat(admin_id)
                    if admin_active is not None and admin_active != update.effective_chat.id:
                        continue
                    try:
                        await context.bot.send_message(
                            chat_id=admin_id,
                            text=f"🤖 AI replied to {user_label} (ID: {update.effective_chat.id}):\n{ai_reply}",
                        )
                    except TelegramError:
                        pass
            except TelegramError as exc:
                logger.warning("Failed to send AI reply to user %s: %s", update.effective_chat.id, exc)


async def credits_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the user's current credits and referral stats."""
    if not update.message or not update.effective_user:
        return
    _record_sender(update, context)
    if not await ensure_channel_joined(update, context):
        return

    store: RequestStore = context.bot_data["store"]
    user_id = update.effective_user.id
    user_rec = store.get_user(user_id)
    credits = store.get_credits(user_id)
    ref_count = int(user_rec.get("referral_count", 0)) if user_rec else 0
    link = await _get_referral_link(context, user_id)

    await update.message.reply_text(
        f"💳 Your Credits: {credits}\n"
        f"👥 Total Referrals: {ref_count}\n\n"
        f"🎁 Share your referral link to earn +1 credit per user:\n{link}"
    )


async def referral_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the user's personal referral link."""
    if not update.message or not update.effective_user:
        return
    _record_sender(update, context)
    if not await ensure_channel_joined(update, context):
        return

    store: RequestStore = context.bot_data["store"]
    user_id = update.effective_user.id
    user_rec = store.get_user(user_id)
    ref_count = int(user_rec.get("referral_count", 0)) if user_rec else 0
    link = await _get_referral_link(context, user_id)

    await update.message.reply_text(
        "🎁 𝐑𝐄𝐅𝐄𝐑𝐑𝐀𝐋 𝐏𝐑𝐎𝐆𝐑𝐀𝐌\n"
        "Invite your friends using your link below.\n"
        "When they join, you get +1 Credit!\n\n"
        f"🔗 Your Referral Link:\n{link}\n\n"
        f"👥 Total Referrals: {ref_count}"
    )


async def plans_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Display ASTRA FUD pricing plans."""
    if not update.message:
        return
    _record_sender(update, context)
    if not await ensure_channel_joined(update, context):
        return
    config: BotConfig = context.bot_data["config"]
    handle = config.owner_username.lstrip("@")
    url = f"https://t.me/{handle}"
    text = (
        "💎 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃 — 𝐏𝐑𝐈𝐂𝐈𝐍𝐆 𝐏𝐋𝐀𝐍𝐒\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "📦 𝐒𝐈𝐍𝐆𝐋𝐄 𝐀𝐏𝐊 𝐏𝐋𝐀𝐍\n"
        "💵 Price: $5\n"
        "📱 1 Modified APK\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "👑 𝐁𝐔𝐋𝐊 𝐀𝐏𝐊 𝐏𝐋𝐀𝐍\n"
        "💵 Price: $40\n"
        "📱 10 Modified APKs\n\n"
        "🎁 SAVE $10 WITH BULK PLAN!\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "⚡ Fast Processing\n"
        "🛡️ Quality Assurance\n"
        "💎 Premium Service\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "📞 𝐂𝐎𝐍𝐓𝐀𝐂𝐓 𝐎𝐖𝐍𝐄𝐑\n"
        f"👑 @{handle}\n\n"
        "✨ Choose Your Plan & Get Started!\n\n"
        "💠 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃"
    )
    await update.message.reply_text(
        text,
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"💬 Contact @{handle}", url=url)]]
        ),
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show all available commands and how the bot works."""
    if not update.message or not update.effective_chat:
        return
    _record_sender(update, context)
    if not await ensure_channel_joined(update, context):
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore | None = context.bot_data.get("store")
    is_admin = is_admin_user(update.effective_chat.id, config, store)
    handle = config.owner_username.lstrip("@")

    text = (
        "🌌 ✦ 𝐀𝐒𝐓𝐑𝐀 𝐅𝐔𝐃 — 𝐇𝐄𝐋𝐏 & 𝐂𝐎𝐌𝐌𝐀𝐍𝐃𝐒 ✦ 🌌\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "👤 𝐔𝐒𝐄𝐑 𝐂𝐎𝐌𝐌𝐀𝐍𝐃𝐒\n"
        "├ 🚀 /start — Welcome message + 1 Free Credit\n"
        "├ 📁 /apk — Submit an APK/file (uses 1 credit, ~5-10 min)\n"
        "├ 💬 Direct Chat — Send any text to chat with Admins\n"
        "├ 💳 /credits — Check your credit balance & referrals\n"
        "├ 🎟 /redeem <code> — Claim a redeem code for credits\n"
        "├ 🎁 /referral — Get your invite link (+1 credit/friend)\n"
        "├ 💎 /plans — View APK pricing plans\n"
        "├ 📞 /contact — Contact owner (@" + handle + ")\n"
        "├ 🆔 /myid — View your Telegram User ID\n"
        "└ ❓ /help — Show this help menu\n"
    )
    if is_admin:
        text += (
            "━━━━━━━━━━━━━━━━━━━━\n"
            "👑 𝐀𝐃𝐌𝐈𝐍 𝐂𝐎𝐌𝐌𝐀𝐍𝐃𝐒\n"
            "├ 👥 /users — Clickable user list for 1-on-1 chat\n"
            "├ 📊 /userinfo <id> — Full user credits & referral tree\n"
            "├ 📜 /history <id> — Separate APK & chat history per user\n"
            "├ 🗑 /removeuser <id> — Remove a user from the bot list\n"
            "├ 💰 /addcredit <id> <amt> — Add or remove user credits\n"
            "├ 🎟 /makecode <credits> [code] — Create a redeem code\n"
            "├ 🧾 /codes — List active/claimed redeem codes\n"
            "├ 👑 /promote <id> — Promote a user to Admin\n"
            "├ 🔻 /demote <id> — Remove a promoted Admin\n"
            "├ 🛡 /admins — List all Admins\n"
            "├ ✉️ /send <id> <msg> — Direct message a user\n"
            "├ 📢 /all <msg> — Broadcast message/file to all users\n"
            "├ 🤖 /ai [on|off] — Toggle AI auto-reply when away\n"
            "└ 🚪 /exit — Exit active 1-on-1 chat\n"
        )
    text += "━━━━━━━━━━━━━━━━━━━━\n✨ Send a message to chat or use /apk to submit a file!"
    await update.message.reply_text(text)


def format_user_details(store: RequestStore, target_id: int) -> str:
    """Format full user profile, credits, referrer, and referred users."""
    user = store.get_user(target_id)
    if not user:
        return f"❌ No data found for User ID: {target_id}"

    name = user.get("full_name") or "User"
    uname = f"@{user['username']}" if user.get("username") else "No username"
    credits = int(user.get("credits", 0))
    last_seen = user.get("last_seen", "Unknown")

    referred_by = user.get("referred_by")
    if referred_by:
        ref_parent = store.get_user(int(referred_by))
        if ref_parent:
            p_uname = f" (@{ref_parent['username']})" if ref_parent.get("username") else ""
            ref_by_text = f"{ref_parent.get('full_name', 'User')}{p_uname} [ID: {referred_by}]"
        else:
            ref_by_text = f"User ID: {referred_by}"
    else:
        ref_by_text = "Direct Join (No referrer)"

    referrals = store.get_referrals_by(target_id)
    if referrals:
        ref_lines = "\n".join(
            f"  • {r.get('full_name', 'User')}"
            + (f" (@{r['username']})" if r.get("username") else "")
            + f" — ID: {r['user_id']}"
            for r in referrals
        )
    else:
        ref_lines = "  • None yet"

    return (
        "📊 𝐔𝐒𝐄𝐑 𝐃𝐄𝐓𝐀𝐈𝐋𝐒\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🪪 Name: {name}\n"
        f"🔗 Username: {uname}\n"
        f"🆔 User ID: {target_id}\n"
        f"💳 Credits: {credits}\n"
        f"🕒 Last Seen: {last_seen}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 Referred By: {ref_by_text}\n"
        f"👥 Total Referrals: {len(referrals)}\n"
        f"📋 Referred Users:\n{ref_lines}"
    )


async def userinfo_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command `/userinfo <user_id>` to inspect a user's credits and referrals."""
    message = update.message
    if not message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    if not is_admin_user(update.effective_chat.id, config, store):
        return

    args = getattr(context, "args", None) or []
    if not args or not args[0].lstrip("-").isdigit():
        await message.reply_text("Usage: /userinfo <user_id>")
        return

    target_id = int(args[0])
    await message.reply_text(format_user_details(store, target_id))


def format_user_history(store: RequestStore, target_id: int) -> str:
    """Format a user's separate APK/file and chat history."""
    user = store.get_user(target_id)
    label = (
        f"{user.get('full_name', 'User')} (ID: {target_id})"
        if user
        else f"User {target_id}"
    )
    entries = store.get_user_history(target_id)
    if not entries:
        return f"📜 History for {label}:\nNo chat or APK/file history recorded yet."

    icons = {
        "user_file": "📥 User APK/File",
        "user_chat": "👤 User Chat",
        "admin_file": "📤 Admin Modified File",
        "admin_chat": "👑 Admin Chat",
    }
    lines = [f"📜 𝐂𝐇𝐀𝐓 & 𝐀𝐏𝐊 𝐇𝐈𝐒𝐓𝐎𝐑𝐘 — {label}", "━━━━━━━━━━━━━━━━━━━━"]
    for item in entries[-20:]:
        tag = icons.get(item.get("direction", ""), "•")
        ts = item.get("timestamp", "")
        content = item.get("content", "")
        sid = item.get("storage_message_id")
        extra = f" [Storage Msg #{sid}]" if sid else ""
        lines.append(f"[{ts}] {tag}: {content}{extra}")
    return "\n".join(lines)


async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command `/history <user_id>` to view a user's separate chat and APK history."""
    message = update.message
    if not message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    if not is_admin_user(update.effective_chat.id, config, store):
        return

    args = getattr(context, "args", None) or []
    if not args or not args[0].lstrip("-").isdigit():
        await message.reply_text("Usage: /history <user_id>")
        return

    await message.reply_text(format_user_history(store, int(args[0])))


async def promote_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command `/promote <user_id>` to promote another user to Admin."""
    message = update.message
    if not message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    if not is_admin_user(update.effective_chat.id, config, store):
        return

    args = getattr(context, "args", None) or []
    if not args or not args[0].lstrip("-").isdigit():
        await message.reply_text("Usage: /promote <user_id>")
        return

    target_id = int(args[0])
    store.add_admin(target_id)
    try:
        await context.bot.set_my_commands(
            _get_admin_commands(),
            scope=BotCommandScopeChat(chat_id=target_id),
        )
    except TelegramError:
        pass
    await message.reply_text(f"👑 User {target_id} has been promoted to Admin!")
    try:
        await context.bot.send_message(
            chat_id=target_id,
            text=(
                "👑 You have been promoted to ASTRA FUD Admin!\n"
                "You will now receive all user messages & APKs and can reply directly. Use /help to see Admin commands."
            ),
            reply_markup=_build_main_reply_keyboard(True),
        )
    except TelegramError as exc:
        logger.warning("Could not notify promoted admin %s: %s", target_id, exc)


async def demote_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command `/demote <user_id>` to remove a promoted Admin."""
    message = update.message
    if not message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    if not is_admin_user(update.effective_chat.id, config, store):
        return

    args = getattr(context, "args", None) or []
    if not args or not args[0].lstrip("-").isdigit():
        await message.reply_text("Usage: /demote <user_id>")
        return

    target_id = int(args[0])
    if target_id == config.admin_chat_id:
        await message.reply_text("❌ Cannot demote the primary owner.")
        return

    if store.remove_admin(target_id):
        await message.reply_text(f"🔻 User {target_id} removed from Admins.")
    else:
        await message.reply_text(f"❌ User {target_id} is not a promoted Admin.")


async def admins_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command `/admins` to list all active Admins."""
    message = update.message
    if not message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    if not is_admin_user(update.effective_chat.id, config, store):
        return

    lines = [f"👑 Owner: {config.admin_chat_id}"]
    for uid in store.list_admins():
        u = store.get_user(uid)
        label = f"{u.get('full_name', 'User')} (ID: {uid})" if u else str(uid)
        lines.append(f"🛡 Admin: {label}")
    await message.reply_text("\n".join(lines))


async def removeuser_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command `/removeuser <user_id>` to remove a user from stored users."""
    message = update.message
    if not message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    if not is_admin_user(update.effective_chat.id, config, store):
        return

    args = getattr(context, "args", None) or []
    if not args or not args[0].lstrip("-").isdigit():
        await message.reply_text("Usage: /removeuser <user_id>")
        return

    target_id = int(args[0])
    if store.remove_user(target_id):
        context.bot_data.get("verified_users", {}).pop(target_id, None)
        await message.reply_text(f"🗑 Removed user {target_id} from the bot list.")
    else:
        await message.reply_text(f"❌ User {target_id} was not found.")


async def contact_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the owner's Telegram contact link."""
    if not update.message:
        return
    _record_sender(update, context)
    if not await ensure_channel_joined(update, context):
        return
    config: BotConfig = context.bot_data["config"]
    handle = config.owner_username.lstrip("@")
    url = f"https://t.me/{handle}"
    await update.message.reply_text(
        f"📞 Need help or want more credits?\nContact Owner: @{handle}",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"💬 Contact @{handle}", url=url)]]
        ),
    )


async def addcredit_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command `/addcredit <user_id> <amount>` to grant or adjust user credits."""
    message = update.message
    if not message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    if not is_admin_user(update.effective_chat.id, config, store):
        return

    args = getattr(context, "args", None) or []
    if len(args) < 2:
        await message.reply_text("Usage: /addcredit <user_id> <amount>")
        return
    try:
        target_id = int(args[0])
        amount = int(args[1])
    except ValueError:
        await message.reply_text("Usage: /addcredit <user_id> <amount> (both must be numbers)")
        return

    new_balance = store.add_credits(target_id, amount)
    await message.reply_text(
        f"Updated credits for user {target_id} ({amount:+d}). New balance: {new_balance}"
    )
    if amount > 0:
        try:
            await context.bot.send_message(
                chat_id=target_id,
                text=f"🎁 Admin added {amount} credit(s) to your account!\n💳 Current Credits: {new_balance}",
            )
        except TelegramError as exc:
            logger.warning("Could not notify user %s about credits: %s", target_id, exc)


async def _process_redeem_attempt(
    message: Message,
    context: ContextTypes.DEFAULT_TYPE,
    store: RequestStore,
    raw_code: str,
) -> None:
    """Validate and apply a redeem code for the sending user."""
    user = message.from_user
    if not user:
        return
    cleaned = raw_code.strip()
    if not cleaned:
        await message.reply_text("❌ Please enter a valid redeem code, or send /cancel.")
        return

    success, status, added = store.redeem_code(cleaned, user.id)
    if not success:
        if status == "already_claimed":
            context.user_data.pop("awaiting_redeem_code", None)
            await message.reply_text("❌ This redeem code has already been claimed.")
        else:
            await message.reply_text(
                "❌ Invalid redeem code. Please check and try again, or send /cancel."
            )
        return

    context.user_data.pop("awaiting_redeem_code", None)
    total_credits = store.get_credits(user.id)
    normalized = re.sub(r"\s+", "", cleaned).upper()
    await message.reply_text(
        "✅ Redeem Code Claimed!\n"
        f"🎟 Code: {normalized}\n"
        f"🎁 Added: +{added} Credit(s)\n"
        f"💳 Total Credits: {total_credits}"
    )


async def redeem_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Allow users to claim a redeem code via `/redeem <code>` or interactive prompt."""
    message = update.message
    if not message or not update.effective_user:
        return
    _record_sender(update, context)
    if not await ensure_channel_joined(update, context):
        return

    store: RequestStore = context.bot_data["store"]
    args = getattr(context, "args", None) or []
    if args:
        await _process_redeem_attempt(message, context, store, args[0])
        return

    context.user_data["awaiting_redeem_code"] = True
    await message.reply_text(
        "🎟 Send your Redeem Code now to claim credits.\n"
        "Example: ASTRA-XXXXXX\n\n"
        "(Send /cancel to cancel.)"
    )


async def _create_and_send_redeem_code(
    message: Message,
    store: RequestStore,
    admin_id: int,
    credits: int,
    custom_code: str | None = None,
) -> None:
    """Create a redeem code and send it to the admin."""
    if credits < 1:
        await message.reply_text("❌ Credits must be at least 1.")
        return
    try:
        record = store.create_redeem_code(credits=credits, created_by=admin_id, code=custom_code)
    except ValueError as exc:
        await message.reply_text(f"❌ {exc}")
        return

    code_escaped = html.escape(record["code"])
    await message.reply_text(
        "✅ <b>Redeem Code Created!</b>\n"
        f"🎟 Code: <code>{code_escaped}</code>\n"
        f"💰 Credits: {record['credits']}\n\n"
        f"Share this code with the user. They can tap <b>🎟 Redeem Code</b> or send <code>/redeem {code_escaped}</code>.",
        parse_mode="HTML",
    )


async def _process_makecode_input(
    message: Message,
    context: ContextTypes.DEFAULT_TYPE,
    store: RequestStore,
    raw_text: str,
) -> None:
    """Parse admin's manual credit input (and optional custom code) to create a redeem code."""
    parts = raw_text.strip().split()
    if not parts:
        await message.reply_text("❌ Send a number of credits (e.g. `5` or `10 VIP10`), or /cancel.")
        return
    try:
        credits = int(parts[0])
    except ValueError:
        await message.reply_text(
            "❌ Invalid credit amount. Send a positive number (e.g. `5` or `10 VIP10`), or /cancel."
        )
        return
    if credits < 1:
        await message.reply_text("❌ Credits must be at least 1. Try again or send /cancel.")
        return

    custom_code = parts[1] if len(parts) > 1 else None
    context.user_data.pop("awaiting_redeem_credits", None)
    await _create_and_send_redeem_code(
        message,
        store,
        admin_id=message.chat_id,
        credits=credits,
        custom_code=custom_code,
    )


async def makecode_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command `/makecode <credits> [custom_code]` or interactive button flow."""
    message = update.message
    if not message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    if not is_admin_user(update.effective_chat.id, config, store):
        return

    args = getattr(context, "args", None) or []
    if args:
        try:
            credits = int(args[0])
        except ValueError:
            await message.reply_text("Usage: /makecode <credits> [custom_code]")
            return
        custom_code = args[1] if len(args) > 1 else None
        context.user_data.pop("awaiting_redeem_credits", None)
        await _create_and_send_redeem_code(
            message,
            store,
            admin_id=update.effective_chat.id,
            credits=credits,
            custom_code=custom_code,
        )
        return

    context.user_data["awaiting_redeem_credits"] = True
    await message.reply_text(
        "🎟 Create Redeem Code\n\n"
        "Send the number of credits for this code (e.g. 5 or 10).\n"
        "Optional custom code: <credits> <CODE> (e.g. 10 VIP10)\n\n"
        "Send /cancel to cancel."
    )


async def codes_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command `/codes` to view active and recently claimed redeem codes."""
    message = update.message
    if not message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    if not is_admin_user(update.effective_chat.id, config, store):
        return

    codes = store.list_redeem_codes()
    if not codes:
        await message.reply_text("No redeem codes created yet. Tap 🎟 Create Redeem Code or use /makecode.")
        return

    lines = ["🎟 <b>Redeem Codes</b> (latest 20):"]
    for item in codes[:20]:
        code_str = html.escape(item["code"])
        credits = item["credits"]
        if item.get("claimed_by") is not None:
            lines.append(f"• <code>{code_str}</code> — {credits} cr (Claimed by {item['claimed_by']})")
        else:
            lines.append(f"• <code>{code_str}</code> — {credits} cr (Active)")
    await message.reply_text("\n".join(lines), parse_mode="HTML")


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cancel any pending interactive prompt such as redeem code entry or creation."""
    message = update.message
    if not message:
        return
    had_pending = bool(
        context.user_data.pop("awaiting_redeem_code", None)
        or context.user_data.pop("awaiting_redeem_credits", None)
        or context.user_data.pop("awaiting_broadcast", None)
    )
    await message.reply_text("❌ Cancelled." if had_pending else "Nothing to cancel.")


async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command `/users` to list everyone who chatted with the bot."""
    message = update.message
    if not message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    if not is_admin_user(update.effective_chat.id, config, store):
        return

    users = store.list_users()
    active_id = store.get_active_chat(update.effective_chat.id)
    if not users:
        await message.reply_text("No users have chatted with the bot yet.")
        return

    buttons = []
    for u in users[:30]:
        uid = u["user_id"]
        name = u.get("full_name") or "User"
        uname = f" (@{u['username']})" if u.get("username") else ""
        prefix = "[ACTIVE] " if active_id == uid else ""
        buttons.append(
            [
                InlineKeyboardButton(
                    f"{prefix}{name}{uname} - {uid}",
                    callback_data=f"chat_select:{uid}",
                )
            ]
        )

    if active_id is not None:
        buttons.append(
            [InlineKeyboardButton("Exit Current Chat", callback_data="chat_exit")]
        )

    await message.reply_text(
        "Select a user to start a 1-on-1 chat:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def exit_chat_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command `/exit` to leave the current 1-on-1 chat session."""
    message = update.message
    if not message or not update.effective_chat:
        return
    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    if not is_admin_user(update.effective_chat.id, config, store):
        return

    store.set_active_chat(None, update.effective_chat.id)
    await message.reply_text("Exited 1-on-1 chat. Use /users to select another user.")


async def chat_session_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline button clicks for selecting or exiting a 1-on-1 chat."""
    query = update.callback_query
    if not query or not query.from_user or not query.data:
        return

    config: BotConfig = context.bot_data["config"]
    store: RequestStore = context.bot_data["store"]
    if not is_admin_user(query.from_user.id, config, store):
        await query.answer("Admin only.", show_alert=True)
        return

    if query.data == "chat_exit":
        store.set_active_chat(None, query.from_user.id)
        await query.answer("Exited chat.")
        await query.edit_message_text("Exited 1-on-1 chat. Use /users to select another user.")
        return

    if query.data.startswith("chat_select:"):
        target_id = int(query.data.split(":", 1)[1])
        store.set_active_chat(target_id, query.from_user.id)
        user_rec = store.get_user(target_id)
        label = (
            f"{user_rec['full_name']} (ID: {target_id})"
            if user_rec
            else f"User {target_id}"
        )
        await query.answer(f"Connected to {target_id}")
        await query.edit_message_text(
            f"1-on-1 Chat started with {label}.\n"
            f"Everything you send (text or files) goes directly to this user until you tap Exit or send /exit.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("📊 User Details", callback_data=f"chat_details:{target_id}"),
                        InlineKeyboardButton("📜 Chat & APKs", callback_data=f"chat_history:{target_id}"),
                    ],
                    [
                        InlineKeyboardButton("🗑 Remove User", callback_data=f"chat_remove:{target_id}"),
                        InlineKeyboardButton("Exit Chat", callback_data="chat_exit"),
                    ],
                ]
            ),
        )
        return

    if query.data.startswith("chat_details:"):
        target_id = int(query.data.split(":", 1)[1])
        await query.answer()
        await query.message.reply_text(format_user_details(store, target_id))
        return

    if query.data.startswith("chat_history:"):
        target_id = int(query.data.split(":", 1)[1])
        await query.answer()
        await query.message.reply_text(format_user_history(store, target_id))
        return

    if query.data.startswith("chat_remove:"):
        target_id = int(query.data.split(":", 1)[1])
        removed = store.remove_user(target_id)
        context.bot_data.get("verified_users", {}).pop(target_id, None)
        await query.answer("User removed." if removed else "User not found.")
        await query.edit_message_text(
            f"🗑 Removed user {target_id} from the bot list. Use /users to view remaining users."
            if removed
            else f"❌ User {target_id} was not found."
        )


def _get_user_commands() -> list[BotCommand]:
    return [
        BotCommand("start", "Start bot & claim 1 free credit"),
        BotCommand("apk", "Submit an APK/file for modification"),
        BotCommand("plans", "View APK pricing plans"),
        BotCommand("credits", "Check your credit balance"),
        BotCommand("redeem", "Claim a redeem code for credits"),
        BotCommand("referral", "Get your referral link (+1 credit/invite)"),
        BotCommand("help", "Show all commands & guide"),
        BotCommand("contact", "Contact owner (@ASTRAFUDBOT)"),
        BotCommand("myid", "Show your Telegram User ID"),
    ]


def _get_admin_commands() -> list[BotCommand]:
    return _get_user_commands() + [
        BotCommand("users", "List all users & start 1-on-1 chat"),
        BotCommand("userinfo", "Full user credits & referrals: /userinfo <id>"),
        BotCommand("history", "Separate APK & chat history: /history <id>"),
        BotCommand("removeuser", "Remove user: /removeuser <id>"),
        BotCommand("addcredit", "Give credits: /addcredit <id> <amount>"),
        BotCommand("makecode", "Create redeem code: /makecode <credits> [code]"),
        BotCommand("codes", "List redeem codes"),
        BotCommand("promote", "Promote user to Admin: /promote <id>"),
        BotCommand("demote", "Remove promoted Admin: /demote <id>"),
        BotCommand("admins", "List all Admins"),
        BotCommand("send", "Direct message: /send <id> <text>"),
        BotCommand("all", "Broadcast to all users: /all <text>"),
        BotCommand("ai", "Toggle AI auto-reply: /ai [on|off]"),
        BotCommand("exit", "Exit current 1-on-1 chat"),
    ]


async def setup_bot_commands(app: Application) -> None:
    """Register Telegram Menu button commands for users and all admins."""
    config: BotConfig = app.bot_data["config"]
    store: RequestStore = app.bot_data["store"]
    try:
        await app.bot.set_my_commands(_get_user_commands(), scope=BotCommandScopeDefault())
        admin_cmds = _get_admin_commands()
        for admin_id in get_all_admins(config, store):
            await app.bot.set_my_commands(
                admin_cmds,
                scope=BotCommandScopeChat(chat_id=admin_id),
            )
    except TelegramError as exc:
        logger.warning("Failed to set bot menu commands: %s", exc)


def build_application(config: BotConfig) -> Application:
    """Create and configure the Telegram bot Application."""
    app = (
        Application.builder()
        .token(config.token)
        .concurrent_updates(True)
        .post_init(setup_bot_commands)
        .build()
    )
    app.bot_data["config"] = config
    app.bot_data["store"] = RequestStore(config.store_path)

    file_filter = (
        filters.Document.ALL
        | filters.PHOTO
        | filters.VIDEO
        | filters.AUDIO
        | filters.VOICE
    )

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("apk", apk_command))
    app.add_handler(CommandHandler("myid", myid_command))
    app.add_handler(CommandHandler(["help", "commands"], help_command))
    app.add_handler(CommandHandler(["plans", "pricing", "price"], plans_command))
    app.add_handler(CommandHandler(["credits", "credit", "balance"], credits_command))
    app.add_handler(CommandHandler(["redeem", "claim"], redeem_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CommandHandler(["referral", "refer", "invite"], referral_command))
    app.add_handler(CommandHandler(["contact", "owner", "support"], contact_command))
    app.add_handler(CommandHandler(["addcredit", "givecredit"], addcredit_command))
    app.add_handler(CommandHandler(["makecode", "newcode", "createredeem", "redeemcode"], makecode_command))
    app.add_handler(CommandHandler("codes", codes_command))
    app.add_handler(CommandHandler(["userinfo", "details"], userinfo_command))
    app.add_handler(CommandHandler(["history", "userhistory"], history_command))
    app.add_handler(CommandHandler(["removeuser", "deleteuser"], removeuser_command))
    app.add_handler(CommandHandler(["promote", "addadmin"], promote_command))
    app.add_handler(CommandHandler(["demote", "removeadmin"], demote_command))
    app.add_handler(CommandHandler("admins", admins_command))
    app.add_handler(CommandHandler(["users", "chats", "list"], users_command))
    app.add_handler(CommandHandler("exit", exit_chat_command))
    app.add_handler(CommandHandler(["send", "reply"], send_to_user_command))
    app.add_handler(CommandHandler(["all", "broadcast"], all_command))
    app.add_handler(CommandHandler("ai", ai_command))
    app.add_handler(ChatJoinRequestHandler(handle_chat_join_request))
    app.add_handler(CallbackQueryHandler(verify_join_callback, pattern=r"^verify_join$"))
    app.add_handler(CallbackQueryHandler(ai_toggle_callback, pattern=r"^ai_toggle:(on|off)$"))
    app.add_handler(
        CallbackQueryHandler(
            chat_session_callback,
            pattern=r"^(chat_select:\d+|chat_details:\d+|chat_history:\d+|chat_remove:\d+|chat_exit)$",
        )
    )
    app.add_handler(MessageHandler(file_filter, handle_user_file))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_other_text))
    return app


class _HealthHandler(BaseHTTPRequestHandler):
    """Minimal HTTP handler for Render/Koyeb/UptimeRobot keep-alive pings."""

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"ASTRA FUD BOT IS RUNNING")

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


def start_health_server(port: int | None = None) -> ThreadingHTTPServer:
    """Start a background HTTP server on `PORT` (default 8000) so PaaS hosts stay awake."""
    listen_port = port if port is not None else int(os.getenv("PORT", "8000"))
    server = ThreadingHTTPServer(("0.0.0.0", listen_port), _HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("Health check server listening on 0.0.0.0:%s", listen_port)
    return server


def prevent_windows_sleep() -> None:
    """Prevent Windows from entering idle sleep while the bot is running."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        es_continuous = 0x80000000
        es_system_required = 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(
            es_continuous | es_system_required
        )
        logger.info("Windows sleep prevention enabled.")
    except Exception as exc:
        logger.warning("Could not set Windows keep-awake state: %s", exc)


def main() -> None:
    """Entry point for running the bot via polling."""
    config = BotConfig.from_env()
    prevent_windows_sleep()
    start_health_server()
    app = build_application(config)
    logger.info("Bot started. Listening for messages...")
    app.run_polling(allowed_updates=Update.ALL_TYPES, bootstrap_retries=-1)


if __name__ == "__main__":
    main()
