#!/usr/bin/env python3
# app.py - Telegram bot with Persian/English localization and expiry worker.

import os
import json
import logging
import traceback
import asyncio
import requests
import psycopg2
import psycopg2.extras
from datetime import datetime, timedelta
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, CallbackQueryHandler, MessageHandler, filters, ConversationHandler
import secrets, re
from dotenv import load_dotenv

load_dotenv()

# config
TELEGRAM_TOKEN = os.getenv('TELEGRAM_TOKEN')
DATABASE_URL = os.getenv('DATABASE_URL')
ROUTERS_JSON = os.getenv('ROUTERS_JSON', '[]')
ROUTERS_JSON_FILE = os.getenv('ROUTERS_JSON_FILE')
MIKROTIK_VERIFY = os.getenv('MIKROTIK_VERIFY', 'true').lower() == 'true'
ADMIN_TELEGRAM_IDS = set(int(x.strip()) for x in os.getenv('ADMIN_TELEGRAM_IDS','').split(',') if x.strip())
DISABLE_ON_EXPIRE = os.getenv('DISABLE_ON_EXPIRE','true').lower() == 'true'
AUTO_PROVISION = os.getenv('AUTO_PROVISION','true').lower() == 'true'

# reminder days CSV like "7,3,1"
REMINDER_DAYS = sorted({int(x.strip()) for x in os.getenv('REMINDER_DAYS','7,3,1').split(',') if x.strip()})

def load_routers_from_env():
    # Prefer external file to avoid JSON escaping issues in .env
    if ROUTERS_JSON_FILE and os.path.exists(ROUTERS_JSON_FILE):
        try:
            with open(ROUTERS_JSON_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            logging.error('Failed to load ROUTERS from file %s: %s', ROUTERS_JSON_FILE, e)
            return []
    # Fallback to inline JSON env var
    try:
        return json.loads(ROUTERS_JSON)
    except Exception as e:
        logging.error('Invalid ROUTERS_JSON; using empty list. Error: %s. Value was: %s', e, ROUTERS_JSON)
        return []

ROUTERS = load_routers_from_env()

# logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logger = logging.getLogger("mikrotik-bot")


# DB
def get_conn():
    return psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.DictCursor)

def init_db():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS accounts (
                id SERIAL PRIMARY KEY,
                tg_username TEXT UNIQUE,
                tg_id BIGINT,
                encrypted_password TEXT NOT NULL,
                router_name TEXT NOT NULL,
                created_at TIMESTAMP NOT NULL,
                expires_at TIMESTAMP NOT NULL,
                status TEXT NOT NULL
            )""")
            # events audit log table
            cur.execute("""CREATE TABLE IF NOT EXISTS events (
                id SERIAL PRIMARY KEY,
                ts TIMESTAMP NOT NULL DEFAULT now(),
                actor_tg_id BIGINT,
                action TEXT NOT NULL,
                target_username TEXT,
                router_name TEXT,
                meta JSONB
            )""")
            # usage stats table (append-only)
            cur.execute("""CREATE TABLE IF NOT EXISTS usage_stats (
                id SERIAL PRIMARY KEY,
                ts TIMESTAMP NOT NULL DEFAULT now(),
                tg_username TEXT NOT NULL,
                router_name TEXT NOT NULL,
                bytes_in BIGINT DEFAULT 0,
                bytes_out BIGINT DEFAULT 0,
                uptime_seconds BIGINT DEFAULT 0
            )""")
            # indexes to speed lookups
            try:
                cur.execute("CREATE INDEX IF NOT EXISTS idx_accounts_status ON accounts(status)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_accounts_expires_at ON accounts(expires_at)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_accounts_status_expires ON accounts(status, expires_at)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_usage_stats_user_ts ON usage_stats(tg_username, ts)")
            except Exception:
                pass
            # add status check constraint if absent (best-effort)
            try:
                cur.execute("ALTER TABLE accounts ADD CONSTRAINT accounts_status_chk CHECK (status IN ('active','suspended','expired'))")
            except Exception:
                pass
            # add tg_id column if missing (best-effort)
            try:
                cur.execute("ALTER TABLE accounts ADD COLUMN IF NOT EXISTS tg_id BIGINT")
            except Exception:
                pass
            conn.commit()

def save_account(tg_username, password, router_name, days):
    now = datetime.utcnow()
    expires = now + timedelta(days=int(days))
    token = password
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO accounts (tg_username, encrypted_password, router_name, created_at, expires_at, status)
                           VALUES (%s,%s,%s,%s,%s,%s)
                           ON CONFLICT (tg_username) DO UPDATE SET encrypted_password=EXCLUDED.encrypted_password, router_name=EXCLUDED.router_name, created_at=EXCLUDED.created_at, expires_at=EXCLUDED.expires_at, status=EXCLUDED.status
                        """, (tg_username, token, router_name, now, expires, 'active'))
            conn.commit()
    return now, expires

