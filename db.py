import os, sqlite3, secrets, hashlib, time, threading

DB_FILE = os.environ.get("DB_FILE", "data.sqlite")
_lock = threading.RLock()        # рекурсивный: rotate_seed внутри себя зовёт get_user
db = sqlite3.connect(DB_FILE, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode = WAL")

db.executescript("""
CREATE TABLE IF NOT EXISTS settings (
  k TEXT PRIMARY KEY,
  v TEXT
);
CREATE TABLE IF NOT EXISTS users (
  id            INTEGER PRIMARY KEY,          -- telegram_id
  name          TEXT,
  balance       INTEGER NOT NULL DEFAULT 0,   -- звёзды, только целые
  server_seed   TEXT NOT NULL,                -- секрет раунда
  seed_hash     TEXT NOT NULL,                -- SHA256(server_seed), публикуется заранее
  next_seed     TEXT NOT NULL,
  next_hash     TEXT NOT NULL,
  client_seed   TEXT NOT NULL,
  pay_code      TEXT UNIQUE,                  -- код в комментарии к переводу GRAM
  nonce         INTEGER NOT NULL DEFAULT 0,
  created_at    INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS inventory (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id  INTEGER NOT NULL,
  gift     TEXT NOT NULL,
  price    INTEGER NOT NULL,
  state    TEXT NOT NULL DEFAULT 'free',      -- free | spent | withdrawing | withdrawn
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS inv_user ON inventory(user_id, state);
CREATE TABLE IF NOT EXISTS payments (
  charge_id TEXT PRIMARY KEY,                 -- telegram_payment_charge_id, защита от повтора
  user_id   INTEGER NOT NULL, stars INTEGER NOT NULL,
  payload   TEXT, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS seeds (
  seed_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
  server_seed TEXT NOT NULL, revealed_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rounds (
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, nonce INTEGER NOT NULL,
  seed_hash TEXT NOT NULL, client_seed TEXT NOT NULL, bet_ids TEXT NOT NULL,
  bet_value INTEGER NOT NULL, target TEXT NOT NULL, target_price INTEGER NOT NULL,
  p_num INTEGER NOT NULL, p_den INTEGER NOT NULL, r32 INTEGER NOT NULL,
  win INTEGER NOT NULL, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, kind TEXT NOT NULL,
  stars INTEGER NOT NULL, ref TEXT, created_at INTEGER NOT NULL
);
""")
db.commit()

now = lambda: int(time.time() * 1000)
sha = lambda s: hashlib.sha256(s.encode()).hexdigest()
new_seed = lambda: secrets.token_hex(32)
ABC = "ACEFHKMNPRTUVWXY349"            # без похожих друг на друга знаков


def get_user(uid: int, name: str = ""):
    with _lock:
        u = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if u:
            return u
        s1, s2 = new_seed(), new_seed()
        while True:
            code = "ХД-" + "".join(secrets.choice(ABC) for _ in range(5))
            if not db.execute("SELECT 1 FROM users WHERE pay_code=?", (code,)).fetchone():
                break
        db.execute(
            """INSERT INTO users (id,name,balance,server_seed,seed_hash,next_seed,next_hash,
                                  client_seed,pay_code,nonce,created_at)
               VALUES (?,?,0,?,?,?,?,?,?,0,?)""",
            (uid, name or "", s1, sha(s1), s2, sha(s2), secrets.token_hex(8), code, now()))
        db.commit()
        return db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def credit(uid: int, stars: int, kind: str, ref=None):
    db.execute("UPDATE users SET balance = balance + ? WHERE id=?", (stars, uid))
    note(uid, kind, stars, ref)


def note(uid: int, kind: str, stars: int, ref=None):
    """Запись в журнал без движения баланса — для ставок подарками."""
    db.execute("INSERT INTO ledger (user_id,kind,stars,ref,created_at) VALUES (?,?,?,?,?)",
               (uid, kind, stars, ref, now()))


def rotate_seed(uid: int):
    """Раскрываем старый секрет и публикуем следующий. Только так игрок может всё проверить."""
    with _lock:
        u = get_user(uid)
        db.execute("INSERT OR IGNORE INTO seeds (seed_hash,user_id,server_seed,revealed_at) VALUES (?,?,?,?)",
                   (u["seed_hash"], uid, u["server_seed"], now()))
        s3 = new_seed()
        db.execute("""UPDATE users SET server_seed=next_seed, seed_hash=next_hash,
                      next_seed=?, next_hash=?, nonce=0 WHERE id=?""", (s3, sha(s3), uid))
        db.commit()
        return {"revealed_server_seed": u["server_seed"]}


# ——— настройки: выключатель бота и прочее ———
def get_setting(k: str, default=""):
    r = db.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return r["v"] if r else default


def set_setting(k: str, v: str):
    with _lock:
        db.execute("INSERT INTO settings (k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))
        db.commit()


# ——— банк: сколько звёзд у заведения, из него платятся выигрыши ———
def get_bank() -> int:
    try:
        return int(get_setting("bank", "0") or 0)
    except Exception:
        return 0


def set_bank(v: int):
    set_setting("bank", str(int(v)))
