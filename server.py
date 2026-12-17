"""
Сервер «Холодного дропа». Только стандартная библиотека Python 3.11+,
ставить через pip нечего.

Мини-приложение в браузере — это картинка. Баланс, подарки и исход каждого
спина считаются здесь. Любая строчка в браузере, которая прибавляет баланс, —
дыра, даже если выглядит как оплата.
"""
import mimetypes
import hmac
import os, json, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import db as D
import telegram as TG
from fair import roll, chance_fraction

PORT = int(os.environ.get("PORT", 8080))
PUBLIC_DIR = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "public"))
SECRET = os.environ.get("WEBHOOK_SECRET", "")
ADMIN = os.environ.get("ADMIN_SECRET", "")
# Render сам подставляет RENDER_EXTERNAL_URL — вписывать адрес руками не нужно
PUBLIC_URL = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
SELL, MAXBET = 0.90, 5
DEFAULT_OFF = "Попробуйте позже."
# адрес панели можно сделать секретным: ADMIN_PAGE=k7x9zq -> /k7x9zq
ADMIN_PAGE = (os.environ.get("ADMIN_PAGE", "admin") or "admin").strip("/")

# ——— курсы и комиссия ———
# GRAM -> доллар -> звёзды. Звезда у Telegram стоит около 1,3 цента,
# но точную цифру ставит владелец: она зависит от пакета и страны.
RATE_DEFAULTS = {"gram_usd": "0.0", "star_usd": "0.013", "fee_stars": "0", "fee_gram": "0",
                 "min_topup": "50"}


def rates():
    r = {k: float(D.get_setting(k, v) or v) for k, v in RATE_DEFAULTS.items()}
    r["gram_stars"] = round(r["gram_usd"] / r["star_usd"], 4) if r["star_usd"] > 0 else 0.0
    return r


def after_fee(amount: float, pct: float) -> int:
    """Сколько звёзд дойдёт до баланса после комиссии. Всегда вниз, в пользу кассы."""
    return max(0, int(amount * (100.0 - max(0.0, min(90.0, pct))) / 100.0))
RATE = {"/api/spin": (20, 60), "/api/sell": (30, 60), "/api/withdraw": (10, 60), "/api/buy": (30, 60),
        "/api/invoice": (10, 60), "/api/seed/rotate": (10, 60),
        "/admin": (10, 300), "*": (120, 60)}
_hits: dict = {}
_hits_lock = threading.Lock()


def as_int(v):
    try:
        return int(v)
    except Exception:
        return None


def too_fast(who: str, path: str) -> bool:
    """Скользящее окно: не даём одному игроку завалить сервер спинами."""
    limit, window = RATE.get(path, RATE["*"])
    now = time.time()
    with _hits_lock:
        q = _hits.setdefault((who, path), [])
        while q and now - q[0] > window:
            q.pop(0)
        if len(q) >= limit:
            return True
        q.append(now)
        if len(_hits) > 20000:                    # чтобы словарь не рос бесконечно
            for k, v in list(_hits.items()):
                if not v or now - v[-1] > 600:
                    _hits.pop(k, None)
    return False

CATALOG = json.load(open("catalog.json", encoding="utf-8"))
BY_NAME = {i["n"]: i for i in CATALOG["items"]}
write_lock = threading.Lock()


def state_of(uid: int):
    u = D.db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    inv = D.db.execute(
        "SELECT id, gift, price FROM inventory WHERE user_id=? AND state='free' ORDER BY id", (uid,)
    ).fetchall()
    return {
        "balance": u["balance"],
        "bank": D.get_bank(),
        "pay_code": u["pay_code"],
        "inventory": [dict(r) for r in inv],
        "fair": {"seed_hash": u["seed_hash"], "next_hash": u["next_hash"],
                 "client_seed": u["client_seed"], "nonce": u["nonce"]},
    }