def get_account(tg_username):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT tg_username, encrypted_password, router_name, created_at, expires_at, status FROM accounts WHERE tg_username=%s", (tg_username,))
            row = cur.fetchone()
            return row

def delete_account_local(tg_username):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM accounts WHERE tg_username=%s", (tg_username,))
            conn.commit()

def update_status_local(tg_username, status):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE accounts SET status=%s WHERE tg_username=%s", (status, tg_username))
            conn.commit()

def extend_account_local(tg_username, extra_days):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT expires_at FROM accounts WHERE tg_username=%s", (tg_username,))
            row = cur.fetchone()
            if not row:
                return None
            new_expires = row['expires_at'] + timedelta(days=int(extra_days))
            cur.execute("UPDATE accounts SET expires_at=%s WHERE tg_username=%s", (new_expires, tg_username))
            conn.commit()
            return new_expires

def set_account_tg_id(tg_username, tg_id):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE accounts SET tg_id=%s WHERE tg_username=%s", (tg_id, tg_username))
            conn.commit()

def log_event(action, actor_tg_id=None, target_username=None, router_name=None, meta=None):
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO events(action, actor_tg_id, target_username, router_name, meta) VALUES (%s,%s,%s,%s,%s)",
                    (action, actor_tg_id, target_username, router_name, json.dumps(meta) if meta is not None else None)
                )
                conn.commit()
    except Exception as e:
        logger.error('Failed to log event %s: %s', action, e)

# Router helpers
def router_by_name(name):
    for r in ROUTERS:
        if r.get('name') == name:
            return r
    return None

def rest_auth(router):
    return (router['user'], router['pass'])

def router_base(router):
    return f"https://{router['ip']}/rest"

def create_ppp_secret(router, username, password, profile='default', service='ovpn', comment=None):
    url = f"{router_base(router)}/ppp/secret"
    payload = {'name': username, 'password': password, 'profile': profile, 'service': service}
    if comment:
        payload['comment'] = comment
    r = requests.put(url, json=payload, auth=rest_auth(router), verify=MIKROTIK_VERIFY, timeout=15)
    r.raise_for_status()
    return r.json()

def find_ppp_secret(router, username):
    url = f"{router_base(router)}/ppp/secret"
    r = requests.get(url, params={'name': username}, auth=rest_auth(router), verify=MIKROTIK_VERIFY, timeout=15)
    r.raise_for_status()
    js = r.json()
    return js[0] if js else None

def patch_ppp_secret(router, id_str, body):
    url = f"{router_base(router)}/ppp/secret/{id_str}"
    r = requests.patch(url, json=body, auth=rest_auth(router), verify=MIKROTIK_VERIFY, timeout=15)
    r.raise_for_status()
    return r.json()

def delete_ppp_secret(router, id_str):
    url = f"{router_base(router)}/ppp/secret/{id_str}"
    r = requests.delete(url, auth=rest_auth(router), verify=MIKROTIK_VERIFY, timeout=15)
    return r.status_code in (200,204)

def list_active(router):
    url = f"{router_base(router)}/ppp/active"
    r = requests.get(url, auth=rest_auth(router), verify=MIKROTIK_VERIFY, timeout=15)
    r.raise_for_status()
    return r.json()

# Utilities
def gen_password_from_username(username):
    out = []
    for ch in username:
        if ch.isalpha():
            out.append(ch.upper() if secrets.randbelow(2)==1 else ch.lower())
        else:
            out.append(ch)
    digits = ''.join(str(secrets.randbelow(10)) for _ in range(4))
    return ''.join(out) + digits

def is_persian(text):
    return bool(re.search('[\u0600-\u06FF]', text))

def detect_lang(update: Update):
    try:
        code = update.effective_user.language_code or ''
        if code.startswith('fa'): return 'fa'
    except Exception:
        pass
    if update.effective_message and update.effective_message.text:
        if is_persian(update.effective_message.text):
            return 'fa'
    return 'en'

