"""
Приём GRAM (бывший Toncoin) на кошелёк проекта.

Работает так: раз в несколько секунд спрашиваем у блокчейна, какие переводы
пришли на наш адрес. В комментарии перевода лежит код игрока — по нему и
зачисляем. Хэш перевода запоминаем, поэтому второй раз тот же платёж не пройдёт.

Начислять по ответу кошелька нельзя: кошелёк подделывается, блокчейн нет.
"""
import os, json, time, threading, urllib.request, urllib.parse

import db as D

API = os.environ.get("TON_API", "https://tonapi.io/v2").rstrip("/")
KEY = os.environ.get("TON_API_KEY", "")
ADDR = os.environ.get("WALLET_ADDRESS", "").strip()
POLL = max(5, int(os.environ.get("WALLET_POLL", "15") or 15))
MIN_GRAM = float(os.environ.get("WALLET_MIN", "0.05") or 0.05)
NANO = 10 ** 9


def _account_hex(addr: str) -> str:
    """UQ…/EQ… и 0:abc… приводим к одному виду, чтобы сравнивать адреса."""
    a = (addr or "").strip()
    if ":" in a:
        return a.split(":", 1)[1].lower().rjust(64, "0")
    import base64
    raw = base64.urlsafe_b64decode(a + "=" * (-len(a) % 4))
    return raw[2:34].hex()


OUR = _account_hex(ADDR) if ADDR else ""


def _get(path: str):
    headers = {"accept": "application/json"}
    if KEY:
        headers["Authorization"] = "Bearer " + KEY
    req = urllib.request.Request(API + path, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def fetch_events(limit: int = 50):
    return _get(f"/accounts/{urllib.parse.quote(ADDR)}/events?limit={int(limit)}").get("events", [])


def gram_to_stars(gram: float) -> int:
    """Курс через доллар, затем комиссия. Всегда вниз, в пользу кассы."""
    try:
        gram_usd = float(D.get_setting("gram_usd", "0") or 0)
        star_usd = float(D.get_setting("star_usd", "0.013") or 0.013)
        fee = float(D.get_setting("fee_gram", "0") or 0)
    except Exception:
        return 0
    if gram_usd <= 0 or star_usd <= 0:
        return 0
    stars = gram * gram_usd / star_usd
    return max(0, int(stars * (100.0 - max(0.0, min(90.0, fee))) / 100.0))


def incoming(events: list):
    """Из ответа блокчейна достаём только пришедшие нам переводы монеты."""
    out = []
    for ev in events or []:
        for a in ev.get("actions") or []:
            if a.get("type") != "TonTransfer" or a.get("status") != "ok":
                continue
            t = a.get("TonTransfer") or {}
            rec = ((t.get("recipient") or {}).get("address") or "")
            if not rec or _account_hex(rec) != OUR:
                continue
            nano = int(t.get("amount") or 0)
            if nano <= 0:
                continue
            out.append({
                "id": str(ev.get("event_id") or ""),
                "gram": nano / NANO,
                "comment": (t.get("comment") or "").strip(),
                "from": ((t.get("sender") or {}).get("address") or ""),
                "at": int(ev.get("timestamp") or 0),
            })
    return out


def apply(items: list):
    """Зачисление. Возвращает, сколько платежей легло и сколько не опознано."""
    done = unknown = 0
    for it in items:
        ref = "ton:" + it["id"]
        with D._lock:
            if D.db.execute("SELECT 1 FROM payments WHERE charge_id=?", (ref,)).fetchone():
                continue
            code = it["comment"].strip().upper()
            u = D.db.execute("SELECT id FROM users WHERE pay_code=?", (code,)).fetchone() if code else None
            stars = gram_to_stars(it["gram"]) if u else 0
            if it["gram"] < MIN_GRAM:
                u, stars = None, 0
            # запись ставим в любом случае — иначе будем разбирать один платёж вечно
            D.db.execute(
                "INSERT INTO payments (charge_id,user_id,stars,payload,created_at) VALUES (?,?,?,?,?)",
                (ref, u["id"] if u else 0, stars, json.dumps(it, ensure_ascii=False), D.now()))
            if u and stars > 0:
                D.credit(u["id"], stars, "gram", ref)
                done += 1
            else:
                unknown += 1
            D.db.commit()
    return done, unknown


def once():
    items = incoming(fetch_events())
    return apply(items)


def loop():
    print(f"кошелёк: слежу за {ADDR}, опрос раз в {POLL} с")
    while True:
        try:
            done, unknown = once()
            if done or unknown:
                print(f"кошелёк: зачислено {done}, без кода {unknown}")
        except Exception as e:
            print("кошелёк:", repr(e))
        time.sleep(POLL)


def start():
    if not ADDR:
        print("кошелёк не слушаю: не задан WALLET_ADDRESS")
        return
    threading.Thread(target=loop, daemon=True).start()
