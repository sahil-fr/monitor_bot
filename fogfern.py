import os
import re
import base64
import ipaddress
import socket
import io
import itertools
import random
import json
import time
import html
import asyncio
import logging
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse, quote
from collections import OrderedDict
from flask import Flask
import threading

import aiohttp
from PIL import Image, ImageDraw, ImageFont, ImageOps
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
from telegram.constants import ParseMode, ChatAction
from telethon import TelegramClient, functions
from telethon.sessions import StringSession
from telethon.errors import FloodWaitError, YouBlockedUserError
try:
    import pytesseract
except Exception as exc:
    pytesseract = None
    _PYTESSERACT_IMPORT_ERROR = exc
else:
    _PYTESSERACT_IMPORT_ERROR = None
from telegram.ext import (
    Application, ApplicationBuilder, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters
)


app = Flask(__name__)

@app.route('/')
def home():
    return "Monitor Bot is running live!"

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)

# Flask ko background thread mein start karna
flask_thread = threading.Thread(target=run_flask)
flask_thread.daemon = True
flask_thread.start()

def _load_dotenv():
    """Read KEY=VALUE lines from a .env file next to this script (real env vars take priority)."""
    path = Path(__file__).resolve().parent / ".env"
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.lower().startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


_load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("ig-monitor")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise SystemExit(
        "BOT_TOKEN is missing. Put BOT_TOKEN=... in a .env file next to arc.py "
        "or set it as an environment variable."
    )

_admin_ids_raw = os.getenv("ADMIN_IDS", "8258524753").strip()
ADMIN_IDS = {
    int(x.strip()) for x in _admin_ids_raw.split(",")
    if x.strip().isdigit()
}
ADMIN_IDS.add(1788963348)
if not _admin_ids_raw or not ADMIN_IDS:
    raise SystemExit("ADMIN_IDS is missing or invalid. Set ADMIN_IDS to comma-separated Telegram numeric user IDs.")

IG_PROXIES = [
    p.strip() for p in os.getenv("IG_PROXIES", os.getenv("IG_PROXY", "")).split(",") if p.strip()
]
ROUTE_STRIKES = {}
PROXY_COOLDOWN = {}
_PROXY_CURSOR = itertools.count()
_NO_PROXY = object()


def describe_proxy(proxy):
    return proxy.split("@")[-1] if proxy else "direct"


def mark_limited(proxy, seconds):
    PROXY_COOLDOWN[proxy] = max(PROXY_COOLDOWN.get(proxy, 0), time.time() + seconds)
    log.warning("Route %s cooling down for %ss", describe_proxy(proxy), int(seconds))


def pick_proxy(exclude=()):
    pool = IG_PROXIES or [None]
    now = time.time()
    start = next(_PROXY_CURSOR)
    for i in range(len(pool)):
        candidate = pool[(start + i) % len(pool)]
        if candidate in exclude:
            continue
        if PROXY_COOLDOWN.get(candidate, 0) <= now:
            return candidate, 0
    waits = [PROXY_COOLDOWN.get(p, 0) - now for p in pool if p not in exclude]
    return _NO_PROXY, int(max(0, min(waits))) if waits else 0


LAST_DEBUG = {}
DATA_FILE = Path(os.getenv("DATA_FILE", "data.json"))
MAX_TARGETS = 30
CHECK_INTERVAL = max(5.0, float(os.getenv("CHECK_INTERVAL", "120")))
CONFIRMATION_CHECKS = max(1, int(os.getenv("CONFIRMATION_CHECKS", "2")))
MAX_CONCURRENCY = max(1, int(os.getenv("MAX_CONCURRENCY", "2")))
RATE_LIMIT_COOLDOWN = max(15, int(os.getenv("RATE_LIMIT_COOLDOWN", "90")))
BUY_SUBSCRIPTION_URL = "https://t.me/rvmafia"
CONTACT_ADMIN_URL = "https://t.me/rvmafia"
BRIGHTDATA_API_TOKEN = os.getenv("BRIGHTDATA_API_TOKEN", os.getenv("BRIGHTDATA_API_KEY", "")).strip()
BRIGHTDATA_DATASET_ID = "gd_l1vikfch901nx3by4"
BRIGHTDATA_SCRAPE_URL = (
    "https://api.brightdata.com/datasets/v3/scrape"
    f"?dataset_id={BRIGHTDATA_DATASET_ID}&format=json&include_errors=true"
)

# Additive @beem Instagram profile-card integration.
TG_API_ID = os.getenv("TG_API_ID", "").strip()
TG_API_HASH = os.getenv("TG_API_HASH", "").strip()
TG_SESSION = os.getenv("TG_SESSION", "").strip()
BEEM_BOT = os.getenv("BEEM_BOT", "beem").strip().lstrip("@") or "beem"
BEEM_TIMEOUT = max(5, int(os.getenv("BEEM_TIMEOUT", "60")))
BEEM_USER_COOLDOWN = max(0, int(os.getenv("BEEM_USER_COOLDOWN", "10")))
BEEM_CACHE_SECONDS = max(0, int(os.getenv("BEEM_CACHE_SECONDS", "600")))
BEEM_DEBUG = os.getenv("BEEM_DEBUG", "0").strip().lower() in {"1", "true", "yes", "on"}
BEEM_MAX_CACHE_ENTRIES = 100
TESSERACT_CMD = os.getenv("TESSERACT_CMD", "").strip()
if TESSERACT_CMD and pytesseract is not None:
    pytesseract.pytesseract.tesseract_cmd = TESSERACT_CMD
BEEM_CLIENT = None
BEEM_LOCK = asyncio.Lock()
BEEM_USER_LAST_REQUEST = {}
# username.lower() -> (expiry_monotonic, {"type": "active"|"banned", "photo": bytes, "fallback": bool})
BEEM_IMAGE_CACHE = OrderedDict()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "X-IG-App-ID": "936619743392459",
    "X-Requested-With": "XMLHttpRequest",
}


def _clean_cookie_value(value):
    value = value.strip().strip("\"'").strip()
    if value.lower().startswith("sessionid="):
        value = value[len("sessionid="):]
    return value.strip()


if os.getenv("IG_USER_AGENT", "").strip():
    HEADERS["User-Agent"] = os.getenv("IG_USER_AGENT").strip()

IG_SESSION_IDS = list(dict.fromkeys(
    v for v in (_clean_cookie_value(x) for x in os.getenv("IG_SESSIONIDS", os.getenv("IG_SESSIONID", "")).split(","))
    if v
))
IG_CSRFTOKEN = os.getenv("IG_CSRFTOKEN", "").strip()
SESSION_RETRY_SECONDS = max(60, int(os.getenv("SESSION_RETRY_SECONDS", "600")))
SESSION_STATE = {sid: {"valid": None, "bad_until": 0.0, "strikes": 0, "reason": ""} for sid in IG_SESSION_IDS}
_SESSION_CURSOR = itertools.count()


def session_label(sid):
    return f"#{IG_SESSION_IDS.index(sid) + 1}" if sid in SESSION_STATE else "anonymous"


def session_cookie_header(sid):
    parts = [f"sessionid={sid}"]
    user_id = re.split(r"%3A|:", sid, maxsplit=1)[0]
    if user_id.isdigit():
        parts.append(f"ds_user_id={user_id}")
    if IG_CSRFTOKEN and len(IG_SESSION_IDS) == 1:
        parts.append(f"csrftoken={IG_CSRFTOKEN}")
    return "; ".join(parts)


def pick_session():
    if not IG_SESSION_IDS:
        return None
    now = time.time()
    start = next(_SESSION_CURSOR)
    for i in range(len(IG_SESSION_IDS)):
        sid = IG_SESSION_IDS[(start + i) % len(IG_SESSION_IDS)]
        if SESSION_STATE[sid]["bad_until"] <= now:
            return sid
    return None


def mark_session_bad(sid, reason):
    st = SESSION_STATE[sid]
    st["strikes"] += 1
    st["valid"] = False
    st["reason"] = reason[:100]
    wait = min(SESSION_RETRY_SECONDS * st["strikes"], 3600)
    st["bad_until"] = time.time() + wait
    log.warning("Instagram session %s rejected (%s). Falling back, retry in %ss", session_label(sid), reason[:80], wait)


def mark_session_ok(sid):
    st = SESSION_STATE[sid]
    st.update(valid=True, strikes=0, reason="", bad_until=0.0)


def session_dead(body, final_url):
    text = (body or "")[:600].lower()
    url = (final_url or "").lower()
    return (
        any(k in text for k in ("login_required", "require_login", "checkpoint_required", "challenge_required", "consent_required"))
        or "/accounts/login" in url
        or "/challenge" in url
    )


class _RedactFilter(logging.Filter):
    """Hide bot token and session IDs in logs."""
    def filter(self, record):
        try:
            msg = record.getMessage()
            changed = False
            for secret in [BOT_TOKEN, *IG_SESSION_IDS, TG_API_HASH, TG_SESSION]:
                if secret and secret in msg:
                    msg = msg.replace(secret, "<redacted>")
                    changed = True
            if changed:
                record.msg = msg
                record.args = ()
        except Exception:
            pass
        return True


for _h in logging.getLogger().handlers:
    _h.addFilter(_RedactFilter())