# Localized messages
MESSAGES = {
    'en': {
        'welcome': 'Hello and welcome to ourbot\nPlease choose:',
        'not_auth': 'You are not authorized to use this bot.',
        'no_tg_username': 'You must set a Telegram username to use this service.',
        'created': 'Created user {username} on {router}\nPassword: {password}\nExpires: {expires}',
        'send_username': 'Please send the VPN username (Telegram username):',
        'not_found': 'Account not found.',
        'show': 'Account {username} on {router}\nStatus: {status}\nExpires: {expires}',
        'suspended': 'User {username} suspended on {router}.',
        'unsuspended': 'User {username} unsuspended on {router}.',
        'deleted': 'Deleted user {username} from {router}.',
        'ask_days': 'How many days to extend?',
        'renewed': 'Extended {username} until {expires}',
        'admin_notif_prefix': '[Admin Notice] ',
        'report_header': 'Accounts report:',
        'events_header': 'Recent events:',
        'user_menu_header': 'Choose an option:',
        'buy': 'Buy/Create account',
        'renew_btn': 'Renew',
        'suspend_btn': 'Suspend/Unsuspend',
        'my_account': 'My account',
        'enter_days': 'Enter number of days:',
        'pending_approval': 'Your request was sent to admins. You will be notified.',
        'no_account': 'No account found for your username.',
        'reminder_msg': 'Your account expires on {date}. Tap to renew.',
        'pay_placeholder': 'Payment is not configured. Admin will contact you.'
    },
    'fa': {
        'welcome': 'سلام و خوش آمدید به ربات ما\nلطفا انتخاب کنید:',
        'not_auth': 'شما اجازه استفاده از این ربات را ندارید.',
        'no_tg_username': 'شما باید یک نام کاربری در تلگرام تنظیم کنید تا از این سرویس استفاده کنید.',
        'created': 'کاربر {username} در {router} ساخته شد\nرمز عبور: {password}\nتاریخ انقضا: {expires}',
        'send_username': 'نام کاربری VPN (نام کاربری تلگرام) را ارسال کنید:',
        'not_found': 'حساب یافت نشد.',
        'show': 'حساب {username} در {router}\nوضعیت: {status}\nانقضا: {expires}',
        'suspended': 'کاربر {username} در {router} معلق شد.',
        'unsuspended': 'کاربر {username} در {router} از تعلیق خارج شد.',
        'deleted': 'کاربر {username} از {router} حذف شد.',
        'ask_days': 'چند روز تمدید شود؟',
        'renewed': 'حساب {username} تا {expires} تمدید شد',
        'admin_notif_prefix': '[اعلان مدیر] ',
        'report_header': 'گزارش حساب‌ها:',
        'events_header': 'رویدادهای اخیر:',
        'user_menu_header': 'یکی از گزینه‌ها را انتخاب کنید:',
        'buy': 'خرید/ایجاد حساب',
        'renew_btn': 'تمدید',
        'suspend_btn': 'تعلیق/بازگردانی',
        'my_account': 'حساب من',
        'enter_days': 'تعداد روزها را وارد کنید:',
        'pending_approval': 'درخواست شما برای مدیران ارسال شد. به شما اطلاع داده می‌شود.',
        'no_account': 'هیچ حسابی برای نام کاربری شما پیدا نشد.',
        'reminder_msg': 'حساب شما در تاریخ {date} منقضی می‌شود. برای تمدید لمس کنید.',
        'pay_placeholder': 'پرداخت پیکربندی نشده است. مدیر با شما تماس می‌گیرد.'
    }
}

