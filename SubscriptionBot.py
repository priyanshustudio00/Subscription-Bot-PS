"""
Telegram Subscription Bot (Pyrogram + SQLite)

- Admin creates plans (name, days, price) and links them to one or many channels
- Users pick a plan, pay by UPI and send a screenshot
- Admin approves with one tap -> user gets private join links
- Access is removed automatically when the subscription expires
- Works with multiple channels/groups; no external database needed
"""

import os
import time
import sqlite3
import asyncio
from datetime import datetime, timedelta, timezone

# Event loop fix for Pyrogram on Python 3.12+ (must run BEFORE importing pyrogram)
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from pyrogram import Client, filters, idle
from pyrogram.enums import ChatMemberStatus, ParseMode
from pyrogram.errors import FloodWait
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

# =====================================================
# CONFIGURATION (from environment variables)
# =====================================================
try:
    API_ID = int(os.environ["API_ID"])
    API_HASH = os.environ["API_HASH"]
    BOT_TOKEN = os.environ["BOT_TOKEN"]
except KeyError as missing:
    raise SystemExit(f"Missing environment variable: {missing}")

OWNER_ID = int(os.environ.get("OWNER_ID", "8881437011"))

# Extra admins who can approve payments, e.g. ADMIN_IDS="111,222"
ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",")
    if x.lstrip("-").isdigit()
}
ADMIN_IDS.add(OWNER_ID)

TZ_OFFSET_MINUTES = int(os.environ.get("TZ_OFFSET_MINUTES", "330"))      # 330 = IST
REMIND_DAYS = int(os.environ.get("REMIND_DAYS", "3"))                    # reminder before expiry
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL_SECONDS", "300"))    # expiry check period
LINK_VALID_HOURS = int(os.environ.get("LINK_VALID_HOURS", "48"))         # invite link lifetime
MAX_PENDING_PER_USER = 3

DATA_DIR = os.path.abspath(os.environ.get("DATA_DIR", "data"))
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "subscriptions.db")

# =====================================================
# DATABASE (SQLite)
# =====================================================
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.executescript("""
CREATE TABLE IF NOT EXISTS channels (
    chat_id INTEGER PRIMARY KEY,
    title   TEXT
);
CREATE TABLE IF NOT EXISTS plans (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name     TEXT NOT NULL,
    days     INTEGER NOT NULL,
    price    REAL NOT NULL,
    channels TEXT NOT NULL            -- 'all' or comma separated chat ids
);
CREATE TABLE IF NOT EXISTS subs (
    user_id    INTEGER NOT NULL,
    chat_id    INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    reminded   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, chat_id)
);
CREATE TABLE IF NOT EXISTS payments (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    user_name  TEXT,
    plan_id    INTEGER,
    plan_name  TEXT NOT NULL,
    days       INTEGER NOT NULL,
    channels   TEXT NOT NULL,
    amount     REAL NOT NULL,
    status     TEXT NOT NULL,         -- pending / approved / rejected
    file_id    TEXT,
    caption    TEXT,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
""")
db.commit()


def q_all(sql, params=()):
    return db.execute(sql, params).fetchall()


def q_one(sql, params=()):
    return db.execute(sql, params).fetchone()


def q_run(sql, params=()):
    cur = db.execute(sql, params)
    db.commit()
    return cur


