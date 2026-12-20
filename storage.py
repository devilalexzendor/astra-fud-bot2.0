"""Persistent mapping between admin-forwarded messages and original user chats."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import secrets
from pathlib import Path
from typing import TypedDict

USER_ID_PATTERN = re.compile(r"User ID:\s*(\d+)")
REDEEM_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class RequestRecord(TypedDict):
    """Metadata stored for each forwarded user file."""

    user_chat_id: int
    user_message_id: int
    username: str


class UserRecord(TypedDict):
    """Metadata stored for each user who has interacted with the bot."""

    user_id: int
    full_name: str
    username: str
    last_seen: str
    credits: int
    welcome_credit_claimed: bool
    referred_by: int | None
    pending_referrer: int | None
    referral_count: int


class HistoryEntry(TypedDict):
    """Single chat message or file event recorded per user."""

    timestamp: str
    direction: str  # "user_file", "user_chat", "admin_file", "admin_chat"
    content: str
    storage_message_id: int | None


class RedeemCodeRecord(TypedDict):
    """Metadata stored for a single-use admin-created redeem code."""

    code: str
    credits: int
    created_by: int
    created_at: str
    claimed_by: int | None
    claimed_at: str | None


class RequestStore:
    """JSON-backed store mapping admin message IDs to user request metadata."""

    def __init__(self, path: str | Path = "pending_requests.json") -> None:
        self.path = Path(path)
        self._data: dict[str, RequestRecord] = {}
        self._join_requests: set[int] = set()
        self._users: dict[str, UserRecord] = {}
        self._active_chats: dict[str, int] = {}
        self._user_history: dict[str, list[HistoryEntry]] = {}
        self._admins: set[int] = set()
        self._awaiting_apk: set[int] = set()
        self._redeem_codes: dict[str, RedeemCodeRecord] = {}
        self._ai_enabled: bool = False
        self._font_style: str = "bold_serif"
        self._bot_enabled: bool = True
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            if "mappings" in raw and isinstance(raw["mappings"], dict):
                self._data = raw["mappings"]
                self._join_requests = {
                    int(uid) for uid in raw.get("join_requests", [])
                }
                if isinstance(raw.get("users"), dict):
                    self._users = raw["users"]
                if isinstance(raw.get("active_chats"), dict):
                    self._active_chats = {
                        str(k): int(v) for k, v in raw["active_chats"].items() if v is not None
                    }
                elif raw.get("active_chat_user_id") is not None:
                    self._active_chats = {"0": int(raw["active_chat_user_id"])}
                if isinstance(raw.get("user_history"), dict):
                    self._user_history = raw["user_history"]
                self._admins = {int(uid) for uid in raw.get("admins", [])}
                self._awaiting_apk = {int(uid) for uid in raw.get("awaiting_apk", [])}
                if isinstance(raw.get("redeem_codes"), dict):
                    self._redeem_codes = raw["redeem_codes"]
                self._ai_enabled = bool(raw.get("ai_enabled", False))
                font_style = raw.get("font_style")
                if isinstance(font_style, str) and font_style:
                    self._font_style = font_style
                self._bot_enabled = bool(raw.get("bot_enabled", True))
            else:
                self._data = raw
        except (json.JSONDecodeError, OSError, ValueError):
            pass

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "mappings": self._data,
            "join_requests": sorted(self._join_requests),
            "users": self._users,
            "active_chats": self._active_chats,
            "user_history": self._user_history,
            "admins": sorted(self._admins),
            "awaiting_apk": sorted(self._awaiting_apk),
            "redeem_codes": self._redeem_codes,
            "ai_enabled": self._ai_enabled,
            "font_style": self._font_style,
            "bot_enabled": self._bot_enabled,
        }
        self.path.write_text(
            json.dumps(payload, indent=2),
            encoding="utf-8",
        )

    def save_mapping(
        self,
        admin_message_id: int,
        user_chat_id: int,
        user_message_id: int,
        username: str = "",
    ) -> None:
        """Record a forwarded admin message ID for later reply routing."""
        self._data[str(admin_message_id)] = {
            "user_chat_id": user_chat_id,
            "user_message_id": user_message_id,
            "username": username,
        }
        self._save()

    def get_mapping(self, admin_message_id: int) -> RequestRecord | None:
        """Look up the original user request by admin message ID."""
        return self._data.get(str(admin_message_id))

    def mark_join_requested(self, user_id: int) -> None:
        """Record that a user has submitted a join request to the force-join channel."""
        if user_id not in self._join_requests:
            self._join_requests.add(user_id)
            self._save()

    def has_join_requested(self, user_id: int) -> bool:
        """Return True if a join request from this user has been recorded."""
        return user_id in self._join_requests

    def record_user(self, user_id: int, full_name: str = "", username: str = "") -> None:
        """Save or update a user who interacted with the bot."""
        existing = self._users.get(str(user_id), {})
        self._users[str(user_id)] = {
            "user_id": user_id,
            "full_name": full_name or existing.get("full_name") or "User",
            "username": username or existing.get("username") or "",
            "last_seen": datetime.now(timezone.utc).isoformat(),
            "credits": int(existing.get("credits", 0)),
            "welcome_credit_claimed": bool(existing.get("welcome_credit_claimed", False)),
            "referred_by": existing.get("referred_by"),
            "pending_referrer": existing.get("pending_referrer"),
            "referral_count": int(existing.get("referral_count", 0)),
        }
        self._save()

    def get_credits(self, user_id: int) -> int:
        """Return the current credit balance for a user."""
        user = self._users.get(str(user_id))
        return int(user.get("credits", 0)) if user else 0

    def add_credits(self, user_id: int, amount: int) -> int:
        """Add (or subtract) credits for a user, clamped at 0, and return new balance."""
        if str(user_id) not in self._users:
            self.record_user(user_id)
        user = self._users[str(user_id)]
        new_balance = max(0, int(user.get("credits", 0)) + amount)
        user["credits"] = new_balance
        self._save()
        return new_balance

    def set_pending_referrer(self, user_id: int, referrer_id: int) -> None:
        """Store a pending referral before the user completes channel verification."""
        if user_id == referrer_id:
            return
        if str(user_id) not in self._users:
            self.record_user(user_id)
        user = self._users[str(user_id)]
        if user.get("referred_by") is None and not user.get("welcome_credit_claimed", False):
            user["pending_referrer"] = referrer_id
            self._save()

    def finalize_referral(self, user_id: int) -> tuple[int | None, int]:
        """Credit the referrer once the referred user joins. Returns (referrer_id, referrer_credits)."""
        user = self._users.get(str(user_id))
        if not user or user.get("referred_by") is not None:
            return None, 0
        referrer_id = user.get("pending_referrer")
        if not referrer_id or referrer_id == user_id:
            return None, 0

        user["referred_by"] = int(referrer_id)
        user["pending_referrer"] = None

        if str(referrer_id) not in self._users:
            self.record_user(int(referrer_id))
        ref_user = self._users[str(referrer_id)]
        ref_user["credits"] = int(ref_user.get("credits", 0)) + 1
        ref_user["referral_count"] = int(ref_user.get("referral_count", 0)) + 1
        self._save()
        return int(referrer_id), int(ref_user["credits"])

    def claim_welcome_credit(self, user_id: int) -> tuple[bool, int]:
        """Grant 1 free welcome credit on first /start; return (newly_claimed, total_credits)."""
        user = self._users.get(str(user_id))
        if not user:
            return False, 0
        if not user.get("welcome_credit_claimed", False):
            user["credits"] = int(user.get("credits", 0)) + 1
            user["welcome_credit_claimed"] = True
            self._save()
            return True, user["credits"]
        return False, int(user.get("credits", 0))

    def list_users(self) -> list[UserRecord]:
        """Return all known users ordered by most recent interaction."""
        return sorted(
            self._users.values(),
            key=lambda u: u.get("last_seen", ""),
            reverse=True,
        )

    def get_user(self, user_id: int) -> UserRecord | None:
        """Return stored user metadata for a user ID."""
        return self._users.get(str(user_id))

    def get_referrals_by(self, referrer_id: int) -> list[UserRecord]:
        """Return all users who were referred by `referrer_id`."""
        return [
            u
            for u in self._users.values()
            if u.get("referred_by") == referrer_id
        ]

    def set_active_chat(self, user_id: int | None, admin_id: int = 0) -> None:
        """Set or clear an admin's active 1-on-1 chat target."""
        key = str(admin_id)
        if user_id is None:
            self._active_chats.pop(key, None)
        else:
            self._active_chats[key] = user_id
        self._save()

    def get_active_chat(self, admin_id: int = 0) -> int | None:
        """Return the active 1-on-1 chat user ID for an admin, or None."""
        return self._active_chats.get(str(admin_id))

    def has_any_active_chat_for(self, user_id: int) -> bool:
        """Return True if any admin currently has an active 1-on-1 chat with user_id."""
        return user_id in self._active_chats.values()

    def set_ai_enabled(self, enabled: bool) -> None:
        """Enable or disable AI auto-reply mode."""
        self._ai_enabled = bool(enabled)
        self._save()

    def is_ai_enabled(self) -> bool:
        """Return True if AI auto-reply mode is enabled."""
        return self._ai_enabled

    def set_font_style(self, style: str) -> None:
        """Persist the admin-selected stylish font preset."""
        self._font_style = style
        self._save()

    def get_font_style(self) -> str:
        """Return the active stylish font preset."""
        return self._font_style

    def set_bot_enabled(self, enabled: bool) -> None:
        """Enable or disable the bot for non-admin users (maintenance mode)."""
        self._bot_enabled = bool(enabled)
        self._save()

    def is_bot_enabled(self) -> bool:
        """Return True if the bot is active for users (False = maintenance mode)."""
        return self._bot_enabled

    def add_admin(self, user_id: int) -> None:
        """Promote a user ID to bot admin."""
        if user_id not in self._admins:
            self._admins.add(user_id)
            self._save()

    def remove_admin(self, user_id: int) -> bool:
        """Demote a promoted admin. Returns True if removed."""
        if user_id in self._admins:
            self._admins.discard(user_id)
            self._active_chats.pop(str(user_id), None)
            self._save()
            return True
        return False

    def is_admin(self, user_id: int) -> bool:
        """Return True if user_id is in the promoted admins list."""
        return user_id in self._admins

    def list_admins(self) -> list[int]:
        """Return sorted list of promoted admin user IDs."""
        return sorted(self._admins)

    def set_awaiting_apk(self, user_id: int, waiting: bool = True) -> None:
        """Mark whether a user has invoked /apk and is ready to upload a file."""
        if waiting:
            self._awaiting_apk.add(user_id)
        else:
            self._awaiting_apk.discard(user_id)
        self._save()

    def is_awaiting_apk(self, user_id: int) -> bool:
        """Return True if the user has invoked /apk and can upload a file."""
        return user_id in self._awaiting_apk

    def remove_user(self, user_id: int) -> bool:
        """Remove a user from the stored users list and clear active chat if needed."""
        removed = self._users.pop(str(user_id), None) is not None
        self._user_history.pop(str(user_id), None)
        self._join_requests.discard(user_id)
        self._awaiting_apk.discard(user_id)
        for admin_key in [k for k, v in self._active_chats.items() if v == user_id]:
            self._active_chats.pop(admin_key, None)
        if removed:
            self._save()
        return removed

    def add_user_history(
        self,
        user_id: int,
        direction: str,
        content: str,
        storage_message_id: int | None = None,
    ) -> None:
        """Append a chat or file event to a user's separate history log."""
        key = str(user_id)
        entries = self._user_history.setdefault(key, [])
        entries.append(
            {
                "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                "direction": direction,
                "content": content,
                "storage_message_id": storage_message_id,
            }
        )
        # Keep the most recent 100 entries per user
        if len(entries) > 100:
            self._user_history[key] = entries[-100:]
        self._save()

    def get_user_history(self, user_id: int) -> list[HistoryEntry]:
        """Return the separate chat and file history for a specific user."""
        return list(self._user_history.get(str(user_id), []))

    def clear_chat_history(self, user_id: int | None = None, *, keep_files: bool = True) -> int:
        """Clear chat history for one user or all users while keeping DB & optionally APK records.

        Returns the number of removed history entries.
        """
        removed_count = 0
        target_keys = [str(user_id)] if user_id is not None else list(self._user_history.keys())
        for key in target_keys:
            entries = self._user_history.get(key)
            if not entries:
                continue
            if keep_files:
                kept = [e for e in entries if e.get("direction") in {"user_file", "admin_file"}]
                removed_count += len(entries) - len(kept)
                if kept:
                    self._user_history[key] = kept
                else:
                    self._user_history.pop(key, None)
            else:
                removed_count += len(entries)
                self._user_history.pop(key, None)
        if removed_count:
            self._save()
        return removed_count

    def get_user_apk_statuses(self, user_id: int) -> list[dict[str, object]]:
        """Return each submitted APK/file for `user_id` with its FUD delivery status."""
        entries = self._user_history.get(str(user_id), [])
        user_files = [e for e in entries if e.get("direction") == "user_file"]
        admin_files = [e for e in entries if e.get("direction") == "admin_file"]
        delivered_count = len(admin_files)

        result: list[dict[str, object]] = []
        for idx, item in enumerate(user_files):
            delivered = idx < delivered_count
            delivered_at = admin_files[idx].get("timestamp", "") if delivered else ""
            result.append(
                {
                    "timestamp": item.get("timestamp", ""),
                    "content": item.get("content", ""),
                    "delivered": delivered,
                    "delivered_at": delivered_at,
                }
            )
        return result

    def create_redeem_code(
        self,
        credits: int,
        created_by: int,
        code: str | None = None,
    ) -> RedeemCodeRecord:
        """Create and persist a single-use redeem code for `credits`."""
        if credits < 1:
            raise ValueError("Credits must be at least 1.")

        if code is not None:
            normalized = re.sub(r"\s+", "", code).upper()
            if not normalized:
                raise ValueError("Redeem code cannot be empty.")
            if normalized in self._redeem_codes:
                raise ValueError(f"Redeem code '{normalized}' already exists.")
        else:
            normalized = self._generate_unique_code()

        record: RedeemCodeRecord = {
            "code": normalized,
            "credits": int(credits),
            "created_by": int(created_by),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "claimed_by": None,
            "claimed_at": None,
        }
        self._redeem_codes[normalized] = record
        self._save()
        return record

    def _generate_unique_code(self) -> str:
        """Generate a unique readable ASTRA-XXXXXX redeem code."""
        for _ in range(50):
            suffix = "".join(secrets.choice(REDEEM_ALPHABET) for _ in range(6))
            candidate = f"ASTRA-{suffix}"
            if candidate not in self._redeem_codes:
                return candidate
        raise RuntimeError("Failed to generate a unique redeem code.")

    def redeem_code(self, code: str, user_id: int) -> tuple[bool, str, int]:
        """Attempt to claim a redeem code for `user_id`.

        Returns (success, status, credits_added) where status is one of:
        'claimed', 'invalid', or 'already_claimed'.
        """
        normalized = re.sub(r"\s+", "", code or "").upper()
        record = self._redeem_codes.get(normalized)
        if not record:
            return False, "invalid", 0
        if record.get("claimed_by") is not None:
            return False, "already_claimed", 0

        credits_added = int(record.get("credits", 0))
        record["claimed_by"] = int(user_id)
        record["claimed_at"] = datetime.now(timezone.utc).isoformat()
        self.add_credits(user_id, credits_added)
        return True, "claimed", credits_added

    def list_redeem_codes(self, only_unclaimed: bool = False) -> list[RedeemCodeRecord]:
        """Return stored redeem codes, newest first."""
        codes = list(self._redeem_codes.values())
        if only_unclaimed:
            codes = [c for c in codes if c.get("claimed_by") is None]
        return sorted(codes, key=lambda c: c.get("created_at", ""), reverse=True)


def extract_user_id_from_text(text: str | None) -> int | None:
    """Fallback parser to extract `User ID: <id>` from a forwarded message caption."""
    if not text:
        return None
    match = USER_ID_PATTERN.search(text)
    if not match:
        return None
    return int(match.group(1))