# Telegram handlers
CHOOSING, TYPING_USERNAME, TYPING_DAYS = range(3)

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = detect_lang(update)
    user = update.effective_user
    is_admin = user.id in ADMIN_TELEGRAM_IDS
    if is_admin:
        kb = [
            [InlineKeyboardButton('Create account' if lang=='en' else 'ایجاد حساب', callback_data='create')],
            [InlineKeyboardButton('Renew account' if lang=='en' else 'تمدید', callback_data='renew'),
             InlineKeyboardButton('Suspend/Unsuspend' if lang=='en' else 'تعلیق/برگرداندن', callback_data='toggle')],
            [InlineKeyboardButton('Show account' if lang=='en' else 'نمایش حساب', callback_data='show'),
             InlineKeyboardButton('Delete account' if lang=='en' else 'حذف حساب', callback_data='delete')],
            [InlineKeyboardButton('Server info' if lang=='en' else 'اطلاعات سرور', callback_data='serverinfo'),
             InlineKeyboardButton('Online users' if lang=='en' else 'کاربران آنلاین', callback_data='online')],
            [InlineKeyboardButton('OpenVPN / L2TP steps' if lang=='en' else 'راهنمای OpenVPN / L2TP', callback_data='ovpn')]
        ]
        await update.message.reply_text(MESSAGES[lang]['welcome'], reply_markup=InlineKeyboardMarkup(kb))
        return
    # user self-service menu
    kb_user = [
        [InlineKeyboardButton(MESSAGES[lang]['buy'], callback_data='user_buy')],
        [InlineKeyboardButton(MESSAGES[lang]['renew_btn'], callback_data='user_renew'),
         InlineKeyboardButton(MESSAGES[lang]['suspend_btn'], callback_data='user_toggle')],
        [InlineKeyboardButton(MESSAGES[lang]['my_account'], callback_data='user_show')]
    ]
    await update.message.reply_text(MESSAGES[lang]['user_menu_header'], reply_markup=InlineKeyboardMarkup(kb_user))

async def button_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action = query.data
    lang = detect_lang(update)
    user = query.from_user
    # user self-service callbacks
    if action in ('user_buy','user_renew','user_toggle','user_show','user_pay','user_approve','user_deny'):
        await handle_user_actions(query, context, action, lang)
        return
    # admin-only below
    if user.id not in ADMIN_TELEGRAM_IDS:
        await query.message.reply_text(MESSAGES[lang]['not_auth'])
        return
    context.user_data['action'] = action
    if action == 'create':
        await query.message.reply_text('Send desired router name (one of configured routers):' if lang=='en' else 'نام روتر را ارسال کنید (یکی از روترهای تنظیم‌شده):')
        return CHOOSING
    if action in ('show','renew','toggle','delete'):
        await query.message.reply_text(MESSAGES[lang]['send_username'])
        return TYPING_USERNAME
    if action == 'serverinfo':
        lines = []
        for r in ROUTERS:
            try:
                res = requests.get(f"https://{r['ip']}/rest/system/resource", auth=rest_auth(r), verify=MIKROTIK_VERIFY, timeout=10)
                res.raise_for_status()
                data = res.json()
                lines.append(f"{r['name']}: uptime={data.get('uptime')} cpu-load={data.get('cpu-load')}")
            except Exception as e:
                lines.append(f"{r['name']}: ERROR: {e}")
        await query.message.reply_text('\n'.join(lines))
        return
    if action == 'online':
        lines = []
        for r in ROUTERS:
            try:
                active = list_active(r)
                lines.append(f"{r['name']} online: {len(active)}")
            except Exception as e:
                lines.append(f"{r['name']}: ERROR: {e}")
        await query.message.reply_text('\n'.join(lines))
        return
    if action == 'ovpn':
        await query.message.reply_text('Send /ovpn_template <router_name> to get template' if lang=='en' else 'برای دریافت قالب اَستفاده از /ovpn_template <router_name> را ارسال کنید')
        return

async def text_choose_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    router_name = update.message.text.strip()
    lang = detect_lang(update)
    user = update.message.from_user
    if user.id not in ADMIN_TELEGRAM_IDS:
        await update.message.reply_text(MESSAGES[lang]['not_auth'])
        return ConversationHandler.END
    router = router_by_name(router_name)
    if not router:
        await update.message.reply_text('Router not found. Available: ' + ','.join([r.get('name') for r in ROUTERS]))
        return ConversationHandler.END
    if not user.username:
        await update.message.reply_text(MESSAGES[lang]['no_tg_username'])
        return ConversationHandler.END
    context.user_data['router_name'] = router_name
    await update.message.reply_text('How many days should the account be valid for?' if lang=='en' else 'حساب چند روز معتبر باشد؟')
    return TYPING_DAYS

