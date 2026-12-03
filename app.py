import os
import json
import logging
import time

import requests
from flask import Flask, request, jsonify

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("smart-dragon-webhook")

# رمز التحقق - نختاره احنا ونفس الرمز لازم ينحط بصفحة Webhooks بإعدادات Meta
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "smart_dragon_verify_2026")

# بيانات واتساب بزنس (Cloud API) - رح نضيفها كـ Environment Variables على Render
WHATSAPP_TOKEN = os.environ.get("WHATSAPP_TOKEN", "")
WHATSAPP_PHONE_NUMBER_ID = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "")
# رقم موح الشخصي يلي بده يستقبل الإشعارات عليه (مش نفس رقم الـ API)
MOH_NOTIFY_NUMBER = os.environ.get("MOH_NOTIFY_NUMBER", "")

WHATSAPP_API_VERSION = "v21.0"

# ملف بسيط نخزن فيه آخر بوست ما زلنا منستنى سعره/فرعه
STATE_FILE = os.path.join(os.path.dirname(__file__), "state.json")


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            logger.exception("Failed to read state file")
    return {"pending": None, "history": []}


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception:
        logger.exception("Failed to write state file")


def send_whatsapp_message(to_number, text):
    """بيبعت رسالة واتساب نصية من رقم المحل (عبر Cloud API) لرقم موح الشخصي."""
    if not WHATSAPP_TOKEN or not WHATSAPP_PHONE_NUMBER_ID:
        logger.warning("WhatsApp credentials missing - cannot send message.")
        return False

    url = f"https://graph.facebook.com/{WHATSAPP_API_VERSION}/{WHATSAPP_PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": to_number,
        "type": "text",
        "text": {"body": text},
    }

    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=15)
        logger.info("WhatsApp send status=%s body=%s", resp.status_code, resp.text)
        return resp.status_code == 200
    except Exception:
        logger.exception("Failed to send WhatsApp message")
        return False


@app.route("/", methods=["GET"])
def health_check():
    """صفحة بسيطة للتأكد إن السيرفر شغال."""
    return jsonify({"status": "ok", "service": "smart-dragon-webhook"})


@app.route("/webhook", methods=["GET"])
def verify_webhook():
    """
    ميتا بتستدعي هالراوت أول مرة للتحقق إن السيرفر حقيقي.
    بيرسل: hub.mode, hub.verify_token, hub.challenge
    ولازم نرجع hub.challenge إذا كان الرمز مطابق.
    """
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")

    if mode == "subscribe" and token == VERIFY_TOKEN:
        logger.info("Webhook verified successfully.")
        return challenge, 200
    else:
        logger.warning("Webhook verification failed. token=%s", token)
        return "Verification failed", 403


def handle_facebook_event(entry):
    """بوست/فيديو جديد نزل ع صفحة فيسبوك."""
    page_id = entry.get("id")
    for change in entry.get("changes", []):
        if change.get("field") != "feed":
            continue
        value = change.get("value", {})
        verb = value.get("verb")
        item = value.get("item")

        # بس البوستات الجديدة يلي فعلاً منشورة (مش حذف أو تعديل)
        if verb != "add":
            continue
        if item not in ("status", "photo", "video", "share"):
            continue

        post_id = value.get("post_id")
        if not post_id:
            continue

        link = f"https://www.facebook.com/{post_id}"
        logger.info("New Facebook post detected: %s", post_id)
        notify_new_post(platform="facebook", post_id=post_id, link=link, page_id=page_id)


def notify_new_post(platform, post_id, link, page_id=None):
    """بتسجل البوست كـ pending وبتبعت رسالة واتساب لموح تسأله عن السعر والفرع."""
    state = load_state()

    pending = state.get("pending") or {}
    posts = pending.get("posts", {})
    posts[platform] = {"post_id": post_id, "link": link, "page_id": page_id}

    state["pending"] = {
        "posts": posts,
        "created_at": pending.get("created_at", time.time()),
    }
    save_state(state)

    text = (
        "🐉 فيديو جديد نزل!\n"
        f"{link}\n\n"
        "ابعتلي السعر والفرع (مثال: 25 دينار - فرع الحرية)\n"
        "أو لو بينزل بالفرعين، اكتب السعر وبس."
    )

    if MOH_NOTIFY_NUMBER:
        send_whatsapp_message(MOH_NOTIFY_NUMBER, text)
    else:
        logger.warning("MOH_NOTIFY_NUMBER not set - notification not sent.")


def handle_whatsapp_event(entry):
    """رد موح جاي من واتساب - نحاول نربطه بالبوست المعلّق."""
    for change in entry.get("changes", []):
        value = change.get("value", {})
        messages = value.get("messages", [])
        for msg in messages:
            if msg.get("type") != "text":
                continue
            from_number = msg.get("from")
            text = msg.get("text", {}).get("body", "")
            logger.info("WhatsApp reply from %s: %s", from_number, text)
            handle_moh_reply(text)


def handle_moh_reply(text):
    state = load_state()
    pending = state.get("pending")
    if not pending:
        logger.info("Got a WhatsApp reply but there is no pending post.")
        return

    record = {
        "posts": pending.get("posts", {}),
        "reply_text": text,
        "resolved_at": time.time(),
    }
    state.setdefault("history", []).append(record)
    state["pending"] = None
    save_state(state)
    logger.info("Matched reply to pending post(s): %s", record)

    # TODO: الخطوة الجاية - استدعاء ManyChat API وتعبنة الحقول المخصصة
    # لكل بوست (فيسبوك/انستجرام) بالسعر والفرع يلي وصلونا بـ text.


@app.route("/webhook", methods=["POST"])
def receive_webhook():
    data = request.get_json(silent=True) or {}
    object_type = data.get("object")
    logger.info("Webhook event received (object=%s): %s", object_type, data)

    for entry in data.get("entry", []):
        if object_type == "page":
            handle_facebook_event(entry)
        elif object_type == "whatsapp_business_account":
            handle_whatsapp_event(entry)
        elif object_type == "instagram":
            # لسا ما في حدث مباشر لاكتشاف بوست انستجرام جديد (بس تعليقات حاليًا)
            logger.info("Instagram event (not a new-post trigger yet): %s", entry)

    return jsonify({"status": "received"}), 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
