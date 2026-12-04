import os
import json
import logging
import threading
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

# --- فحص دوري (Polling) لمنشورات صفحة فيسبوك ---
# بديل عن الـ Webhook لحقل "feed" يلي مش متوفر حاليًا بالتطبيق.
# لازم نحصل على Page Access Token دائم + رقم تعريف الصفحة.
FB_PAGE_ACCESS_TOKEN = os.environ.get("FB_PAGE_ACCESS_TOKEN", "")
FB_PAGE_ID = os.environ.get("FB_PAGE_ID", "")
FB_POLL_INTERVAL_SECONDS = int(os.environ.get("FB_POLL_INTERVAL_SECONDS", "180"))
# فحص دوري للتعليقات (أسرع من فحص البوستات) - بديل عن الـ webhook المباشر
# للتعليقات يلي فيسبوك مش بيبعته فعليًا لصفحتنا.
FB_COMMENT_POLL_INTERVAL_SECONDS = int(os.environ.get("FB_COMMENT_POLL_INTERVAL_SECONDS", "30"))
GRAPH_API_VERSION = "v21.0"

# ملف بسيط نخزن فيه آخر بوست ما زلنا منستنى سعره/فرعه
STATE_FILE = os.path.join(os.path.dirname(__file__), "state.json")


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            logger.exception("Failed to read state file")
    return {"pending": None, "history": [], "seen_fb_post_ids": [], "fb_poll_initialized": False}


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


def find_reply_for_post(platform, post_id):
    """بيدور على آخر سعر/فرع موح بعته لنفس البوست/الفيديو بالضبط (الأحدث أولاً)."""
    state = load_state()
    history = state.get("history", [])
    platform = (platform or "").strip().lower()
    post_id = str(post_id or "").strip()
    if not post_id:
        return None

    for record in reversed(history):
        posts = record.get("posts", {})
        if platform:
            entry = posts.get(platform)
            if entry and str(entry.get("post_id")) == post_id:
                return record.get("reply_text", "")
        else:
            for entry in posts.values():
                if str(entry.get("post_id")) == post_id:
                    return record.get("reply_text", "")
    return None


def already_replied_to_comment(comment_id):
    state = load_state()
    return str(comment_id) in state.get("replied_comment_ids", [])


def mark_comment_replied(comment_id):
    state = load_state()
    ids = state.get("replied_comment_ids", [])
    ids.append(str(comment_id))
    state["replied_comment_ids"] = ids[-500:]
    save_state(state)


def reply_to_comment_publicly(comment_id, message):
    """بيرد رد عام (بدون سعر) تحت تعليق الزبون - فيسبوك."""
    if not FB_PAGE_ACCESS_TOKEN:
        logger.warning("FB_PAGE_ACCESS_TOKEN missing - cannot post public reply.")
        return False
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{comment_id}/comments"
    try:
        resp = requests.post(
            url,
            data={"message": message, "access_token": FB_PAGE_ACCESS_TOKEN},
            timeout=15,
        )
        logger.info("Public comment reply status=%s body=%s", resp.status_code, resp.text)
        return resp.status_code == 200
    except Exception:
        logger.exception("Failed to post public comment reply")
        return False


def send_private_reply_to_comment(comment_id, message):
    """بيبعت رسالة خاصة (Private Reply) لصاحب التعليق فيها السعر والفرع - فيسبوك.
    بتحتاج صلاحية pages_messaging. لحد ما توافق مراجعة فيسبوك، بتشتغل بس
    مع المستخدمين يلي إلهم دور بالتطبيق (مسؤول/مختبر)."""
    if not FB_PAGE_ACCESS_TOKEN:
        logger.warning("FB_PAGE_ACCESS_TOKEN missing - cannot send private reply.")
        return False
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/me/messages"
    payload = {
        "recipient": {"comment_id": comment_id},
        "message": {"text": message},
    }
    try:
        resp = requests.post(
            url,
            params={"access_token": FB_PAGE_ACCESS_TOKEN},
            json=payload,
            timeout=15,
        )
        logger.info("Private reply status=%s body=%s", resp.status_code, resp.text)
        return resp.status_code == 200
    except Exception:
        logger.exception("Failed to send private reply")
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


def process_facebook_comment(comment_id, post_id, commenter_id, page_id=None):
    """المنطق المشترك لأي تعليق فيسبوك (جاي من webhook أو من الفحص الدوري):
    رد عام (بدون سعر) + رسالة خاصة فيها السعر والفرع، لو عنا سعر مسجل لهالبوست.
    بترجع True لو فعلاً رد، وFalse لو تجاهله (مكرر/بدون سعر/من الصفحة نفسها)."""
    if not comment_id or not post_id:
        return False

    # ما منرد على تعليقاتنا احنا (الصفحة نفسها) عشان ما نعمل حلقة لا متناهية
    if commenter_id and page_id and str(commenter_id) == str(page_id):
        return False

    if already_replied_to_comment(comment_id):
        return False

    reply_text = find_reply_for_post("facebook", post_id)
    if not reply_text:
        logger.info("No saved price/branch yet for post %s - skipping auto-reply.", post_id)
        return False

    public_message = "شكراً لتعليقك 🐉 بعتنالك التفاصيل عالخاص 📩"
    private_message = (
        "أهلاً فيك 🐉 شكراً لاهتمامك بالفيديو!\n\n"
        f"{reply_text}\n\n"
        "لأي استفسار تواصل معنا واتساب 📲 0775106277"
    )

    reply_to_comment_publicly(comment_id, public_message)
    send_private_reply_to_comment(comment_id, private_message)
    mark_comment_replied(comment_id)
    return True