async def text_username(update: Update, context: ContextTypes.DEFAULT_TYPE):
    username = update.message.text.strip().lstrip('@')
    lang = detect_lang(update)
    user = update.message.from_user
    if user.id not in ADMIN_TELEGRAM_IDS:
        await update.message.reply_text(MESSAGES[lang]['not_auth'])
        return ConversationHandler.END
    action = context.user_data.get('action')
    context.user_data['username'] = username
    if action == 'show':
        row = get_account(username)
        if not row:
            await update.message.reply_text(MESSAGES[lang]['not_found'])
            return ConversationHandler.END
        await update.message.reply_text(MESSAGES[lang]['show'].format(
            username=row['tg_username'], router=row['router_name'], status=row['status'], expires=row['expires_at'].isoformat()
        ))
        return ConversationHandler.END
    if action == 'renew':
        await update.message.reply_text(MESSAGES[lang]['ask_days'])
        return TYPING_DAYS
    if action == 'toggle':
        row = get_account(username)
        if not row:
            await update.message.reply_text(MESSAGES[lang]['not_found'])
            return ConversationHandler.END
        router = router_by_name(row['router_name'])
        if not router:
            await update.message.reply_text('Router not found for this account.')
            return ConversationHandler.END
        try:
            secret = find_ppp_secret(router, username)
            if not secret:
                await update.message.reply_text(MESSAGES[lang]['not_found'])
                return ConversationHandler.END
            currently_disabled = str(secret.get('disabled', 'false')).lower() == 'true'
            new_disabled = 'false' if currently_disabled else 'true'
            patch_ppp_secret(router, secret['.id'], {'disabled': new_disabled})
            new_status = 'active' if new_disabled == 'false' else 'suspended'
            update_status_local(username, new_status)
            if new_status == 'suspended':
                await update.message.reply_text(MESSAGES[lang]['suspended'].format(username=username, router=router['name']))
            else:
                await update.message.reply_text(MESSAGES[lang]['unsuspended'].format(username=username, router=router['name']))
            log_event('toggle', actor_tg_id=user.id, target_username=username, router_name=router['name'], meta={'new_status': new_status})
            await notify_admins(context, f"{MESSAGES[lang]['admin_notif_prefix']}toggle {username} -> {new_status} on {router['name']}")
        except Exception as e:
            logger.error('toggle error: %s', traceback.format_exc())
            await update.message.reply_text('Failed to toggle: ' + str(e))
        return ConversationHandler.END
    if action == 'delete':
        row = get_account(username)
        if not row:
            await update.message.reply_text(MESSAGES[lang]['not_found'])
            return ConversationHandler.END
        router = router_by_name(row['router_name'])
        try:
            if router:
                secret = find_ppp_secret(router, username)
                if secret:
                    delete_ppp_secret(router, secret['.id'])
            delete_account_local(username)
            await update.message.reply_text(MESSAGES[lang]['deleted'].format(username=username, router=router['name'] if router else '-'))
            log_event('delete', actor_tg_id=user.id, target_username=username, router_name=router['name'] if router else None, meta=None)
            await notify_admins(context, f"{MESSAGES[lang]['admin_notif_prefix']}deleted {username} from {router['name'] if router else '-'}")
        except Exception as e:
            logger.error('delete error: %s', traceback.format_exc())
            await update.message.reply_text('Failed to delete: ' + str(e))
        return ConversationHandler.END
    return ConversationHandler.END

async def handle_user_actions(query, context, action, lang):
    user = query.from_user
    username = user.username
    if not username:
        await query.message.reply_text(MESSAGES[lang]['no_tg_username'])
        return
    if action == 'user_show':
        row = get_account(username)
        if not row:
            await query.message.reply_text(MESSAGES[lang]['no_account'])
            return
        await query.message.reply_text(MESSAGES[lang]['show'].format(
            username=row['tg_username'], router=row['router_name'], status=row['status'], expires=row['expires_at'].isoformat()
        ))
        return
    if action == 'user_toggle':
        row = get_account(username)
        if not row:
            await query.message.reply_text(MESSAGES[lang]['not_found'])
            return
        # require admin approval for toggle
        await notify_admins(context, f"{MESSAGES[lang]['admin_notif_prefix']}user {username} requests toggle")
        await query.message.reply_text(MESSAGES[lang]['pending_approval'])
        return
    if action == 'user_buy' or action == 'user_renew':
        context.user_data['action'] = action
        await query.message.reply_text(MESSAGES[lang]['enter_days'])
        return