def get_setting(key):
    row = q_one("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else None


def set_setting(key, value):
    q_run(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


# =====================================================
# HELPERS
# =====================================================
app = Client(
    "subscription_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    workdir=DATA_DIR,
    parse_mode=ParseMode.DISABLED,   # plain text everywhere, no formatting surprises
)

awaiting = {}  # user_id -> plan_id (user is about to send a payment screenshot)


def is_admin_id(user_id):
    return user_id in ADMIN_IDS


def is_admin(message):
    return bool(message.from_user and is_admin_id(message.from_user.id))


def fmt_ts(ts):
    tz = timezone(timedelta(minutes=TZ_OFFSET_MINUTES))
    return datetime.fromtimestamp(ts, tz).strftime("%d %b %Y, %I:%M %p")


def chan_title(chat_id):
    row = q_one("SELECT title FROM channels WHERE chat_id=?", (chat_id,))
    return (row["title"] if row and row["title"] else str(chat_id))


def plan_channel_ids(spec):
    """Resolve a plan's channel spec ('all' or '-100..,-100..') to existing channel ids."""
    existing = {r["chat_id"] for r in q_all("SELECT chat_id FROM channels")}
    if spec == "all":
        return sorted(existing)
    ids = []
    for part in spec.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit() and int(part) in existing:
            ids.append(int(part))
    return ids


def activate(user_id, days, chat_ids):
    """Give (or extend) access to each channel. Returns {chat_id: expires_at}."""
    now = int(time.time())
    result = {}
    for cid in chat_ids:
        row = q_one(
            "SELECT expires_at FROM subs WHERE user_id=? AND chat_id=?", (user_id, cid)
        )
        base = max(now, row["expires_at"]) if row else now
        new_expiry = base + days * 86400
        q_run(
            "INSERT INTO subs(user_id, chat_id, expires_at, reminded) VALUES(?,?,?,0) "
            "ON CONFLICT(user_id, chat_id) DO UPDATE SET "
            "expires_at=excluded.expires_at, reminded=0",
            (user_id, cid, new_expiry),
        )
        result[cid] = new_expiry
    return result


def has_active_sub(user_id, chat_id):
    return q_one(
        "SELECT 1 FROM subs WHERE user_id=? AND chat_id=? AND expires_at>?",
        (user_id, chat_id, int(time.time())),
    ) is not None


async def make_links(client, user_id, chat_ids):
    """Join-request invite links. The bot only approves users with an active plan."""
    expire = datetime.now(timezone.utc) + timedelta(hours=LINK_VALID_HOURS)
    lines = []
    for cid in chat_ids:
        title = chan_title(cid)
        try:
            link = await client.create_chat_invite_link(
                cid,
                name=f"sub_{user_id}"[:32],
                expire_date=expire,
                creates_join_request=True,
            )
            lines.append(f"• {title}\n{link.invite_link}")
        except Exception as e:
            print("Invite link error:", cid, repr(e))
            lines.append(f"• {title}: could not create a link, please contact the admin.")
    return "\n\n".join(lines)


async def remove_member(client, chat_id, user_id):
    """Kick (ban + unban) so the user can join again after renewing."""
    for _ in range(2):
        try:
            await client.ban_chat_member(chat_id, user_id)
            await client.unban_chat_member(chat_id, user_id)
            return True
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except Exception as e:
            print("Remove member error:", chat_id, user_id, repr(e))
            return False
    return False


async def safe_send(client, user_id, text, **kwargs):
    try:
        await client.send_message(user_id, text, **kwargs)
        return True
    except Exception as e:
        print("Send error:", user_id, repr(e))
        return False


# =====================================================
# USER COMMANDS
# =====================================================
@app.on_message(filters.command("start") & filters.private)
async def start_command(client, message):
    plans = q_all("SELECT * FROM plans ORDER BY price")
    if not plans:
        await message.reply_text("👋 Welcome! No plans are available yet. Please check back soon.")
        return

    buttons = [
        [InlineKeyboardButton(
            f"{p['name']} • {p['days']} days • ₹{p['price']:g}", callback_data=f"plan:{p['id']}"
        )]
        for p in plans
    ]
    await message.reply_text(
        "👋 Welcome!\n\nChoose a plan to get access:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


@app.on_message(filters.command("myid"))
async def my_id(client, message):
    if message.from_user:
        await message.reply_text(f"🆔 {message.from_user.id}")


@app.on_message(filters.command("mysub") & filters.private)
async def my_sub(client, message):
    rows = q_all(
        "SELECT chat_id, expires_at FROM subs WHERE user_id=? AND expires_at>? ORDER BY expires_at",
        (message.from_user.id, int(time.time())),
    )
    if not rows:
        await message.reply_text("You have no active subscription. Send /start to buy a plan.")
        return

    text = "✅ Your active subscriptions\n\n"
    for r in rows:
        text += f"• {chan_title(r['chat_id'])}\n  Expires: {fmt_ts(r['expires_at'])}\n"
    await message.reply_text(
        text,
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔗 Get join links", callback_data="getlinks")]]
        ),
    )


@app.on_callback_query(filters.regex(r"^plan:(\d+)$"))
async def choose_plan(client, cq):
    plan_id = int(cq.data.split(":")[1])
    plan = q_one("SELECT * FROM plans WHERE id=?", (plan_id,))
    if not plan:
        await cq.answer("This plan is no longer available.", show_alert=True)
        return

    upi = get_setting("upi_id")
    qr = get_setting("qr_file_id")
    if not upi and not qr:
        await cq.answer("Payment details are not set up yet. Please contact the admin.", show_alert=True)
        return

    pending = q_one(
        "SELECT COUNT(*) AS c FROM payments WHERE user_id=? AND status='pending'",
        (cq.from_user.id,),
    )["c"]
    if pending >= MAX_PENDING_PER_USER:
        await cq.answer("You already have payments waiting for approval. Please wait.", show_alert=True)
        return

    chans = plan_channel_ids(plan["channels"])
    titles = "\n".join(f"  • {chan_title(c)}" for c in chans) or "  (none)"
    text = (
        f"📦 {plan['name']}\n"
        f"⏳ Duration: {plan['days']} days\n"
        f"💰 Price: ₹{plan['price']:g}\n\n"
        f"📺 You will get access to:\n{titles}\n\n"
    )
    if upi:
        text += f"Pay ₹{plan['price']:g} to this UPI ID:\n{upi}\n\n"
    text += (
        "After paying, send the payment screenshot here as a photo. "
        "You can add the transaction ID as the caption."
    )

    awaiting[cq.from_user.id] = plan_id
    cancel = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="cancel")]])

    if qr:
        try:
            await client.send_photo(cq.from_user.id, qr, caption=text, reply_markup=cancel)
        except Exception as e:
            print("QR send error:", repr(e))
            await client.send_message(cq.from_user.id, text, reply_markup=cancel)
    else:
        await client.send_message(cq.from_user.id, text, reply_markup=cancel)
    await cq.answer()