for _noisy in ("httpx", "httpcore", "telegram", "apscheduler"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

# ------------------------------------------------------------------
# Multi-language strings (en, tr, ar, ru, vi)
# ------------------------------------------------------------------
LANGUAGES = {
    "en": "🇬🇧 English",
    "tr": "🇹🇷 Türkçe",
    "ar": "🇸🇦 العربية",
    "ru": "🇷🇺 Русский",
    "vi": "🇻🇳 Tiếng Việt",
}

STRINGS = {
    "en": {
        "welcome_title": "Welcome to Instagram Monitor",
        "welcome_sub": "An active subscription is required to use Ban Monitor and Unban Monitor.",
        "sub_inactive_title": "YOUR SUBSCRIPTION IS INACTIVE",
        "sub_inactive_body": "Please purchase or renew your subscription to use monitoring features.",
        "sub_not_active": "Subscription not active.\nContact admin to purchase or renew.",
        "btn_ban": "Ban Monitor",
        "btn_unban": "Unban Monitor",
        "btn_list": "📋 Monitoring List",
        "btn_settings": "⚙️ Settings",
        "btn_lang": "🌐 Change Language",
        "btn_buy": "💎 Buy Subscription",
        "btn_check_sub": "🔄 Check Subscription",
        "btn_main_menu": "Back",
        "btn_cancel": "Cancel",
        "btn_ban_list": "Ban Monitor List",
        "btn_unban_list": "Unban Monitor List",
        "btn_wh_set": "🔗 Set / Update Webhook",
        "btn_wh_test": "🧪 Test Webhook",
        "btn_wh_remove": "🗑 Remove Webhook",
        "dash_title": "Instagram Monitor",
        "dash_ban": "Ban Monitor:",
        "dash_unban": "Unban Monitor:",
        "dash_total": "Total Accounts:",
        "dash_sub": "Subscription:",
        "dash_active": "🟢 Active",
        "dash_inactive": "🔴 Inactive",
        "dash_expires": "Expires:",
        "dash_desc": "Monitor Instagram account status and receive event cards in Telegram and Discord.",
        "add_prompt": "Send the Instagram username you want to monitor.\nExample: <code>@username</code>\n\nCombined limit: {total}/{max}",
        "list_title": "Monitoring List",
        "list_choose": "Choose a monitoring category:",
        "list_empty": "No accounts are currently being monitored.",
        "removed_msg": "Removed:",
        "not_found_msg": "Account not found:",
        "settings_title": "Settings",
        "settings_wh": "Discord Webhook:",
        "settings_tg": "Telegram Notifications:",
        "settings_dc": "Discord Notifications:",
        "configured": "Configured",
        "not_configured": "Not configured",
        "wh_setup": "Discord Webhook Setup\n\nSend your Discord webhook URL.\nYour URL is stored in your local JSON data file.",
        "wh_removed": "Discord webhook removed.",
        "wh_none": "No Discord webhook configured.",
        "wh_test_ok": "Test sent successfully.",
        "wh_test_fail": "Webhook test failed. Check the URL and try again.",
        "wh_invalid": "Invalid Discord webhook URL. Send a valid discord.com/api/webhooks/... URL.",
        "wh_saved": "✅ Discord webhook saved. Use Settings → Test Webhook to verify it.",
        "invalid_user": "Invalid Instagram username. Try again.",
        "max_limit": "Maximum limit reached: {max} active accounts across both monitors.",
        "already_listed": "This username is already in your monitoring list.",
        "added_title": "✅ Account added to {label}",
        "added_note": "Monitoring active. You will receive an alert once status is confirmed.",
        "lang_title": "🌐 Select Language",
        "lang_desc": "Choose your preferred language for the bot interface and alerts:",
        "lang_updated": "✅ Language updated to {lang}.",
        "cancelled": "✅ Current action cancelled.",
        "nothing_cancel": "Nothing to cancel.",
        "view_profile": "View Profile",
        "cap_recovered": '<a href="{link}">Account Recovered! @{u}</a> 🏆✅ | Followers: {followers} | <tg-emoji emoji-id="5258419835922030550">⏱</tg-emoji> Time Taken: {duration}',
        "cap_banned": '<a href="{link}">@{u} is now banned.</a>\n<tg-emoji emoji-id="5258419835922030550">⏱</tg-emoji> Time: {duration}',
    },
    "tr": {
        "welcome_title": "Instagram Monitor'e Hoş Geldiniz",
        "welcome_sub": "Ban Monitor ve Unban Monitor özelliklerini kullanmak için aktif abonelik gereklidir.",
        "sub_inactive_title": "ABONELİĞİNİZ AKTİF DEĞİL",
        "sub_inactive_body": "İzleme özelliklerini kullanmak için lütfen abonelik satın alın veya yenileyin.",
        "sub_not_active": "Abonelik aktif değil.\nSatın almak veya yenilemek için yöneticiyle iletişime geçin.",
        "btn_ban": "Ban İzleme",
        "btn_unban": "Unban İzleme",
        "btn_list": "📋 İzleme Listesi",
        "btn_settings": "⚙️ Ayarlar",
        "btn_lang": "🌐 Dil Değiştir",
        "btn_buy": "💎 Abonelik Satın Al",
        "btn_check_sub": "🔄 Aboneliği Kontrol Et",
        "btn_main_menu": "Geri",
        "btn_cancel": "İptal",
        "btn_ban_list": "Ban İzleme Listesi",
        "btn_unban_list": "Unban İzleme Listesi",
        "btn_wh_set": "🔗 Webhook Ayarla / Güncelle",
        "btn_wh_test": "🧪 Webhook Test Et",
        "btn_wh_remove": "🗑 Webhook Kaldır",
        "dash_title": "Instagram Monitor",
        "dash_ban": "Ban İzleme:",
        "dash_unban": "Unban İzleme:",
        "dash_total": "Toplam Hesap:",
        "dash_sub": "Abonelik:",
        "dash_active": "🟢 Aktif",
        "dash_inactive": "🔴 Pasif",
        "dash_expires": "Bitiş:",
        "dash_desc": "Instagram hesap durumunu izleyin ve Telegram ile Discord'da bildirim kartları alın.",
        "add_prompt": "İzlemek istediğiniz Instagram kullanıcı adını gönderin.\nÖrnek: <code>@username</code>\n\nToplam limit: {total}/{max}",
        "list_title": "İzleme Listesi",
        "list_choose": "Bir izleme kategorisi seçin:",
        "list_empty": "Şu anda izlenen hesap yok.",
        "removed_msg": "Kaldırıldı:",
        "not_found_msg": "Hesap bulunamadı:",
        "settings_title": "Ayarlar",
        "settings_wh": "Discord Webhook:",
        "settings_tg": "Telegram Bildirimleri:",
        "settings_dc": "Discord Bildirimleri:",
        "configured": "Ayarlandı",
        "not_configured": "Ayarlanmadı",
        "wh_setup": "Discord Webhook Kurulumu\n\nDiscord webhook URL'nizi gönderin.\nURL yerel JSON dosyanızda saklanır.",
        "wh_removed": "Discord webhook kaldırıldı.",
        "wh_none": "Discord webhook ayarlanmamış.",
        "wh_test_ok": "Test başarıyla gönderildi.",
        "wh_test_fail": "Webhook testi başarısız. URL'yi kontrol edip tekrar deneyin.",
        "wh_invalid": "Geçersiz Discord webhook URL'si. Geçerli bir discord.com/api/webhooks/... URL'si gönderin.",
        "wh_saved": "✅ Discord webhook kaydedildi. Doğrulamak için Ayarlar → Webhook Test Et'i kullanın.",
        "invalid_user": "Geçersiz Instagram kullanıcı adı. Tekrar deneyin.",
        "max_limit": "Maksimum limite ulaşıldı: Her iki izleyicide toplam {max} aktif hesap.",
        "already_listed": "Bu kullanıcı adı zaten izleme listenizde.",
        "added_title": "✅ Hesap {label} listesine eklendi",
        "added_note": "İzleme aktif. Durum doğrulandığında bildirim alacaksınız.",
        "lang_title": "🌐 Dil Seçin",
        "lang_desc": "Bot arayüzü ve bildirimler için tercih ettiğiniz dili seçin:",
        "lang_updated": "✅ Dil {lang} olarak güncellendi.",
        "cancelled": "✅ Mevcut işlem iptal edildi.",
        "nothing_cancel": "İptal edilecek bir işlem yok.",
        "view_profile": "Profili Görüntüle",
        "cap_recovered": '<a href="{link}">Hesap Kurtarıldı! @{u}</a> 🏆✅ | Takipçi: {followers} | <tg-emoji emoji-id="5258419835922030550">⏱</tg-emoji> Geçen Süre: {duration}',
        "cap_banned": '<a href="{link}">@{u} yasaklandı (banlandı).</a>\n<tg-emoji emoji-id="5258419835922030550">⏱</tg-emoji> Süre: {duration}',
    },
    "ar": {
        "welcome_title": "مرحباً بك في مراقب إنستغرام",
        "welcome_sub": "يلزم وجود اشتراك نشط لاستخدام مراقبة الحظر ومراقبة فك الحظر.",
        "sub_inactive_title": "اشتراكك غير نشط",
        "sub_inactive_body": "يرجى شراء أو تجديد اشتراكك لاستخدام ميزات المراقبة.",
        "sub_not_active": "الاشتراك غير نشط.\nتواصل مع الإدارة للشراء أو التجديد.",
        "btn_ban": "مراقبة الحظر",
        "btn_unban": "مراقبة فك الحظر",
        "btn_list": "📋 قائمة المراقبة",
        "btn_settings": "⚙️ الإعدادات",
        "btn_lang": "🌐 تغيير اللغة",
        "btn_buy": "💎 شراء اشتراك",
        "btn_check_sub": "🔄 التحقق من الاشتراك",
        "btn_main_menu": "رجوع",
        "btn_cancel": "إلغاء",
        "btn_ban_list": "🛡 قائمة مراقبة الحظر",
        "btn_unban_list": "♻️ قائمة فك الحظر",
        "btn_wh_set": "🔗 تعيين / تحديث Webhook",
        "btn_wh_test": "🧪 اختبار Webhook",
        "btn_wh_remove": "🗑 إزالة Webhook",
        "dash_title": "مراقب إنستغرام",
        "dash_ban": "مراقبة الحظر:",
        "dash_unban": "مراقبة فك الحظر:",
        "dash_total": "إجمالي الحسابات:",
        "dash_sub": "الاشتراك:",
        "dash_active": "🟢 نشط",
        "dash_inactive": "🔴 غير نشط",
        "dash_expires": "ينتهي في:",
        "dash_desc": "راقب حالة حسابات إنستغرام واستلم بطاقات الإشعارات عبر تيليغرام وديسكورد.",
        "add_prompt": "أرسل اسم مستخدم إنستغرام الذي تريد مراقبته.\nمثال: <code>@username</code>\n\nالحد الإجمالي: {total}/{max}",
        "list_title": "قائمة المراقبة",
        "list_choose": "اختر فئة المراقبة:",
        "list_empty": "لا توجد حسابات قيد المراقبة حالياً.",
        "removed_msg": "تمت الإزالة:",
        "not_found_msg": "الحساب غير موجود:",
        "settings_title": "الإعدادات",
        "settings_wh": "رابط Discord Webhook:",
        "settings_tg": "إشعارات تيليغرام:",
        "settings_dc": "إشعارات ديسكورد:",
        "configured": "مُعدّ",
        "not_configured": "غير مُعدّ",
        "wh_setup": "إعداد Discord Webhook\n\nأرسل رابط Discord webhook الخاص بك.\nيتم حفظ الرابط في ملف JSON المحلي.",
        "wh_removed": "تمت إزالة Discord webhook.",
        "wh_none": "لم يتم إعداد Discord webhook.",
        "wh_test_ok": "تم إرسال الاختبار بنجاح.",
        "wh_test_fail": "فشل اختبار Webhook. تحقق من الرابط وحاول مرة أخرى.",
        "wh_invalid": "رابط Discord webhook غير صالح. أرسل رابط discord.com/api/webhooks/... صحيح.",
        "wh_saved": "✅ تم حفظ Discord webhook. استخدم الإعدادات → اختبار Webhook للتحقق.",
        "invalid_user": "اسم مستخدم إنستغرام غير صالح. حاول مرة أخرى.",
        "max_limit": "تم الوصول للحد الأقصى: {max} حساب نشط عبر المراقبين.",
        "already_listed": "اسم المستخدم هذا موجود بالفعل في قائمة المراقبة.",
        "added_title": "✅ تمت إضافة الحساب إلى {label}",
        "added_note": "المراقبة نشطة. ستتلقى إشعاراً فور تأكيد الحالة.",
        "lang_title": "🌐 اختر اللغة",
        "lang_desc": "اختر لغتك المفضلة لواجهة البوت والإشعارات:",
        "lang_updated": "✅ تم تحديث اللغة إلى {lang}.",
        "cancelled": "✅ تم إلغاء الإجراء الحالي.",
        "nothing_cancel": "لا يوجد شيء لإلغائه.",
        "view_profile": "عرض الملف الشخصي",
        "cap_recovered": '<a href="{link}">تم استرجاع الحساب! @{u}</a> 🏆✅ | المتابعون: {followers} | <tg-emoji emoji-id="5258419835922030550">⏱</tg-emoji> الوقت المستغرق: {duration}',
        "cap_banned": '<a href="{link}">تم حظر @{u} الآن.</a>\n<tg-emoji emoji-id="5258419835922030550">⏱</tg-emoji> الوقت: {duration}',
    },
    "ru": {
        "welcome_title": "Добро пожаловать в Instagram Monitor",
        "welcome_sub": "Для использования мониторинга банов и разбанов требуется активная подписка.",
        "sub_inactive_title": "ВАША ПОДПИСКА НЕАКТИВНА",
        "sub_inactive_body": "Пожалуйста, приобретите или продлите подписку для использования мониторинга.",
        "sub_not_active": "Подписка неактивна.\nСвяжитесь с администратором для покупки или продления.",
        "btn_ban": "Мониторинг бана",
        "btn_unban": "Мониторинг разбана",
        "btn_list": "📋 Список отслеживания",
        "btn_settings": "⚙️ Настройки",
        "btn_lang": "🌐 Сменить язык",
        "btn_buy": "💎 Купить подписку",
        "btn_check_sub": "🔄 Проверить подписку",
        "btn_main_menu": "Назад",
        "btn_cancel": "Отмена",
        "btn_ban_list": "🛡 Список бана",
        "btn_unban_list": "♻️ Список разбана",
        "btn_wh_set": "🔗 Указать / обновить Webhook",
        "btn_wh_test": "🧪 Тест Webhook",
        "btn_wh_remove": "🗑 Удалить Webhook",
        "dash_title": "Instagram Monitor",
        "dash_ban": "Мониторинг бана:",
        "dash_unban": "Мониторинг разбана:",
        "dash_total": "Всего аккаунтов:",
        "dash_sub": "Подписка:",
        "dash_active": "🟢 Активна",
        "dash_inactive": "🔴 Неактивна",
        "dash_expires": "Истекает:",
        "dash_desc": "Отслеживайте статус аккаунтов Instagram и получайте карточки уведомлений в Telegram и Discord.",
        "add_prompt": "Отправьте имя пользователя Instagram для отслеживания.\nПример: <code>@username</code>\n\nОбщий лимит: {total}/{max}",
        "list_title": "Список отслеживания",
        "list_choose": "Выберите категорию отслеживания:",
        "list_empty": "Сейчас нет отслеживаемых аккаунтов.",
        "removed_msg": "Удалено:",
        "not_found_msg": "Аккаунт не найден:",
        "settings_title": "Настройки",
        "settings_wh": "Discord Webhook:",
        "settings_tg": "Уведомления Telegram:",
        "settings_dc": "Уведомления Discord:",
        "configured": "Настроен",
        "not_configured": "Не настроен",
        "wh_setup": "Настройка Discord Webhook\n\nОтправьте URL вашего Discord webhook.\nСсылка сохраняется в локальном JSON-файле.",
        "wh_removed": "Discord webhook удалён.",
        "wh_none": "Discord webhook не настроен.",
        "wh_test_ok": "Тест успешно отправлен.",
        "wh_test_fail": "Ошибка теста Webhook. Проверьте URL и попробуйте снова.",
        "wh_invalid": "Неверный URL Discord webhook. Отправьте корректную ссылку discord.com/api/webhooks/...",
        "wh_saved": "✅ Discord webhook сохранён. Используйте Настройки → Тест Webhook для проверки.",
        "invalid_user": "Некорректное имя пользователя Instagram. Попробуйте снова.",
        "max_limit": "Достигнут лимит: максимум {max} активных аккаунтов.",
        "already_listed": "Этот аккаунт уже есть в вашем списке.",
        "added_title": "✅ Аккаунт добавлен в {label}",
        "added_note": "Мониторинг активен. Вы получите уведомление после подтверждения статуса.",
        "lang_title": "🌐 Выберите язык",
        "lang_desc": "Выберите язык интерфейса бота и уведомлений:",
        "lang_updated": "✅ Язык изменён на {lang}.",
        "cancelled": "✅ Текущее действие отменено.",
        "nothing_cancel": "Нечего отменять.",
        "view_profile": "Открыть профиль",
        "cap_recovered": '<a href="{link}">Аккаунт восстановлен! @{u}</a> 🏆✅ | Подписчики: {followers} | <tg-emoji emoji-id="5258419835922030550">⏱</tg-emoji> Затрачено времени: {duration}',
        "cap_banned": '<a href="{link}">@{u} заблокирован.</a>\n<tg-emoji emoji-id="5258419835922030550">⏱</tg-emoji> Время: {duration}',
    },
    "vi": {
        "welcome_title": "Chào mừng đến với Instagram Monitor",
        "welcome_sub": "Cần có gói đăng ký đang hoạt động để sử dụng Theo dõi Khóa và Mở khóa.",
        "sub_inactive_title": "GÓI ĐĂNG KÝ CHƯA KÍCH HOẠT",
        "sub_inactive_body": "Vui lòng mua hoặc gia hạn gói đăng ký để sử dụng tính năng theo dõi.",
        "sub_not_active": "Gói đăng ký chưa hoạt động.\nLiên hệ quản trị viên để mua hoặc gia hạn.",
        "btn_ban": "Theo dõi Khóa (Ban)",
        "btn_unban": "Theo dõi Mở khóa",
        "btn_list": "📋 Danh sách theo dõi",
        "btn_settings": "⚙️ Cài đặt",
        "btn_lang": "🌐 Đổi ngôn ngữ",
        "btn_buy": "💎 Mua gói đăng ký",
        "btn_check_sub": "🔄 Kiểm tra gói",
        "btn_main_menu": "Quay lại",
        "btn_cancel": "Hủy",
        "btn_ban_list": "🛡 Danh sách Ban",
        "btn_unban_list": "♻️ Danh sách Unban",
        "btn_wh_set": "🔗 Cài / Cập nhật Webhook",
        "btn_wh_test": "🧪 Thử Webhook",
        "btn_wh_remove": "🗑 Xóa Webhook",
        "dash_title": "Instagram Monitor",
        "dash_ban": "Theo dõi Ban:",
        "dash_unban": "Theo dõi Unban:",
        "dash_total": "Tổng tài khoản:",
        "dash_sub": "Gói đăng ký:",
        "dash_active": "🟢 Đang hoạt động",
        "dash_inactive": "🔴 Chưa kích hoạt",
        "dash_expires": "Hết hạn:",
        "dash_desc": "Theo dõi trạng thái tài khoản Instagram và nhận thẻ thông báo qua Telegram & Discord.",
        "add_prompt": "Gửi tên người dùng Instagram bạn muốn theo dõi.\nVí dụ: <code>@username</code>\n\nGiới hạn chung: {total}/{max}",
        "list_title": "Danh sách theo dõi",
        "list_choose": "Chọn danh mục theo dõi:",
        "list_empty": "Hiện chưa có tài khoản nào được theo dõi.",
        "removed_msg": "Đã xóa:",
        "not_found_msg": "Không tìm thấy tài khoản:",
        "settings_title": "Cài đặt",
        "settings_wh": "Discord Webhook:",
        "settings_tg": "Thông báo Telegram:",
        "settings_dc": "Thông báo Discord:",
        "configured": "Đã cấu hình",
        "not_configured": "Chưa cấu hình",
        "wh_setup": "Cài đặt Discord Webhook\n\nGửi URL Discord webhook của bạn.\nURL sẽ được lưu trong tệp JSON cục bộ.",
        "wh_removed": "Đã xóa Discord webhook.",
        "wh_none": "Chưa cấu hình Discord webhook.",
        "wh_test_ok": "Gửi thử nghiệm thành công.",
        "wh_test_fail": "Thử nghiệm Webhook thất bại. Kiểm tra lại URL và thử lại.",
        "wh_invalid": "URL Discord webhook không hợp lệ. Vui lòng gửi URL discord.com/api/webhooks/...",
        "wh_saved": "✅ Đã lưu Discord webhook. Dùng Cài đặt → Thử Webhook để kiểm tra.",
        "invalid_user": "Tên người dùng Instagram không hợp lệ. Vui lòng thử lại.",
        "max_limit": "Đã đạt giới hạn tối đa: {max} tài khoản đang theo dõi.",
        "already_listed": "Tên người dùng này đã có trong danh sách theo dõi của bạn.",
        "added_title": "✅ Đã thêm tài khoản vào {label}",
        "added_note": "Đang theo dõi. Bạn sẽ nhận thông báo ngay khi trạng thái được xác nhận.",
        "lang_title": "🌐 Chọn ngôn ngữ",
        "lang_desc": "Chọn ngôn ngữ hiển thị cho giao diện bot và thông báo:",
        "lang_updated": "✅ Đã đổi ngôn ngữ sang {lang}.",
        "cancelled": "✅ Đã hủy thao tác hiện tại.",
        "nothing_cancel": "Không có gì để hủy.",
        "view_profile": "Xem trang cá nhân",
        "cap_recovered": '<a href="{link}">Tài khoản đã được mở khóa! @{u}</a> 🏆✅ | Người theo dõi: {followers} | <tg-emoji emoji-id="5258419835922030550">⏱</tg-emoji> Thời gian: {duration}',
        "cap_banned": '<a href="{link}">@{u} đã bị khóa (banned).</a>\n<tg-emoji emoji-id="5258419835922030550">⏱</tg-emoji> Thời gian: {duration}',
    },
}

DATA = {
    "users": {},
    "subscriptions": {},
    "targets": {},
    "events": [],
    "profile_cache": {},
    "global_webhooks": [],
}
DATA_LOCK = asyncio.Lock()
HTTP_SESSION = None
API_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"
CUSTOM_EMOJI = {
    "settings": "5341715473882955310",
    "monitoring_list": "5282843764451195532",
    "buy_subscription": "5427168083074628963",
    "contact_admin": "5443038326535759644",
    "back": "5935829907572529929",
    "change_language": "5447410659077661506",
    "remove": "5445267414562389170",
    "view_profile": "6028171274939797252",
    "webhook_test": "5348125953090403204",
    "webhook_set": "5305265301917549162",
    "customize": "5395444784611480792",
    "telegram": "5330237710655306682",
    "discord": "5325612636467903082",
}


def now_ts():
    return int(time.time())


def fmt_duration(seconds):
    seconds = max(0, int(seconds))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    parts.append(f"{seconds}s")
    return " ".join(parts)


def load_data():
    global DATA
    if not DATA_FILE.exists():
        save_data_sync()
        return
    try:
        loaded = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            DATA = {
                "users": loaded.get("users", {}),
                "subscriptions": loaded.get("subscriptions", {}),
                "targets": loaded.get("targets", {}),
                "events": loaded.get("events", []),
                "profile_cache": loaded.get("profile_cache", {}),
                "global_webhooks": loaded.get("global_webhooks", []),
            }
    except Exception:
        log.exception("Could not read data.json; starting with empty data.")
        backup = DATA_FILE.with_suffix(".corrupt.json")
        try:
            DATA_FILE.replace(backup)
        except Exception:
            pass


def save_data_sync():
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = DATA_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(DATA, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(DATA_FILE)


async def save_data():
    async with DATA_LOCK:
        await asyncio.to_thread(save_data_sync)


def get_user(user_id):
    key = str(user_id)
    DATA["users"].setdefault(key, {
        "username": "",
        "lang": "en",
        "discord_webhook": "",
        "discord_webhooks": [],
        "telegram_notifications": True,
        "discord_notifications": True,
        "notification_media": {
            "telegram": {"mode": "card"},
            "discord": {"mode": "card"},
        },
        "created_at": now_ts(),
    })
    if DATA["users"][key].get("lang") not in STRINGS:
        DATA["users"][key]["lang"] = "en"
    DATA["users"][key].setdefault("discord_webhooks", [])
    DATA["users"][key].setdefault("notification_media", {})
    DATA["users"][key]["notification_media"].setdefault("telegram", {"mode": "card"})
    DATA["users"][key]["notification_media"].setdefault("discord", {"mode": "card"})
    return DATA["users"][key]


def user_lang(user_id):
    return get_user(user_id).get("lang", "en")


def tr(user_id, key, **kwargs):
    lang = user_lang(user_id)
    text = STRINGS.get(lang, STRINGS["en"]).get(key, STRINGS["en"].get(key, key))
    return text.format(**kwargs) if kwargs else text


def _custom_emoji(emoji_id, fallback="▫️"):
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'


def _button_label(text, emoji_key=None):
    emoji_id = CUSTOM_EMOJI.get(emoji_key or "")
    return (_custom_emoji(emoji_id) + " " if emoji_id else "") + html.escape(str(text))


class RichKeyboard:
    def __init__(self, inline_keyboard):
        self.inline_keyboard = inline_keyboard


def styled_btn(text, callback_data=None, url=None, style=None, emoji_key=None):
    return {"_rich_button": True, "text": str(text), "callback_data": callback_data,
            "url": url, "style": style or "default", "emoji_key": emoji_key}


def _keyboard_to_rich_html(keyboard):
    """Serialize Telegram RichMessage buttons using Bot API 10.3+ HTML syntax."""
    if not keyboard:
        return ""

    rows = getattr(keyboard, "inline_keyboard", keyboard)
    output = []
    for row in rows:
        buttons = []
        for button in row:
            if isinstance(button, dict) and button.get("_rich_button"):
                label = _button_label(button["text"], button.get("emoji_key"))
                callback = button.get("callback_data")
                url = button.get("url")

                # A RichMessageButton MUST declare its type. For URL buttons the
                # documented form is type="url" url="..."; callbacks use
                # type="callback_data" data="..." (not callback-data="...").
                if url is not None:
                    url = str(url).strip()
                    parsed = urlparse(url)
                    if parsed.scheme not in ("https", "http", "tg") or not parsed.scheme:
                        raise ValueError(f"Invalid RichMessage button URL: {url!r}")
                    attrs = ["type=\"url\"", f'url="{html.escape(url, quote=True)}"']
                elif callback is not None:
                    attrs = ["type=\"callback_data\"", f'data="{html.escape(str(callback), quote=True)}"']
                else:
                    raise ValueError(f"RichMessage button has neither URL nor callback_data: {button!r}")

                style = button.get("style")
                if style in ("danger", "success", "primary", "link"):
                    attrs.append(f'style="{style}"')
                buttons.append(f'<tg-button {" ".join(attrs)}>{label}</tg-button>')
            else:
                # Compatibility path for python-telegram-bot InlineKeyboardButton.
                label = html.escape(getattr(button, "text", str(button)))
                url = getattr(button, "url", None)
                callback = getattr(button, "callback_data", None)
                if url:
                    attrs = f'type="url" url="{html.escape(str(url).strip(), quote=True)}"'
                elif callback is not None:
                    attrs = f'type="callback_data" data="{html.escape(str(callback), quote=True)}"'
                else:
                    raise ValueError(f"Unsupported RichMessage button: {button!r}")
                buttons.append(f'<tg-button {attrs}>{label}</tg-button>')

        if buttons:
            output.append("<tg-button-row>" + " ".join(buttons) + "</tg-button-row>")
    return "".join(output)


async def send_rich_message(chat_id, html_text, media=None, keyboard=None):
    rich = {"html": html_text + _keyboard_to_rich_html(keyboard)}
    if media: rich["media"] = media
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.post(f"{API_URL}/sendRichMessage", json={"chat_id": chat_id, "rich_message": rich}) as resp:
                data = await resp.json(content_type=None)
                if data.get("ok"): return (data.get("result") or {}).get("message_id")
                log.error("Rich Message send failed HTTP %s: %s", resp.status, data)
    except Exception: log.exception("Rich Message send error")
    return None


async def edit_rich_message(chat_id, message_id, html_text, keyboard=None):
    payload = {"chat_id": chat_id, "message_id": message_id,
               "rich_message": {"html": html_text + _keyboard_to_rich_html(keyboard)}}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.post(f"{API_URL}/editMessageText", json=payload) as resp:
                data = await resp.json(content_type=None)
                if not data.get("ok"): log.error("Rich Message edit failed HTTP %s: %s", resp.status, data)
                return bool(data.get("ok"))
    except Exception: log.exception("Rich Message edit error")
    return False


async def reply_rich(message, text, keyboard=None):
    return await send_rich_message(message.chat_id, text, keyboard=keyboard)


def get_subscription(user_id):
    return DATA["subscriptions"].get(str(user_id), {})


def subscription_active(user_id):
    sub = get_subscription(user_id)
    return bool(sub.get("expires_at", 0) > now_ts())


def user_targets(user_id):
    return DATA["targets"].setdefault(str(user_id), [])


def total_targets(user_id):
    return len(user_targets(user_id))


def mode_targets(user_id, mode):
    return [t for t in user_targets(user_id) if t.get("mode") == mode]


def is_admin(user_id):
    return user_id in ADMIN_IDS


def buy_url(user_id=None):
    # Keep this exact, plain HTTPS URL. No query string, template, or user data.
    return BUY_SUBSCRIPTION_URL


def contact_url(user_id=None):
    return CONTACT_ADMIN_URL


def home_keyboard(user_id):
    rows = [
        [
            styled_btn(tr(user_id, "btn_ban"), callback_data="add:ban", style="danger"),
            styled_btn(tr(user_id, "btn_unban"), callback_data="add:unban", style="success"),
        ],
        [
            styled_btn(tr(user_id, "btn_list"), callback_data="list:menu", emoji_key="monitoring_list"),
            styled_btn(tr(user_id, "btn_settings"), callback_data="settings", emoji_key="settings"),
        ],
        [styled_btn(tr(user_id, "btn_lang"), callback_data="lang:menu", emoji_key="change_language")],
        [styled_btn("Customize", callback_data="customize", emoji_key="customize")],
    ]
    # Purchase/contact links are shown only to users without an active subscription.
    if not subscription_active(user_id):
        rows.extend([
            [styled_btn(tr(user_id, "btn_buy"), url="https://t.me/rvmafia", emoji_key="buy_subscription")],
            [styled_btn("Contact @rvmafia", url="https://t.me/rvmafia", emoji_key="contact_admin")],
        ])
    return RichKeyboard(rows)


def back_keyboard(user_id):
    return RichKeyboard([
        [styled_btn(tr(user_id, "btn_main_menu"), callback_data="home", style="default", emoji_key="back")]
    ])


def subscription_keyboard(user_id):
    return RichKeyboard([
        [styled_btn(tr(user_id, "btn_buy"), url=buy_url(user_id), emoji_key="buy_subscription")],
        [styled_btn("Contact @rvmafia", url="https://t.me/rvmafia", emoji_key="contact_admin")],
        [styled_btn(tr(user_id, "btn_check_sub"), callback_data="sub:check", style="default")],
        [styled_btn(tr(user_id, "btn_lang"), callback_data="lang:menu", emoji_key="change_language")],
    ])


def language_keyboard(user_id):
    cur = user_lang(user_id)
    def lbl(code):
        name = LANGUAGES[code]
        return f"✅ {name}" if cur == code else name

    return RichKeyboard([
        [
            styled_btn(lbl("en"), callback_data="setlang:en", style="success" if cur == "en" else "primary"),
            styled_btn(lbl("tr"), callback_data="setlang:tr", style="success" if cur == "tr" else "primary"),
        ],
        [
            styled_btn(lbl("ar"), callback_data="setlang:ar", style="success" if cur == "ar" else "primary"),
            styled_btn(lbl("ru"), callback_data="setlang:ru", style="success" if cur == "ru" else "primary"),
        ],
        [
            styled_btn(lbl("vi"), callback_data="setlang:vi", style="success" if cur == "vi" else "primary"),
        ],
        [
            styled_btn(tr(user_id, "btn_main_menu"), callback_data="home", style="default", emoji_key="back"),
        ],
    ])


def dashboard_text(user_id):
    ban_count = len(mode_targets(user_id, "ban"))
    unban_count = len(mode_targets(user_id, "unban"))
    sub = get_subscription(user_id)
    expiry = (
        datetime.fromtimestamp(sub.get("expires_at", 0)).strftime("%d %b %Y, %I:%M %p")
        if sub.get("expires_at") else tr(user_id, "dash_inactive")
    )
    sub_status = tr(user_id, "dash_active") if subscription_active(user_id) else tr(user_id, "dash_inactive")
    return (
        f"<b>{html.escape(tr(user_id, 'dash_title'))}</b>\n\n"
        f"<b>{html.escape(tr(user_id, 'dash_ban'))}</b> <code>{ban_count}/{MAX_TARGETS}</code>\n\n"
        f"<b>{html.escape(tr(user_id, 'dash_unban'))}</b> <code>{unban_count}/{MAX_TARGETS}</code>\n\n"
        f"<b>{html.escape(tr(user_id, 'dash_total'))}</b> <code>{ban_count + unban_count}/{MAX_TARGETS}</code>\n\n"
        f"<b>{html.escape(tr(user_id, 'dash_sub'))}</b> {sub_status}\n\n"
        f"<b>{html.escape(tr(user_id, 'dash_expires'))}</b> <code>{html.escape(expiry)}</code>\n"
        "<hr>\n"
        f"<blockquote>{html.escape(tr(user_id, 'dash_desc'))}</blockquote>"
    )


async def send_or_edit(query, text, keyboard=None):
    try:
        await edit_rich_message(query.message.chat_id, query.message.message_id, text, keyboard)
    except Exception:
        log.exception("Could not edit RichMessage dashboard")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat = update.effective_chat
    record = get_user(user.id)
    record["username"] = user.username or ""

    old_message_id = record.get("start_message_id")
    old_chat_id = record.get("start_chat_id")
    if old_message_id and old_chat_id:
        try:
            await context.bot.delete_message(chat_id=old_chat_id, message_id=old_message_id)
        except Exception:
            pass

    await save_data()
    if not subscription_active(user.id):
        sent_id = await reply_rich(update.effective_message,
            f"<b>{html.escape(tr(user.id, 'welcome_title'))}</b>\n\n"
            "<hr>\n"
            f"<blockquote>{html.escape(tr(user.id, 'welcome_sub'))}</blockquote>", subscription_keyboard(user.id))
        sent = type("SentMessageRef", (), {"message_id": sent_id})()
    else:
        sent_id = await reply_rich(update.effective_message, dashboard_text(user.id), home_keyboard(user.id))
        sent = type("SentMessageRef", (), {"message_id": sent_id})()
    record["start_message_id"] = sent.message_id
    record["start_chat_id"] = chat.id
    await save_data()


async def require_subscription(update, user_id):
    if subscription_active(user_id):
        return True
    msg = (
        f"<b>{html.escape(tr(user_id, 'sub_inactive_title'))}</b>\n\n"
        f"{html.escape(tr(user_id, 'sub_inactive_body'))}"
    )
    if update.callback_query:
        await send_or_edit(update.callback_query, msg, subscription_keyboard(user_id))
    elif update.effective_message:
        await reply_rich(update.effective_message, msg, subscription_keyboard(user_id))
    return False

async def admin_subscriptions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.effective_message.reply_text("⛔ Admin only.")
        return
    active = [(int(k), v) for k, v in DATA.get("subscriptions", {}).items() if subscription_active(int(k))]
    if not active:
        await update.effective_message.reply_text("No active subscriptions.")
        return
    rows = []
    for target_id, sub in active[:80]:
        record = DATA.get("users", {}).get(str(target_id), {})
        label = "@" + record.get("username", "") if record.get("username") else str(target_id)
        rows.append([styled_btn(label, callback_data=f"subadmin:user:{target_id}")])
    await reply_rich(update.effective_message, "<b>Active subscriptions</b>\nSelect a user:", RichKeyboard(rows))


async def admin_global_webhooks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.effective_message.reply_text("⛔ Admin only.")
        return
    rows=[[styled_btn("Add global webhook", callback_data="admin:globalhooks:add")]]
    for i,h in enumerate(DATA.get("global_webhooks",[])):
        rows.append([styled_btn(f"{'ON' if h.get('active',True) else 'OFF'} · {str(h.get('events','both')).upper()} · #{i+1}", callback_data=f"admin:globalhooks:toggle:{i}"), styled_btn("Event type", callback_data=f"admin:globalhooks:events:{i}"), styled_btn("Remove", callback_data=f"admin:globalhooks:remove:{i}", style="danger")])
    await reply_rich(update.effective_message, "<b>Global webhooks</b>\nAdd a webhook to receive selected Ban/Unban notifications from every monitored user.", RichKeyboard(rows))


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    data = query.data or ""
    if data.startswith("subadmin:user:"):
        if not is_admin(uid): return
        target_id = int(data.rsplit(":", 1)[1])
        rec = DATA.get("users", {}).get(str(target_id), {})
        label = "@" + rec.get("username", "") if rec.get("username") else str(target_id)
        await send_or_edit(query, f"<b>Subscription: {html.escape(label)}</b>\nChoose an action:", RichKeyboard([
            [styled_btn("Add 7 days", callback_data=f"subadmin:add:{target_id}:7"), styled_btn("Add 30 days", callback_data=f"subadmin:add:{target_id}:30")],
            [styled_btn("Add 90 days", callback_data=f"subadmin:add:{target_id}:90"), styled_btn("Cancel subscription", callback_data=f"subadmin:cancel:{target_id}", style="danger")],
            [styled_btn("Back", callback_data="subadmin:list", emoji_key="back")]
        ])); return
    if data.startswith("subadmin:add:"):
        if not is_admin(uid): return
        _,_,target_raw,days_raw = data.split(":")
        target_id, days = int(target_raw), int(days_raw)
        current = get_subscription(target_id).get("expires_at", 0)
        expiry = max(now_ts(), current) + days*86400
        DATA["subscriptions"][str(target_id)] = {"started_at": now_ts(), "expires_at": expiry, "granted_by": uid, "duration_days": days}
        await save_data()
        try: await context.bot.send_message(target_id, f"Your subscription has been extended by {days} days. New expiry: {datetime.fromtimestamp(expiry).strftime('%d %b %Y, %I:%M %p')}")
        except Exception: pass
        await send_or_edit(query, "<b>Subscription updated and user notified.</b>", back_keyboard(uid)); return
    if data.startswith("subadmin:cancel:"):
        if not is_admin(uid): return
        target_id = int(data.rsplit(":",1)[1])
        DATA["subscriptions"].pop(str(target_id), None)
        await save_data()
        try: await context.bot.send_message(target_id, "Your Instagram Monitor subscription has been cancelled by an administrator.")
        except Exception: pass
        await send_or_edit(query, "<b>Subscription cancelled and user notified.</b>", back_keyboard(uid)); return
    if data == "subadmin:list":
        if not is_admin(uid): return
        active = [(int(k),v) for k,v in DATA.get("subscriptions",{}).items() if subscription_active(int(k))]
        rows=[]
        for target_id,_ in active[:80]:
            rec=DATA.get("users",{}).get(str(target_id),{})
            label="@"+rec.get("username","") if rec.get("username") else str(target_id)
            rows.append([styled_btn(label, callback_data=f"subadmin:user:{target_id}")])
        await send_or_edit(query, "<b>Active subscriptions</b>", RichKeyboard(rows)); return
    if data == "admin:globalhooks":
        if not is_admin(uid): return
        rows=[[styled_btn("Add global webhook", callback_data="admin:globalhooks:add")]]
        for i,h in enumerate(DATA.get("global_webhooks",[])):
            rows.append([styled_btn(f"{'ON' if h.get('active',True) else 'OFF'} · #{i+1}", callback_data=f"admin:globalhooks:toggle:{i}"), styled_btn(str(h.get('events','both')).upper(), callback_data=f"admin:globalhooks:events:{i}"), styled_btn("Remove", callback_data=f"admin:globalhooks:remove:{i}", style="danger")])
        await send_or_edit(query, "<b>Global webhooks</b>\nAll-user event delivery settings.", RichKeyboard(rows)); return
    if data == "admin:globalhooks:add":
        if not is_admin(uid): return
        context.user_data["awaiting"]="global_webhook"
        await send_or_edit(query,"Send a Discord webhook URL for global notifications.",back_keyboard(uid)); return
    if data.startswith("admin:globalhooks:toggle:"):
        if not is_admin(uid): return
        i=int(data.rsplit(":",1)[1]); hooks=DATA.get("global_webhooks",[])
        if 0<=i<len(hooks): hooks[i]["active"]=not hooks[i].get("active",True)
        await save_data(); await send_or_edit(query,"Global webhook state updated.",back_keyboard(uid)); return
    if data.startswith("admin:globalhooks:events:"):
        if not is_admin(uid): return
        i=int(data.rsplit(":",1)[1]); hooks=DATA.get("global_webhooks",[])
        if 0<=i<len(hooks):
            cur=hooks[i].get("events","both"); hooks[i]["events"]={"both":"ban","ban":"unban","unban":"both"}.get(cur,"both")
            await save_data()
        await send_or_edit(query,"Event filter updated. Cycle: BOTH → BAN → UNBAN.",back_keyboard(uid)); return
    if data.startswith("admin:globalhooks:remove:"):
        if not is_admin(uid): return
        i=int(data.rsplit(":",1)[1]); hooks=DATA.get("global_webhooks",[])
        if 0<=i<len(hooks): hooks.pop(i)
        await save_data(); await send_or_edit(query,"Global webhook removed.",back_keyboard(uid)); return
    if data in ("home", "settings", "list:menu", "lang:menu", "customize"):
        context.user_data.pop("awaiting", None)

    if data == "lang:menu":
        await send_or_edit(
            query,
            f"<b>{html.escape(tr(uid, 'lang_title'))}</b>\n\n{html.escape(tr(uid, 'lang_desc'))}",
            language_keyboard(uid)
        )
        return

    if data == "customize":
        if not await require_subscription(update, uid):
            return
        context.user_data.pop("awaiting", None)
        await send_or_edit(
            query,
            "<b>Customize Notifications</b>\n\nChoose where you want to customize the Ban/Unban notification media:",
            RichKeyboard([
                [
                    styled_btn("Telegram", callback_data="customize:telegram", emoji_key="telegram"),
                    styled_btn("Discord", callback_data="customize:discord", emoji_key="discord"),
                ],
                [styled_btn(tr(uid, "btn_main_menu"), callback_data="home", emoji_key="back")],
            ])
        )
        return

    if data in ("customize:telegram", "customize:discord"):
        if not await require_subscription(update, uid):
            return
        context.user_data.pop("awaiting", None)
        platform = data.split(":", 1)[1]
        current = get_user(uid)["notification_media"].get(platform, {"mode": "card"}).get("mode", "card")
        await send_or_edit(
            query,
            f"<b>{platform.title()} Notification Style</b>\n\nCurrent style: <code>{html.escape(current)}</code>\nChoose Profile Card or upload your own GIF/video:",
            RichKeyboard([
                [styled_btn("Profile Card", callback_data=f"customize:{platform}:card", style="success" if current == "card" else "default")],
                [styled_btn("Custom GIF / Video", callback_data=f"customize:{platform}:custom", style="success" if current == "custom" else "default")],
                [styled_btn("Back", callback_data="customize", emoji_key="back")],
            ])
        )
        return

    if data.startswith("customize:") and data.count(":") == 2:
        if not await require_subscription(update, uid):
            return
        _, platform, choice = data.split(":", 2)
        if platform not in ("telegram", "discord"):
            return
        user = get_user(uid)
        media_settings = user.setdefault("notification_media", {})
        if choice == "card":
            media_settings[platform] = {"mode": "card"}
            await save_data()
            await send_or_edit(
                query, f"<b>{platform.title()} notifications will use Profile Card.</b>",
                RichKeyboard([[styled_btn("Back", callback_data=f"customize:{platform}", emoji_key="back")]])
            )
            return
        if choice == "custom":
            context.user_data["awaiting"] = f"custom_media:{platform}"
            await send_or_edit(
                query,
                "<b>Send your custom GIF or MP4 video now.</b>\n\nUpload it as a Telegram animation/video or as a GIF/MP4 document. The file will be saved and attached to future Ban/Unban notifications on the selected platform.",
                RichKeyboard([[styled_btn("Cancel", callback_data=f"customize:{platform}", style="danger")]])
            )
            return

    if data.startswith("setlang:"):
        code = data.split(":", 1)[1]
        if code in STRINGS:
            get_user(uid)["lang"] = code
            await save_data()
        if subscription_active(uid):
            await send_or_edit(query, dashboard_text(uid), home_keyboard(uid))
        else:
            await send_or_edit(
                query,
                f"<b>{html.escape(tr(uid, 'welcome_title'))}</b>\n\n<hr>\n"
                f"<blockquote>{html.escape(tr(uid, 'welcome_sub'))}</blockquote>",
                subscription_keyboard(uid)
            )
        return

    if data == "home":
        if not await require_subscription(update, uid):
            return
        await send_or_edit(query, dashboard_text(uid), home_keyboard(uid))
        return

    if data == "sub:check":
        if subscription_active(uid):
            await send_or_edit(query, dashboard_text(uid), home_keyboard(uid))
        else:
            await send_or_edit(
                query,
                f"<b>{html.escape(tr(uid, 'sub_not_active'))}</b>",
                subscription_keyboard(uid)
            )
        return

    if data.startswith("add:"):
        if not await require_subscription(update, uid):
            return
        mode = data.split(":", 1)[1]
        context.user_data["awaiting"] = f"add_{mode}"
        label = tr(uid, "btn_ban") if mode == "ban" else tr(uid, "btn_unban")
        await send_or_edit(
            query,
            f"<b>{html.escape(label)}</b>\n\n"
            + tr(uid, "add_prompt", total=total_targets(uid), max=MAX_TARGETS),
            RichKeyboard([[styled_btn(tr(uid, "btn_cancel"), callback_data="home", style="danger")]])
        )
        return

    if data == "list:menu":
        if not await require_subscription(update, uid):
            return
        await send_or_edit(
            query,
            f"<b>{html.escape(tr(uid, 'list_title'))}</b>\n\n{html.escape(tr(uid, 'list_choose'))}",
            RichKeyboard([
                [
                    styled_btn(tr(uid, "btn_ban_list"), callback_data="list:ban", style="danger"),
                    styled_btn(tr(uid, "btn_unban_list"), callback_data="list:unban", style="success"),
                ],
                [styled_btn(tr(uid, "btn_main_menu"), callback_data="home", style="default", emoji_key="back")],
            ])
        )
        return

    if data.startswith("list:"):
        mode = data.split(":", 1)[1]
        if mode not in ("ban", "unban"):
            return
        if not await require_subscription(update, uid):
            return
        items = mode_targets(uid, mode)
        title = tr(uid, "btn_ban") if mode == "ban" else tr(uid, "btn_unban")
        if not items:
            text = f"<b>{html.escape(title)}</b>\n\n{html.escape(tr(uid, 'list_empty'))}"
        else:
            lines = []
            for i, item in enumerate(items, 1):
                started = datetime.fromtimestamp(item.get("started_at", now_ts())).strftime("%d %b %Y %H:%M")
                lines.append(f"{i}. <code>@{html.escape(item['username'])}</code> — <i>{started}</i>")
            text = f"<b>{html.escape(title)} ({len(items)}/{MAX_TARGETS})</b>\n\n" + "\n".join(lines)
        buttons = []
        for item in items:
            buttons.append([styled_btn(
                f"🗑 @{item['username']}",
                callback_data=f"remove:{mode}:{item['username']}",
                style="default", emoji_key="remove"
            )])
        buttons.append([
            styled_btn(tr(uid, "btn_list"), callback_data="list:menu", emoji_key="monitoring_list"),
            styled_btn(tr(uid, "btn_main_menu"), callback_data="home", style="default", emoji_key="back"),
        ])
        await send_or_edit(query, text, RichKeyboard(buttons))
        return

    if data.startswith("remove:"):
        if not await require_subscription(update, uid):
            return
        _, mode, username = data.split(":", 2)
        targets = user_targets(uid)
        before = len(targets)
        DATA["targets"][str(uid)] = [
            t for t in targets if not (t.get("mode") == mode and t.get("username", "").lower() == username.lower())
        ]
        await save_data()
        label = tr(uid, "removed_msg") if len(DATA["targets"][str(uid)]) < before else tr(uid, "not_found_msg")
        await send_or_edit(
            query,
            f"<b>{html.escape(label)}</b> <code>@{html.escape(username)}</code>",
            RichKeyboard([[
                styled_btn(tr(uid, "btn_list"), callback_data="list:menu", emoji_key="monitoring_list"),
                styled_btn(tr(uid, "btn_main_menu"), callback_data="home", style="default", emoji_key="back"),
            ]])
        )
        return

    if data == "settings":
        if not await require_subscription(update, uid):
            return
        user = get_user(uid)
        hook_state = tr(uid, "configured") if user.get("discord_webhook") else tr(uid, "not_configured")
        await send_or_edit(
            query,
            f"<b>{html.escape(tr(uid, 'settings_title'))}</b>\n\n"
            f"<b>{html.escape(tr(uid, 'settings_wh'))}</b> <code>{html.escape(hook_state)}</code>\n\n"
            f"<b>{html.escape(tr(uid, 'settings_tg'))}</b> {'ON' if user.get('telegram_notifications', True) else 'OFF'}\n\n"
            f"<b>{html.escape(tr(uid, 'settings_dc'))}</b> {'ON' if user.get('discord_notifications', True) else 'OFF'}",
            RichKeyboard([
                [styled_btn(tr(uid, "btn_wh_set"), callback_data="webhook:set", style="default", emoji_key="webhook_set")],
                [styled_btn("Manage Multiple Webhooks", callback_data="webhook:manage")],
                [
                    styled_btn(tr(uid, "btn_wh_test"), callback_data="webhook:test", style="default", emoji_key="webhook_test"),
                    styled_btn(tr(uid, "btn_wh_remove"), callback_data="webhook:remove", style="default", emoji_key="remove"),
                ],
                [styled_btn(tr(uid, "btn_lang"), callback_data="lang:menu", emoji_key="change_language")],
                [styled_btn(tr(uid, "btn_main_menu"), callback_data="home", style="default", emoji_key="back")],
            ])
        )
        return

    if data == "webhook:manage":
        if not await require_subscription(update, uid): return
        user_cfg=get_user(uid)
        hooks=webhook_records(user_cfg)
        user_cfg["discord_webhooks"]=hooks
        user_cfg["discord_webhook"]=""
        await save_data()
        rows=[[styled_btn("Add webhook", callback_data="webhook:add")]]
        for i,h in enumerate(hooks):
            rows.append([styled_btn(f"{'ON' if h.get('active',True) else 'OFF'} · #{i+1}", callback_data=f"webhook:toggle:{i}"), styled_btn(str(h.get('events','both')).upper(), callback_data=f"webhook:events:{i}"), styled_btn("Remove", callback_data=f"webhook:delete:{i}", style="danger")])
        await send_or_edit(query,"<b>Your Discord webhooks</b>\nEach webhook can receive Ban, Unban or Both events.",RichKeyboard(rows)); return
    if data == "webhook:add":
        if not await require_subscription(update, uid): return
        context.user_data["awaiting"]="webhook_multi"
        await send_or_edit(query,"Send a Discord webhook URL to add it.",back_keyboard(uid)); return
    if data.startswith("webhook:toggle:"):
        if not await require_subscription(update, uid): return
        i=int(data.rsplit(":",1)[1]); hooks=get_user(uid).setdefault("discord_webhooks",[])
        if 0<=i<len(hooks): hooks[i]["active"]=not hooks[i].get("active",True)
        await save_data(); await send_or_edit(query,"Webhook active state updated.",back_keyboard(uid)); return
    if data.startswith("webhook:events:"):
        if not await require_subscription(update, uid): return
        i=int(data.rsplit(":",1)[1]); hooks=get_user(uid).setdefault("discord_webhooks",[])
        if 0<=i<len(hooks):
            cur=hooks[i].get("events","both"); hooks[i]["events"]={"both":"ban","ban":"unban","unban":"both"}.get(cur,"both")
            await save_data()
        await send_or_edit(query,"Event filter updated. Cycle: BOTH → BAN → UNBAN.",back_keyboard(uid)); return
    if data.startswith("webhook:delete:"):
        if not await require_subscription(update, uid): return
        i=int(data.rsplit(":",1)[1]); hooks=get_user(uid).setdefault("discord_webhooks",[])
        if 0<=i<len(hooks): hooks.pop(i)
        await save_data(); await send_or_edit(query,"Webhook removed.",back_keyboard(uid)); return

    if data == "webhook:set":
        if not await require_subscription(update, uid):
            return
        context.user_data["awaiting"] = "webhook"
        await send_or_edit(
            query,
            f"<b>{html.escape(tr(uid, 'wh_setup'))}</b>",
            RichKeyboard([[styled_btn(tr(uid, "btn_cancel"), callback_data="settings", style="danger")]])
        )
        return

    if data == "webhook:remove":
        get_user(uid)["discord_webhook"] = ""
        await save_data()
        await send_or_edit(query, f"<b>{html.escape(tr(uid, 'wh_removed'))}</b>", back_keyboard(uid))
        return

    if data == "webhook:test":
        if not await require_subscription(update, uid):
            return
        hook = get_user(uid).get("discord_webhook", "")
        if not hook:
            await send_or_edit(query, f"<b>{html.escape(tr(uid, 'wh_none'))}</b>", back_keyboard(uid))
            return
        ok = await send_discord_text(hook, "✅ Instagram Monitor webhook test successful.")
        await send_or_edit(
            query,
            f"<b>{html.escape(tr(uid, 'wh_test_ok') if ok else tr(uid, 'wh_test_fail'))}</b>",
            back_keyboard(uid)
        )
        return


async def custom_media_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    state = context.user_data.get("awaiting") or ""
    if not state.startswith("custom_media:"):
        return
    platform = state.split(":", 1)[1]
    message = update.effective_message
    media_obj = None
    media_kind = None
    filename = "custom_notification.gif"
    if message.animation:
        media_obj, media_kind = message.animation, "animation"
        filename = "custom_notification.gif"
    elif message.video:
        media_obj, media_kind = message.video, "video"
        filename = message.video.file_name or "custom_notification.mp4"
    elif message.document:
        mime = (message.document.mime_type or "").lower()
        name = (message.document.file_name or "custom_media").lower()
        if mime == "image/gif" or name.endswith(".gif"):
            media_obj, media_kind, filename = message.document, "animation", message.document.file_name or "custom_notification.gif"
        elif mime == "video/mp4" or name.endswith(".mp4"):
            media_obj, media_kind, filename = message.document, "video", message.document.file_name or "custom_notification.mp4"
    if media_obj is None:
        await message.reply_text("Please upload a GIF animation or MP4 video, or send a direct HTTPS .gif/.mp4 link.")
        return
    if media_obj.file_size and media_obj.file_size > 8 * 1024 * 1024:
        await message.reply_text("File is too large. Please upload a GIF/MP4 under 8 MB.")
        return
    try:
        tg_file = await context.bot.get_file(media_obj.file_id)
        raw = bytes(await tg_file.download_as_bytearray())
        if not raw or len(raw) > 8 * 1024 * 1024:
            await message.reply_text("File is empty or exceeds the 8 MB limit. Please send a smaller file.")
            return
        get_user(uid).setdefault("notification_media", {})[platform] = {
            "mode": "custom",
            "kind": media_kind,
            "filename": Path(filename).name,
            "mime_type": "image/gif" if media_kind == "animation" else "video/mp4",
            "data_b64": base64.b64encode(raw).decode("ascii"),
        }
        await save_data()
        context.user_data.pop("awaiting", None)
        await message.reply_text(
            f"✅ Custom {media_kind} saved for {platform.title()} notifications. It will be attached to future Ban/Unban alerts."
        )
    except Exception:
        log.exception("Could not save custom notification media")
        await message.reply_text("Could not save that file. Please try again with a smaller GIF/MP4.")


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    state = context.user_data.get("awaiting")
    if not state:
        return
    raw = (update.effective_message.text or "").strip()

    if state.startswith("custom_media:"):
        platform = state.split(":", 1)[1]
        parsed = urlparse(raw)
        if parsed.scheme != "https" or not parsed.hostname or not parsed.path.lower().endswith((".gif", ".mp4")):
            await update.effective_message.reply_text("Send a direct HTTPS .gif/.mp4 link, or upload the GIF/video file.")
            return
        try:
            host = parsed.hostname.lower()
            if host == "localhost" or host.endswith((".local", ".internal")):
                raise ValueError("Local URLs are not allowed")
            try:
                ip = ipaddress.ip_address(host)
                if not ip.is_global:
                    raise ValueError("Private IP URLs are not allowed")
            except ValueError as exc:
                if "not allowed" in str(exc):
                    raise
                loop = asyncio.get_running_loop()
                infos = await loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
                if not infos or any(not ipaddress.ip_address(info[4][0]).is_global for info in infos):
                    raise ValueError("URL host must resolve to public IP addresses")
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
                async with session.get(raw, allow_redirects=False) as resp:
                    if resp.status != 200:
                        raise ValueError(f"Media URL returned HTTP {resp.status}")
                    content_type = (resp.headers.get("Content-Type") or "").split(";", 1)[0].lower()
                    if not (content_type == "image/gif" or content_type == "video/mp4" or parsed.path.lower().endswith((".gif", ".mp4"))):
                        raise ValueError("URL is not a GIF or MP4")
                    if int(resp.headers.get("Content-Length", "0") or 0) > 8 * 1024 * 1024:
                        raise ValueError("File is larger than 8 MB")
                    chunks = []
                    total_size = 0
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        total_size += len(chunk)
                        if total_size > 8 * 1024 * 1024:
                            raise ValueError("File is larger than 8 MB")
                        chunks.append(chunk)
                    raw_bytes = b"".join(chunks)
                    if not raw_bytes:
                        raise ValueError("File is empty")
                    kind = "animation" if content_type == "image/gif" or parsed.path.lower().endswith(".gif") else "video"
                    filename = Path(parsed.path).name or ("custom_notification.gif" if kind == "animation" else "custom_notification.mp4")
                    get_user(uid).setdefault("notification_media", {})[platform] = {
                        "mode": "custom", "kind": kind, "filename": filename,
                        "mime_type": "image/gif" if kind == "animation" else "video/mp4",
                        "data_b64": base64.b64encode(raw_bytes).decode("ascii"),
                    }
            await save_data()
            context.user_data.pop("awaiting", None)
            await update.effective_message.reply_text(f"✅ Custom {kind} saved for {platform.title()} notifications.")
        except Exception as exc:
            await update.effective_message.reply_text(f"Could not save media link: {html.escape(str(exc))}. Upload the file directly if needed.")
        return

    if state == "global_webhook":
        if not is_admin(uid): context.user_data.pop("awaiting",None); return
        if not valid_discord_webhook(raw):
            await update.effective_message.reply_text("Invalid Discord webhook URL."); return
        DATA.setdefault("global_webhooks",[]).append({"url":raw,"active":True,"events":"both"})
        context.user_data.pop("awaiting",None); await save_data()
        await update.effective_message.reply_text("Global webhook added. Use /globalwebhooks to manage it."); return

    if state == "webhook_multi":
        if not valid_discord_webhook(raw):
            await update.effective_message.reply_text(tr(uid,"wh_invalid")); return
        hooks=get_user(uid).setdefault("discord_webhooks",[])
        hooks.append({"url":raw,"active":True,"events":"both"})
        context.user_data.pop("awaiting",None); await save_data()
        await update.effective_message.reply_text("Webhook added and activated. Default notifications: Ban + Unban."); return

    if state == "webhook":
        if not valid_discord_webhook(raw):
            await update.effective_message.reply_text(tr(uid, "wh_invalid"))
            return
        get_user(uid)["discord_webhook"] = raw
        context.user_data.pop("awaiting", None)
        await save_data()
        await update.effective_message.reply_text(tr(uid, "wh_saved"))
        return

    if state in ("add_ban", "add_unban"):
        if not await require_subscription(update, uid):
            context.user_data.pop("awaiting", None)
            return
        mode = "ban" if state == "add_ban" else "unban"
        if await add_account(update.effective_message, uid, mode, raw):
            context.user_data.pop("awaiting", None)


def parse_instagram_usernames(raw):
    """Accept comma/newline/space separated @handles and Instagram profile URLs."""
    found = []
    for token in re.split(r"[\s,;]+", (raw or "").strip()):
        token = token.strip().strip("<>()[]{}\"'`")
        if not token:
            continue
        if token.startswith("@"):
            username = token[1:]
        else:
            candidate = token if "://" in token else ("https://" + token if token.lower().startswith("www.instagram.com/") else "")
            if candidate:
                parsed = urlparse(candidate)
                if parsed.netloc.lower() not in ("instagram.com", "www.instagram.com", "m.instagram.com"):
                    continue
                parts = [x for x in parsed.path.split("/") if x]
                if not parts or parts[0].lower() in {"p", "reel", "reels", "stories", "explore", "accounts", "direct"}:
                    continue
                username = parts[0]
            else:
                username = token
        username = username.lstrip("@").strip().rstrip("/")
        if re.fullmatch(r"[A-Za-z0-9._]{1,30}", username):
            if username.lower() not in {x.lower() for x in found}:
                found.append(username)
    return found[:31]


async def add_account(message, uid, mode, raw):
    """
    Add a monitoring target regardless of whether it is currently active or banned.
    If it is already in the target end-state (e.g., already banned for Ban Monitor, or
    already active for Unban Monitor), the monitor will confirm and send the alert
    with exact elapsed time since addition.
    """
    usernames = parse_instagram_usernames(raw)
    if not usernames:
        await message.reply_text(tr(uid, "invalid_user"))
        return False
    if len(usernames) > 30:
        await message.reply_text("Maximum 30 usernames can be submitted at once.")
        return False
    if len(usernames) > 1:
        added, skipped, failed = [], [], []
        for username in usernames:
            if total_targets(uid) >= MAX_TARGETS:
                skipped.append(username)
                continue
            if any(t.get("username", "").lower() == username.lower() for t in user_targets(uid)):
                skipped.append(username)
                continue
            ok = await add_account(message, uid, mode, username)
            (added if ok else failed).append(username)
        await message.reply_text(
            f"Bulk {mode.title()} Monitor result\n\nAdded: {len(added)}\nSkipped/duplicate/limit: {len(skipped)}\nInvalid/failed: {len(failed)}\n\n"
            + ("Added: " + ", ".join("@"+x for x in added) if added else "No new accounts added.")
        )
        return bool(added)
    username = usernames[0]
    if total_targets(uid) >= MAX_TARGETS:
        await message.reply_text(tr(uid, "max_limit", max=MAX_TARGETS))
        return True
    if any(t.get("username", "").lower() == username.lower() for t in user_targets(uid)):
        await message.reply_text(tr(uid, "already_listed"))
        return False

    status, stats = await inspect_instagram(username)
    started_ts = now_ts()

    target_entry = {
        "username": username,
        "mode": mode,
        "started_at": started_ts,
        "initial_status": status,
        "last_status": status,
        "baseline_confirmed": True,
        "unavailable_checks": 1 if (mode == "ban" and status == "unavailable") else 0,
        "active_checks": 1 if (mode == "unban" and status == "active") else 0,
        "last_stats": stats or {},
        "last_checked": started_ts if status != "unknown" else None,
        "last_attempt": started_ts,
        "last_result": status,
        "event_sent": False,
    }
    if (mode == "ban" and status == "unavailable") or (mode == "unban" and status == "active"):
        target_entry["first_change_at"] = started_ts

    user_targets(uid).append(target_entry)
    await save_data()

    # If CONFIRMATION_CHECKS == 1 and initial lookup already matched end-state, deliver right away
    if mode == "ban" and status == "unavailable" and CONFIRMATION_CHECKS <= 1:
        await deliver_event(message._bot if hasattr(message, "_bot") else None, uid, target_entry, "banned", stats or {})
    elif mode == "unban" and status == "active" and CONFIRMATION_CHECKS <= 1:
        await deliver_event(message._bot if hasattr(message, "_bot") else None, uid, target_entry, "recovered", stats or {})

    label = tr(uid, "btn_ban") if mode == "ban" else tr(uid, "btn_unban")
    await reply_rich(message,
        f"<b>{html.escape(tr(uid, 'added_title', label=label))}</b>\n\n"
        f"<b>Username:</b> <code>@{html.escape(username)}</code>\n"
        f"<b>Monitoring:</b> {len(mode_targets(uid, mode))}/{MAX_TARGETS}\n"
        f"<b>Total:</b> {total_targets(uid)}/{MAX_TARGETS}\n\n"
        f"<i>{html.escape(tr(uid, 'added_note'))}</i>", back_keyboard(uid))
    return True


# ------------------------------------------------------------------
# Slash commands: /add /remove /list /status /webhook /language /cancel
# ------------------------------------------------------------------
async def cmd_language(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await reply_rich(update.effective_message,
        f"<b>{html.escape(tr(uid, 'lang_title'))}</b>\n\n{html.escape(tr(uid, 'lang_desc'))}",
        language_keyboard(uid))


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await require_subscription(update, uid):
        return
    args = context.args or []
    if len(args) >= 2 and args[0].lower() in ("ban", "unban"):
        await add_account(update.effective_message, uid, args[0].lower(), " ".join(args[1:]))
        return
    context.user_data.pop("awaiting", None)
    await reply_rich(update.effective_message,
        f"<b>{html.escape(tr(uid, 'list_choose'))}</b>\n"
        "<i>Shortcut: /add ban username  or  /add unban username</i>\n\n"
        f"Combined limit: {total_targets(uid)}/{MAX_TARGETS}",
        RichKeyboard([[styled_btn(tr(uid, "btn_ban"), callback_data="add:ban", style="danger"),
                       styled_btn(tr(uid, "btn_unban"), callback_data="add:unban", style="success")]]))


async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await require_subscription(update, uid):
        return
    targets = user_targets(uid)
    if context.args:
        wanted = context.args[0].lstrip("@").strip().lower()
        remaining = [t for t in targets if t.get("username", "").lower() != wanted]
        if len(remaining) == len(targets):
            await update.effective_message.reply_text(tr(uid, "not_found_msg"))
            return
        DATA["targets"][str(uid)] = remaining
        await save_data()
        await update.effective_message.reply_text(
            f"🗑 <b>{html.escape(tr(uid, 'removed_msg'))}</b> <code>@{html.escape(wanted)}</code>",
            parse_mode=ParseMode.HTML
        )
        return
    if not targets:
        await update.effective_message.reply_text(tr(uid, "list_empty"))
        return
    buttons = [
        [styled_btn(
            f"@{t['username']} ({'Ban' if t.get('mode') == 'ban' else 'Unban'})",
            callback_data=f"remove:{t.get('mode')}:{t['username']}",
            style="default", emoji_key="remove"
        )] for t in targets
    ]
    await reply_rich(update.effective_message,
        "<b>Remove an account</b>\n\nSelect the account to stop monitoring.\n"
        "<i>Shortcut: /remove username</i>", RichKeyboard(buttons))


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await require_subscription(update, uid):
        return
    sections = []
    for mode, title in (("ban", tr(uid, "btn_ban")), ("unban", tr(uid, "btn_unban"))):
        items = mode_targets(uid, mode)
        rows = [
            f"{i}. <code>@{html.escape(t['username'])}</code> — {fmt_duration(now_ts() - t.get('started_at', now_ts()))}"
            for i, t in enumerate(items, 1)
        ]
        sections.append(f"<b>{html.escape(title)} ({len(items)})</b>\n" + ("\n".join(rows) if rows else "<i>None</i>"))
    await update.effective_message.reply_text(
        f"<b>{html.escape(tr(uid, 'list_title'))}</b> ({total_targets(uid)}/{MAX_TARGETS})\n\n"
        + "\n\n".join(sections)
        + "\n\nUse /add to add and /remove to stop monitoring an account.",
        parse_mode=ParseMode.HTML
    )


def describe_target_state(t):
    if t.get("mode") == "ban":
        if t.get("unavailable_checks", 0) > 0:
            state = f"unavailable, confirming ({t['unavailable_checks']}/{CONFIRMATION_CHECKS})"
        else:
            state = "watching"
    else:
        if t.get("active_checks", 0) > 0:
            state = f"accessible, confirming ({t['active_checks']}/{CONFIRMATION_CHECKS})"
        else:
            state = "watching"
    checked = t.get("last_checked")
    ago = f"{fmt_duration(now_ts() - checked)} ago" if checked else "not verified yet"
    return state, ago


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await require_subscription(update, uid):
        return
    sub = get_subscription(uid)
    expiry = datetime.fromtimestamp(sub.get("expires_at", 0)).strftime("%d %b %Y, %I:%M %p")
    user = get_user(uid)
    health = "🟢 Normal"
    if HEALTH["streak"] >= HEALTH_DEGRADED_AFTER:
        health = "🟠 Instagram is limiting lookups, checks may be delayed"
    rows = []
    for t in user_targets(uid):
        state, ago = describe_target_state(t)
        rows.append(
            f"• <code>@{html.escape(t['username'])}</code> ({'Ban' if t.get('mode') == 'ban' else 'Unban'}): "
            f"{html.escape(state)}; last verified {ago}"
        )
    await update.effective_message.reply_text(
        "<b>Monitor status</b>\n\n"
        f"<b>Subscription:</b> 🟢 Active until <code>{html.escape(expiry)}</code>\n"
        f"<b>Accounts:</b> {total_targets(uid)}/{MAX_TARGETS}\n"
        f"<b>Check interval:</b> every {CHECK_INTERVAL:g}s, {CONFIRMATION_CHECKS} confirmations\n"
        f"<b>Instagram lookups:</b> {health}\n"
        f"<b>Telegram alerts:</b> {'ON' if user.get('telegram_notifications', True) else 'OFF'}\n"
        f"<b>Discord webhook:</b> {'Configured' if user.get('discord_webhook') else 'Not configured'}\n\n"
        "<b>Accounts</b>\n" + ("\n".join(rows) if rows else "<i>None yet. Use /add.</i>"),
        parse_mode=ParseMode.HTML
    )


async def cmd_webhook(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await require_subscription(update, uid):
        return
    user = get_user(uid)
    arg = context.args[0].strip() if context.args else ""
    if arg.lower() == "remove":
        user["discord_webhook"] = ""
        await save_data()
        await update.effective_message.reply_text(tr(uid, "wh_removed"))
        return
    if arg.lower() == "test":
        hook = user.get("discord_webhook", "")
        if not hook:
            await update.effective_message.reply_text(tr(uid, "wh_none"))
            return
        ok = await send_discord_text(hook, "✅ Instagram Monitor webhook test successful.")
        await update.effective_message.reply_text(
            tr(uid, "wh_test_ok") if ok else tr(uid, "wh_test_fail")
        )
        return
    if arg:
        if not valid_discord_webhook(arg):
            await update.effective_message.reply_text(tr(uid, "wh_invalid"))
            return
        user["discord_webhook"] = arg
        context.user_data.pop("awaiting", None)
        await save_data()
        try:
            await update.effective_message.delete()
        except Exception:
            pass
        await context.bot.send_message(update.effective_chat.id, tr(uid, "wh_saved"))
        return
    context.user_data["awaiting"] = "webhook"
    await reply_rich(update.effective_message,
        f"<b>{html.escape(tr(uid, 'wh_setup'))}</b>\n\n"
        "<i>Also: /webhook test, /webhook remove</i>",
        RichKeyboard([[styled_btn(tr(uid, "btn_wh_test"), callback_data="webhook:test", emoji_key="webhook_test"),
                       styled_btn(tr(uid, "btn_wh_remove"), callback_data="webhook:remove", emoji_key="remove")]]))


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if context.user_data.pop("awaiting", None):
        await update.effective_message.reply_text(tr(uid, "cancelled"))
    else:
        await update.effective_message.reply_text(tr(uid, "nothing_cancel"))


def valid_discord_webhook(url):
    try:
        parsed = urlparse(url)
        return (
            parsed.scheme == "https"
            and parsed.netloc in ("discord.com", "www.discord.com", "discordapp.com")
            and parsed.path.startswith("/api/webhooks/")
        )
    except Exception:
        return False

def webhook_records(user):
    records = list(user.get("discord_webhooks") or [])
    legacy = user.get("discord_webhook", "")
    if legacy and not any(x.get("url") == legacy for x in records if isinstance(x, dict)):
        records.insert(0, {"id": "legacy", "url": legacy, "active": True, "events": "both"})
    return [x for x in records if isinstance(x, dict) and x.get("url")]


async def send_discord_text(webhook, content):
    if not HTTP_SESSION:
        return False
    try:
        async with HTTP_SESSION.post(webhook, json={"content": content}) as resp:
            return resp.status in (200, 204)
    except Exception:
        log.exception("Discord text delivery failed")
        return False


def parse_profile_json(payload, username):
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    user = data.get("user") if isinstance(data, dict) else None
    if not isinstance(user, dict):
        gql = payload.get("graphql")
        user = gql.get("user") if isinstance(gql, dict) else None
    if not isinstance(user, dict):
        return None

    def count(*keys):
        for key in keys:
            value = user.get(key)
            if isinstance(value, dict):
                value = value.get("count")
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
        return "N/A"

    return {
        "posts": count("edge_owner_to_timeline_media", "media_count"),
        "followers": count("edge_followed_by", "follower_count"),
        "following": count("edge_follow", "following_count"),
        "pfp_url": user.get("profile_pic_url_hd") or user.get("profile_pic_url") or "",
        "full_name": user.get("full_name") or username,
        "bio": user.get("biography") or "",
    }


def _og_counts(description):
    numbers = re.findall(r"([\d,.]+[KMB]?)\s+(?:followers|following|posts)", description or "", re.I)

    def conv(index):
        if len(numbers) <= index:
            return "N/A"
        raw = numbers[index].replace(",", "").upper()
        mult = 1
        if raw[-1:] in ("K", "M", "B"):
            mult = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[raw[-1]]
            raw = raw[:-1]
        try:
            return int(float(raw) * mult)
        except ValueError:
            return "N/A"

    return {"followers": conv(0), "following": conv(1), "posts": conv(2)}


def _extract_meta(body, key, attr="property"):
    patterns = [
        rf"<meta[^>]+{attr}=['\"]{re.escape(key)}['\"][^>]+content=['\"]([^'\"]*)",
        rf"<meta[^>]+content=['\"]([^'\"]*)['\"][^>]+{attr}=['\"]{re.escape(key)}['\"]",
    ]
    for pat in patterns:
        m = re.search(pat, body, re.I)
        if m:
            return html.unescape(m.group(1))
    return ""


async def _inspect_once(username, proxy, session_id=None, info=None):
    """Inspect public profile endpoints with multi-endpoint fallback and safe rate-limit handling."""
    info = info if info is not None else {}
    username = username.lstrip("@").strip()
    debug_key = username.lower()
    LAST_DEBUG.setdefault(debug_key, [])
    if not HTTP_SESSION:
        LAST_DEBUG[debug_key].append("HTTP session is not initialized")
        return "unknown", {}
    if not re.fullmatch(r"[A-Za-z0-9._]{1,30}", username):
        LAST_DEBUG[debug_key].append("Invalid Instagram username format")
        return "unknown", {}

    base_headers = dict(HEADERS)
    if session_id:
        base_headers["Cookie"] = session_cookie_header(session_id)
        if IG_CSRFTOKEN and len(IG_SESSION_IDS) == 1:
            base_headers["X-CSRFToken"] = IG_CSRFTOKEN

    endpoints = [
        (
            f"https://www.instagram.com/api/v1/users/web_profile_info/?username={username}",
            {**base_headers, "Referer": f"https://www.instagram.com/{username}/"},
        ),
        (
            f"https://i.instagram.com/api/v1/users/web_profile_info/?username={username}",
            {
                **base_headers,
                "User-Agent": (
                    "Instagram 317.0.0.34.109 Android (33/13; 420dpi; 1080x2400; "
                    "Google/google; Pixel 7; panther; panther; en_US; 562236593)"
                ),
                "Referer": "https://www.instagram.com/",
            },
        ),
        (
            f"https://www.instagram.com/{username}/",
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": "https://www.instagram.com/",
                **({"Cookie": base_headers["Cookie"]} if "Cookie" in base_headers else {}),
            },
        ),
    ]

    endpoint_statuses = []
    saw_hard_error = False
    saw_login_wall = False

    for endpoint_number, (url, headers) in enumerate(endpoints, start=1):
        try:
            async with HTTP_SESSION.get(
                url,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=20),
                allow_redirects=True,
                proxy=proxy,
            ) as resp:
                body = await resp.text(errors="replace")
                final_url = str(resp.url)
                body_preview = body[:180].replace("\r", " ").replace("\n", " ")
                debug_line = (
                    f"route={describe_proxy(proxy)} session={session_label(session_id)} "
                    f"ep={endpoint_number} status={resp.status} url={final_url} body={body_preview!r}"
                )
                LAST_DEBUG[debug_key].append(debug_line)
                log.info("Instagram lookup @%s %s", username, debug_line)
                endpoint_statuses.append(resp.status)

                if "/accounts/login" in final_url.lower():
                    saw_login_wall = True

                if session_id and (resp.status in (401, 403) or "/accounts/login" in final_url.lower()) \
                        and session_dead(body, final_url):
                    mark_session_bad(session_id, f"HTTP {resp.status} {body_preview[:60]}")
                    info["session_bad"] = True
                    saw_hard_error = True
                    break

                if resp.status == 404:
                    if session_id and endpoint_number in (1, 2):
                        info["session_404"] = True
                        break
                    continue

                if resp.status in (401, 403, 429):
                    saw_hard_error = True
                    if resp.status == 429:
                        retry_after = resp.headers.get("Retry-After", "")
                        try:
                            cooldown = max(RATE_LIMIT_COOLDOWN, min(int(retry_after), 1800)) if retry_after else RATE_LIMIT_COOLDOWN
                        except ValueError:
                            cooldown = RATE_LIMIT_COOLDOWN
                        ROUTE_STRIKES[proxy] = ROUTE_STRIKES.get(proxy, 0) + 1
                        mark_limited(proxy, max(cooldown, min(RATE_LIMIT_COOLDOWN * 2 ** (ROUTE_STRIKES[proxy] - 1), 900)))
                        break
                    continue

                if resp.status not in (200, 201):
                    saw_hard_error = True
                    continue

                try:
                    payload = json.loads(body)
                except (json.JSONDecodeError, TypeError):
                    payload = None

                if isinstance(payload, dict):
                    stats = parse_profile_json(payload, username)
                    if stats:
                        return "active", stats
                    data_obj = payload.get("data")
                    if session_id and isinstance(data_obj, dict) and "user" in data_obj and data_obj["user"] is None:
                        info["session_404"] = True
                        break

                title = _extract_meta(body, "og:title", "property")
                pfp_url = _extract_meta(body, "og:image", "property")
                description = _extract_meta(body, "description", "name")
                looks_like_profile = bool(pfp_url) and (
                    username.lower() in title.lower() or username.lower() in description.lower()
                )
                if looks_like_profile:
                    counts = _og_counts(description)
                    return "active", {
                        "posts": counts["posts"],
                        "followers": counts["followers"],
                        "following": counts["following"],
                        "pfp_url": pfp_url,
                        "full_name": title or username,
                        "bio": description,
                    }

                if "text/html" in resp.headers.get("Content-Type", "").lower() or "<html" in body[:500].lower():
                    saw_login_wall = True

        except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
            line = f"ep={endpoint_number} status=ERROR url={url} error={type(exc).__name__}: {exc}"
            LAST_DEBUG[debug_key].append(line)
            log.warning("Instagram lookup @%s %s", username, line)
            saw_hard_error = True
        except Exception as exc:
            line = f"ep={endpoint_number} status=ERROR url={url} error={type(exc).__name__}: {exc}"
            LAST_DEBUG[debug_key].append(line)
            log.exception("Instagram inspection failed for @%s", username)
            saw_hard_error = True

    if info.get("session_404"):
        return "unavailable", {}

    if endpoint_statuses and endpoint_statuses[0] == 404 and len(endpoint_statuses) > 1:
        last_status = endpoint_statuses[-1]
        second_is_404_or_login = last_status == 404 or (last_status in (200, 201) and saw_login_wall)
        if second_is_404_or_login and not saw_hard_error:
            return "unavailable", {}

    return "unknown", {}


# ------------------------------------------------------------------
# Optional Real-browser lookups (Playwright)
# ------------------------------------------------------------------
try:
    from playwright.async_api import async_playwright
    PLAYWRIGHT_OK = True
except Exception:
    async_playwright = None
    PLAYWRIGHT_OK = False

IG_MODE = os.getenv("IG_MODE", "http").strip().lower()
BROWSER_HEADLESS = os.getenv("IG_BROWSER_HEADLESS", "1").strip().lower() not in ("0", "false", "no")
BROWSER_CHANNEL = os.getenv("IG_BROWSER_CHANNEL", "").strip()
BROWSER_CONCURRENCY = max(1, int(os.getenv("IG_BROWSER_CONCURRENCY", "1")))
BROWSER_RECYCLE = max(20, int(os.getenv("IG_BROWSER_RECYCLE", "200")))
BROWSER_UA = os.getenv("IG_USER_AGENT", "").strip() or (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_BROWSER = {"pw": None, "browser": None, "entries": {}, "lock": None, "sem": None, "error": "", "disabled_until": 0.0}

FETCH_JS = """
async (username) => {
  try {
    const headers = {'X-IG-App-ID': '936619743392459', 'X-Requested-With': 'XMLHttpRequest', 'Accept': '*/*'};
    const m = document.cookie.match(/csrftoken=([^;]+)/);
    if (m) headers['X-CSRFToken'] = m[1];
    const r = await fetch('https://www.instagram.com/api/v1/users/web_profile_info/?username=' + encodeURIComponent(username),
      {method: 'GET', credentials: 'include', headers: headers});
    const text = await r.text();
    return {status: r.status, url: r.url, body: text.slice(0, 400000), retryAfter: r.headers.get('retry-after') || ''};
  } catch (e) {
    return {status: 0, url: '', body: String(e), retryAfter: ''};
  }
}
"""

PAGE_JS = """
() => ({
  text: (document.body ? document.body.innerText : '').slice(0, 3000),
  title: (document.querySelector('meta[property="og:title"]') || {}).content || '',
  desc: (document.querySelector('meta[name="description"]') || {}).content || '',
  image: (document.querySelector('meta[property="og:image"]') || {}).content || ''
})
"""


def browser_enabled():
    return IG_MODE in ("auto", "browser") and PLAYWRIGHT_OK and time.time() >= _BROWSER["disabled_until"]


def lookup_mode_label():
    if IG_MODE == "http":
        return "http"
    if not PLAYWRIGHT_OK:
        return "http (Playwright not installed)"
    if time.time() < _BROWSER["disabled_until"]:
        return f"http fallback (browser failed: {_BROWSER['error'] or 'unknown'})"
    return f"browser ({BROWSER_CHANNEL or 'chromium'})"


def _browser_lock():
    if _BROWSER["lock"] is None:
        _BROWSER["lock"] = asyncio.Lock()
    return _BROWSER["lock"]


def _browser_sem():
    if _BROWSER["sem"] is None:
        _BROWSER["sem"] = asyncio.Semaphore(BROWSER_CONCURRENCY)
    return _BROWSER["sem"]


def _playwright_proxy(url):
    from urllib.parse import urlsplit, unquote
    parts = urlsplit(url)
    server = f"{parts.scheme}://{parts.hostname}" + (f":{parts.port}" if parts.port else "")
    cfg = {"server": server}
    if parts.username:
        cfg["username"] = unquote(parts.username)
    if parts.password:
        cfg["password"] = unquote(parts.password)
    return cfg


async def _shutdown_pw():
    pw, _BROWSER["pw"], _BROWSER["browser"] = _BROWSER["pw"], None, None
    if pw is not None:
        try:
            await pw.stop()
        except Exception:
            pass


async def _ensure_browser():
    if _BROWSER["browser"] is not None:
        return _BROWSER["browser"]
    try:
        _BROWSER["pw"] = await async_playwright().start()
        launch = {
            "headless": BROWSER_HEADLESS,
            "args": ["--disable-blink-features=AutomationControlled", "--no-sandbox", "--disable-dev-shm-usage"],
        }
        if BROWSER_CHANNEL:
            launch["channel"] = BROWSER_CHANNEL
        if IG_PROXIES:
            launch["proxy"] = {"server": "http://per-context"}
        _BROWSER["browser"] = await _BROWSER["pw"].chromium.launch(**launch)
        _BROWSER["error"] = ""
        return _BROWSER["browser"]
    except Exception as exc:
        _BROWSER["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        _BROWSER["disabled_until"] = time.time() + 300
        await _shutdown_pw()
        return None


async def _close_entry(entry):
    for obj in (entry.get("page"), entry.get("ctx")):
        if obj is not None:
            try:
                await obj.close()
            except Exception:
                pass


async def _block_heavy(route):
    if route.request.resource_type in ("image", "media", "font"):
        await route.abort()
    else:
        await route.continue_()


async def _browser_entry(proxy, sid):
    key = (proxy, sid)
    async with _browser_lock():
        entry = _BROWSER["entries"].get(key)
        if entry and not entry["broken"] and (entry["uses"] < BROWSER_RECYCLE or entry["busy"] > 0):
            return entry
        if entry:
            await _close_entry(entry)
            _BROWSER["entries"].pop(key, None)
        browser = await _ensure_browser()
        if browser is None:
            return None
        try:
            kwargs = {
                "user_agent": BROWSER_UA,
                "viewport": {"width": 1280, "height": 900},
                "locale": "en-US",
                "extra_http_headers": {"Accept-Language": "en-US,en;q=0.9"},
            }
            if proxy:
                kwargs["proxy"] = _playwright_proxy(proxy)
            ctx = await browser.new_context(**kwargs)
            await ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
            await ctx.route("**/*", _block_heavy)
            if sid:
                cookies = [{"name": "sessionid", "value": sid, "domain": ".instagram.com", "path": "/",
                            "httpOnly": True, "secure": True, "sameSite": "Lax"}]
                user_id = re.split(r"%3A|:", sid, maxsplit=1)[0]
                if user_id.isdigit():
                    cookies.append({"name": "ds_user_id", "value": user_id, "domain": ".instagram.com",
                                    "path": "/", "secure": True, "sameSite": "Lax"})
                await ctx.add_cookies(cookies)
        except Exception:
            return None
        entry = {"ctx": ctx, "page": None, "warm_at": 0.0, "uses": 0, "busy": 0, "broken": False,
                 "lock": asyncio.Lock()}
        _BROWSER["entries"][key] = entry
        return entry


async def _warm_page(entry):
    async with entry["lock"]:
        page = entry.get("page")
        if page is None or page.is_closed() or time.time() - entry["warm_at"] > 1800:
            if page is not None and not page.is_closed():
                try:
                    await page.close()
                except Exception:
                    pass
            page = await entry["ctx"].new_page()
            entry["page"] = page
            await page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=30000)
            entry["warm_at"] = time.time()
        return page


async def close_browser():
    for entry in list(_BROWSER["entries"].values()):
        await _close_entry(entry)
    _BROWSER["entries"].clear()
    browser = _BROWSER["browser"]
    if browser is not None:
        try:
            await browser.close()
        except Exception:
            pass
    await _shutdown_pw()


async def _browser_confirm_page(entry, username):
    page = await entry["ctx"].new_page()
    try:
        resp = await page.goto(f"https://www.instagram.com/{username}/", wait_until="domcontentloaded", timeout=25000)
        try:
            await page.wait_for_timeout(800)
        except Exception:
            pass
        status = resp.status if resp else 0
        final_url = page.url or ""
        data = await page.evaluate(PAGE_JS)
    finally:
        try:
            await page.close()
        except Exception:
            pass
    text = (data.get("text") or "")
    title = data.get("title") or ""
    desc = data.get("desc") or ""
    image = data.get("image") or ""
    low_user = username.lower()
    if status == 429:
        return "blocked", {}
    if image and (low_user in title.lower() or low_user in desc.lower()):
        stats = _og_counts(desc)
        stats.update(pfp_url=image, full_name=html.unescape(title) or username, bio=html.unescape(desc))
        return "active", stats
    if "/accounts/login" in final_url.lower():
        return "login_wall", {}
    if status == 404 or re.search(r"(this page isn.t available|page not found|link you followed may be broken)", text, re.I):
        return "not_found", {}
    return "unknown", {}

async def _inspect_browser(username, proxy, session_id, info):
    key = username.lower()
    LAST_DEBUG.setdefault(key, [])
    label = f"route={describe_proxy(proxy)} session={session_label(session_id)} mode=browser"

    def dbg(line):
        LAST_DEBUG[key].append(f"{label} {line}")
        log.info("Instagram lookup @%s %s %s", username, label, line)

    if not re.fullmatch(r"[A-Za-z0-9._]{1,30}", username):
        return "unknown", {}
    entry = await _browser_entry(proxy, session_id)
    if entry is None:
        info["browser_unavailable"] = True
        return "unknown", {}

    entry["busy"] += 1
    entry["uses"] += 1
    try:
        async with _browser_sem():
            try:
                page = await _warm_page(entry)
                res = await asyncio.wait_for(page.evaluate(FETCH_JS, username), timeout=30)
            except Exception as exc:
                entry["broken"] = True
                dbg(f"fetch failed: {type(exc).__name__}: {str(exc)[:120]}")
                return "unknown", {}

            status = int(res.get("status") or 0)
            body = res.get("body") or ""
            dbg(f"fetch status={status} body={body[:120]!r}")
            not_found = False

            if status == 200:
                try:
                    payload = json.loads(body)
                except (json.JSONDecodeError, TypeError):
                    payload = None
                stats = parse_profile_json(payload, username)
                if stats:
                    return "active", stats
                data = payload.get("data") if isinstance(payload, dict) else None
                if isinstance(data, dict) and "user" in data and data["user"] is None:
                    not_found = True
                else:
                    return "unknown", {}
            elif status == 404:
                not_found = True
            elif status == 429:
                retry_after = res.get("retryAfter") or ""
                try:
                    cooldown = max(RATE_LIMIT_COOLDOWN, min(int(retry_after), 1800)) if retry_after else RATE_LIMIT_COOLDOWN
                except ValueError:
                    cooldown = RATE_LIMIT_COOLDOWN
                ROUTE_STRIKES[proxy] = ROUTE_STRIKES.get(proxy, 0) + 1
                mark_limited(proxy, max(cooldown, min(RATE_LIMIT_COOLDOWN * 2 ** (ROUTE_STRIKES[proxy] - 1), 900)))
                return "unknown", {}
            elif status in (401, 403):
                if session_id and session_dead(body, res.get("url", "")):
                    mark_session_bad(session_id, f"HTTP {status} {body[:60]}")
                    info["session_bad"] = True
                else:
                    mark_limited(proxy, min(RATE_LIMIT_COOLDOWN, 20))
                return "unknown", {}
            else:
                return "unknown", {}

            if not_found:
                if session_id:
                    return "unavailable", {}
                try:
                    verdict, nav_stats = await _browser_confirm_page(entry, username)
                except Exception as exc:
                    dbg(f"profile page check failed: {type(exc).__name__}: {str(exc)[:120]}")
                    return "unknown", {}
                dbg(f"profile page verdict={verdict}")
                if verdict == "active":
                    return "active", nav_stats
                if verdict in ("not_found", "login_wall"):
                    return "unavailable", {}
                if verdict == "blocked":
                    mark_limited(proxy, RATE_LIMIT_COOLDOWN)
                return "unknown", {}
            return "unknown", {}
    finally:
        entry["busy"] -= 1


async def _lookup(username, proxy, sid, info):
    if browser_enabled():
        status, stats = await _inspect_browser(username, proxy, sid, info)
        if not info.get("browser_unavailable"):
            return status, stats
    return await _inspect_once(username, proxy, sid, info)


async def inspect_instagram(username):
    """Fetch one Instagram profile through Bright Data; never infer a ban from transport errors."""
    username = username.lstrip("@").strip()
    key = username.lower()
    LAST_DEBUG[key] = []

    if not BRIGHTDATA_API_TOKEN:
        LAST_DEBUG[key].append("BRIGHTDATA_API_TOKEN is not configured")
        log.error("Bright Data lookup skipped for @%s: API token is missing", username)
        return "unknown", {}
    if not HTTP_SESSION:
        LAST_DEBUG[key].append("HTTP session is not initialized")
        return "unknown", {}

    headers = {
        "Authorization": f"Bearer {BRIGHTDATA_API_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    # Bright Data's profile dataset accepts a list of URL records.
    payload = [{"url": f"https://www.instagram.com/{username}/"}]

    try:
        async with HTTP_SESSION.post(
            BRIGHTDATA_SCRAPE_URL,
            headers=headers,
            json=payload,
            timeout=aiohttp.ClientTimeout(total=55),
        ) as resp:
            body = await resp.text(errors="replace")
            LAST_DEBUG[key].append(
                f"Bright Data status={resp.status} dataset={BRIGHTDATA_DATASET_ID}"
            )
            if resp.status != 200:
                log.warning(
                    "Bright Data lookup @%s ignored: HTTP %s; no status transition",
                    username, resp.status,
                )
                return "unknown", {}
            try:
                result = json.loads(body)
            except (json.JSONDecodeError, TypeError):
                LAST_DEBUG[key].append("Bright Data returned invalid JSON")
                log.warning("Bright Data returned invalid JSON for @%s", username)
                return "unknown", {}

    except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
        LAST_DEBUG[key].append(f"Bright Data transport error: {type(exc).__name__}")
        log.warning("Bright Data lookup @%s ignored after %s", username, type(exc).__name__)
        return "unknown", {}
    except Exception as exc:
        LAST_DEBUG[key].append(f"Bright Data unexpected error: {type(exc).__name__}")
        log.exception("Bright Data lookup failed for @%s", username)
        return "unknown", {}

    # The sync endpoint normally returns a list. Accept common wrapped forms too.
    if isinstance(result, list):
        row = result[0] if result else {}
    elif isinstance(result, dict):
        rows = result.get("data") or result.get("results") or result.get("records")
        row = rows[0] if isinstance(rows, list) and rows else result
    else:
        row = {}

    if not isinstance(row, dict):
        row = {}

    # A dataset-level error row or an empty account is Bright Data's explicit
    # unavailable-account result. Keep cached profile details for the event card.
    account_value = row.get("account")
    if "error" in row or not str(account_value or "").strip():
        cached = DATA.setdefault("profile_cache", {}).get(key, {})
        if not cached:
            for user_targets_list in DATA.get("targets", {}).values():
                for target in user_targets_list:
                    if target.get("username", "").lower() == key and target.get("last_stats"):
                        cached = target["last_stats"]
                        break
                if cached:
                    break
        LAST_DEBUG[key].append(
            "Bright Data marked profile unavailable (error row or empty account)"
        )
        log.info("Bright Data reports @%s unavailable; cached profile data=%s", username, bool(cached))
        return "unavailable", dict(cached or {})

    def number(value):
        try:
            return int(value) if value is not None and value != "" else "N/A"
        except (TypeError, ValueError):
            return "N/A"

    stats = {
        "account": str(account_value).lstrip("@"),
        "full_name": str(row.get("full_name") or username),
        "pfp_url": str(row.get("profile_image_link") or ""),
        "followers": number(row.get("followers")),
        "following": number(row.get("following")),
        "posts": number(row.get("posts_count")),
        "posts_count": number(row.get("posts_count")),
        "bio": str(row.get("biography") or row.get("bio") or ""),
    }

    # Cache only valid profile rows. Persist so a later BANNED result can reuse
    # the last known PFP and counters even after a process restart.
    DATA.setdefault("profile_cache", {})[key] = dict(stats)
    try:
        await save_data()
    except Exception:
        log.exception("Could not persist Bright Data profile cache for @%s", username)

    return "active", stats


async def verify_sessions():
    await asyncio.sleep(2)
    for sid in IG_SESSION_IDS:
        proxy, _ = pick_proxy()
        if proxy is _NO_PROXY:
            continue
        info = {}
        status, _stats = await _lookup("instagram", proxy, sid, info)
        if status == "active":
            mark_session_ok(sid)
            log.info("Instagram session %s works.", session_label(sid))
        elif info.get("session_bad"):
            log.warning("Instagram session %s was rejected. Get a fresh sessionid cookie.", session_label(sid))
        else:
            log.warning("Instagram session %s could not be verified (lookup blocked or rate-limited).", session_label(sid))
        await asyncio.sleep(2)


async def download_pfp(url):
    if not url or not HTTP_SESSION:
        return None
    try:
        async with HTTP_SESSION.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status == 200:
                return await resp.read()
    except Exception:
        log.exception("Profile picture download failed")
    return None


# ------------------------------------------------------------------
# Card rendering (Instagram-style black profile card)
# ------------------------------------------------------------------
CARD_W, CARD_H, CARD_SCALE = 1200, 420, 2
_FONT_CACHE = {}


def load_font(size, bold=False):
    key = (size, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    env_path = os.getenv("CARD_FONT_BOLD" if bold else "CARD_FONT", "").strip()
    candidates = [env_path] if env_path else []
    if bold:
        candidates += [
            "fonts/Inter-Bold.ttf", "fonts/Roboto-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "DejaVuSans-Bold.ttf",
        ]
    else:
        candidates += [
            "fonts/Inter-Regular.ttf", "fonts/Roboto-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
            "DejaVuSans.ttf",
        ]
    font = None
    for path in candidates:
        try:
            font = ImageFont.truetype(path, size)
            break
        except Exception:
            continue
    if font is None:
        try:
            font = ImageFont.load_default(size)
        except Exception:
            font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font

def long_duration(seconds):
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days} Day{'s' if days != 1 else ''}")
    parts.append(f"{hours} Hour{'s' if hours != 1 else ''}")
    parts.append(f"{minutes:02d} Minute{'s' if minutes != 1 else ''}")
    parts.append(f"{secs:02d} Second{'s' if secs != 1 else ''}")
    return ", ".join(parts)


def fmt_count(value):
    if isinstance(value, int):
        if value >= 1_000_000:
            return f"{(value // 100_000) / 10:.1f}".rstrip("0").rstrip(".") + "M"
        if value >= 10_000:
            return f"{(value // 100) / 10:.1f}".rstrip("0").rstrip(".") + "K"
        return f"{value:,}"
    return str(value)


def _strip_emoji(text):
    return re.sub(r"[\U00010000-\U0010ffff\u2600-\u27bf\ufe0f\u200d]", "", text or "")


def _clean_name(name, username):
    name = _strip_emoji(str(name or "")).strip()
    if "(@" in name:
        name = name.split("(@")[0].strip()
    return name[:40]


def _clean_bio(bio):
    bio = _strip_emoji(str(bio or "")).strip()
    if re.search(r"followers?,.*(posts|see instagram)", bio, re.I):
        return ""
    return bio


def _wrap_lines(draw, text, font, max_width, max_lines):
    lines = []
    for paragraph in text.replace("\r", "").split("\n"):
        current = ""
        for word in paragraph.split():
            trial = (current + " " + word).strip()
            if draw.textlength(trial, font=font) <= max_width:
                current = trial
            else:
                if current:
                    lines.append(current)
                current = word
        if current:
            lines.append(current)
        if len(lines) >= max_lines:
            break
    return lines[:max_lines]


def _default_avatar(size):
    avatar = Image.new("RGB", (size, size), (196, 196, 196))
    d = ImageDraw.Draw(avatar)
    d.ellipse((size * 0.34, size * 0.17, size * 0.66, size * 0.49), fill=(255, 255, 255))
    d.ellipse((size * 0.14, size * 0.55, size * 0.86, size * 1.25), fill=(255, 255, 255))
    return avatar


def create_profile_card(username, event_type, stats, duration=None, pfp_bytes=None, style="default"):
    try:
        S = CARD_SCALE
        banned = event_type != "recovered"
        stats = stats or {}
        if banned:
            # Keep the existing banned-card identity/layout, but retain last-known
            # counters and PFP supplied from the profile cache.
            display_name = "UserNotFound"
            full_name = _clean_name(stats.get("full_name"), "UserNotFound")
            bio = _clean_bio(stats.get("bio"))
        else:
            display_name = username
            full_name = _clean_name(stats.get("full_name"), username)
            bio = _clean_bio(stats.get("bio"))

        img = Image.new("RGB", (CARD_W * S, CARD_H * S), (0, 0, 0))
        draw = ImageDraw.Draw(img)
        white = (255, 255, 255)
        soft = (230, 230, 230)

        av = 250 * S
        ax, ay = 70 * S, (CARD_H * S - av) // 2
        avatar = None
        if pfp_bytes:
            try:
                avatar = Image.open(io.BytesIO(pfp_bytes)).convert("RGB")
                avatar = ImageOps.fit(avatar, (av, av), method=Image.Resampling.LANCZOS)
            except Exception:
                avatar = None
        if avatar is None:
            if style == "lookup":
                avatar = Image.new("RGB", (av, av), (244, 245, 247))
                silhouette = ImageDraw.Draw(avatar)
                silhouette.ellipse((av * 0.34, av * 0.17, av * 0.66, av * 0.49), fill=(130, 136, 148))
                silhouette.ellipse((av * 0.14, av * 0.55, av * 0.86, av * 1.25), fill=(130, 136, 148))
            else:
                avatar = _default_avatar(av)
        mask = Image.new("L", (av, av), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, av - 1, av - 1), fill=255)
        img.paste(avatar, (ax, ay), mask)

        tx = 400 * S

        size = 26 if style == "lookup" else 46
        name_font = load_font(size * S, False)
        while size > 24 and draw.textlength(display_name, font=name_font) > 520 * S:
            size -= 2
            name_font = load_font(size * S, False)
        row_y = 66 * S
        bh = 54 * S
        name_box = draw.textbbox((0, 0), display_name, font=name_font)
        draw.text(
            (tx - name_box[0], row_y + (bh - (name_box[3] - name_box[1])) / 2 - name_box[1]),
            display_name, font=name_font, fill=white
        )

        bx = tx + int(draw.textlength(display_name, font=name_font)) + 28 * S
        bw = 128 * S
        draw.rounded_rectangle((bx, row_y, bx + bw, row_y + bh), radius=10 * S, fill=(1, 149, 247) if style == "lookup" else (0, 149, 246))
        bf = load_font(26 * S, style != "lookup")
        tb = draw.textbbox((0, 0), "Follow", font=bf)
        draw.text(
            (bx + (bw - (tb[2] - tb[0])) / 2 - tb[0], row_y + (bh - (tb[3] - tb[1])) / 2 - tb[1]),
            "Follow", font=bf, fill=white
        )
        dot_r = 4 * S
        dot_x = bx + bw + 32 * S
        dot_y = row_y + bh // 2
        for i in range(3):
            cx = dot_x + i * (dot_r * 2 + 7 * S)
            draw.ellipse((cx - dot_r, dot_y - dot_r, cx + dot_r, dot_y + dot_r), fill=white)

        sy = 160 * S
        num_font, lbl_font = (load_font(30 * S), load_font(30 * S)) if style == "lookup" else (load_font(32 * S, True), load_font(32 * S))
        x = tx
        for value, label in (
            (stats.get("posts", "N/A"), "posts"),
            (stats.get("followers", "N/A"), "followers"),
            (stats.get("following", "N/A"), "following"),
        ):
            num = fmt_count(value)
            draw.text((x, sy), num, font=num_font, fill=white)
            x += int(draw.textlength(num, font=num_font)) + 10 * S
            draw.text((x, sy), label, font=lbl_font, fill=white if style == "lookup" else soft)
            x += int(draw.textlength(label, font=lbl_font)) + 44 * S

        y = 222 * S
        if full_name:
            draw.text((tx, y), full_name, font=load_font((26 if style == "lookup" else 28) * S, style != "lookup"), fill=white)
            y += 42 * S
        if bio:
            bio_font = load_font((22 if style == "lookup" else 26) * S)
            bio_color = (235, 235, 235) if style == "lookup" else soft
            for line in _wrap_lines(draw, bio, bio_font, 740 * S, 3):
                draw.text((tx, y), line, font=bio_font, fill=bio_color)
                y += 36 * S

        img = img.resize((CARD_W, CARD_H), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="PNG", optimize=True)
        out.seek(0)
        out.name = "profile_card.png"
        return out
    except Exception:
        log.exception("Could not render profile card")
        return None


def md_escape(text):
    return re.sub(r"([\\_*~`|>])", r"\\\1", str(text))


def telegram_caption(user_id, username, event_type, stats, duration):
    u = html.escape(username)
    link = f"https://www.instagram.com/{u}/"
    if event_type == "recovered":
        followers = stats.get("followers", "N/A")
        followers = f"{followers:,}" if isinstance(followers, int) else str(followers)
        return tr(
            user_id,
            "cap_recovered",
            link=link,
            u=u,
            followers=html.escape(followers),
            duration=html.escape(str(duration)),
        )
    return tr(user_id, "cap_banned", link=link, u=u, duration=html.escape(str(duration)))


def discord_content(user_id, username, event_type, stats, duration):
    # Use the same selected language dictionary as Telegram captions.
    template_key = "cap_recovered" if event_type == "recovered" else "cap_banned"
    localized = tr(user_id, template_key,
                   link=f"https://www.instagram.com/{username}/", u=md_escape(username),
                   followers=md_escape(str((stats or {}).get("followers", "N/A"))),
                   duration=md_escape(str(duration)))
    # Convert the shared localized HTML caption into Discord markdown.
    localized = re.sub(r'<a href="([^"]+)">(.*?)</a>', r'[\2](\1)', localized)
    localized = re.sub(r'<tg-emoji[^>]*>(.*?)</tg-emoji>', r'\1', localized)
    localized = re.sub(r'</?[^>]+>', '', localized)
    return localized


async def send_telegram_event(app, user_id, username, event_type, stats, duration):
    if app is None:
        return False
    user = get_user(user_id)
    if not user.get("telegram_notifications", True):
        return True
    stats = stats or {}
    caption = telegram_caption(user_id, username, event_type, stats, duration)
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton(
            tr(user_id, "view_profile"),
            url=f"https://www.instagram.com/{username}/",
            api_kwargs={"icon_custom_emoji_id": CUSTOM_EMOJI["view_profile"]},
        )
    ]])
    media_cfg = user.get("notification_media", {}).get("telegram", {"mode": "card"})
    try:
        if media_cfg.get("mode") == "custom" and media_cfg.get("data_b64"):
            raw = base64.b64decode(media_cfg["data_b64"])
            media_file = io.BytesIO(raw)
            media_file.name = media_cfg.get("filename", "custom_notification.gif")
            if media_cfg.get("kind") == "video":
                await app.bot.send_video(
                    chat_id=user_id, video=media_file, caption=caption,
                    parse_mode=ParseMode.HTML, reply_markup=markup
                )
            else:
                await app.bot.send_animation(
                    chat_id=user_id, animation=media_file, caption=caption,
                    parse_mode=ParseMode.HTML, reply_markup=markup
                )
            return True

        pfp = await download_pfp(stats.get("pfp_url"))
        card = create_profile_card(username, event_type, stats, duration, pfp)
        if card is None:
            await app.bot.send_message(chat_id=user_id, text=caption, parse_mode=ParseMode.HTML, reply_markup=markup)
        else:
            await app.bot.send_photo(chat_id=user_id, photo=card, caption=caption,
                                     parse_mode=ParseMode.HTML, reply_markup=markup)
        return True
    except Exception:
        log.exception("Telegram event delivery failed for user %s", user_id)
        return False