# ——— спин: весь расчёт здесь, клиент только рисует ———
def do_spin(uid: int, bet_ids: list, target_name: str):
    with write_lock:
        u = D.db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        target = BY_NAME.get(target_name)
        if not target:
            raise ValueError("нет такой цели")

        marks = ",".join("?" * len(bet_ids))
        rows = D.db.execute(
            f"SELECT * FROM inventory WHERE user_id=? AND state='free' AND id IN ({marks})",
            (uid, *bet_ids)).fetchall()
        if len(rows) != len(bet_ids):
            raise ValueError("ставка недоступна")

        bet_value = sum(r["price"] for r in rows)
        f = chance_fraction(bet_value, target["p"])
        if not f:
            raise ValueError("такой шанс недоступен")

        # из банка платится выигрыш: чего в банке нет, того и выиграть нельзя
        bank = D.get_bank()
        if target["p"] > bank:
            raise ValueError("подарок недоступен: не хватает банка")

        nonce = u["nonce"]
        r = roll(u["server_seed"], u["client_seed"], nonce, f["p_num"], f["p_den"])

        D.db.execute("UPDATE users SET nonce = nonce + 1 WHERE id=?", (uid,))
        c = D.db.execute(
            f"UPDATE inventory SET state='spent' WHERE state='free' AND user_id=? AND id IN ({marks})",
            (uid, *bet_ids))
        if c.rowcount != len(bet_ids):            # кто-то успел продать подарок между проверкой и списанием
            D.db.rollback()
            raise ValueError("ставка недоступна")
        D.note(uid, "bet", -bet_value, "gifts:" + ",".join(map(str, bet_ids)))

        # проигрыш оседает в банке, выигрыш из него уходит
        D.set_bank(bank + bet_value - (target["p"] if r["win"] else 0))

        prize_id = None
        if r["win"]:
            cur = D.db.execute(
                "INSERT INTO inventory (user_id,gift,price,state,created_at) VALUES (?,?,?,'free',?)",
                (uid, target["n"], target["p"], D.now()))
            prize_id = cur.lastrowid

        cur = D.db.execute(
            """INSERT INTO rounds (user_id,nonce,seed_hash,client_seed,bet_ids,bet_value,target,
                                   target_price,p_num,p_den,r32,win,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (uid, nonce, u["seed_hash"], u["client_seed"], json.dumps(bet_ids), bet_value,
             target["n"], target["p"], f["p_num"], f["p_den"], r["r32"], int(r["win"]), D.now()))
        D.db.commit()

        return {"round_id": cur.lastrowid, "nonce": nonce, "seed_hash": u["seed_hash"],
                "client_seed": u["client_seed"], "p_num": f["p_num"], "p_den": f["p_den"],
                "chance": f["p"], "r32": r["r32"], "angle": r["angle"], "win": bool(r["win"]),
                "prize": {"id": prize_id, "gift": target["n"], "price": target["p"]} if r["win"] else None}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json; charset=utf-8")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("content-length") or 0)
        if n > 65536:
            return None
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return None

    def _auth(self):
        user = TG.check_init_data(self.headers.get("x-init-data", ""))
        if not user:
            self._send(401, {"error": "bad initData"})
            return None
        return D.get_user(user["id"], user.get("first_name", ""))

    def _admin(self):
        ip = self.client_address[0]
        if too_fast("admin:" + ip, "/admin"):          # 10 попыток за 5 минут с одного адреса
            self._send(429, {"error": "слишком много попыток, подождите"})
            return False
        if not ADMIN or not hmac.compare_digest(self.headers.get("x-admin", ""), ADMIN):
            time.sleep(1)                              # подбор становится бессмысленно медленным
            print("неудачный вход в админку с", ip)
            self._send(403, {"error": "forbidden"})
            return False
        return True

    # ——— GET ———
    def do_GET(self):
        try:
            return self._get()
        except Exception as e:
            try:
                self._send(500, {"error": "внутренняя ошибка"})
            except Exception:
                pass
            print("GET", self.path, repr(e))

    def _get(self):
        p = self.path.split("?")[0]
        if p.startswith("/api/") and not self._guard(p):
            return
        if p == "/health":
            return self._send(200, {"ok": True, "catalog": len(CATALOG["items"])})
        if p == "/api/catalog":
            return self._send(200, {**CATALOG, "bank": D.get_bank()})
        if p == "/api/rates":
            return self._send(200, rates())
        if p == "/api/status":
            return self._send(200, {"maintenance": D.get_setting("maintenance") == "1",
                                    "message": D.get_setting("maintenance_text") or DEFAULT_OFF})
        if p == "/admin/queue":
            if not self._admin():
                return
            w = D.db.execute("""SELECT i.id,i.user_id,u.name,u.pay_code,i.gift,i.price,i.created_at
                                FROM inventory i JOIN users u ON u.id=i.user_id
                                WHERE i.state='withdrawing' ORDER BY i.id""").fetchall()
            t = D.db.execute("""SELECT kind, COUNT(*) n, SUM(stars) sum FROM ledger
                                WHERE created_at > ? GROUP BY kind""", (D.now() - 86400000,)).fetchall()
            return self._send(200, {"bank": D.get_bank(), "withdrawals": [dict(r) for r in w],
                                    "today": [dict(r) for r in t]})
        if p.startswith("/api/round/"):
            u = self._auth()
            if not u:
                return
            r = D.db.execute("SELECT * FROM rounds WHERE id=? AND user_id=?",
                             (p.rsplit("/", 1)[-1], u["id"])).fetchone()
            if not r:
                return self._send(404, {"error": "нет раунда"})
            s = D.db.execute("SELECT server_seed FROM seeds WHERE seed_hash=? AND user_id=?",
                             (r["seed_hash"], u["id"])).fetchone()
            out = dict(r)
            # секрет только после смены сида, иначе игрок предскажет следующий раунд
            out["server_seed"] = s["server_seed"] if s else None
            out["how"] = ("Проверьте: SHA256(server_seed) == seed_hash, далее "
                          "HMAC_SHA256(server_seed, client_seed + ':' + nonce), первые 4 байта как uint32 = r32, "
                          "win = min(r32, 2^32-r32) * p_den * 2 < p_num * 2^32") if s else \
                         "Секрет раскроется после смены сида: POST /api/seed/rotate"
            return self._send(200, out)
        return self._static(p)

    # ——— отдача самого мини-приложения из папки public ———
    def _static(self, p):
        if p in ("", "/"):
            p = "/index.html"
        if p.strip("/") in (ADMIN_PAGE, ADMIN_PAGE + ".html"):
            p = "/_admin.html"
        elif "_admin" in p:
            return self._send(404, {"error": "not found"})
        rel = os.path.normpath(p).lstrip("/\\")
        f = os.path.realpath(os.path.join(PUBLIC_DIR, rel))
        if not f.startswith(PUBLIC_DIR + os.sep) or not os.path.isfile(f):
            return self._send(404, {"error": "not found"})
        ctype = mimetypes.guess_type(f)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        body = open(f, "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # страницу не кэшируем, иначе игроки застрянут на старой версии
        self.send_header("Cache-Control",
                         "no-cache" if f.endswith(".html") else "public, max-age=604800")
        self.end_headers()
        self.wfile.write(body)

    # ——— POST ———
    def _guard(self, p):
        who = self.headers.get("x-init-data", "")[:120] or self.client_address[0]
        if too_fast(who, p):
            self._send(429, {"error": "слишком часто, подождите"})
            return False
        return True

    def do_POST(self):
        try:
            return self._post()
        except Exception as e:
            try:
                self._send(500, {"error": "внутренняя ошибка"})
            except Exception:
                pass
            print("POST", self.path, repr(e))

    def _post(self):
        p = self.path.split("?")[0]
        if p != "/api/webhook" and not self._guard(p):
            return
        body = self._body()
        if body is None:
            return self._send(400, {"error": "bad json"})

        if p == "/api/webhook":
            if not SECRET or not hmac.compare_digest(
                    self.headers.get("x-telegram-bot-api-secret-token", ""), SECRET):
                return self._send(401, {"error": "forbidden"})
            self._send(200, {"ok": True})            # отвечаем сразу, обрабатываем после
            return self._update(body)

        if p.startswith("/admin/"):
            if not self._admin():
                return
            if p == "/admin/credit":
                code = str(body.get("code", "")).strip().upper()
                r = rates()
                if body.get("gram") not in (None, ""):
                    try:
                        gram = float(body["gram"])
                    except Exception:
                        return self._send(400, {"error": "bad amount"})
                    if r["gram_stars"] <= 0:
                        return self._send(409, {"error": "сначала задайте курс GRAM в долларах"})
                    stars = after_fee(gram * r["gram_stars"], r["fee_gram"])
                else:
                    try:
                        stars = int(body.get("stars"))
                    except Exception:
                        return self._send(400, {"error": "bad amount"})
                ref = str(body.get("ref", ""))[:120]
                u = D.db.execute("SELECT id,name,balance FROM users WHERE pay_code=? OR id=?",
                                 (code, code if code.isdigit() else -1)).fetchone()
                if not u:
                    return self._send(404, {"error": "игрок не найден"})
                if ref and D.db.execute("SELECT 1 FROM ledger WHERE kind='manual' AND ref=?", (ref,)).fetchone():
                    return self._send(409, {"error": "этот перевод уже зачислен"})
                with write_lock:
                    D.credit(u["id"], stars, "manual", ref or None)
                    D.db.commit()
                after = D.db.execute("SELECT balance FROM users WHERE id=?", (u["id"],)).fetchone()["balance"]
                return self._send(200, {"user": u["id"], "name": u["name"], "was": u["balance"], "now": after})
            if p == "/admin/rates":
                for k in RATE_DEFAULTS:
                    if body.get(k) is not None:
                        try:
                            v = float(body[k])
                        except Exception:
                            return self._send(400, {"error": f"не число: {k}"})
                        if k == "min_topup" and not 1 <= v <= 100000:
                            return self._send(400, {"error": "порог: от 1 до 100000"})
                        if v < 0 or (k.startswith("fee") and v > 90):
                            return self._send(400, {"error": f"недопустимое значение: {k}"})
                        D.set_setting(k, repr(v))
                return self._send(200, rates())
            if p == "/admin/bank":
                cur = D.get_bank()
                if body.get("set") is not None:
                    v = as_int(body.get("set"))
                    if v is None or v < 0:
                        return self._send(400, {"error": "нужно целое число от нуля"})
                    D.set_bank(v)
                elif body.get("add") is not None:
                    v = as_int(body.get("add"))
                    if v is None:
                        return self._send(400, {"error": "нужно целое число"})
                    D.set_bank(max(0, cur + v))
                return self._send(200, {"bank": D.get_bank(), "was": cur})
            if p == "/admin/maintenance":
                on = bool(body.get("on"))
                D.set_setting("maintenance", "1" if on else "0")
                if body.get("message") is not None:
                    D.set_setting("maintenance_text", str(body.get("message"))[:300])
                return self._send(200, {"maintenance": on,
                                        "message": D.get_setting("maintenance_text") or DEFAULT_OFF})
            if p == "/admin/sent":
                with write_lock:
                    c = D.db.execute("UPDATE inventory SET state='withdrawn' WHERE id=? AND state='withdrawing'",
                                     (as_int(body.get("id")) or 0,))
                    D.db.commit()
                return self._send(200 if c.rowcount else 404,
                                  {"ok": True} if c.rowcount else {"error": "заявки нет"})
            return self._send(404, {"error": "not found"})

        if D.get_setting("maintenance") == "1":
            return self._send(503, {"maintenance": True,
                                    "error": D.get_setting("maintenance_text") or DEFAULT_OFF})

        u = self._auth()
        if not u:
            return

        if p == "/api/session":
            return self._send(200, {"user": {"id": u["id"], "name": u["name"]}, **state_of(u["id"])})

        if p == "/api/invoice":
            try:
                stars = int(body.get("stars"))
            except Exception:
                return self._send(400, {"error": "bad amount"})
            low = int(rates()["min_topup"])
            if stars < low:
                return self._send(400, {"error": f"пополнение от {low} звёзд"})
            if stars > 100000:
                return self._send(400, {"error": "слишком большая сумма"})
            try:
                link = TG.create_stars_invoice(f"{stars} звёзд", "Пополнение баланса в «Холодном дропе»",
                                               f"topup:{u['id']}:{D.now()}", stars)
                return self._send(200, {"link": link})
            except Exception as e:
                return self._send(502, {"error": str(e)})

        if p == "/api/seed":
            seed = str(body.get("client_seed", ""))[:64]
            if not seed:
                return self._send(400, {"error": "empty"})
            if u["nonce"] != 0:
                return self._send(409, {"error": "сид меняется только до первого спина"})
            with write_lock:
                D.db.execute("UPDATE users SET client_seed=? WHERE id=?", (seed, u["id"]))
                D.db.commit()
            return self._send(200, state_of(u["id"]))

        if p == "/api/seed/rotate":
            return self._send(200, {**D.rotate_seed(u["id"]), **state_of(u["id"])})

        if p == "/api/spin":
            ids = [int(x) for x in body.get("bet", []) if isinstance(x, int)]
            if not ids or len(ids) > MAXBET:
                return self._send(400, {"error": f"ставка от 1 до {MAXBET} подарков"})
            if len(set(ids)) != len(ids):
                return self._send(400, {"error": "повтор подарка в ставке"})
            try:
                out = do_spin(u["id"], ids, str(body.get("target", "")))
            except ValueError as e:
                return self._send(409, {"error": str(e)})
            return self._send(200, {**out, **state_of(u["id"])})

        if p == "/api/buy":
            want = body.get("gifts")
            if not isinstance(want, list) or not 1 <= len(want) <= 50:
                return self._send(400, {"error": "от 1 до 50 подарков за раз"})
            items = [BY_NAME.get(str(n)) for n in want]
            if any(i is None for i in items):
                return self._send(400, {"error": "нет такого подарка"})
            # цену берём из своего каталога, а не из того, что прислал браузер
            total = sum(i["p"] for i in items)
            with write_lock:
                bal = D.db.execute("SELECT balance FROM users WHERE id=?", (u["id"],)).fetchone()["balance"]
                if bal < total:
                    return self._send(409, {"error": "не хватает звёзд", "need": total, "have": bal})
                c = D.db.execute("UPDATE users SET balance = balance - ? WHERE id=? AND balance >= ?",
                                 (total, u["id"], total))
                if c.rowcount != 1:
                    D.db.rollback()
                    return self._send(409, {"error": "не хватает звёзд"})
                for i in items:
                    D.db.execute(
                        "INSERT INTO inventory (user_id,gift,price,state,created_at) VALUES (?,?,?,'free',?)",
                        (u["id"], i["n"], i["p"], D.now()))
                D.note(u["id"], "buy", -total, ",".join(i["n"] for i in items)[:200])
                D.db.commit()
            return self._send(200, {"spent": total, **state_of(u["id"])})

        if p == "/api/sell":
            gid = as_int(body.get("id"))
            if gid is None:
                return self._send(400, {"error": "bad id"})
            with write_lock:
                # и выборка, и захват состояния — под замком, иначе два
                # одновременных запроса продадут один подарок дважды
                row = D.db.execute("SELECT * FROM inventory WHERE id=? AND user_id=? AND state='free'",
                                   (gid, u["id"])).fetchone()
                if not row:
                    return self._send(409, {"error": "подарок недоступен"})
                got = round(row["price"] * SELL)
                c = D.db.execute("UPDATE inventory SET state='spent' WHERE id=? AND state='free'", (gid,))
                if c.rowcount != 1:
                    D.db.rollback()
                    return self._send(409, {"error": "подарок недоступен"})
                D.credit(u["id"], got, "sell", f"inv:{gid}")
                # подарок вернулся заведению целиком, звёзд отдали 90% — разница в банк
                D.set_bank(D.get_bank() + row["price"] - got)
                D.db.commit()
            return self._send(200, {"got": got, **state_of(u["id"])})

        if p == "/api/withdraw":
            gid = as_int(body.get("id"))
            if gid is None:
                return self._send(400, {"error": "bad id"})
            with write_lock:
                c = D.db.execute(
                    "UPDATE inventory SET state='withdrawing' WHERE id=? AND user_id=? AND state='free'",
                    (gid, u["id"]))
                if c.rowcount != 1:
                    D.db.rollback()
                    return self._send(409, {"error": "подарок недоступен"})
                D.db.commit()
            return self._send(200, {"queued": True, **state_of(u["id"])})

        self._send(404, {"error": "not found"})

    # ——— разбор обновления от Telegram ———
    def _update(self, u: dict):
        try:
            if "pre_checkout_query" in u:
                # ответить надо в течение 10 секунд, иначе платёж отменится
                return TG.answer_pre_checkout(u["pre_checkout_query"]["id"], True)
            sp = (u.get("message") or {}).get("successful_payment")
            if sp:
                frm = u["message"]["from"]
                with write_lock:
                    cur = D.db.execute(
                        "INSERT OR IGNORE INTO payments (charge_id,user_id,stars,payload,created_at) VALUES (?,?,?,?,?)",
                        (sp["telegram_payment_charge_id"], frm["id"], sp["total_amount"],
                         sp.get("invoice_payload"), D.now()))
                    if cur.rowcount == 0:
                        return                        # повтор того же платежа
                    D.get_user(frm["id"], frm.get("first_name", ""))
                    got = after_fee(sp["total_amount"], rates()["fee_stars"])
                    D.credit(frm["id"], got, "topup", sp["telegram_payment_charge_id"])
                    D.db.commit()
        except Exception as e:
            print("webhook:", e)


if __name__ == "__main__":
    print(f"сервер слушает :{PORT}")
    if PUBLIC_URL and SECRET and os.environ.get("BOT_TOKEN"):
        try:
            TG.set_webhook(f"{PUBLIC_URL}/api/webhook", SECRET)
            print("вебхук установлен:", f"{PUBLIC_URL}/api/webhook")
        except Exception as e:
            print("вебхук не установился:", e)
    else:
        print("вебхук не ставлю: заполни BOT_TOKEN, PUBLIC_URL и WEBHOOK_SECRET")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