@app.on_callback_query(filters.regex(r"^cancel$"))
async def cancel_purchase(client, cq):
    awaiting.pop(cq.from_user.id, None)
    await cq.answer("Cancelled.")
    try:
        await cq.message.delete()
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^getlinks$"))
async def get_links(client, cq):
    rows = q_all(
        "SELECT chat_id FROM subs WHERE user_id=? AND expires_at>?",
        (cq.from_user.id, int(time.time())),
    )
    if not rows:
        await cq.answer("You have no active subscription.", show_alert=True)
        return
    links = await make_links(client, cq.from_user.id, [r["chat_id"] for r in rows])
    await client.send_message(
        cq.from_user.id,
        f"🔗 Tap a link, then press 'Request to join'. You will be approved automatically.\n\n{links}",
    )
    await cq.answer()


@app.on_message(filters.photo & filters.private)
async def receive_screenshot(client, message):
    user = message.from_user
    plan_id = awaiting.pop(user.id, None)
    if plan_id is None:
        return  # not in a purchase flow; ignore

    plan = q_one("SELECT * FROM plans WHERE id=?", (plan_id,))
    if not plan:
        await message.reply_text("❌ That plan is no longer available. Send /start to see the current plans.")
        return

    pending = q_one(
        "SELECT COUNT(*) AS c FROM payments WHERE user_id=? AND status='pending'", (user.id,)
    )["c"]
    if pending >= MAX_PENDING_PER_USER:
        await message.reply_text("⏳ You already have payments waiting for approval. Please wait.")
        return

    name = user.first_name or "User"
    cur = q_run(
        "INSERT INTO payments(user_id, user_name, plan_id, plan_name, days, channels, amount, "
        "status, file_id, caption, created_at) VALUES(?,?,?,?,?,?,?,'pending',?,?,?)",
        (
            user.id, name, plan["id"], plan["name"], plan["days"], plan["channels"],
            plan["price"], message.photo.file_id, message.caption or "", int(time.time()),
        ),
    )
    pid = cur.lastrowid

    username = f"@{user.username}" if user.username else "no username"
    caption = (
        f"💳 New payment #{pid}\n"
        f"👤 {name} ({username})\n"
        f"🆔 {user.id}\n"
        f"📦 {plan['name']} • {plan['days']} days\n"
        f"💰 ₹{plan['price']:g}\n"
        f"📝 {message.caption or '-'}"
    )
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Approve", callback_data=f"ok:{pid}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"no:{pid}"),
    ]])

    sent = 0
    for admin_id in ADMIN_IDS:
        try:
            await client.send_photo(admin_id, message.photo.file_id, caption=caption, reply_markup=markup)
            sent += 1
        except Exception as e:
            print("Could not notify admin:", admin_id, repr(e))

    if sent == 0:
        q_run("DELETE FROM payments WHERE id=?", (pid,))
        await message.reply_text("❌ Could not reach the admin right now. Please try again later.")
        return

    await message.reply_text(
        "✅ Screenshot received!\n\nThe admin will verify your payment shortly. "
        "You will get your join links as soon as it is approved."
    )