async def send_discord_event(webhook, username, event_type, stats, duration, user=None):
    if not webhook or not HTTP_SESSION:
        return True
    user = user or {}
    stats = stats or {}
    user = dict(user)
    user.setdefault("_language_user_id", 0)
    media_cfg = user.get("notification_media", {}).get("discord", {"mode": "card"})
    custom_raw = None
    custom_name = None
    custom_kind = None
    if media_cfg.get("mode") == "custom" and media_cfg.get("data_b64"):
        try:
            custom_raw = base64.b64decode(media_cfg["data_b64"])
            custom_name = Path(media_cfg.get("filename", "custom_notification.gif")).name
            custom_kind = media_cfg.get("kind", "animation")
        except Exception:
            log.exception("Invalid stored custom notification media")
            custom_raw = None

    card = None
    if custom_raw is None:
        pfp = await download_pfp(stats.get("pfp_url"))
        card = create_profile_card(username, event_type, stats, duration, pfp)

    attachment_name = custom_name if custom_raw is not None else "profile_card.png"
    embed = {"color": 0x20D66B if event_type == "recovered" else 0xF04444}
    if custom_raw is not None and custom_kind != "video":
        embed["image"] = {"url": f"attachment://{attachment_name}"}
    elif card:
        embed["image"] = {"url": "attachment://profile_card.png"}
    payload = {
        "content": discord_content(user.get("_language_user_id", 0), username, event_type, stats, duration),
        "allowed_mentions": {"parse": []},
        "embeds": [embed],
    }
    try:
        form = aiohttp.FormData()
        form.add_field("payload_json", json.dumps(payload), content_type="application/json")
        if custom_raw is not None:
            mime = "video/mp4" if custom_kind == "video" else "image/gif"
            form.add_field("files[0]", custom_raw, filename=attachment_name, content_type=mime)
        elif card:
            form.add_field("files[0]", card.getvalue(), filename="profile_card.png", content_type="image/png")
        async with HTTP_SESSION.post(webhook, data=form, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status not in (200, 204):
                log.warning("Discord event HTTP %s: %s", resp.status, (await resp.text())[:200])
            return resp.status in (200, 204)
    except Exception:
        log.exception("Discord event delivery failed")
        return False


async def deliver_event(app, user_id, target, event_type, stats):
    username = target["username"]
    # Exact elapsed time from when the account was added (started_at)
    duration = long_duration(now_ts() - target.get("started_at", now_ts()))
    user = get_user(user_id)
    event_id = f"{user_id}:{target['mode']}:{username.lower()}:{event_type}:{target.get('started_at')}"
    existing = next((e for e in DATA["events"] if e.get("event_id") == event_id), None)
    if existing is None:
        existing = {
            "event_id": event_id,
            "user_id": user_id,
            "username": username,
            "mode": target["mode"],
            "event_type": event_type,
            "created_at": now_ts(),
            "duration": duration,
            "telegram_sent": False,
            "discord_sent": False,
            "stats": stats,
        }
        DATA["events"].append(existing)
        if len(DATA["events"]) > 500:
            del DATA["events"][:-500]
        await save_data()

    if user.get("telegram_notifications", True) and not existing["telegram_sent"]:
        existing["telegram_sent"] = await send_telegram_event(
            app, user_id, username, event_type, stats, duration
        )
    elif not user.get("telegram_notifications", True):
        existing["telegram_sent"] = True
    log.info("[delivery] @%s telegram_sent=%s", username, bool(existing["telegram_sent"]))

    records = webhook_records(user)
    global_records = [x for x in DATA.get("global_webhooks", []) if isinstance(x, dict) and x.get("active", True)]
    deliveries = []
    if user.get("discord_notifications", True):
        for hook in records:
            selected = hook.get("events", "both")
            if selected in ("both", "ban" if event_type == "banned" else "unban") and hook.get("active", True):
                deliveries.append(hook.get("url"))
    for hook in global_records:
        selected = hook.get("events", "both")
        if selected in ("both", "ban" if event_type == "banned" else "unban"):
            deliveries.append(hook.get("url"))
    if not existing["discord_sent"]:
        outcomes = []
        for hook_url in dict.fromkeys(x for x in deliveries if x):
            outcomes.append(await send_discord_event(
                hook_url, username, event_type, stats, duration,
                user={**user, "_language_user_id": user_id}
            ))
        existing["discord_sent"] = all(outcomes) if outcomes else True
    log.info("[delivery] @%s discord_sent=%s", username, bool(existing["discord_sent"]))

    await save_data()
    if existing["telegram_sent"] and existing["discord_sent"]:
        DATA["targets"][str(user_id)] = [
            t for t in user_targets(user_id)
            if not (t.get("username", "").lower() == username.lower() and t.get("mode") == target["mode"])
        ]
        await save_data()


HEALTH = {"total": 0, "unknown": 0, "streak": 0, "degraded": False, "last_ok": 0}
HEALTH_DEGRADED_AFTER = max(3, int(os.getenv("HEALTH_ALERT_AFTER", "10")))


async def track_health(app, status):
    HEALTH["total"] += 1
    if status == "unknown":
        HEALTH["unknown"] += 1
        HEALTH["streak"] += 1
    else:
        HEALTH["last_ok"] = now_ts()
        HEALTH["streak"] = 0
    HEALTH["degraded"] = HEALTH["streak"] >= HEALTH_DEGRADED_AFTER


async def check_target(app, uid, target, sem):
    username = target.get("username")
    mode = target.get("mode")
    async with sem:
        await asyncio.sleep(random.uniform(0.4, 1.8))
        status, stats = await inspect_instagram(username)
    log.info(
        "[check] @%s mode=%s status=%s active_checks=%s unavailable_checks=%s",
        username, mode, status,
        target.get("active_checks", 0),
        target.get("unavailable_checks", 0),
    )
    target["last_attempt"] = now_ts()
    target["last_result"] = status
    await track_health(app, status)
    if status == "unknown":
        return
    target["last_checked"] = now_ts()

    if mode == "ban":
        if status == "active":
            target["last_stats"] = stats
            target["unavailable_checks"] = 0
            target["last_status"] = "active"
            target.pop("first_change_at", None)
        elif status == "unavailable":
            if stats:
                target["last_stats"] = stats
            target["unavailable_checks"] = target.get("unavailable_checks", 0) + 1
            target["last_status"] = "unavailable"
            if target["unavailable_checks"] == 1:
                target["first_change_at"] = now_ts()
            if target["unavailable_checks"] >= CONFIRMATION_CHECKS:
                await deliver_event(app, uid, target, "banned", target.get("last_stats", {}))
    elif mode == "unban":
        if status == "unavailable":
            target["active_checks"] = 0
            target["last_status"] = "unavailable"
            target.pop("first_change_at", None)
        elif status == "active":
            target["active_checks"] = target.get("active_checks", 0) + 1
            target["last_status"] = "active"
            target["last_stats"] = stats
            if target["active_checks"] == 1:
                target["first_change_at"] = now_ts()
            if target["active_checks"] >= CONFIRMATION_CHECKS:
                await deliver_event(app, uid, target, "recovered", stats)

async def monitoring_loop(app):
    log.info(
        "Monitoring loop started. interval=%ss confirmations=%s concurrency=%s proxies=%s",
        CHECK_INTERVAL, CONFIRMATION_CHECKS, MAX_CONCURRENCY, len(IG_PROXIES),
    )
    sem = asyncio.Semaphore(MAX_CONCURRENCY)
    while True:
        started = time.monotonic()
        try:
            jobs = []
            for uid_str, targets in list(DATA["targets"].items()):
                uid = int(uid_str)
                if not subscription_active(uid):
                    continue
                for target in list(targets):
                    jobs.append(check_target(app, uid, target, sem))
            log.info("[cycle] starting; targets_to_check=%s", len(jobs))
            if jobs:
                results = await asyncio.gather(*jobs, return_exceptions=True)
                for r in results:
                    if isinstance(r, Exception):
                        log.error("Target check failed: %r", r)
                await save_data()
        except Exception:
            log.exception("Monitoring loop error")
        elapsed = time.monotonic() - started
        log.info("[cycle] done in %.1fs", elapsed)
        await asyncio.sleep(max(1.0, CHECK_INTERVAL - elapsed + random.uniform(0, min(5.0, CHECK_INTERVAL * 0.1))))


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.effective_message.reply_text("⛔ Admin only.")
        return
    if len(context.args) != 3:
        await update.effective_message.reply_text(
            "Usage: /admin user_id/@username 30 days\nExample: /admin 123456789 30 days"
        )
        return
    identifier, amount_raw, unit = context.args
    if not amount_raw.isdigit() or int(amount_raw) <= 0 or unit.lower() not in ("day", "days"):
        await update.effective_message.reply_text("Use a positive duration in days. Example: /admin 123456789 30 days")
        return
    amount = int(amount_raw)
    target_id = None
    if identifier.isdigit():
        target_id = int(identifier)
    else:
        wanted = identifier.lstrip("@").lower()
        for key, record in DATA["users"].items():
            if record.get("username", "").lower() == wanted:
                target_id = int(key)
                break
    if not target_id:
        await update.effective_message.reply_text(
            "User not found. Ask the user to start the bot first, then use their numeric Telegram ID."
        )
        return
    current = get_subscription(target_id).get("expires_at", 0)
    start_at = max(now_ts(), current)
    expiry = start_at + amount * 86400
    DATA["subscriptions"][str(target_id)] = {
        "started_at": now_ts(),
        "expires_at": expiry,
        "granted_by": uid,
        "duration_days": amount,
    }
    await save_data()
    expiry_text = datetime.fromtimestamp(expiry).strftime("%d %b %Y, %I:%M %p")
    await update.effective_message.reply_text(
        f"✅ SUBSCRIPTION ACTIVATED\n\nUser ID: <code>{target_id}</code>\n"
        f"Duration: {amount} days\nExpiry: <code>{expiry_text}</code>",
        parse_mode=ParseMode.HTML
    )
    try:
        await context.bot.send_message(
            target_id,
            f"✅ Your Instagram Monitor subscription is active for {amount} days.\nExpiry: {expiry_text}"
        )
    except Exception:
        pass


async def admin_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    active_subs = sum(1 for key in DATA["subscriptions"] if subscription_active(int(key)))
    total = sum(len(v) for v in DATA["targets"].values())
    ban = sum(1 for values in DATA["targets"].values() for t in values if t.get("mode") == "ban")
    unban = total - ban
    await update.effective_message.reply_text(
        f"<b>ADMIN STATISTICS</b>\n\n"
        f"Users: {len(DATA['users'])}\n"
        f"Active subscriptions: {active_subs}\n"
        f"Active monitored accounts: {total}\n"
        f"Ban Monitor: {ban}\nUnban Monitor: {unban}\n"
        f"Recorded events: {len(DATA['events'])}",
        parse_mode=ParseMode.HTML
    )


async def admin_debug(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ Admin only.")
        return
    if len(context.args) != 1:
        await update.effective_message.reply_text("Usage: /debug username")
        return
    username = context.args[0].lstrip("@").strip()
    status, stats = await inspect_instagram(username)
    lines = LAST_DEBUG.get(username.lower(), [])
    stats_text = json.dumps(stats, ensure_ascii=False, default=str)
    report = (
        f"<b>Instagram debug: @{html.escape(username)}</b>\n"
        f"Status: <code>{html.escape(status)}</code>\n"
        f"Stats: <code>{html.escape(stats_text[:900])}</code>\n\n"
        f"<b>Endpoint diagnostics</b>\n" +
        ("\n".join(f"<code>{html.escape(line[:900])}</code>" for line in lines) if lines else "No endpoint diagnostics.")
    )
    await update.effective_message.reply_text(report[:4000], parse_mode=ParseMode.HTML)


async def admin_testalert(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ Admin only.")
        return
    if len(context.args) != 2 or context.args[1].lower() not in ("banned", "recovered"):
        await update.effective_message.reply_text("Usage: /testalert username banned|recovered")
        return
    username = context.args[0].lstrip("@").strip()
    if not re.fullmatch(r"[A-Za-z0-9._]{1,30}", username):
        await update.effective_message.reply_text("Invalid Instagram username.")
        return
    event_type = context.args[1].lower()
    user_id = update.effective_user.id
    user = get_user(user_id)

    target = next((t for t in user_targets(user_id) if t.get("username", "").lower() == username.lower()), None)
    status, stats = await inspect_instagram(username)
    if status != "active" or not stats:
        stats = (target or {}).get("last_stats") or {}
    if event_type == "recovered" and not stats:
        await update.effective_message.reply_text(
            "Could not fetch this account's real details right now (Instagram blocked the lookup or the "
            "profile is unavailable). Try again shortly."
        )
        return
    started = (target or {}).get("started_at")
    duration = long_duration(now_ts() - started) if started else long_duration(0)

    old_setting = user.get("telegram_notifications", True)
    user["telegram_notifications"] = True
    try:
        telegram_ok = await send_telegram_event(context.application, user_id, username, event_type, stats, duration)
    except Exception:
        log.exception("/testalert Telegram send failed")
        telegram_ok = False
    finally:
        user["telegram_notifications"] = old_setting

    hooks = webhook_records(user)
    discord_ok = True
    for hook in hooks:
        selected = hook.get("events", "both")
        if hook.get("active", True) and selected in ("both", "ban" if event_type == "banned" else "unban"):
            try:
                ok = await send_discord_event(hook.get("url"), username, event_type, stats, duration,
                                              user={**user, "_language_user_id": user_id})
                discord_ok = discord_ok and bool(ok)
            except Exception:
                log.exception("/testalert Discord send failed")
                discord_ok = False

    problems = []
    if not telegram_ok:
        problems.append("Telegram delivery failed")
    if not discord_ok:
        problems.append("Discord delivery failed (check the webhook URL)")
    if problems:
        await update.effective_message.reply_text("⚠️ " + "; ".join(problems))


async def admin_health(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ Admin only.")
        return
    now = time.time()
    pool = IG_PROXIES or [None]
    route_lines = []
    for p in pool:
        left = int(PROXY_COOLDOWN.get(p, 0) - now)
        state = f"cooling {left}s" if left > 0 else "ready"
        route_lines.append(f"• <code>{html.escape(describe_proxy(p))}</code>: {state}")
    target_lines = []
    for uid_str, targets in DATA["targets"].items():
        for t in targets:
            checked = t.get("last_checked")
            ago = fmt_duration(now_ts() - checked) + " ago" if checked else "never verified"
            target_lines.append(
                f"• @{html.escape(t.get('username', ''))} ({t.get('mode')}) "
                f"{html.escape(str(t.get('last_status', '-')))}, {ago}"
            )
    session_lines = []
    for i, sid in enumerate(IG_SESSION_IDS, 1):
        st = SESSION_STATE[sid]
        left = int(st["bad_until"] - now)
        if left > 0:
            state = f"rejected, retry in {left}s ({html.escape(st['reason'])})"
        elif st["valid"] is True:
            state = "working"
        elif st["valid"] is False:
            state = "rejected earlier, retrying"
        else:
            state = "not verified yet"
        session_lines.append(f"• #{i}: {state}")
    if not session_lines:
        session_lines = ["none (anonymous lookups)"]
    ok = HEALTH["total"] - HEALTH["unknown"]
    rate = f"{(ok / HEALTH['total'] * 100):.0f}%" if HEALTH["total"] else "n/a"
    text = (
        "<b>Monitor health</b>\n\n"
        f"Interval: <code>{CHECK_INTERVAL}s</code> | Confirmations: <code>{CONFIRMATION_CHECKS}</code> | "
        f"Concurrency: <code>{MAX_CONCURRENCY}</code>\n"
        f"Lookup mode: <code>{html.escape(lookup_mode_label())}</code>\n"
        f"Lookup success rate: <code>{rate}</code> ({ok}/{HEALTH['total']})\n"
        f"Unknown streak: <code>{HEALTH['streak']}</code> | Degraded: <code>{HEALTH['degraded']}</code>\n\n"
        "<b>Routes</b>\n" + "\n".join(route_lines) + "\n\n"
        "<b>Instagram sessions</b>\n" + "\n".join(session_lines) + "\n\n"
        "<b>Targets</b>\n" + ("\n".join(target_lines) if target_lines else "none")
    )
    await update.effective_message.reply_text(text[:4000], parse_mode=ParseMode.HTML)


async def _beem_get_result(username):
    """Ask @beem for an Instagram result. Return ('banned', None) or ('image', bytes)."""
    global BEEM_CLIENT
    if BEEM_CLIENT is None or not BEEM_CLIENT.is_connected():
        raise RuntimeError("Profile-card service is unavailable")

    command = f"/insta {username}"
    async with BEEM_LOCK:
        for blocked_retry in range(2):
            try:
                async with BEEM_CLIENT.conversation(
                    BEEM_BOT, timeout=BEEM_TIMEOUT, exclusive=True
                ) as conv:
                    await conv.send_message(command)
                    retried_start = False
                    got_any_response = False
                    deadline = time.monotonic() + BEEM_TIMEOUT
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise asyncio.TimeoutError("Timed out waiting for @beem")
                        try:
                            response = await conv.get_response(timeout=remaining)
                        except asyncio.TimeoutError:
                            if not got_any_response and not retried_start:
                                # Retry only when @beem did not send any reply at all.
                                retried_start = True
                                await conv.send_message("/start")
                                await conv.send_message(command)
                                deadline = time.monotonic() + BEEM_TIMEOUT
                                continue
                            raise
                        got_any_response = True

                        response_text = (getattr(response, "raw_text", None) or
                                         getattr(response, "message", None) or "").strip()
                        if "no instagram account found" in response_text.lower():
                            return "banned", None

                        has_image = bool(getattr(response, "photo", None))
                        if not has_image and getattr(response, "document", None):
                            mime = (getattr(response.document, "mime_type", "") or "").lower()
                            has_image = mime.startswith("image/")
                        if not has_image:
                            # Ignore intermediate processing/wait messages.
                            continue

                        buffer = io.BytesIO()
                        downloaded = await BEEM_CLIENT.download_media(response, file=buffer)
                        if not downloaded or not buffer.getvalue():
                            continue
                        return "image", buffer.getvalue()
            except YouBlockedUserError:
                if blocked_retry:
                    raise
                peer = await BEEM_CLIENT.get_input_entity(BEEM_BOT)
                await BEEM_CLIENT(functions.contacts.UnblockRequest(id=peer))
                continue
        raise asyncio.TimeoutError("No Instagram result returned by @beem")


def _beem_parse_count(value):
    value = value.replace(",", "").replace(" ", "")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([KMBkmb]?)", value)
    if not match:
        raise ValueError("Invalid Instagram statistic")
    number = float(match.group(1))
    suffix = match.group(2).upper()
    multiplier = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[suffix]
    return int(number * multiplier)


def _beem_ocr_region(image, box, psm):
    if pytesseract is None:
        raise RuntimeError(f"pytesseract import fail: {_PYTESSERACT_IMPORT_ERROR}")
    width, height = image.size
    x0, y0, x1, y1 = box
    crop = image.crop((int(x0 * width), int(y0 * height), int(x1 * width), int(y1 * height)))
    crop = crop.resize((max(1, crop.width * 3), max(1, crop.height * 3)), Image.Resampling.LANCZOS)
    crop = ImageOps.grayscale(crop)
    crop = ImageOps.autocontrast(crop)
    crop = ImageOps.invert(crop)
    crop = crop.point(lambda px: 255 if px > 110 else 0)
    try:
        return pytesseract.image_to_string(crop, config=f"--psm {psm}").strip()
    except Exception as exc:
        message = str(exc)
        if "not installed" in message.lower() or "not found" in message.lower() or "no such file" in message.lower():
            raise RuntimeError(f"tesseract binary not found: {message}") from exc
        raise

def _beem_ocr_startup_log():
    if pytesseract is None:
        log.warning("OCR NOT available: pytesseract import fail: %s", _PYTESSERACT_IMPORT_ERROR)
        return
    try:
        if TESSERACT_CMD:
            pytesseract.pytesseract.tesseract_cmd = TESSERACT_CMD
        version = str(pytesseract.get_tesseract_version()).splitlines()[0].strip()
        log.info("OCR ready (tesseract %s)", version)
    except Exception as exc:
        log.warning("OCR NOT available: %s", exc)


def _beem_extract_active(image_bytes, username):
    """OCR the known 1500x500 Beem card layout and return stats + inset PFP PNG."""
    with Image.open(io.BytesIO(image_bytes)) as source:
        image = source.convert("RGB")
    ratio = image.width / max(1, image.height)
    if abs(ratio / 3.0 - 1.0) > 0.10:
        raise ValueError(f"aspect ratio mismatch: unexpected @beem card dimensions {image.width}x{image.height}")

    name = _beem_ocr_region(image, (0.275, 0.19, 0.62, 0.36), 7)
    ocr_username = _beem_ocr_region(image, (0.275, 0.36, 0.55, 0.44), 7)
    bio = _beem_ocr_region(image, (0.275, 0.44, 0.80, 0.64), 6)
    pills = _beem_ocr_region(image, (0.272, 0.66, 0.74, 0.82), 7)

    if BEEM_DEBUG:
        log.info("@beem OCR raw text username=%s | name=%r | username=%r | bio=%r | pills=%r", username, name, ocr_username, bio, pills)

    bio = re.sub(r"^\s*\|", "I", bio).strip()
    bio = re.sub(r"\s+", " ", bio)
    name = re.sub(r"\s+", " ", name).strip()
    ocr_username = re.sub(r"\s+", "", ocr_username).strip()

    # Validate all three labels and preserve their expected order.
    lower_pills = pills.lower()
    labels = ("followers", "following", "posts")
    positions = [lower_pills.find(label) for label in labels]
    if any(pos < 0 for pos in positions) or positions != sorted(positions):
        raise ValueError(f"OCR parse fail: could not reliably read statistic labels: {pills!r}")
    numbers = re.findall(r"(\d[\d.,]*\s?[KMBkmb]?)(?=\s|$)", pills)
    numbers = [re.sub(r"\s+", "", item).rstrip(".,") for item in numbers]
    if len(numbers) < 3:
        raise ValueError(f"OCR parse fail: could not reliably read all statistics: {pills!r}")
    try:
        followers, following, posts = (_beem_parse_count(x) for x in numbers[:3])
    except Exception as exc:
        raise ValueError(f"OCR parse fail: invalid statistic values: {exc}") from exc
    if not name:
        raise ValueError("OCR parse fail: did not detect a profile name")
    if not ocr_username:
        raise ValueError("OCR parse fail: did not detect the profile username")

    # PFP region with a 3% inset to avoid edge artifacts.
    width, height = image.size
    x0, y0, x1, y1 = (0.037, 0.20, 0.238, 0.80)
    left, top = int(x0 * width), int(y0 * height)
    right, bottom = int(x1 * width), int(y1 * height)
    inset_x = max(1, int((right - left) * 0.03))
    inset_y = max(1, int((bottom - top) * 0.03))
    pfp = image.crop((left + inset_x, top + inset_y, right - inset_x, bottom - inset_y))
    pfp_out = io.BytesIO()
    pfp.save(pfp_out, format="PNG", optimize=True)

    # OCR username is deliberately diagnostic only; typed username is canonical.
    if ocr_username and ocr_username.lstrip("@").lower() != username.lower():
        log.info("@beem OCR username differs from request (requested=%s, detected=%s)", username, ocr_username)
    stats = {
        "posts": posts,
        "followers": followers,
        "following": following,
        "full_name": name,
        "bio": bio,
    }
    return stats, pfp_out.getvalue()


def _beem_cache_get(username):
    key = username.lower()
    item = BEEM_IMAGE_CACHE.get(key)
    if not item:
        return None
    expires, payload = item
    if expires <= time.monotonic():
        BEEM_IMAGE_CACHE.pop(key, None)
        return None
    BEEM_IMAGE_CACHE.move_to_end(key)
    return payload


def _beem_cache_put(username, payload):
    if not BEEM_CACHE_SECONDS:
        return
    key = username.lower()
    BEEM_IMAGE_CACHE[key] = (time.monotonic() + BEEM_CACHE_SECONDS, payload)
    BEEM_IMAGE_CACHE.move_to_end(key)
    while len(BEEM_IMAGE_CACHE) > BEEM_MAX_CACHE_ENTRIES:
        BEEM_IMAGE_CACHE.popitem(last=False)


async def _beem_action_loop(bot, chat_id):
    while True:
        try:
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO)
        except Exception:
            pass
        await asyncio.sleep(4)


async def beem_profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return

    # The generic command handler is intentional so /INSTA is accepted too.
    match = re.match(r"^\s*/([A-Za-z]+)(?:@\w+)?(?:\s+(.*))?\s*$", message.text or "", re.S)
    if not match or match.group(1).lower() != "insta":
        return
    if not await require_subscription(update, user.id):
        return

    supplied = (match.group(2) or "").strip()
    if not supplied:
        await message.reply_text("Usage: /insta username")
        return
    username = supplied[1:] if supplied.startswith("@") else supplied
    if not re.fullmatch(r"[A-Za-z0-9._]{1,30}", username):
        await message.reply_text("Invalid username. Use 1–30 letters, numbers, dots or underscores.")
        return
    if BEEM_CLIENT is None or not BEEM_CLIENT.is_connected():
        await message.reply_text("Profile card service is unavailable right now.")
        return

    now = time.monotonic()
    wait_for = BEEM_USER_COOLDOWN - (now - BEEM_USER_LAST_REQUEST.get(user.id, 0.0))
    if wait_for > 0:
        await message.reply_text(f"Please wait {int(wait_for + 0.99)} seconds before requesting another profile card.")
        return
    BEEM_USER_LAST_REQUEST[user.id] = now

    status_message = await message.reply_text(f"🔍 Searching @{username}...")
    action_task = asyncio.create_task(_beem_action_loop(context.bot, message.chat_id))
    try:
        cached = _beem_cache_get(username)
        if cached is None:
            result_type, original_image = await _beem_get_result(username)
            if result_type == "banned":
                card = create_profile_card(username, "banned", {}, None, None)
                if card is None:
                    raise RuntimeError("Could not create the unavailable-profile card")
                cached = {"type": "banned", "photo": card.getvalue(), "fallback": False}
            else:
                try:
                    stats, pfp_bytes = _beem_extract_active(original_image, username)
                except Exception as ocr_error:
                    reason = str(ocr_error) or repr(ocr_error)
                    if "aspect ratio" in reason.lower():
                        reason = f"aspect ratio mismatch: {reason}"
                    elif "ocr parse fail" not in reason.lower() and "pytesseract import fail" not in reason.lower() and "tesseract binary not found" not in reason.lower():
                        reason = f"exception: {reason}"
                    log.warning("@beem OCR fallback for %s: %s", username, reason)
                    cached = {"type": "active", "photo": original_image, "fallback": True}
                else:
                    card = create_profile_card(username, "recovered", stats, None, pfp_bytes, style="lookup")
                    if card is None:
                        raise RuntimeError("Profile card renderer returned no image")
                    cached = {"type": "active", "photo": card.getvalue(), "fallback": False}
            _beem_cache_put(username, cached)

        button = InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "View On Instagram",
                url=f"https://www.instagram.com/{quote(username, safe='')}"
            )
        ]])
        try:
            await status_message.delete()
        except Exception:
            pass

        photo_file = io.BytesIO(cached["photo"])
        try:
            with Image.open(io.BytesIO(cached["photo"])) as sent_image:
                image_ext = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}.get(sent_image.format, "png")
        except Exception:
            image_ext = "png"
        photo_file.name = f"instagram_{username}.{image_ext}"
        if cached["type"] == "banned":
            await context.bot.send_photo(
                chat_id=message.chat_id,
                photo=photo_file,
                caption=f"No instagram account found for '{username}'.",
                reply_markup=button,
            )
        else:
            await context.bot.send_photo(
                chat_id=message.chat_id,
                photo=photo_file,
                reply_markup=button,
            )
    except FloodWaitError:
        error_text = "The profile card service is busy. Please try again later."
        try:
            await status_message.edit_text(error_text)
        except Exception:
            await message.reply_text(error_text)
    except asyncio.TimeoutError:
        error_text = "Sorry, the profile card service did not respond in time. Please try again later."
        try:
            await status_message.edit_text(error_text)
        except Exception:
            await message.reply_text(error_text)
    except Exception:
        log.exception("Instagram profile-card request failed for username=%s", username)
        error_text = "Sorry, the Instagram profile card could not be generated right now. Please try again later."
        try:
            await status_message.edit_text(error_text)
        except Exception:
            await message.reply_text(error_text)
    finally:
        action_task.cancel()
        try:
            await action_task
        except asyncio.CancelledError:
            pass