async def text_days(update: Update, context: ContextTypes.DEFAULT_TYPE):
    txt = update.message.text.strip()
    action = context.user_data.get('action')
    lang = detect_lang(update)
    user = update.message.from_user
    if user.id not in ADMIN_TELEGRAM_IDS:
        await update.message.reply_text(MESSAGES[lang]['not_auth'])
        return ConversationHandler.END
    if action == 'create':
        router_name = context.user_data.get('router_name')
        router = router_by_name(router_name)
        username = user.username
        password = gen_password_from_username(username)
        expires = datetime.utcnow() + timedelta(days=int(txt))
        comment = f"expiry:{expires.date().isoformat()}"
        try:
            create_ppp_secret(router, username, password, profile='default', service='ovpn', comment=comment)
            save_now, save_expires = save_account(username, password, router_name, txt)
            await update.message.reply_text(MESSAGES[lang]['created'].format(username=username, router=router_name, password=password, expires=save_expires.isoformat()))
            log_event('create', actor_tg_id=user.id, target_username=username, router_name=router_name, meta={'expires': save_expires.isoformat()})
            await notify_admins(context, f"{MESSAGES[lang]['admin_notif_prefix']}created {username} on {router_name} exp {save_expires.date().isoformat()}")
        except Exception as e:
            logger.error('create error: %s', traceback.format_exc())
            await update.message.reply_text('Failed to create on router: ' + str(e))
        return ConversationHandler.END
    if action == 'renew':
        username = context.user_data.get('username')
        new_expires = extend_account_local(username, int(txt))
        if not new_expires:
            await update.message.reply_text('Account not found locally.')
            return ConversationHandler.END
        row = get_account(username)
        router = router_by_name(row['router_name'])
        if router:
            secret = find_ppp_secret(router, username)
            if secret:
                patch_ppp_secret(router, secret['.id'], {'comment': f"expiry:{new_expires.date().isoformat()}"})
        await update.message.reply_text(MESSAGES[lang]['renewed'].format(username=username, expires=new_expires.isoformat()))
        log_event('renew', actor_tg_id=user.id, target_username=username, router_name=row['router_name'], meta={'new_expires': new_expires.isoformat()})
        await notify_admins(context, f"{MESSAGES[lang]['admin_notif_prefix']}renewed {username} until {new_expires.date().isoformat()} on {row['router_name']}")
        return ConversationHandler.END
    return ConversationHandler.END

    # user self-service flows
    if action in ('user_buy','user_renew'):
        username = update.message.from_user.username
        tg_id = update.message.from_user.id
        days = int(txt)
        row = get_account(username)
        if action == 'user_buy' and row:
            await update.message.reply_text(MESSAGES[lang]['show'].format(username=row['tg_username'], router=row['router_name'], status=row['status'], expires=row['expires_at'].isoformat()))
            return ConversationHandler.END
        if not AUTO_PROVISION:
            await notify_admins(context, f"{MESSAGES[lang]['admin_notif_prefix']}user {username} requests {action} for {days}d")
            await update.message.reply_text(MESSAGES[lang]['pending_approval'])
            return ConversationHandler.END
        # auto provision/renew
        if action == 'user_buy':
            # assign to first router by default
            if not ROUTERS:
                await update.message.reply_text('No routers configured.')
                return ConversationHandler.END
            router_name = ROUTERS[0]['name']
            router = ROUTERS[0]
            password = gen_password_from_username(username)
            expires = datetime.utcnow() + timedelta(days=days)
            comment = f"expiry:{expires.date().isoformat()}"
            try:
                create_ppp_secret(router, username, password, profile='default', service='ovpn', comment=comment)
                save_now, save_expires = save_account(username, password, router_name, days)
                set_account_tg_id(username, tg_id)
                await update.message.reply_text(MESSAGES[lang]['created'].format(username=username, router=router_name, password=password, expires=save_expires.isoformat()))
                log_event('user_buy', actor_tg_id=tg_id, target_username=username, router_name=router_name, meta={'expires': save_expires.isoformat()})
                await notify_admins(context, f"{MESSAGES[lang]['admin_notif_prefix']}auto-provisioned {username} for {days}d on {router_name}")
            except Exception as e:
                logger.error('user_buy error: %s', traceback.format_exc())
                await update.message.reply_text('Failed to create: ' + str(e))
            return ConversationHandler.END
        if action == 'user_renew':
            if not row:
                await update.message.reply_text(MESSAGES[lang]['no_account'])
                return ConversationHandler.END
            new_expires = extend_account_local(username, days)
            if not new_expires:
                await update.message.reply_text('Account not found locally.')
                return ConversationHandler.END
            router = router_by_name(row['router_name'])
            if router:
                secret = find_ppp_secret(router, username)
                if secret:
                    patch_ppp_secret(router, secret['.id'], {'comment': f"expiry:{new_expires.date().isoformat()}"})
            await update.message.reply_text(MESSAGES[lang]['renewed'].format(username=username, expires=new_expires.isoformat()))
            log_event('user_renew', actor_tg_id=tg_id, target_username=username, router_name=row['router_name'], meta={'new_expires': new_expires.isoformat()})
            await notify_admins(context, f"{MESSAGES[lang]['admin_notif_prefix']}user {username} renewed to {new_expires.date().isoformat()}")
            return ConversationHandler.END