# =====================================================
# PAYMENT APPROVAL (ADMIN BUTTONS)
# =====================================================
async def mark_message(cq, note):
    try:
        base = cq.message.caption or cq.message.text or ""
        await cq.message.edit_caption(f"{base}\n\n{note}", reply_markup=None)
    except Exception as e:
        print("Edit caption error:", repr(e))


@app.on_callback_query(filters.regex(r"^(ok|no):(\d+)$"))
async def decide_payment(client, cq):
    if not is_admin_id(cq.from_user.id):
        await cq.answer("Not allowed.", show_alert=True)
        return

    action, pid = cq.data.split(":")
    pid = int(pid)
    pay = q_one("SELECT * FROM payments WHERE id=?", (pid,))
    if not pay or pay["status"] != "pending":
        await cq.answer("This payment was already processed.", show_alert=True)
        await mark_message(cq, "ℹ️ Already processed.")
        return

    admin_name = cq.from_user.first_name or str(cq.from_user.id)

    if action == "no":
        cur = q_run("UPDATE payments SET status='rejected' WHERE id=? AND status='pending'", (pid,))
        if cur.rowcount == 0:
            await cq.answer("Already processed.", show_alert=True)
            return
        await safe_send(
            client, pay["user_id"],
            f"❌ Your payment #{pid} could not be verified. "
            "If you paid, please contact the admin with your transaction ID."
        )
        await cq.answer("Rejected.")
        await mark_message(cq, f"❌ Rejected by {admin_name}")
        return

    chat_ids = plan_channel_ids(pay["channels"])
    if not chat_ids:
        await cq.answer(
            "This plan has no valid channels any more. Fix the plan/channels first.",
            show_alert=True,
        )
        return

    cur = q_run("UPDATE payments SET status='approved' WHERE id=? AND status='pending'", (pid,))
    if cur.rowcount == 0:
        await cq.answer("Already processed.", show_alert=True)
        return

    expiries = activate(pay["user_id"], pay["days"], chat_ids)
    links = await make_links(client, pay["user_id"], chat_ids)
    last = max(expiries.values())

    delivered = await safe_send(
        client, pay["user_id"],
        f"✅ Payment approved!\n\n"
        f"📦 {pay['plan_name']} • valid until {fmt_ts(last)}\n\n"
        f"🔗 Tap a link, then press 'Request to join'. You will be approved automatically.\n\n{links}",
    )
    await cq.answer("Approved.")
    note = f"✅ Approved by {admin_name}"
    if not delivered:
        note += "\n⚠️ Could not message the user. Ask them to send /mysub to the bot."
    await mark_message(cq, note)