def handle_facebook_comment(value, page_id):
    """تعليق جديد وصل عن طريق webhook مباشر (لو اشتغل عند فيسبوك)."""
    comment_id = value.get("comment_id")
    post_id = value.get("post_id")
    commenter_id = (value.get("from") or {}).get("id")
    process_facebook_comment(comment_id, post_id, commenter_id, page_id)


def handle_facebook_event(entry):
    """بوست/فيديو جديد، أو تعليق جديد، ع صفحة فيسبوك."""
    page_id = entry.get("id")
    for change in entry.get("changes", []):
        if change.get("field") != "feed":
            continue
        value = change.get("value", {})
        verb = value.get("verb")
        item = value.get("item")

        # تعليق جديد على بوست - رد تلقائي (عام + خاص لو متوفر سعر)
        if item == "comment" and verb == "add":
            handle_facebook_comment(value, page_id)
            continue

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


def poll_facebook_posts_once():
    """بتسأل فيسبوك: في بوست جديد على الصفحة؟ (بديل الـ Webhook)."""
    if not FB_PAGE_ACCESS_TOKEN or not FB_PAGE_ID:
        return

    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{FB_PAGE_ID}/posts"
    params = {
        "fields": "id,created_time,permalink_url",
        "limit": 10,
        "access_token": FB_PAGE_ACCESS_TOKEN,
    }

    try:
        resp = requests.get(url, params=params, timeout=15)
        if resp.status_code != 200:
            logger.warning("FB polling failed status=%s body=%s", resp.status_code, resp.text)
            return
        posts = resp.json().get("data", [])
    except Exception:
        logger.exception("Failed to poll Facebook posts")
        return

    if not posts:
        return

    state = load_state()
    seen_ids = set(state.get("seen_fb_post_ids", []))

    # أول مرة منشغّل فيها الفحص الدوري: نسجل البوستات الموجودة حاليًا كـ "معروفة"
    # بدون ما نبعت إشعار عنها (مش جديدة، كانت موجودة من قبل).
    if not state.get("fb_poll_initialized"):
        for p in posts:
            seen_ids.add(p["id"])
        state["seen_fb_post_ids"] = list(seen_ids)[-200:]
        state["fb_poll_initialized"] = True
        save_state(state)
        logger.info("FB polling initialized with %d existing posts.", len(posts))
        return

    # البوستات الجديدة يلي لسا ما شفناها - الأقدم أولاً عشان الترتيب يصير صحيح
    new_posts = [p for p in posts if p["id"] not in seen_ids]
    new_posts.reverse()

    for p in new_posts:
        post_id = p["id"]
        link = p.get("permalink_url") or f"https://www.facebook.com/{post_id}"
        logger.info("New Facebook post detected via polling: %s", post_id)
        notify_new_post(platform="facebook", post_id=post_id, link=link, page_id=FB_PAGE_ID)
        seen_ids.add(post_id)

    if new_posts:
        state = load_state()
        current_seen = set(state.get("seen_fb_post_ids", []))
        current_seen.update(seen_ids)
        state["seen_fb_post_ids"] = list(current_seen)[-200:]
        save_state(state)


def start_facebook_polling_thread():
    if not FB_PAGE_ACCESS_TOKEN or not FB_PAGE_ID:
        logger.warning("FB_PAGE_ACCESS_TOKEN / FB_PAGE_ID not set - polling disabled.")
        return

    def _loop():
        logger.info("Facebook polling thread started (every %ss).", FB_POLL_INTERVAL_SECONDS)
        while True:
            try:
                poll_facebook_posts_once()
            except Exception:
                logger.exception("Unexpected error in Facebook polling loop")
            time.sleep(FB_POLL_INTERVAL_SECONDS)

    t = threading.Thread(target=_loop, daemon=True)
    t.start()


def get_facebook_post_ids_to_watch():
    """بوستات فيسبوك يلي عندها سعر/فرع مسجل (آخر 20) - هذول يلي بنفحص تعليقاتهم."""
    state = load_state()
    history = state.get("history", [])
    post_ids = []
    for record in reversed(history):
        entry = record.get("posts", {}).get("facebook")
        if entry and entry.get("post_id"):
            pid = str(entry["post_id"])
            if pid not in post_ids:
                post_ids.append(pid)
        if len(post_ids) >= 20:
            break
    return post_ids


