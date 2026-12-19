# ASTRA FUD — Telegram File Bot

A Telegram bot for receiving user files/APKs with Force Channel Join, a Credit & Referral system, Storage Channel backup, and an Admin 1-on-1 chat & manual modification workflow.

## Features
- **Force Channel Join / Request**: Users must join (or request to join) `REQUIRED_CHANNEL` before using the bot.
- **Welcome & Free Credit (`/start`)**: Displays the ASTRA FUD welcome card with user details and grants 1 free credit on first start.
- **File Intake & Storage**: Users with `>= 1` credit can send files/APKs. The bot shows an animated **ASTRA FUD** status message (`~ 5-10 Minutes`), forwards the file to `ADMIN_CHAT_ID`, and backs up a copy to `STORAGE_CHANNEL`.
- **Referral & Credits (`/referral`, `/credits`)**: Users earn `+1` credit for each new user who joins via their referral link. Sending a modified file back deducts `1` credit.
- **Pricing & Contact (`/plans`, `/contact`)**: Shows Single (`$5`) and Bulk (`$40`) APK plans with a direct contact button for `@ASTRAFUDBOT`.
- **Help & Quick Menus (`/help`)**: Left-side Menu commands and bottom quick-action keyboard buttons for both users and admin.
- **Admin Tools**:
  - `/users` — Clickable user list for isolated 1-on-1 chat (until `/exit`).
  - `/userinfo <user_id>` — Full profile, credits, referrer, and list of referred users.
  - `/removeuser <user_id>` — Remove a user from the bot list.
  - `/addcredit <user_id> <amount>` — Grant or adjust user credits.
  - `/send <user_id> <message>` (or reply / caption with `<user_id>`) — Direct delivery to a user.

## Setup
1. Create a virtual environment and install dependencies:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and fill in `BOT_TOKEN`, `ADMIN_CHAT_ID`, `REQUIRED_CHANNEL`, `STORAGE_CHANNEL`, and `OWNER_USERNAME`.
3. Add your bot as an **Admin** in both `REQUIRED_CHANNEL` and `STORAGE_CHANNEL`.
4. Start the bot:
   ```powershell
   .\.venv\Scripts\python.exe -u bot.py
   ```

## Tests
```powershell
.\.venv\Scripts\pytest.exe -v
```