# =====================================================
# JOIN REQUESTS (only subscribers get in)
# =====================================================
@app.on_chat_join_request()
async def on_join_request(client, request):
    chat_id = request.chat.id
    if not q_one("SELECT 1 FROM channels WHERE chat_id=?", (chat_id,)):
        return  # not one of our managed channels

    user_id = request.from_user.id
    try:
        if is_admin_id(user_id) or has_active_sub(user_id, chat_id):
            await client.approve_chat_join_request(chat_id, user_id)
        else:
            await client.decline_chat_join_request(chat_id, user_id)
            await safe_send(
                client, user_id,
                "❌ You need an active subscription to join. Send /start to see the plans."
            )
    except FloodWait as e:
        await asyncio.sleep(e.value + 1)
    except Exception as e:
        print("Join request error:", repr(e))


# =====================================================
# ADMIN COMMANDS
# =====================================================
@app.on_message(filters.command("help") & filters.private)
async def help_command(client, message):
    if not is_admin(message):
        return
    await message.reply_text(
        "👑 ADMIN COMMANDS\n\n"
        "CHANNELS\n"
        "/addchannel CHAT_ID - Add a channel/group (bot must be admin there)\n"
        "/delchannel CHAT_ID - Remove a channel\n"
        "/channels - List channels\n\n"
        "PLANS\n"
        "/addplan Name | days | price | channels\n"
        "   channels = all  OR  -100111,-100222\n"
        "/plans - List plans\n"
        "/delplan PLAN_ID - Delete a plan\n\n"
        "PAYMENT DETAILS\n"
        "/setupi UPI_ID - Set the UPI ID\n"
        "/setqr - Reply to a photo to set the QR code\n\n"
        "USERS\n"
        "/grant USER_ID PLAN_ID - Give a plan for free\n"
        "/revoke USER_ID [CHAT_ID] - Remove access now\n"
        "/subs - Active subscribers\n"
        "/stats - Summary"
    )


@app.on_message(filters.command("addchannel") & filters.private)
async def add_channel(client, message):
    if not is_admin(message):
        return
    if len(message.command) < 2 or not message.command[1].lstrip("-").isdigit():
        await message.reply_text("Usage: /addchannel -1001234567890")
        return

    chat_id = int(message.command[1])
    try:
        chat = await client.get_chat(chat_id)
        me = await client.get_chat_member(chat_id, "me")
    except Exception as e:
        await message.reply_text(
            f"❌ Could not access that chat. Add the bot as an admin first.\n\n{str(e)[:500]}"
        )
        return

    privileges = getattr(me, "privileges", None)
    is_chat_admin = me.status == ChatMemberStatus.ADMINISTRATOR
    can_invite = bool(privileges and getattr(privileges, "can_invite_users", False))
    can_ban = bool(privileges and getattr(privileges, "can_restrict_members", False))
    if not (is_chat_admin and can_invite and can_ban):
        await message.reply_text(
            "❌ The bot needs these admin rights in that chat:\n"
            "• Invite users via link\n"
            "• Ban users\n\n"
            "Give the rights and run the command again."
        )
        return

    title = chat.title or str(chat_id)
    q_run(
        "INSERT INTO channels(chat_id, title) VALUES(?,?) "
        "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title",
        (chat_id, title),
    )
    await message.reply_text(f"✅ Channel added: {title}\n🆔 {chat_id}")