def poll_facebook_comments_once():
    """بديل عن الـ webhook المباشر للتعليقات (يلي فيسبوك مش بيبعته فعليًا لصفحتنا):
    بتفحص تعليقات آخر الفيديوهات يلي عندها سعر مسجل، وبترد تلقائيًا على الجديد منها."""
    if not FB_PAGE_ACCESS_TOKEN:
        return

    post_ids = get_facebook_post_ids_to_watch()
    if not post_ids:
        return

    state = load_state()
    initialized_posts = set(state.get("fb_comment_poll_initialized_posts", []))
    replied_ids = set(state.get("replied_comment_ids", []))
    state_changed = False

    for post_id in post_ids:
        url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{post_id}/comments"
        params = {
            "fields": "id,from",
            "order": "reverse_chronological",
            "limit": 50,
            "access_token": FB_PAGE_ACCESS_TOKEN,
        }
        try:
            resp = requests.get(url, params=params, timeout=15)
            if resp.status_code != 200:
                logger.warning(
                    "FB comments polling failed post=%s status=%s body=%s",
                    post_id, resp.status_code, resp.text,
                )
                continue
            comments = resp.json().get("data", [])
        except Exception:
            logger.exception("Failed to poll Facebook comments for post %s", post_id)
            continue

        if post_id not in initialized_posts:
            # أول فحص لهالبوست: منسجل التعليقات الموجودة حاليًا كـ "متجاوَب عليها"
            # بدون رد فعلي، عشان ما نرد على تعليقات قديمة من قبل ما نفعّل الميزة.
            for c in comments:
                replied_ids.add(str(c["id"]))
            initialized_posts.add(post_id)
            state_changed = True
            logger.info("Comment polling initialized for post %s (%d existing comments).", post_id, len(comments))
            continue

        for c in comments:
            comment_id = str(c.get("id"))
            if comment_id in replied_ids:
                continue
            commenter_id = (c.get("from") or {}).get("id")
            did_reply = process_facebook_comment(comment_id, post_id, commenter_id, FB_PAGE_ID)
            replied_ids.add(comment_id)
            state_changed = True
            if did_reply:
                logger.info("Auto-replied to comment %s on post %s via polling.", comment_id, post_id)

    if state_changed:
        state = load_state()
        state["fb_comment_poll_initialized_posts"] = list(initialized_posts)[-200:]
        state["replied_comment_ids"] = list(replied_ids)[-500:]
        save_state(state)


def start_facebook_comment_polling_thread():
    if not FB_PAGE_ACCESS_TOKEN:
        logger.warning("FB_PAGE_ACCESS_TOKEN not set - comment polling disabled.")
        return

    def _loop():
        logger.info("Facebook comment polling thread started (every %ss).", FB_COMMENT_POLL_INTERVAL_SECONDS)
        while True:
            try:
                poll_facebook_comments_once()
            except Exception:
                logger.exception("Unexpected error in Facebook comment polling loop")
            time.sleep(FB_COMMENT_POLL_INTERVAL_SECONDS)

    t = threading.Thread(target=_loop, daemon=True)
    t.start()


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

    # ملاحظة: ما عاد نحتاج نستدعي ManyChat API من هون.
    # هلأ سيرفرنا هو يلي برد تلقائياً على تعليقات فيسبوك مباشرة
    # (شوف handle_facebook_comment فوق) أول ما حدا يعلّق على نفس الفيديو.
    # راوت /manychat/lookup لسا موجود تحت كخيار احتياطي.


@app.route("/manychat/lookup", methods=["GET", "POST"])
def manychat_lookup():
    """
    ManyChat (خطوة External Request) بتنادي هالراوت وبتبعت رقم البوست/الفيديو
    يلي الزبون علّق عليه (post_id لفيسبوك أو media_id لانستجرام).
    احنا برجعله آخر سعر/فرع موح بعتهم لنفس الفيديو بالضبط (من يلي اتسجل
    سابقًا عبر رد الواتساب).

    الرد:
      {"found": true, "reply_text": "25 دينار - فرع الحرية"}
      أو
      {"found": false}   -> لو ما لقينا هالفيديو بالذات (مثلاً لسا ما انضاف
                             اكتشاف بوستات انستجرام، أو موح لسا ما رد عليه).
    """
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
    else:
        data = request.args

    platform = (data.get("platform") or "").strip().lower()
    post_id = str(data.get("post_id") or data.get("media_id") or "").strip()

    if not post_id:
        return jsonify({"found": False, "error": "missing post_id"}), 200

    reply_text = find_reply_for_post(platform, post_id)
    if reply_text is None:
        logger.info("ManyChat lookup miss: platform=%s post_id=%s", platform, post_id)
        return jsonify({"found": False}), 200

    logger.info(
        "ManyChat lookup hit: platform=%s post_id=%s -> %s",
        platform, post_id, reply_text,
    )
    return jsonify({"found": True, "reply_text": reply_text}), 200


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


# بنشغّل الفحص الدوري لمنشورات فيسبوك + تعليقاتها عند إقلاع السيرفر (مع gunicorn بردو، مش بس python app.py)
start_facebook_polling_thread()
start_facebook_comment_polling_thread()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