async def notify_admins(context: ContextTypes.DEFAULT_TYPE, text: str):
    # Fire-and-forget notifications to all admins; ignore errors per recipient
    for admin_id in ADMIN_TELEGRAM_IDS:
        try:
            await context.bot.send_message(chat_id=admin_id, text=text)
        except Exception as e:
            logger.warning('Failed to notify admin %s: %s', admin_id, e)

async def ovpn_template_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    lang = detect_lang(update)
    if len(args) < 1:
        await update.message.reply_text('Usage: /ovpn_template <router_name>' if lang=='en' else 'دستور: /ovpn_template <router_name>')
        return
    router_name = args[0]
    router = router_by_name(router_name)
    if not router:
        await update.message.reply_text('Router not found.')
        return
    template = f"""client
dev tun
proto tcp
remote {router['ip']} 1194
auth-user-pass
"""
    await update.message.reply_document(document=template.encode(), filename=f"ovpn_template_{router_name}.ovpn")

async def report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = detect_lang(update)
    user = update.message.from_user
    if user.id not in ADMIN_TELEGRAM_IDS:
        await update.message.reply_text(MESSAGES[lang]['not_auth'])
        return
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM accounts")
            total = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM accounts WHERE status='active'")
            active = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM accounts WHERE status='expired'")
            expired = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM accounts WHERE status='suspended'")
            suspended = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM accounts WHERE expires_at <= now() + interval '3 days' AND status='active'")
            exp_soon = cur.fetchone()[0]
    lines = [MESSAGES[lang]['report_header'],
             f"total: {total}", f"active: {active}", f"suspended: {suspended}", f"expired: {expired}", f"expiring_3d: {exp_soon}"]
    await update.message.reply_text('\n'.join(lines))