@app.on_message(filters.command("delchannel") & filters.private)
async def del_channel(client, message):
    if not is_admin(message):
        return
    if len(message.command) < 2 or not message.command[1].lstrip("-").isdigit():
        await message.reply_text("Usage: /delchannel -1001234567890")
        return

    chat_id = int(message.command[1])
    if not q_one("SELECT 1 FROM channels WHERE chat_id=?", (chat_id,)):
        await message.reply_text("❌ Channel not found.")
        return

    q_run("DELETE FROM channels WHERE chat_id=?", (chat_id,))
    q_run("DELETE FROM subs WHERE chat_id=?", (chat_id,))
    await message.reply_text(
        "🗑️ Channel removed. Plans that listed it will skip it. "
        "Existing members are not kicked."
    )


@app.on_message(filters.command("channels") & filters.private)
async def list_channels(client, message):
    if not is_admin(message):
        return
    rows = q_all("SELECT * FROM channels ORDER BY title")
    if not rows:
        await message.reply_text("No channels yet. Use /addchannel.")
        return
    text = "📺 Channels\n\n"
    for r in rows:
        text += f"• {r['title']}\n  {r['chat_id']}\n"
    await message.reply_text(text)


@app.on_message(filters.command("addplan") & filters.private)
async def add_plan(client, message):
    if not is_admin(message):
        return

    usage = (
        "Usage:\n/addplan Name | days | price | channels\n\n"
        "Examples:\n/addplan Gold | 30 | 199 | all\n"
        "/addplan Silver | 7 | 49 | -1001111111111,-1002222222222"
    )
    if len(message.command) < 2:
        await message.reply_text(usage)
        return

    parts = [p.strip() for p in message.text.split(None, 1)[1].split("|")]
    if len(parts) != 4:
        await message.reply_text(usage)
        return

    name, days_s, price_s, chan_s = parts
    try:
        days = int(days_s)
        price = float(price_s)
        if not name or days <= 0 or price <= 0:
            raise ValueError
    except ValueError:
        await message.reply_text("❌ Name must not be empty; days and price must be above 0.\n\n" + usage)
        return

    if chan_s.lower() == "all":
        spec = "all"
        if not q_all("SELECT 1 FROM channels"):
            await message.reply_text("❌ Add a channel first with /addchannel.")
            return
    else:
        ids = [x.strip() for x in chan_s.split(",") if x.strip()]
        existing = {str(r["chat_id"]) for r in q_all("SELECT chat_id FROM channels")}
        bad = [x for x in ids if x not in existing]
        if not ids or bad:
            await message.reply_text(
                "❌ These channels are not added yet: " + (", ".join(bad) or chan_s)
                + "\nUse /channels to see the valid IDs."
            )
            return
        spec = ",".join(ids)

    cur = q_run(
        "INSERT INTO plans(name, days, price, channels) VALUES(?,?,?,?)",
        (name, days, price, spec),
    )
    await message.reply_text(
        f"✅ Plan #{cur.lastrowid} created\n\n📦 {name}\n⏳ {days} days\n💰 ₹{price:g}\n"
        f"📺 {'All channels' if spec == 'all' else spec}"
    )


@app.on_message(filters.command("plans") & filters.private)
async def list_plans(client, message):
    if not is_admin(message):
        return
    rows = q_all("SELECT * FROM plans ORDER BY id")
    if not rows:
        await message.reply_text("No plans yet. Use /addplan.")
        return
    text = "📦 Plans\n\n"
    for p in rows:
        chans = plan_channel_ids(p["channels"])
        names = ", ".join(chan_title(c) for c in chans) or "(no valid channels)"
        scope = "all channels" if p["channels"] == "all" else "selected channels"
        text += (
            f"#{p['id']} {p['name']}\n"
            f"   ⏳ {p['days']} days • 💰 ₹{p['price']:g}\n"
            f"   📺 {scope}: {names}\n\n"
        )
    await message.reply_text(text[:4000])