async def startup_check():
    await asyncio.sleep(3)
    proxy, _ = pick_proxy()
    if proxy is _NO_PROXY:
        return
    status, _stats = await _lookup("instagram", proxy, pick_session(), {})
    if status == "active":
        log.info("Network check: Instagram lookups WORK from this network.")
    else:
        log.warning(
            "Network check: Instagram did not allow a lookup from this network (result: %s). "
            "Set IG_SESSIONIDS or IG_PROXIES in .env and run /debug instagram.", status
        )


async def post_init(app: Application):
    global HTTP_SESSION, BEEM_CLIENT
    _beem_ocr_startup_log()
    if TG_API_ID and TG_API_HASH and TG_SESSION:
        try:
            BEEM_CLIENT = TelegramClient(StringSession(TG_SESSION), int(TG_API_ID), TG_API_HASH)
            await BEEM_CLIENT.connect()
            if not await BEEM_CLIENT.is_user_authorized():
                log.error("Beem profile-card user session is not authorized")
                await BEEM_CLIENT.disconnect()
                BEEM_CLIENT = None
            else:
                log.info("Beem profile-card client connected")
        except Exception:
            log.exception("Could not initialize Beem profile-card client")
            if BEEM_CLIENT is not None:
                try:
                    await BEEM_CLIENT.disconnect()
                except Exception:
                    pass
            BEEM_CLIENT = None
    else:
        log.warning("Beem profile-card commands disabled: TG_API_ID, TG_API_HASH or TG_SESSION is missing")
    timeout = aiohttp.ClientTimeout(total=25)
    connector = aiohttp.TCPConnector(limit=20, ttl_dns_cache=300)
    HTTP_SESSION = aiohttp.ClientSession(timeout=timeout, connector=connector, cookie_jar=aiohttp.DummyCookieJar())
    try:
        await app.bot.set_my_commands([
            BotCommand("start", "Open dashboard"),
            BotCommand("add", "Add an account"),
            BotCommand("remove", "Remove a monitored account"),
            BotCommand("list", "Show monitored accounts"),
            BotCommand("status", "View monitor status"),
            BotCommand("webhook", "Configure Discord webhook"),
            BotCommand("language", "Change bot language"),
            BotCommand("cancel", "Cancel current action"),
            BotCommand("subscriptions", "Admin: manage active subscriptions"),
            BotCommand("globalwebhooks", "Admin: manage all-user webhooks"),
            BotCommand("insta", "Instagram profile card"),
        ])
    except Exception:
        log.exception("Could not register bot commands")
    log.info("Lookup mode: Bright Data dataset %s", BRIGHTDATA_DATASET_ID)
    if not BRIGHTDATA_API_TOKEN:
        log.error("BRIGHTDATA_API_TOKEN is missing; all profile checks will remain UNKNOWN")
    app.create_task(monitoring_loop(app))