async def usage_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = detect_lang(update)
    args = context.args
    username = None
    if update.effective_user.id in ADMIN_TELEGRAM_IDS and args:
        username = args[0]
    else:
        username = update.effective_user.username
    if not username:
        await update.message.reply_text(MESSAGES[lang]['no_tg_username'])
        return
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT ts, bytes_in, bytes_out, uptime_seconds
                FROM usage_stats
                WHERE tg_username=%s AND ts >= now() - interval '7 days'
                ORDER BY ts DESC LIMIT 10
            """, (username,))
            rows = cur.fetchall()
    if not rows:
        await update.message.reply_text('No usage data.')
        return
    lines = [f"Usage for {username} (last 10 samples):"]
    for r in rows:
        lines.append(f"{r['ts'].isoformat()} in={r['bytes_in']} out={r['bytes_out']} up={r['uptime_seconds']}s")
    await update.message.reply_text('\n'.join(lines))

async def events_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = detect_lang(update)
    user = update.message.from_user
    if user.id not in ADMIN_TELEGRAM_IDS:
        await update.message.reply_text(MESSAGES[lang]['not_auth'])
        return
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT ts, action, target_username, router_name FROM events ORDER BY ts DESC LIMIT 10")
            rows = cur.fetchall()
    lines = [MESSAGES[lang]['events_header']]
    for r in rows:
        lines.append(f"{r['ts'].isoformat()} {r['action']} {r['target_username'] or ''} {r['router_name'] or ''}")
    await update.message.reply_text('\n'.join(lines))

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error('Exception while handling an update: %s', context.error)

# Expiry worker - runs in background
async def job_expiry_scan(context: ContextTypes.DEFAULT_TYPE):
    try:
        logger.info('Job: expiry scan start')
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT tg_username, router_name FROM accounts WHERE expires_at <= now() AND status!='expired'")
                rows = cur.fetchall()
                for row in rows:
                    username = row['tg_username']
                    router = router_by_name(row['router_name'])
                    if router and DISABLE_ON_EXPIRE:
                        try:
                            secret = find_ppp_secret(router, username)
                            if secret:
                                patch_ppp_secret(router, secret['.id'], {'disabled': 'true'})
                                update_status_local(username, 'expired')
                                log_event('auto_expire_disable', actor_tg_id=None, target_username=username, router_name=router['name'], meta=None)
                                for admin_id in ADMIN_TELEGRAM_IDS:
                                    await context.bot.send_message(chat_id=admin_id, text=f"Expired {username} disabled on {router['name']}")
                        except Exception as e:
                            logger.error('Failed to disable %s on %s: %s', username, router['name'], e)
                    else:
                        update_status_local(username, 'expired')
        logger.info('Job: expiry scan done')
    except Exception as e:
        logger.error('Job expiry error: %s', e)

async def job_reminders(context: ContextTypes.DEFAULT_TYPE):
    try:
        logger.info('Job: reminders start')
        days_list = REMINDER_DAYS
        with get_conn() as conn:
            with conn.cursor() as cur:
                for d in days_list:
                    cur.execute("""
                        SELECT tg_username, tg_id, expires_at, router_name
                        FROM accounts
                        WHERE status='active' AND expires_at::date = (now() + (%s||' days')::interval)::date
                    """, (str(d),))
                    rows = cur.fetchall()
                    for row in rows:
                        if row['tg_id']:
                            msg = MESSAGES['fa' if is_persian(row['tg_username']) else 'en']['reminder_msg'].format(date=row['expires_at'].date().isoformat())
                            kb = InlineKeyboardMarkup([[InlineKeyboardButton('Renew', callback_data='user_renew'), InlineKeyboardButton('Pay', callback_data='user_pay')]])
                            try:
                                await context.bot.send_message(chat_id=row['tg_id'], text=msg, reply_markup=kb)
                            except Exception as se:
                                logger.warning('Failed to DM reminder to %s: %s', row['tg_username'], se)
        logger.info('Job: reminders done')
    except Exception as e:
        logger.error('Job reminders error: %s', e)

async def job_usage_ingest(context: ContextTypes.DEFAULT_TYPE):
    try:
        logger.info('Job: usage ingest start')
        for r in ROUTERS:
            try:
                active = list_active(r)
            except Exception as e:
                logger.warning('Active list failed on %s: %s', r['name'], e)
                continue
            with get_conn() as conn:
                with conn.cursor() as cur:
                    for sess in active:
                        username = sess.get('name') or sess.get('user') or ''
                        bytes_in = int(sess.get('bytes-in', 0)) if 'bytes-in' in sess else int(sess.get('rx-byte', 0)) if 'rx-byte' in sess else 0
                        bytes_out = int(sess.get('bytes-out', 0)) if 'bytes-out' in sess else int(sess.get('tx-byte', 0)) if 'tx-byte' in sess else 0
                        uptime = sess.get('uptime') or '0s'
                        # convert uptime like 1d2h3m4s roughly to seconds
                        def parse_uptime(u):
                            total = 0
                            for part in re.findall(r"(\d+)([dhms])", str(u)):
                                v = int(part[0])
                                if part[1]=='d': total += v*86400
                                elif part[1]=='h': total += v*3600
                                elif part[1]=='m': total += v*60
                                elif part[1]=='s': total += v
                            return total
                        up_sec = parse_uptime(uptime)
                        if username:
                            cur.execute("INSERT INTO usage_stats(tg_username, router_name, bytes_in, bytes_out, uptime_seconds) VALUES (%s,%s,%s,%s,%s)", (username, r['name'], bytes_in, bytes_out, up_sec))
                    conn.commit()
        logger.info('Job: usage ingest done')
    except Exception as e:
        logger.error('Job usage ingest error: %s', e)

def main():
    init_db()
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler('start', start_cmd), CallbackQueryHandler(button_cb)],
        states={
            CHOOSING: [MessageHandler(filters.TEXT & ~filters.COMMAND, text_choose_router)],
            TYPING_USERNAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, text_username)],
            TYPING_DAYS: [MessageHandler(filters.TEXT & ~filters.COMMAND, text_days)]
        },
        fallbacks=[]
    )
    app.add_handler(conv)
    app.add_handler(CommandHandler('ovpn_template', ovpn_template_cmd))
    app.add_handler(CommandHandler('report', report_cmd))
    app.add_handler(CommandHandler('events', events_cmd))
    app.add_handler(CommandHandler('usage', usage_cmd))
    app.add_error_handler(error_handler)

    # schedule background jobs
    app.job_queue.run_repeating(job_expiry_scan, interval=24*3600, first=10)
    app.job_queue.run_repeating(job_reminders, interval=12*3600, first=60)
    app.job_queue.run_repeating(job_usage_ingest, interval=3600, first=120)

    app.run_polling()

if __name__ == '__main__':
    main()