@app.on_message(filters.command("delplan") & filters.private)
async def del_plan(client, message):
    if not is_admin(message):
        return
    if len(message.command) < 2 or not message.command[1].isdigit():
        await message.reply_text("Usage: /delplan PLAN_ID")
        return
    cur = q_run("DELETE FROM plans WHERE id=?", (int(message.command[1]),))
    await message.reply_text("🗑️ Plan deleted." if cur.rowcount else "❌ Plan not found.")


@app.on_message(filters.command("setupi") & filters.private)
async def set_upi(client, message):
    if not is_admin(message):
        return
    if len(message.command) < 2:
        await message.reply_text("Usage: /setupi yourname@bank")
        return
    set_setting("upi_id", message.command[1].strip())
    await message.reply_text("✅ UPI ID saved.")


@app.on_message(filters.command("setqr") & filters.private)
async def set_qr(client, message):
    if not is_admin(message):
        return
    target = message.reply_to_message
    if not target or not target.photo:
        await message.reply_text("Reply to your QR code photo with /setqr.")
        return
    set_setting("qr_file_id", target.photo.file_id)
    await message.reply_text("✅ QR code saved.")


@app.on_message(filters.command("grant") & filters.private)
async def grant(client, message):
    if not is_admin(message):
        return
    if (
        len(message.command) < 3
        or not message.command[1].isdigit()
        or not message.command[2].isdigit()
    ):
        await message.reply_text("Usage: /grant USER_ID PLAN_ID")
        return

    user_id, plan_id = int(message.command[1]), int(message.command[2])
    plan = q_one("SELECT * FROM plans WHERE id=?", (plan_id,))
    if not plan:
        await message.reply_text("❌ Plan not found.")
        return
    chat_ids = plan_channel_ids(plan["channels"])
    if not chat_ids:
        await message.reply_text("❌ That plan has no valid channels.")
        return

    expiries = activate(user_id, plan["days"], chat_ids)
    links = await make_links(client, user_id, chat_ids)
    delivered = await safe_send(
        client, user_id,
        f"🎁 You have been given access: {plan['name']} • valid until {fmt_ts(max(expiries.values()))}\n\n"
        f"🔗 Tap a link, then press 'Request to join'.\n\n{links}",
    )
    await message.reply_text(
        f"✅ Granted '{plan['name']}' to {user_id}."
        + ("" if delivered else "\n⚠️ Could not message the user (they must start the bot first).")
    )


@app.on_message(filters.command("revoke") & filters.private)
async def revoke(client, message):
    if not is_admin(message):
        return
    if len(message.command) < 2 or not message.command[1].isdigit():
        await message.reply_text("Usage: /revoke USER_ID [CHAT_ID]")
        return

    user_id = int(message.command[1])
    if len(message.command) >= 3 and message.command[2].lstrip("-").isdigit():
        rows = q_all("SELECT chat_id FROM subs WHERE user_id=? AND chat_id=?",
                     (user_id, int(message.command[2])))
    else:
        rows = q_all("SELECT chat_id FROM subs WHERE user_id=?", (user_id,))

    if not rows:
        await message.reply_text("❌ No matching subscription found.")
        return

    failed = 0
    for r in rows:
        ok = await remove_member(client, r["chat_id"], user_id)
        failed += 0 if ok else 1
        q_run("DELETE FROM subs WHERE user_id=? AND chat_id=?", (user_id, r["chat_id"]))
    await message.reply_text(
        f"✅ Revoked {len(rows)} subscription(s) for {user_id}."
        + (f"\n⚠️ Could not remove them from {failed} chat(s). Check the bot's admin rights." if failed else "")
    )


