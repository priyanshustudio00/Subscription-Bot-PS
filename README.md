# Telegram Subscription Bot

A paid-membership bot for Telegram channels and groups (Pyrogram + SQLite).

Admins create plans (name, days, price) and link each plan to one, several or all channels. Users pay by UPI and send a screenshot. The admin approves with one tap, the user gets private join links, and access is removed automatically when time runs out.

## Features
- Multiple channels/groups, each plan can cover any set of them
- Plans with custom duration and price (`/addplan`)
- UPI ID and QR code shown to the buyer
- Payment screenshot goes to the owner/admins with Approve / Reject buttons
- Join links are "request to join" links: the bot only approves people with an active plan, so a shared link is useless
- Renewal adds time on top of what is left
- Reminder before expiry, automatic removal after expiry
- Manual `/grant` and `/revoke`, `/subs`, `/stats`
- No external database: everything is in one SQLite file (`data/subscriptions.db`)

## Telegram setup
1. Create the bot with @BotFather.
2. Add the bot as **admin** in every channel/group with these rights:
   - Invite users via link
   - Ban users
3. Get each channel's ID (starts with `-100`), then in the bot's private chat:
   ```
   /addchannel -1001234567890
   ```

## Admin quick start
```
/setupi yourname@bank
/setqr                      (reply to your QR code photo)
/addplan Gold | 30 | 199 | all
/addplan Silver | 7 | 49 | -1001111111111,-1002222222222
/plans
```

## Commands
| Command | Who | What it does |
|---------|-----|--------------|
| `/start` | User | Show plans and buy |
| `/mysub` | User | Show active subscriptions and get fresh join links |
| `/addchannel CHAT_ID` | Admin | Add a channel (checks the bot's rights) |
| `/delchannel CHAT_ID` | Admin | Remove a channel |
| `/channels` | Admin | List channels |
| `/addplan Name \| days \| price \| channels` | Admin | Create a plan (`all` or comma separated IDs) |
| `/plans`, `/delplan ID` | Admin | List or delete plans |
| `/setupi UPI_ID`, `/setqr` | Admin | Payment details |
| `/grant USER_ID PLAN_ID` | Admin | Give a plan for free |
| `/revoke USER_ID [CHAT_ID]` | Admin | Remove access now |
| `/subs`, `/stats` | Admin | Subscribers and totals |

To change a plan, delete it and add it again. Users who already paid keep what they bought.

## Environment variables
| Name | Required | Default | Description |
|------|----------|---------|-------------|
| API_ID | Yes | | Numeric API ID from my.telegram.org |
| API_HASH | Yes | | API hash from my.telegram.org |
| BOT_TOKEN | Yes | | Token from @BotFather |
| OWNER_ID | No | set in code | Owner's Telegram ID |
| ADMIN_IDS | No | empty | Extra admins who can approve payments, comma separated |
| TZ_OFFSET_MINUTES | No | 330 | Time zone for dates shown (330 = IST) |
| REMIND_DAYS | No | 3 | Send a reminder this many days before expiry |
| CHECK_INTERVAL_SECONDS | No | 300 | How often expiry is checked |
| LINK_VALID_HOURS | No | 48 | How long a join link stays valid |
| DATA_DIR | No | `data` | Folder for the database and session |

Admins (owner and `ADMIN_IDS`) must open the bot and press Start once, otherwise Telegram will not let the bot message them.

## Run
```bash
pip install -r requirements.txt
export API_ID=123456
export API_HASH=your_hash
export BOT_TOKEN=your_token
python SubscriptionBot.py
```

## Run 24/7 on a VPS (systemd)
Create `/etc/systemd/system/subbot.service`:

```ini
[Unit]
Description=Subscription Bot
After=network.target

[Service]
WorkingDirectory=/home/ubuntu/subbot
Environment=API_ID=123456
Environment=API_HASH=your_hash
Environment=BOT_TOKEN=your_token
ExecStart=/usr/bin/python3 SubscriptionBot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now subbot
journalctl -u subbot -f
```

## Important
- Approve a payment only after you see the money in your bank/UPI app. Screenshots can be faked.
- Back up `data/subscriptions.db` regularly. It holds all subscriptions and payment history.
- Do not run this bot on Render's free plan: files are deleted on restart, and subscriptions would be lost.
- Never commit API_HASH or BOT_TOKEN to GitHub.