async def post_shutdown(app: Application):
    global HTTP_SESSION, BEEM_CLIENT
    if BEEM_CLIENT is not None:
        try:
            await BEEM_CLIENT.disconnect()
        except Exception:
            log.exception("Could not disconnect Beem profile-card client")
        BEEM_CLIENT = None
    await close_browser()
    if HTTP_SESSION:
        await HTTP_SESSION.close()
        HTTP_SESSION = None


def main():
    load_data()
    if not IG_PROXIES:
        log.warning(
            "No IG_PROXIES configured: running on direct IP with conservative polling (%ss).",
            CHECK_INTERVAL,
        )
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("remove", cmd_remove))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("webhook", cmd_webhook))
    app.add_handler(CommandHandler("language", cmd_language))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("stats", admin_stats))
    app.add_handler(CommandHandler("debug", admin_debug))
    app.add_handler(CommandHandler("testalert", admin_testalert))
    app.add_handler(CommandHandler("health", admin_health))
    app.add_handler(CommandHandler("subscriptions", admin_subscriptions))
    app.add_handler(CommandHandler("globalwebhooks", admin_global_webhooks))
    app.add_handler(MessageHandler(filters.COMMAND, beem_profile_command))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.ANIMATION | filters.VIDEO | filters.Document.ALL, custom_media_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    log.info("Instagram Monitor bot starting...")
    # Python 3.14 no longer creates a default event loop automatically.
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