@app.on_message(filters.command("subs") & filters.private)
async def list_subs(client, message):
    if not is_admin(message):
        return
    rows = q_all(
        "SELECT user_id, chat_id, expires_at FROM subs WHERE expires_at>? "
        "ORDER BY expires_at LIMIT 40",
        (int(time.time()),),
    )
    if not rows:
        await message.reply_text("No active subscribers.")
        return
    text = "👥 Active subscriptions (soonest to expire first)\n\n"
    for r in rows:
        text += f"{r['user_id']} • {chan_title(r['chat_id'])} • {fmt_ts(r['expires_at'])}\n"
    await message.reply_text(text[:4000])


@app.on_message(filters.command("stats") & filters.private)
async def stats(client, message):
    if not is_admin(message):
        return
    now = int(time.time())
    users = q_one("SELECT COUNT(DISTINCT user_id) AS c FROM subs WHERE expires_at>?", (now,))["c"]
    pending = q_one("SELECT COUNT(*) AS c FROM payments WHERE status='pending'")["c"]
    approved = q_one(
        "SELECT COUNT(*) AS c, COALESCE(SUM(amount),0) AS s FROM payments WHERE status='approved'"
    )
    channels = q_one("SELECT COUNT(*) AS c FROM channels")["c"]
    plans = q_one("SELECT COUNT(*) AS c FROM plans")["c"]
    await message.reply_text(
        "📊 Stats\n\n"
        f"📺 Channels: {channels}\n"
        f"📦 Plans: {plans}\n"
        f"👥 Active subscribers: {users}\n"
        f"⏳ Pending payments: {pending}\n"
        f"✅ Approved payments: {approved['c']} (₹{approved['s']:g})"
    )


# =====================================================
# EXPIRY WORKER
# =====================================================
async def run_expiry_pass(client):
    now = int(time.time())

    # 1) Reminders
    soon = q_all(
        "SELECT user_id, chat_id, expires_at FROM subs "
        "WHERE reminded=0 AND expires_at>? AND expires_at<=?",
        (now, now + REMIND_DAYS * 86400),
    )
    for r in soon:
        await safe_send(
            client, r["user_id"],
            f"⏰ Your access to {chan_title(r['chat_id'])} expires on {fmt_ts(r['expires_at'])}.\n"
            "Send /start to renew; the new time is added on top of what is left."
        )
        q_run("UPDATE subs SET reminded=1 WHERE user_id=? AND chat_id=?", (r["user_id"], r["chat_id"]))

    # 2) Expired -> remove from channel
    expired = q_all("SELECT user_id, chat_id FROM subs WHERE expires_at<=?", (now,))
    for r in expired:
        removed = await remove_member(client, r["chat_id"], r["user_id"])
        q_run("DELETE FROM subs WHERE user_id=? AND chat_id=?", (r["user_id"], r["chat_id"]))
        await safe_send(
            client, r["user_id"],
            f"⌛ Your subscription for {chan_title(r['chat_id'])} has expired. "
            "Send /start to renew."
        )
        if not removed:
            await safe_send(
                client, OWNER_ID,
                f"⚠️ Could not remove user {r['user_id']} from {chan_title(r['chat_id'])}. "
                "Check the bot's admin rights."
            )
        await asyncio.sleep(0.5)  # stay well below Telegram's flood limits


async def expiry_loop(client):
    while True:
        try:
            await run_expiry_pass(client)
        except Exception as e:
            print("Expiry loop error:", repr(e))
        await asyncio.sleep(CHECK_INTERVAL)


# =====================================================
# RUN
# =====================================================
background_tasks = []


async def main():
    await app.start()
    background_tasks.append(asyncio.create_task(expiry_loop(app)))

    me = await app.get_me()
    print("====================================")
    print(f"SUBSCRIPTION BOT RUNNING as @{me.username}")
    print(f"Admins: {sorted(ADMIN_IDS)}")
    print("====================================")

    await idle()
    await app.stop()


if __name__ == "__main__":
    app.run(main())
