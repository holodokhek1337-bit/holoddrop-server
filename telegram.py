import os, json, hmac, hashlib, time, urllib.request, urllib.parse

TOKEN = os.environ.get("BOT_TOKEN", "")
# TG_API можно подменить, чтобы прогнать оплату без настоящего Telegram
BASE = os.environ.get("TG_API", "https://api.telegram.org").rstrip("/")
API = lambda: f"{BASE}/bot{TOKEN}"


def call(method: str, body: dict):
    req = urllib.request.Request(
        f"{API()}/{method}",
        data=json.dumps(body).encode(),
        headers={"content-type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        j = json.loads(r.read())
    if not j.get("ok"):
        raise RuntimeError(f"{method}: {j.get('description')}")
    return j["result"]


def check_init_data(init_data: str, max_age_sec: int = 86400):
    """
    Проверка подписи initData. Без неё любой пришлёт чужой telegram_id
    и будет играть с чужого баланса.
    """
    if not init_data:
        return None
    p = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
    got = p.pop("hash", None)
    if not got:
        return None
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(p.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, got):
        return None
    if time.time() - int(p.get("auth_date", 0) or 0) > max_age_sec:
        return None
    try:
        return json.loads(p.get("user", "null"))
    except Exception:
        return None


def create_stars_invoice(title: str, description: str, payload: str, stars: int):
    """Валюта XTR, provider_token для цифровых товаров не нужен."""
    return call("createInvoiceLink", {
        "title": title, "description": description, "payload": payload,
        "currency": "XTR", "prices": [{"label": title, "amount": stars}],
    })


answer_pre_checkout = lambda qid, ok=True, err=None: call(
    "answerPreCheckoutQuery", {"pre_checkout_query_id": qid, "ok": ok, "error_message": err})

refund_stars = lambda uid, charge_id: call(
    "refundStarPayment", {"user_id": uid, "telegram_payment_charge_id": charge_id})

set_webhook = lambda url, secret: call("setWebhook", {
    "url": url, "secret_token": secret, "allowed_updates": ["message", "pre_checkout_query"]})
