"""
agency_core.py — бизнес-логика доработки V5 (без aiogram, чтобы её можно было тестировать отдельно):
единый баланс в центах, транзакции, реферальные ссылки и статусы, наставники, статистика с ручными
корректировками, заявки на вывод TRC20, очередь публикации заявок, настройки, журнал действий админов.

Деньги: ТОЛЬКО целые центы (int). float не используется нигде.
Все изменения баланса идут через _apply_tx_con() внутри одной транзакции SQLite (BEGIN IMMEDIATE)
и защищены UNIQUE(tx_uid) — повторная обработка того же события не создаёт вторую запись.
"""
import hashlib
import html
import logging
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

try:                      # .env должен быть прочитан до чтения MODEL_BONUS_USD и др.
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

log = logging.getLogger("agency")

MSK = timezone(timedelta(hours=3))


# ======================= КОНФИГУРАЦИЯ =======================
def _db_path() -> str:
    return os.getenv("DB_PATH", "vuitton.db")


def usd_to_cents(text) -> int:
    d = Decimal(str(text).strip().replace(",", "."))
    return int((d * 100).to_integral_value())


def _env_cents(name: str, default: str) -> int:
    try:
        return usd_to_cents(os.getenv(name, default) or default)
    except (InvalidOperation, ValueError):
        return usd_to_cents(default)


MODEL_BONUS_CENTS = _env_cents("MODEL_BONUS_USD", "6")
REFERRAL_BONUS_CENTS = _env_cents("REFERRAL_BONUS_USD", "10")           # за приглашённого скаута
OPERATOR_BONUS_CENTS = _env_cents("REFERRAL_OPERATOR_BONUS_USD", "50")   # за приглашённого оператора
MIN_WITHDRAW_CENTS = _env_cents("MIN_WITHDRAW_USD", "0.01")
MAX_AMOUNT_CENTS = 10_000_000 * 100          # потолок одной операции, защита от опечаток


def fmt_usd(cents: int, sign: bool = False) -> str:
    cents = int(cents)
    neg = cents < 0
    body = f"{abs(cents) // 100}.{abs(cents) % 100:02d}"
    if sign:
        return ("-" if neg else "+") + body
    return ("-" if neg else "") + body


def usd_short(cents: int) -> str:
    """10 USD / 6 USD / 2.50 USD — для причин транзакций."""
    return f"{cents // 100}" if cents % 100 == 0 else f"{cents / 100:.2f}"


_AMOUNT_RE = re.compile(r"^\d{1,9}(?:[.,]\d{1,2})?$")


def parse_usd(text: str) -> Optional[int]:
    """'12', '12.5', '12,50' → центы. Иначе None. Ноль и отрицательные не принимаются."""
    t = (text or "").strip().replace(" ", "")
    t = t.replace("USD", "").replace("$", "").strip()
    if not _AMOUNT_RE.match(t):
        return None
    try:
        c = usd_to_cents(t)
    except (InvalidOperation, ValueError):
        return None
    return c if 0 < c <= MAX_AMOUNT_CENTS else None


def esc(v) -> str:
    return html.escape(str(v if v is not None else ""))


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def msk_now() -> datetime:
    return datetime.now(MSK)


def fmt_dt(iso) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone(MSK).strftime("%d.%m.%Y %H:%M")
    except Exception:
        return iso or "—"


def fmt_date(iso) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone(MSK).strftime("%d.%m.%Y")
    except Exception:
        return iso or "—"


# ======================= БАЗА =======================
@contextmanager
def db():
    """Явная транзакция: BEGIN IMMEDIATE → COMMIT/ROLLBACK. Блокирует других писателей до конца операции."""
    con = sqlite3.connect(_db_path(), timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            yield con
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
    finally:
        con.close()


@contextmanager
def ro():
    con = sqlite3.connect(_db_path(), timeout=15)
    con.row_factory = sqlite3.Row
    try:
        yield con
    finally:
        con.close()


def _add_cols(con, table: str, cols):
    have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
    for col, ddl in cols:
        if col not in have:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def init_agency_db():
    """Безопасные миграции: только CREATE IF NOT EXISTS и ALTER ... ADD COLUMN. Старые данные не трогаются.
    Вызывать после init_db() и init_team_db()."""
    con = sqlite3.connect(_db_path(), timeout=15)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, role TEXT DEFAULT 'user',
            model_interest INTEGER DEFAULT 0, is_blocked INTEGER DEFAULT 0,
            created_at TEXT NOT NULL, last_seen TEXT NOT NULL)""")
        had_src = "reg_source" in {r["name"] for r in con.execute("PRAGMA table_info(users)")}
        _add_cols(con, "users", [("reg_source", "TEXT"), ("referrer_id", "INTEGER")])
        if not had_src:   # источник у уже существовавших пользователей неизвестен — не выдаём его за «direct»
            con.execute("UPDATE users SET reg_source='legacy' WHERE reg_source IS NULL")
        con.execute("""CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_by INTEGER, updated_at TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS wallets (
            user_id INTEGER PRIMARY KEY, balance_cents INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS wallet_tx (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tx_uid TEXT NOT NULL UNIQUE,
            user_id INTEGER NOT NULL,
            amount_cents INTEGER NOT NULL,
            kind TEXT NOT NULL,
            reason TEXT NOT NULL,
            balance_after_cents INTEGER NOT NULL,
            ref_type TEXT, ref_id INTEGER,
            created_by INTEGER,
            created_at TEXT NOT NULL,
            notified INTEGER NOT NULL DEFAULT 0,
            notify_error TEXT)""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_wtx_user ON wallet_tx(user_id, id)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_wtx_kind ON wallet_tx(kind, created_at)")
        con.execute("""CREATE TABLE IF NOT EXISTS referral_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL, owner_rank TEXT,
            target_kind TEXT NOT NULL, code TEXT NOT NULL UNIQUE, active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL, UNIQUE(owner_id, target_kind))""")
        con.execute("""CREATE TABLE IF NOT EXISTS referrals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            invitee_id INTEGER NOT NULL UNIQUE,
            inviter_id INTEGER NOT NULL,
            inviter_rank TEXT,
            link_id INTEGER,
            target_kind TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'clicked',
            clicked_at TEXT NOT NULL,
            registered_at TEXT,
            approved_at TEXT,
            started_at TEXT, started_by INTEGER,
            rewarded_at TEXT, reward_tx_uid TEXT,
            inviter_notified INTEGER NOT NULL DEFAULT 0)""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_ref_inviter ON referrals(inviter_id)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_ref_status ON referrals(status)")
        con.execute("""CREATE TABLE IF NOT EXISTS mentors (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL UNIQUE,
            display_name TEXT, bio TEXT, active INTEGER NOT NULL DEFAULT 1,
            added_by INTEGER, created_at TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS user_mentor (
            user_id INTEGER PRIMARY KEY, mentor_id INTEGER NOT NULL,
            assigned_by INTEGER, assigned_at TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS stat_overrides (
            metric TEXT PRIMARY KEY, value INTEGER NOT NULL, set_by INTEGER, set_at TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS withdrawals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            op_token TEXT UNIQUE,
            user_id INTEGER NOT NULL, amount_cents INTEGER NOT NULL,
            address TEXT NOT NULL, network TEXT NOT NULL DEFAULT 'TRC20',
            status TEXT NOT NULL DEFAULT 'pending',
            txid TEXT, reject_reason TEXT,
            created_at TEXT NOT NULL,
            reviewed_by INTEGER, reviewed_at TEXT,
            paid_by INTEGER, paid_at TEXT)""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_wd_status ON withdrawals(status, id)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_wd_user ON withdrawals(user_id)")
        # --- дополнение: снимок данных скаута в заявке (история переживает удаление/архивацию профиля) ---
        wcols = {r[1] for r in con.execute("PRAGMA table_info(withdrawals)")}
        for col in ("username_snap", "first_name_snap"):
            if col not in wcols:
                con.execute(f"ALTER TABLE withdrawals ADD COLUMN {col} TEXT")
        con.execute("""UPDATE withdrawals SET
            username_snap=COALESCE(username_snap,(SELECT username FROM users u WHERE u.user_id=withdrawals.user_id)),
            first_name_snap=COALESCE(first_name_snap,(SELECT first_name FROM users u WHERE u.user_id=withdrawals.user_id))
            WHERE username_snap IS NULL OR first_name_snap IS NULL""")
        con.execute("""CREATE TABLE IF NOT EXISTS withdrawal_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, withdrawal_id INTEGER NOT NULL,
            old_status TEXT, new_status TEXT NOT NULL, reason TEXT, admin_id INTEGER, created_at TEXT NOT NULL)""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_wdlog ON withdrawal_log(withdrawal_id, id)")
        con.execute("""CREATE TABLE IF NOT EXISTS fin_adjust (
            user_id INTEGER NOT NULL, scope TEXT NOT NULL, period TEXT NOT NULL,
            mode TEXT NOT NULL, value_cents INTEGER NOT NULL, reason TEXT NOT NULL,
            set_by INTEGER, set_at TEXT NOT NULL, PRIMARY KEY(user_id, scope, period))""")
        con.execute("""CREATE TABLE IF NOT EXISTS fin_adjust_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, scope TEXT NOT NULL, period TEXT NOT NULL,
            action TEXT NOT NULL, value_cents INTEGER, old_final_cents INTEGER, new_final_cents INTEGER,
            reason TEXT NOT NULL, admin_id INTEGER, created_at TEXT NOT NULL)""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_fadjlog ON fin_adjust_log(user_id, id)")
        con.execute("""CREATE TABLE IF NOT EXISTS app_publications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL, source_id INTEGER NOT NULL,
            user_id INTEGER, kind TEXT, text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0, error TEXT, message_id INTEGER,
            approved_by INTEGER, created_at TEXT NOT NULL, sent_at TEXT,
            UNIQUE(source, source_id))""")
        con.execute("""CREATE TABLE IF NOT EXISTS admin_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER NOT NULL, action TEXT NOT NULL,
            target TEXT, details TEXT, created_at TEXT NOT NULL)""")
        # после перезапуска ничего не «отправляется» — зависшие записи можно повторить из админки
        con.execute("UPDATE app_publications SET status='failed', error=COALESCE(error,'прервано перезапуском') "
                    "WHERE status='sending'")
        con.commit()
    finally:
        con.close()


# ======================= НАСТРОЙКИ / ЖУРНАЛ =======================
def get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    with ro() as con:
        r = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def set_setting(key: str, value: str, by: Optional[int] = None):
    with db() as con:
        con.execute("""INSERT INTO settings(key,value,updated_by,updated_at) VALUES(?,?,?,?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_by=excluded.updated_by,
                       updated_at=excluded.updated_at""", (key, value, by, utcnow()))


def del_setting(key: str):
    with db() as con:
        con.execute("DELETE FROM settings WHERE key=?", (key,))


def audit(admin_id: int, action: str, target: str = "", details: str = ""):
    try:
        with db() as con:
            con.execute("INSERT INTO admin_audit(admin_id,action,target,details,created_at) VALUES(?,?,?,?,?)",
                        (admin_id, action, str(target)[:200], str(details)[:1000], utcnow()))
    except sqlite3.Error:
        log.exception("audit failed: %s", action)


DEFAULT_TRAINING_URL = "https://t.me/+Sx4nV-giY9wyN2Vi"     # ссылка из ТЗ; меняется в админке


def training_url() -> str:
    """Пусто, если админ явно очистил ссылку (кнопка скрыта); иначе настройка → TRAINING_URL → ссылка из ТЗ."""
    v = get_setting("training_url")
    return (v if v is not None else (os.getenv("TRAINING_URL") or DEFAULT_TRAINING_URL)).strip()


def training_button_text() -> str:
    return get_setting("training_btn", "📚 Обучение") or "📚 Обучение"


def welcome_template() -> Optional[str]:
    v = get_setting("welcome_text")
    return v if v and v.strip() else None


def render_welcome(template: str, name: str) -> str:
    """Подставляет только {name}; остальные фигурные скобки остаются как есть (без str.format)."""
    return template.replace("{name}", esc(name or "друг"))


def applications_group_id() -> Optional[int]:
    raw = get_setting("applications_group_id")
    if raw is None:
        raw = os.getenv("APPLICATIONS_GROUP_ID", "")
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return v or None


def parse_group_id(text: str):
    """(ok, value_or_error). Пригласительную ссылку НЕ принимаем: это не chat_id."""
    t = (text or "").strip()
    if "t.me" in t or t.startswith("http") or "+" in t:
        return False, ("Это пригласительная ссылка, а не ID чата. Нужен числовой chat_id вида "
                       "<code>-1001234567890</code>. Добавьте бота в группу и узнайте ID (например, через @getidsbot "
                       "или из лога бота).")
    if not re.fullmatch(r"-?\d{5,20}", t):
        return False, "Нужно целое число, например <code>-1001234567890</code>."
    v = int(t)
    if v == 0:
        return False, "ID не может быть нулём."
    return True, v


# ======================= ПОЛЬЗОВАТЕЛИ =======================
def get_user(uid):
    with ro() as con:
        return con.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()


def find_user(query: str):
    q = (query or "").strip()
    if not q:
        return None
    if q.lstrip("-").isdigit():
        return get_user(int(q))
    q = q.lstrip("@").lower()
    with ro() as con:
        return con.execute("SELECT * FROM users WHERE lower(username)=?", (q,)).fetchone()


def set_reg_source(uid: int, source: str):
    """Источник регистрации фиксируется один раз (первый известный). Не перезаписывается."""
    with db() as con:
        con.execute("UPDATE users SET reg_source=? WHERE user_id=? AND (reg_source IS NULL OR reg_source='')",
                    (source, uid))


def display_name(u) -> str:
    if u is None:
        return "—"
    return f"@{u['username']}" if u["username"] else (u["first_name"] or str(u["user_id"]))


# ======================= БАЛАНС =======================
KIND_TITLES = {
    "model_bonus": "Награда за модель",
    "referral_bonus": "Реферальный бонус",
    "manual_credit": "Ручное начисление",
    "manual_debit": "Ручное списание",
    "bonus": "Бонус",
    "withdraw_reserve": "Резерв на вывод",
    "withdraw_refund": "Возврат резерва",
}
CREDIT_KINDS = ("model_bonus", "referral_bonus", "manual_credit", "bonus")   # считаются «заработком»
# Резерв при создании заявки на вывод пользователь уже видит в подтверждении — отдельное уведомление не шлём.
SILENT_KINDS = ("withdraw_reserve",)


def _ensure_wallet(con, uid: int):
    con.execute("INSERT OR IGNORE INTO wallets(user_id,balance_cents,updated_at) VALUES(?,0,?)", (uid, utcnow()))


def _apply_tx_con(con, uid: int, amount: int, kind: str, reason: str, tx_uid: str,
                  created_by=None, ref_type=None, ref_id=None) -> dict:
    """Ядро. Вызывать ТОЛЬКО внутри открытой BEGIN IMMEDIATE транзакции."""
    if not isinstance(amount, int) or isinstance(amount, bool) or amount == 0:
        return {"ok": False, "error": "bad_amount"}
    if abs(amount) > MAX_AMOUNT_CENTS:
        return {"ok": False, "error": "too_big"}
    ex = con.execute("SELECT * FROM wallet_tx WHERE tx_uid=?", (tx_uid,)).fetchone()
    if ex:   # идемпотентность: то же событие уже проведено
        return {"ok": True, "duplicate": True, "tx_id": ex["id"], "user_id": ex["user_id"],
                "amount": ex["amount_cents"], "balance": ex["balance_after_cents"], "kind": ex["kind"],
                "reason": ex["reason"]}
    if not con.execute("SELECT 1 FROM users WHERE user_id=?", (uid,)).fetchone():
        return {"ok": False, "error": "no_user"}
    _ensure_wallet(con, uid)
    bal = con.execute("SELECT balance_cents FROM wallets WHERE user_id=?", (uid,)).fetchone()["balance_cents"]
    new = bal + amount
    if new < 0:
        return {"ok": False, "error": "insufficient", "balance": bal}
    now = utcnow()
    con.execute("UPDATE wallets SET balance_cents=?, updated_at=? WHERE user_id=?", (new, now, uid))
    cur = con.execute("""INSERT INTO wallet_tx(tx_uid,user_id,amount_cents,kind,reason,balance_after_cents,
                         ref_type,ref_id,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                      (tx_uid, uid, amount, kind, reason, new, ref_type, ref_id, created_by, now))
    return {"ok": True, "duplicate": False, "tx_id": cur.lastrowid, "user_id": uid, "amount": amount,
            "balance": new, "kind": kind, "reason": reason}


def apply_tx(uid: int, amount: int, kind: str, reason: str, tx_uid: str, **kw) -> dict:
    with db() as con:
        return _apply_tx_con(con, uid, amount, kind, reason, tx_uid, **kw)


def get_balance(uid: int) -> int:
    with ro() as con:
        r = con.execute("SELECT balance_cents FROM wallets WHERE user_id=?", (uid,)).fetchone()
    return r["balance_cents"] if r else 0


def reconcile(uid: int) -> bool:
    """Баланс в кошельке == сумма всех транзакций. Для проверок и тестов."""
    with ro() as con:
        s = con.execute("SELECT COALESCE(SUM(amount_cents),0) s FROM wallet_tx WHERE user_id=?", (uid,)).fetchone()["s"]
    return s == get_balance(uid)


def credit_model_bonus(user_id: int, alert_id: int, admin_id: int) -> dict:
    """+6 USD за новую модель. Событие уникально по id оповещения → повтор не начислит второй раз."""
    return apply_tx(user_id, MODEL_BONUS_CENTS, "model_bonus",
                    f"Вознаграждение за новую модель — {usd_short(MODEL_BONUS_CENTS)} USD",
                    tx_uid=f"model:{alert_id}", created_by=admin_id, ref_type="model_alert", ref_id=alert_id)


def new_op_token() -> str:
    return secrets.token_hex(8)


def manual_adjust(admin_id: int, user_id: int, amount_cents: int, reason: str, op_token: str) -> dict:
    """amount_cents > 0 — начисление, < 0 — списание. op_token создаётся при открытии экрана подтверждения,
    поэтому повторное нажатие «Подтвердить» не создаст вторую операцию."""
    reason = (reason or "").strip()
    if not reason:
        return {"ok": False, "error": "no_reason"}
    kind = "manual_credit" if amount_cents > 0 else "manual_debit"
    res = apply_tx(user_id, amount_cents, kind, reason[:300], tx_uid=f"manual:{op_token}", created_by=admin_id)
    if res.get("ok") and not res.get("duplicate"):
        audit(admin_id, kind, user_id, f"{fmt_usd(amount_cents, True)} USD · {reason[:200]}")
    return res


def tx_history(uid: int, limit: int = 10, offset: int = 0):
    with ro() as con:
        rows = con.execute("SELECT * FROM wallet_tx WHERE user_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
                           (uid, limit, offset)).fetchall()
        total = con.execute("SELECT COUNT(*) n FROM wallet_tx WHERE user_id=?", (uid,)).fetchone()["n"]
    return rows, total


def tx_line(t, with_admin: bool = False) -> str:
    title = KIND_TITLES.get(t["kind"], t["kind"])
    s = (f"{fmt_dt(t['created_at'])} · <b>{fmt_usd(t['amount_cents'], True)} USD</b> · {esc(title)}\n"
         f"   {esc(t['reason'])} · баланс: {fmt_usd(t['balance_after_cents'])} USD")
    if with_admin and t["created_by"]:
        s += f" · админ <code>{t['created_by']}</code>"
    return s


def balance_notice_text(amount: int, reason: str, balance: int) -> str:
    if amount > 0:
        return (f"💰 <b>Ваш баланс пополнен!</b>\n\nНа ваш баланс зачислено: <b>{fmt_usd(amount, True)} USD</b>.\n\n"
                f"Причина: {esc(reason)}.\n\nТекущий баланс: <b>{fmt_usd(balance)} USD</b>.")
    return (f"💸 <b>Изменение баланса</b>\n\nС вашего баланса списано: <b>{fmt_usd(amount, True)} USD</b>.\n\n"
            f"Причина: {esc(reason)}.\n\nТекущий баланс: <b>{fmt_usd(balance)} USD</b>.")


def claim_notify(tx_id: int) -> bool:
    """True — уведомление по этой транзакции ещё не отправлялось, и мы его «забрали» (at-most-once)."""
    with db() as con:
        return con.execute("UPDATE wallet_tx SET notified=1 WHERE id=? AND notified=0", (tx_id,)).rowcount == 1


def mark_notify_failed(tx_id: int, err: str):
    with db() as con:
        con.execute("UPDATE wallet_tx SET notified=-1, notify_error=? WHERE id=?", (str(err)[:300], tx_id))


def get_tx(tx_id: int):
    with ro() as con:
        return con.execute("SELECT * FROM wallet_tx WHERE id=?", (tx_id,)).fetchone()


class _Rollback(Exception):
    """Внутренний сигнал: откатить открытую транзакцию и вернуть res вызывающему."""
    def __init__(self, res):
        self.res = res


# ======================= TRC20 =======================
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _b58decode(s: str) -> Optional[bytes]:
    n = 0
    for ch in s:
        i = _B58.find(ch)
        if i < 0:
            return None
        n = n * 58 + i
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(s) - len(s.lstrip("1"))
    return b"\x00" * pad + raw


def validate_trc20(addr: str) -> bool:
    """Формат TRON-адреса: Base58Check, 25 байт = 0x41 + 20 байт + 4 байта контрольной суммы (двойной SHA-256).
    Проверяет ТОЛЬКО формат; существование кошелька это не доказывает."""
    a = (addr or "").strip()
    if len(a) != 34 or not a.startswith("T"):
        return False
    raw = _b58decode(a)
    if raw is None or len(raw) != 25 or raw[0] != 0x41:
        return False
    return hashlib.sha256(hashlib.sha256(raw[:21]).digest()).digest()[:4] == raw[21:]


_TXID_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def valid_txid(t: str) -> bool:
    return bool(_TXID_RE.match((t or "").strip()))


# ======================= ВЫВОД СРЕДСТВ =======================
WD_STATUS = {"pending": "⏳ ожидает", "approved": "✅ одобрена (ждёт отметки о выплате)",
             "paid": "💸 выполнена", "rejected": "❌ отклонена"}


def create_withdrawal(user_id: int, amount_cents: int, address: str, op_token: str) -> dict:
    try:
        return _create_withdrawal(user_id, amount_cents, address, op_token)
    except _Rollback as r:
        return r.res


def _create_withdrawal(user_id: int, amount_cents: int, address: str, op_token: str) -> dict:
    """Создаёт заявку и в ТОЙ ЖЕ транзакции резервирует сумму (списывает с доступного баланса).
    Повтор с тем же op_token возвращает уже созданную заявку (duplicate=True) и ничего не списывает."""
    address = (address or "").strip()
    if amount_cents < MIN_WITHDRAW_CENTS:
        return {"ok": False, "error": "too_small"}
    if not validate_trc20(address):
        return {"ok": False, "error": "bad_address"}
    with db() as con:
        ex = con.execute("SELECT * FROM withdrawals WHERE op_token=?", (op_token,)).fetchone()
        if ex:
            return {"ok": True, "duplicate": True, "id": ex["id"], "amount": ex["amount_cents"],
                    "balance": con.execute("SELECT COALESCE((SELECT balance_cents FROM wallets WHERE user_id=?),0) b",
                                           (user_id,)).fetchone()["b"]}
        if not con.execute("SELECT 1 FROM users WHERE user_id=?", (user_id,)).fetchone():
            return {"ok": False, "error": "no_user"}
        su = con.execute("SELECT username, first_name FROM users WHERE user_id=?", (user_id,)).fetchone()
        wid = con.execute("""INSERT INTO withdrawals(op_token,user_id,amount_cents,address,network,status,created_at,
                                                     username_snap,first_name_snap)
                             VALUES(?,?,?,?,?,?,?,?,?)""",
                          (op_token, user_id, amount_cents, address, "TRC20", "pending", utcnow(),
                           su["username"], su["first_name"])).lastrowid
        res = _apply_tx_con(con, user_id, -amount_cents, "withdraw_reserve",
                            f"Заявка на вывод #{wid} (резерв)", tx_uid=f"wd:{wid}:reserve",
                            ref_type="withdrawal", ref_id=wid)
        if not res["ok"]:
            raise _Rollback(res)          # откатываем и саму заявку
        return {"ok": True, "duplicate": False, "id": wid, "amount": amount_cents,
                "balance": res["balance"], "tx_id": res["tx_id"]}


def get_withdrawal(wid: int):
    with ro() as con:
        return con.execute("""SELECT w.*, COALESCE(u.username, w.username_snap) AS username,
                              COALESCE(u.first_name, w.first_name_snap) AS first_name FROM withdrawals w
                              LEFT JOIN users u ON u.user_id=w.user_id WHERE w.id=?""", (wid,)).fetchone()


def list_withdrawals(status: Optional[str] = None, limit: int = 20, user_id: Optional[int] = None):
    q, p = ("SELECT w.*, COALESCE(u.username, w.username_snap) AS username, COALESCE(u.first_name, w.first_name_snap) AS first_name "
            "FROM withdrawals w LEFT JOIN users u ON u.user_id=w.user_id WHERE 1=1"), []
    if status:
        q += " AND w.status=?"
        p.append(status)
    if user_id:
        q += " AND w.user_id=?"
        p.append(user_id)
    q += " ORDER BY w.id DESC LIMIT ?"
    p.append(limit)
    with ro() as con:
        return con.execute(q, p).fetchall()


def count_withdrawals(status: str) -> int:
    with ro() as con:
        return con.execute("SELECT COUNT(*) n FROM withdrawals WHERE status=?", (status,)).fetchone()["n"]


def approve_withdrawal(wid: int, admin_id: int, txid: str) -> dict:
    if not valid_txid(txid):
        return {"ok": False, "error": "bad_txid"}
    with db() as con:
        n = con.execute("""UPDATE withdrawals SET status='approved', txid=?, reviewed_by=?, reviewed_at=?
                           WHERE id=? AND status='pending'""", (txid.strip().lower(), admin_id, utcnow(), wid)).rowcount
    if not n:
        return {"ok": False, "error": "wrong_status"}
    _wd_log(wid, "pending", "approved", "одобрена (TXID указан)", admin_id)
    audit(admin_id, "withdraw_approve", wid, f"txid={txid.strip()}")
    return {"ok": True}


def reject_withdrawal(wid: int, admin_id: int, reason: str) -> dict:
    """Отклонение — только из «ожидает». Резерв возвращается на баланс той же транзакцией, один раз."""
    reason = (reason or "").strip()[:300]
    if not reason:
        return {"ok": False, "error": "no_reason"}
    with db() as con:
        w = con.execute("SELECT * FROM withdrawals WHERE id=?", (wid,)).fetchone()
        if not w:
            return {"ok": False, "error": "not_found"}
        n = con.execute("""UPDATE withdrawals SET status='rejected', reject_reason=?, reviewed_by=?, reviewed_at=?
                           WHERE id=? AND status='pending'""", (reason, admin_id, utcnow(), wid)).rowcount
        if not n:
            return {"ok": False, "error": "wrong_status"}
        res = _apply_tx_con(con, w["user_id"], w["amount_cents"], "withdraw_refund",
                            f"Возврат: заявка на вывод #{wid} отклонена", tx_uid=f"wd:{wid}:refund",
                            created_by=admin_id, ref_type="withdrawal", ref_id=wid)
    _wd_log(wid, "pending", "rejected", reason, admin_id)
    audit(admin_id, "withdraw_reject", wid, reason)
    return {"ok": True, "user_id": w["user_id"], "tx": res}


def complete_withdrawal(wid: int, admin_id: int) -> dict:
    with db() as con:
        n = con.execute("""UPDATE withdrawals SET status='paid', paid_by=?, paid_at=?
                           WHERE id=? AND status='approved'""", (admin_id, utcnow(), wid)).rowcount
    if not n:
        return {"ok": False, "error": "wrong_status"}
    _wd_log(wid, "approved", "paid", "отмечена выполненной", admin_id)
    audit(admin_id, "withdraw_paid", wid)
    return {"ok": True}


def pending_withdraw_sum(uid: int) -> int:
    with ro() as con:
        return con.execute("SELECT COALESCE(SUM(amount_cents),0) s FROM withdrawals WHERE user_id=? "
                           "AND status IN ('pending','approved')", (uid,)).fetchone()["s"]


# ======================= РЕФЕРАЛЫ =======================
REF_KINDS = {"scout": "скаутов", "operator": "операторов", "model": "моделей"}
REF_KIND_ONE = {"scout": "скаут", "operator": "оператор", "model": "модель"}
REF_STATUS = {
    "clicked": "👀 Перешёл по ссылке",
    "registered": "📝 Зарегистрировался",
    "pending": "⏳ Заявка ожидает одобрения",
    "awaiting_start": "🕓 Одобрен · ожидает начала работы",
    "working": "🛠 Приступил к работе",
    "rewarded": "💰 Вознаграждение начислено",
    "rejected": "❌ Заявка отклонена",
}


def ref_payload(code: str) -> str:
    return f"ar_{code}"


def get_or_create_link(owner_id: int, kind: str, owner_rank: Optional[str]) -> Optional[str]:
    if kind not in REF_KINDS:
        return None
    with db() as con:
        r = con.execute("SELECT code FROM referral_links WHERE owner_id=? AND target_kind=?", (owner_id, kind)).fetchone()
        if r:
            return r["code"]
        while True:
            code = secrets.token_hex(5)
            if not con.execute("SELECT 1 FROM referral_links WHERE code=?", (code,)).fetchone():
                break
        con.execute("INSERT INTO referral_links(owner_id,owner_rank,target_kind,code,created_at) VALUES(?,?,?,?,?)",
                    (owner_id, owner_rank, kind, code, utcnow()))
        return code


def link_by_code(code: str):
    with ro() as con:
        return con.execute("SELECT * FROM referral_links WHERE code=? AND active=1", (code,)).fetchone()


def bind_referral(invitee_id: int, code: str, is_admin_invitee: bool = False) -> dict:
    """Закрепляет приглашённого за пригласившим. Один раз и навсегда (UNIQUE(invitee_id)).
    status: ok | bad_link | self | admin | already_bound | already_registered"""
    link = link_by_code(code)
    if not link:
        return {"status": "bad_link"}
    inviter = link["owner_id"]
    if inviter == invitee_id:
        return {"status": "self"}
    if is_admin_invitee:
        return {"status": "admin"}
    with db() as con:
        ex = con.execute("SELECT * FROM referrals WHERE invitee_id=?", (invitee_id,)).fetchone()
        if ex:
            return {"status": "already_bound", "same": ex["inviter_id"] == inviter, "referral": dict(ex)}
        u = con.execute("SELECT rank FROM users WHERE user_id=?", (invitee_id,)).fetchone()
        has_app = con.execute("SELECT 1 FROM applications WHERE user_id=?", (invitee_id,)).fetchone()
        if (u and u["rank"]) or has_app:
            return {"status": "already_registered"}
        # защита от «кольца»: нельзя стать приглашённым того, кого сам же привёл
        loop = con.execute("SELECT 1 FROM referrals WHERE invitee_id=? AND inviter_id=?", (inviter, invitee_id)).fetchone()
        if loop:
            return {"status": "self"}
        con.execute("""INSERT INTO referrals(invitee_id,inviter_id,inviter_rank,link_id,target_kind,status,clicked_at)
                       VALUES(?,?,?,?,?,?,?)""",
                    (invitee_id, inviter, link["owner_rank"], link["id"], link["target_kind"], "clicked", utcnow()))
        con.execute("UPDATE users SET referrer_id=?, reg_source=? WHERE user_id=?",
                    (inviter, f"referral:{link['target_kind']}", invitee_id))
        return {"status": "ok", "inviter_id": inviter, "target_kind": link["target_kind"]}


def get_referral(invitee_id: int):
    with ro() as con:
        return con.execute("SELECT * FROM referrals WHERE invitee_id=?", (invitee_id,)).fetchone()


def referral_registered(invitee_id: int):
    """Приглашённый подал заявку / зарегистрировался. Возвращает строку referrals, ЕСЛИ это первый раз
    (чтобы пригласившему ушло ровно одно уведомление), иначе None."""
    with db() as con:
        con.execute("""UPDATE referrals SET registered_at=COALESCE(registered_at,?),
                       status=CASE WHEN status IN ('clicked','registered') THEN 'pending' ELSE status END
                       WHERE invitee_id=?""", (utcnow(), invitee_id))
        n = con.execute("UPDATE referrals SET inviter_notified=1 WHERE invitee_id=? AND inviter_notified=0",
                        (invitee_id,)).rowcount
        row = con.execute("SELECT * FROM referrals WHERE invitee_id=?", (invitee_id,)).fetchone()
    return row if (n and row) else None


def referral_approved(invitee_id: int) -> bool:
    with db() as con:
        n = con.execute("""UPDATE referrals SET approved_at=COALESCE(approved_at,?), status='awaiting_start'
                           WHERE invitee_id=? AND status IN ('clicked','registered','pending')""",
                        (utcnow(), invitee_id)).rowcount
    return n > 0


def referral_rejected(invitee_id: int) -> bool:
    with db() as con:
        n = con.execute("UPDATE referrals SET status='rejected' WHERE invitee_id=? AND status IN "
                        "('clicked','registered','pending')", (invitee_id,)).rowcount
    return n > 0


def mark_started(invitee_id: int, admin_id: int) -> bool:
    with db() as con:
        n = con.execute("""UPDATE referrals SET status='working', started_at=?, started_by=?
                           WHERE invitee_id=? AND status='awaiting_start'""",
                        (utcnow(), admin_id, invitee_id)).rowcount
    if n:
        audit(admin_id, "referral_started", invitee_id)
    return n > 0


def referral_reward_cents(role: Optional[str]) -> int:
    """Сумма вознаграждения по роли приглашённого: скаут — 10 USD, оператор — 50 USD, остальные — 0
    (за модель платится только 6 USD в сценарии «Разослать модель»)."""
    return {"scout": REFERRAL_BONUS_CENTS, "operator": OPERATOR_BONUS_CENTS}.get(role or "", 0)


def _invitee_role(con, invitee_id: int, link_kind: Optional[str]) -> Optional[str]:
    """Фактическая роль приглашённого (после одобрения); если её ещё нет — тип ссылки."""
    u = con.execute("SELECT rank FROM users WHERE user_id=?", (invitee_id,)).fetchone()
    if u and u["rank"] in ("scout", "operator", "model"):
        return u["rank"]
    return link_kind


def grant_referral_reward(invitee_id: int, admin_id: int) -> dict:
    try:
        return _grant_referral_reward(invitee_id, admin_id)
    except _Rollback as e:
        return e.res


def _grant_referral_reward(invitee_id: int, admin_id: int) -> dict:
    """+10 USD (приглашённый скаут) или +50 USD (приглашённый оператор) пригласившему СКАУТУ. Статус и деньги меняются одной транзакцией.
    Повтор: статус уже 'rewarded' → ok/duplicate, а tx_uid=refbonus:<invitee> уникален в любом случае."""
    with db() as con:
        r = con.execute("SELECT * FROM referrals WHERE invitee_id=?", (invitee_id,)).fetchone()
        if not r:
            return {"ok": False, "error": "not_found"}
        if r["status"] == "rewarded":
            tx = con.execute("SELECT * FROM wallet_tx WHERE tx_uid=?", (f"refbonus:{invitee_id}",)).fetchone()
            return {"ok": True, "duplicate": True, "inviter_id": r["inviter_id"],
                    "balance": tx["balance_after_cents"] if tx else 0}
        if r["status"] != "working":
            return {"ok": False, "error": "not_working"}
        if (r["inviter_rank"] or "") != "scout":
            return {"ok": False, "error": "inviter_not_scout"}
        amount = referral_reward_cents(_invitee_role(con, invitee_id, r["target_kind"]))
        if amount <= 0:
            return {"ok": False, "error": "no_reward_for_role"}
        res = _apply_tx_con(con, r["inviter_id"], amount, "referral_bonus",
                            f"Реферальное вознаграждение — {usd_short(amount)} USD",
                            tx_uid=f"refbonus:{invitee_id}", created_by=admin_id,
                            ref_type="referral", ref_id=r["id"])
        if not res["ok"]:
            raise _Rollback(res)
        con.execute("UPDATE referrals SET status='rewarded', rewarded_at=?, reward_tx_uid=? WHERE id=?",
                    (utcnow(), f"refbonus:{invitee_id}", r["id"]))
    audit(admin_id, "referral_reward", invitee_id, f"inviter={r['inviter_id']}")
    return {**res, "inviter_id": r["inviter_id"]}


def referral_force_approve(invitee_id: int, admin_id: int) -> bool:
    ok = referral_approved(invitee_id)
    if ok:
        audit(admin_id, "referral_approve", invitee_id)
    return ok


def list_referrals(inviter_id: Optional[int] = None, status: Optional[str] = None, limit: int = 20, offset: int = 0):
    q = ("SELECT r.*, u.username iu, u.first_name ifn, i.username inv_u, i.first_name inv_fn FROM referrals r "
         "LEFT JOIN users u ON u.user_id=r.invitee_id LEFT JOIN users i ON i.user_id=r.inviter_id WHERE 1=1")
    p = []
    if inviter_id:
        q += " AND r.inviter_id=?"
        p.append(inviter_id)
    if status:
        q += " AND r.status=?"
        p.append(status)
    q += " ORDER BY r.id DESC LIMIT ? OFFSET ?"
    p += [limit, offset]
    with ro() as con:
        return con.execute(q, p).fetchall()


def inviters_overview(limit: int = 30):
    with ro() as con:
        return con.execute("""SELECT r.inviter_id, u.username, u.first_name, COUNT(*) total,
                  SUM(r.status='working') working, SUM(r.status='rewarded') rewarded
                  FROM referrals r LEFT JOIN users u ON u.user_id=r.inviter_id
                  GROUP BY r.inviter_id ORDER BY total DESC LIMIT ?""", (limit,)).fetchall()


def links_overview(limit: int = 40):
    with ro() as con:
        return con.execute("""SELECT l.*, u.username, u.first_name,
                  (SELECT COUNT(*) FROM referrals r WHERE r.link_id=l.id) uses
                  FROM referral_links l LEFT JOIN users u ON u.user_id=l.owner_id
                  ORDER BY l.id DESC LIMIT ?""", (limit,)).fetchall()


# ======================= ПЕРИОДЫ И СТАТИСТИКА =======================
PERIOD_TITLES = {"today": "Сегодня", "7d": "7 дней", "30d": "30 дней", "all": "Всё время"}


def period_start(period: str) -> Optional[datetime]:
    today = msk_now().replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "today":
        return today
    if period == "7d":
        return today - timedelta(days=6)
    if period == "30d":
        return today - timedelta(days=29)
    if period == "week":                    # календарная неделя (с понедельника), МСК
        return today - timedelta(days=today.weekday())
    if period == "month":                   # календарный месяц, МСК
        return today.replace(day=1)
    return None


def _since_iso(period: str) -> str:
    s = period_start(period)
    return s.astimezone(timezone.utc).isoformat(timespec="seconds") if s else "0000-01-01"


def _since_date(period: str) -> str:
    s = period_start(period)
    return s.date().isoformat() if s else "0000-01-01"


def user_stats(uid: int, period: str) -> dict:
    si, sd = _since_iso(period), _since_date(period)
    ck = ",".join(f"'{k}'" for k in CREDIT_KINDS)
    with ro() as con:
        rep = con.execute("""SELECT COALESCE(SUM(scouts),0) s, COALESCE(SUM(models),0) m, COALESCE(SUM(operators),0) o
                             FROM reports WHERE user_id=? AND status<>'rejected' AND report_date>=?""",
                          (uid, sd)).fetchone()
        ref = con.execute("""SELECT COUNT(*) invited,
               COALESCE(SUM(registered_at IS NOT NULL),0) registered,
               COALESCE(SUM(approved_at IS NOT NULL),0) approved,
               COALESCE(SUM(started_at IS NOT NULL),0) started,
               COALESCE(SUM(status='working'),0) awaiting_reward,
               COALESCE(SUM(status='rewarded'),0) rewarded
               FROM referrals WHERE inviter_id=? AND clicked_at>=?""", (uid, si)).fetchone()
        earn = con.execute(f"SELECT COALESCE(SUM(amount_cents),0) s FROM wallet_tx WHERE user_id=? "
                           f"AND kind IN ({ck}) AND created_at>=?", (uid, si)).fetchone()["s"]
        refsum = con.execute("SELECT COALESCE(SUM(amount_cents),0) s FROM wallet_tx WHERE user_id=? "
                             "AND kind='referral_bonus' AND created_at>=?", (uid, si)).fetchone()["s"]
        allpos = con.execute("SELECT COALESCE(SUM(amount_cents),0) s FROM wallet_tx WHERE user_id=? "
                             "AND amount_cents>0 AND kind<>'withdraw_refund' AND created_at>=?", (uid, si)).fetchone()["s"]
        bonus_n = con.execute("SELECT COUNT(*) n FROM wallet_tx WHERE user_id=? AND kind='referral_bonus' "
                              "AND created_at>=?", (uid, si)).fetchone()["n"]
    return {"scouts": rep["s"], "models": rep["m"], "operators": rep["o"],
            "invited": ref["invited"], "registered": ref["registered"], "approved": ref["approved"],
            "started": ref["started"], "awaiting_reward": ref["awaiting_reward"], "rewarded": ref["rewarded"],
            "earn": earn, "ref_sum": refsum, "all_credits": allpos, "bonus_count": bonus_n}


# --- общая статистика агентства с ручными корректировками ---
STAT_KEYS = [
    ("models_week", "📸 Модели · неделя"), ("models_month", "📸 Модели · месяц"), ("models_all", "📸 Модели · всё время"),
    ("earn_week", "💵 Заработок команды · неделя"), ("earn_month", "💵 Заработок команды · месяц"),
    ("earn_all", "💵 Заработок команды · всё время"),
    ("emp_total", "👥 Сотрудников всего"), ("emp_scouts", "🔎 Скаутов"), ("emp_operators", "🎧 Операторов"),
    ("emp_models", "📸 Моделей (сотрудников)"), ("emp_other", "🏅 Прочих (тимлиды и выше)"),
]
STAT_LABEL = dict(STAT_KEYS)
MONEY_STATS = {"earn_week", "earn_month", "earn_all"}


def auto_stats() -> dict:
    ck = ",".join(f"'{k}'" for k in CREDIT_KINDS)
    out = {}
    with ro() as con:
        for p in ("week", "month", "all"):
            si = _since_iso(p)
            out[f"models_{p}"] = con.execute("SELECT COUNT(*) n FROM model_alerts WHERE created_at>=?", (si,)).fetchone()["n"]
            out[f"earn_{p}"] = con.execute(f"SELECT COALESCE(SUM(amount_cents),0) s FROM wallet_tx WHERE kind IN ({ck}) "
                                           f"AND created_at>=?", (si,)).fetchone()["s"]
        e = con.execute("""SELECT COUNT(*) total, COALESCE(SUM(rank='scout'),0) sc, COALESCE(SUM(rank='operator'),0) op,
                           COALESCE(SUM(rank='model'),0) mo FROM users WHERE rank IS NOT NULL AND rank<>''""").fetchone()
        out["emp_total"], out["emp_scouts"], out["emp_operators"], out["emp_models"] = e["total"], e["sc"], e["op"], e["mo"]
        out["emp_other"] = e["total"] - e["sc"] - e["op"] - e["mo"]
    return out


def overrides() -> dict:
    with ro() as con:
        return {r["metric"]: r["value"] for r in con.execute("SELECT metric,value FROM stat_overrides")}


def stat_rows() -> list:
    """[(key, label, auto, manual|None, final)] — автоматическое / ручное / итоговое значения раздельно.
    Итог = ручное, если задано, иначе автоматическое (ручное ЗАМЕНЯЕТ, а не прибавляется — двойного учёта нет)."""
    a, m = auto_stats(), overrides()
    return [(k, lbl, a.get(k, 0), m.get(k), m.get(k, a.get(k, 0))) for k, lbl in STAT_KEYS]


def final_stats() -> dict:
    return {k: fin for k, _l, _a, _m, fin in stat_rows()}


def set_override(key: str, value: int, admin_id: int) -> bool:
    if key not in STAT_LABEL or value < 0 or value > 10**12:
        return False
    with db() as con:
        con.execute("""INSERT INTO stat_overrides(metric,value,set_by,set_at) VALUES(?,?,?,?)
                       ON CONFLICT(metric) DO UPDATE SET value=excluded.value,set_by=excluded.set_by,set_at=excluded.set_at""",
                    (key, int(value), admin_id, utcnow()))
    audit(admin_id, "stat_override", key, str(value))
    return True


def reset_override(key: str, admin_id: int) -> bool:
    with db() as con:
        n = con.execute("DELETE FROM stat_overrides WHERE metric=?", (key,)).rowcount
    if n:
        audit(admin_id, "stat_reset", key)
    return n > 0


def agency_block() -> str:
    f = final_stats()
    m = lambda k: fmt_usd(f[k])
    return "\n".join([
        "📊 <b>Агентство</b>",
        f"📸 Модели: неделя <b>{f['models_week']}</b> · месяц <b>{f['models_month']}</b> · всё время <b>{f['models_all']}</b>",
        f"💵 Заработок команды: неделя <b>{m('earn_week')}</b> · месяц <b>{m('earn_month')}</b> · всё время <b>{m('earn_all')}</b> USD",
        f"👥 Сотрудников: <b>{f['emp_total']}</b> · скаутов {f['emp_scouts']} · операторов {f['emp_operators']}"
        + (f" · моделей {f['emp_models']}" if f['emp_models'] else "")
        + (f" · прочих {f['emp_other']}" if f['emp_other'] else ""),
    ])


def parse_override_value(key: str, text: str) -> Optional[int]:
    t = (text or "").strip()
    if key in MONEY_STATS:
        if t == "0":
            return 0
        return parse_usd(t)
    return int(t) if t.isdigit() and len(t) <= 9 else None


# ======================= НАСТАВНИКИ =======================
def add_mentor(user_id: int, admin_id: int, display_name: str = "", bio: str = "") -> dict:
    if not get_user(user_id):
        return {"ok": False, "error": "no_user"}
    with db() as con:
        ex = con.execute("SELECT * FROM mentors WHERE user_id=?", (user_id,)).fetchone()
        if ex and ex["active"]:
            return {"ok": False, "error": "exists", "id": ex["id"]}
        if ex:
            con.execute("UPDATE mentors SET active=1, display_name=COALESCE(NULLIF(?,''),display_name), "
                        "bio=COALESCE(NULLIF(?,''),bio) WHERE id=?", (display_name, bio, ex["id"]))
            mid = ex["id"]
        else:
            mid = con.execute("INSERT INTO mentors(user_id,display_name,bio,added_by,created_at) VALUES(?,?,?,?,?)",
                              (user_id, display_name, bio, admin_id, utcnow())).lastrowid
    audit(admin_id, "mentor_add", user_id)
    return {"ok": True, "id": mid}


def remove_mentor(mentor_id: int, admin_id: int) -> bool:
    with db() as con:
        n = con.execute("UPDATE mentors SET active=0 WHERE id=? AND active=1", (mentor_id,)).rowcount
        con.execute("DELETE FROM user_mentor WHERE mentor_id=?", (mentor_id,))
    if n:
        audit(admin_id, "mentor_remove", mentor_id)
    return n > 0


def edit_mentor(mentor_id: int, field: str, value: str, admin_id: int) -> bool:
    if field not in ("display_name", "bio"):
        return False
    with db() as con:
        n = con.execute(f"UPDATE mentors SET {field}=? WHERE id=? AND active=1", (value.strip()[:500], mentor_id)).rowcount
    if n:
        audit(admin_id, "mentor_edit", mentor_id, field)
    return n > 0


def list_mentors(active_only: bool = True):
    with ro() as con:
        return con.execute("""SELECT m.*, u.username, u.first_name, u.rank, u.level,
                  (SELECT COUNT(*) FROM user_mentor um WHERE um.mentor_id=m.id) students
                  FROM mentors m JOIN users u ON u.user_id=m.user_id
                  WHERE (?=0 OR m.active=1) ORDER BY m.id""", (1 if active_only else 0,)).fetchall()


def get_mentor(mentor_id: int):
    with ro() as con:
        return con.execute("""SELECT m.*, u.username, u.first_name, u.rank, u.level FROM mentors m
                              JOIN users u ON u.user_id=m.user_id WHERE m.id=?""", (mentor_id,)).fetchone()


def mentor_of(uid: int):
    with ro() as con:
        return con.execute("""SELECT m.*, u.username, u.first_name FROM user_mentor um
                  JOIN mentors m ON m.id=um.mentor_id AND m.active=1 JOIN users u ON u.user_id=m.user_id
                  WHERE um.user_id=?""", (uid,)).fetchone()


def assign_mentor(user_id: int, mentor_id: int, admin_id: int) -> dict:
    m = get_mentor(mentor_id)
    if not m or not m["active"]:
        return {"ok": False, "error": "no_mentor"}
    if m["user_id"] == user_id:
        return {"ok": False, "error": "self"}
    if not get_user(user_id):
        return {"ok": False, "error": "no_user"}
    with db() as con:
        con.execute("""INSERT INTO user_mentor(user_id,mentor_id,assigned_by,assigned_at) VALUES(?,?,?,?)
                       ON CONFLICT(user_id) DO UPDATE SET mentor_id=excluded.mentor_id,
                       assigned_by=excluded.assigned_by, assigned_at=excluded.assigned_at""",
                    (user_id, mentor_id, admin_id, utcnow()))
    audit(admin_id, "mentor_assign", user_id, f"mentor={mentor_id}")
    return {"ok": True}


def unassign_mentor(user_id: int, admin_id: int) -> bool:
    with db() as con:
        n = con.execute("DELETE FROM user_mentor WHERE user_id=?", (user_id,)).rowcount
    if n:
        audit(admin_id, "mentor_unassign", user_id)
    return n > 0


def mentor_stats(mentor_user_id: int) -> dict:
    """Публичная для сотрудников статистика наставника: приведённые люди и заработок. Баланс и выводы не раскрываются."""
    out = {}
    for p in ("7d", "30d", "all"):
        out[p] = user_stats(mentor_user_id, p)
    with ro() as con:
        out["students"] = con.execute("""SELECT COUNT(*) n FROM user_mentor um JOIN mentors m ON m.id=um.mentor_id
                                         WHERE m.user_id=?""", (mentor_user_id,)).fetchone()["n"]
    return out


# ======================= ПУБЛИКАЦИЯ ОДОБРЕННЫХ ЗАЯВОК =======================
PUB_KIND_TITLES = {"scout": "🔎 Скаут", "operator": "🎧 Оператор", "model": "📸 Модель",
                   "role_change": "🔄 Смена роли", "team": "👑 Команда"}
# В закрытый чат НЕ выносим телефон и дату рождения: это личные данные, группе они не нужны.
_PUBLIC_LABELS = ("ФИО", "Telegram", "Английский", "Опыт", "Наушники", "Страна")


def public_answer_lines(answers: str) -> list:
    out = []
    for line in (answers or "").splitlines():
        lbl = line.split(":", 1)[0].strip()
        if lbl in _PUBLIC_LABELS:
            out.append(line.strip())
    return out


def build_publication(kind: str, user, lines: list, approved_by_name: str, extra_title: str = "") -> str:
    title = PUB_KIND_TITLES.get(kind, kind)
    L = [f"✅ <b>Одобрена заявка · {esc(title)}</b>" + (f" · {esc(extra_title)}" if extra_title else ""), ""]
    uid_txt = f" · ID <code>{user['user_id']}</code>" if user["user_id"] else " · ещё не запускал(а) бота"
    L.append(f"👤 {esc(user['first_name'] or '—')} · " + (f"@{esc(user['username'])}" if user["username"] else "без username")
             + uid_txt)
    L += [esc(x) for x in lines]
    L += ["", f"📅 Регистрация: {fmt_date(user['created_at'])}", f"🧑‍💼 Одобрил: {esc(approved_by_name)}"]
    return "\n".join(L)[:4000]


def queue_publication(source: str, source_id: int, user_id: int, kind: str, text: str, approved_by: int) -> Optional[int]:
    """Кладёт публикацию в очередь. Возвращает id, если её можно отправлять (новая или упавшая раньше),
    None — если такая уже отправлена/отправляется (защита от повторов)."""
    with db() as con:
        con.execute("""INSERT OR IGNORE INTO app_publications(source,source_id,user_id,kind,text,status,approved_by,created_at)
                       VALUES(?,?,?,?,?,'pending',?,?)""", (source, source_id, user_id, kind, text, approved_by, utcnow()))
        r = con.execute("SELECT id,status FROM app_publications WHERE source=? AND source_id=?", (source, source_id)).fetchone()
    return r["id"] if r and r["status"] in ("pending", "failed") else None


def claim_publication(pid: int) -> bool:
    with db() as con:
        return con.execute("UPDATE app_publications SET status='sending', attempts=attempts+1 "
                           "WHERE id=? AND status IN ('pending','failed')", (pid,)).rowcount == 1


def finish_publication(pid: int, ok: bool, message_id: Optional[int] = None, error: str = ""):
    with db() as con:
        if ok:
            con.execute("UPDATE app_publications SET status='sent', message_id=?, error=NULL, sent_at=? WHERE id=?",
                        (message_id, utcnow(), pid))
        else:
            con.execute("UPDATE app_publications SET status='failed', error=? WHERE id=?", (str(error)[:300], pid))


def get_publication(pid: int):
    with ro() as con:
        return con.execute("SELECT * FROM app_publications WHERE id=?", (pid,)).fetchone()


def list_publications(status: Optional[str] = None, limit: int = 15):
    q, p = "SELECT * FROM app_publications WHERE 1=1", []
    if status:
        q += " AND status=?"
        p.append(status)
    q += " ORDER BY id DESC LIMIT ?"
    p.append(limit)
    with ro() as con:
        return con.execute(q, p).fetchall()


def count_failed_publications() -> int:
    with ro() as con:
        return con.execute("SELECT COUNT(*) n FROM app_publications WHERE status='failed'").fetchone()["n"]


# ======================= СТАТИСТИКА ПО ДОЛЖНОСТЯМ (админка) =======================
ROLE_GROUPS = {"scout": ("scout",), "operator": ("operator",), "model": ("model",),
               "leaders": ("jr_tl", "sr_tl", "squad", "partner")}
ROLE_TITLES = {"scout": "🔎 Скауты", "operator": "🎧 Операторы", "model": "📸 Модели", "leaders": "🏅 Тимлиды и выше"}


def role_stats(group: str, period: str) -> dict:
    ranks = ROLE_GROUPS.get(group, ())
    if not ranks:
        return {}
    q = ",".join("?" * len(ranks))
    si, sd = _since_iso(period), _since_date(period)
    ck = ",".join(f"'{k}'" for k in CREDIT_KINDS)
    with ro() as con:
        n = con.execute(f"SELECT COUNT(*) n FROM users WHERE rank IN ({q})", ranks).fetchone()["n"]
        rep = con.execute(f"""SELECT COUNT(DISTINCT r.user_id) active, COALESCE(SUM(r.scouts),0) s,
                COALESCE(SUM(r.models),0) m, COALESCE(SUM(r.operators),0) o, COALESCE(SUM(r.hours),0) h
                FROM reports r JOIN users u ON u.user_id=r.user_id
                WHERE u.rank IN ({q}) AND r.status<>'rejected' AND r.report_date>=?""", (*ranks, sd)).fetchone()
        earn = con.execute(f"""SELECT COALESCE(SUM(t.amount_cents),0) s FROM wallet_tx t JOIN users u ON u.user_id=t.user_id
                WHERE u.rank IN ({q}) AND t.kind IN ({ck}) AND t.created_at>=?""", (*ranks, si)).fetchone()["s"]
        ref = con.execute(f"""SELECT COUNT(*) n FROM referrals r JOIN users u ON u.user_id=r.inviter_id
                WHERE u.rank IN ({q}) AND r.clicked_at>=?""", (*ranks, si)).fetchone()["n"]
    return {"count": n, "active": rep["active"], "scouts": rep["s"], "models": rep["m"], "operators": rep["o"],
            "hours": rep["h"], "earn": earn, "invited": ref}


def finance_totals() -> dict:
    with ro() as con:
        r = con.execute("""SELECT COALESCE((SELECT SUM(balance_cents) FROM wallets),0) balances,
                COALESCE((SELECT SUM(amount_cents) FROM wallet_tx WHERE amount_cents>0 AND kind<>'withdraw_refund'),0) credits,
                COALESCE((SELECT -SUM(amount_cents) FROM wallet_tx WHERE kind='manual_debit'),0) debits,
                COALESCE((SELECT SUM(amount_cents) FROM withdrawals WHERE status IN ('pending','approved')),0) in_work,
                COALESCE((SELECT SUM(amount_cents) FROM withdrawals WHERE status='paid'),0) paid""").fetchone()
    return dict(r)


def top_balances(limit: int = 15):
    with ro() as con:
        return con.execute("""SELECT w.user_id, w.balance_cents, u.username, u.first_name FROM wallets w
                LEFT JOIN users u ON u.user_id=w.user_id WHERE w.balance_cents<>0
                ORDER BY w.balance_cents DESC LIMIT ?""", (limit,)).fetchall()


def recent_tx(limit: int = 15):
    with ro() as con:
        return con.execute("""SELECT t.*, u.username, u.first_name FROM wallet_tx t
                LEFT JOIN users u ON u.user_id=t.user_id ORDER BY t.id DESC LIMIT ?""", (limit,)).fetchall()


def has_wallet(uid: int) -> bool:
    with ro() as con:
        return bool(con.execute("SELECT 1 FROM wallet_tx WHERE user_id=? LIMIT 1", (uid,)).fetchone())



# =====================================================================================
# ДОПОЛНЕНИЕ: финансовая статистика профиля, корректировки админа, история выводов
# =====================================================================================
FIN_SCOPES = {"personal": "👤 Личный", "team": "👥 Команда"}
FIN_PERIODS = {"week": "7 дней", "month": "30 дней", "all": "Всё время"}
_FIN_PERIOD_KEY = {"week": "7d", "month": "30d", "all": "all"}      # неделя = последние 7 дней, месяц = последние 30
WD_STATUS_SHORT = {"pending": "Ожидает", "approved": "Одобрена", "paid": "Выполнена", "rejected": "Отклонена"}
_MSK = timezone(timedelta(hours=3))
MAX_FIN_CENTS = 10**12


def _wd_log(wid: int, old: Optional[str], new: str, reason: str, admin_id: Optional[int]):
    try:
        with db() as con:
            con.execute("INSERT INTO withdrawal_log(withdrawal_id,old_status,new_status,reason,admin_id,created_at) "
                        "VALUES(?,?,?,?,?,?)", (wid, old, new, (reason or "")[:300], admin_id, utcnow()))
    except sqlite3.Error:
        log.exception("withdrawal_log write failed (#%s)", wid)


def team_user_ids(uid: int) -> list:
    """Команда пользователя: все участники и лидер его команды (или команд, которыми он руководит), включая его самого.
    Пусто, если пользователь не состоит в команде и не лидер."""
    with ro() as con:
        tids = {r[0] for r in con.execute("SELECT id FROM teams WHERE leader_id=?", (uid,))}
        tids |= {r[0] for r in con.execute("SELECT team_id FROM team_members WHERE user_id=?", (uid,))}
        if not tids:
            return []
        tl = sorted(tids)
        q = ",".join("?" * len(tl))
        ids = {r[0] for r in con.execute(f"SELECT leader_id FROM teams WHERE id IN ({q})", tl)}
        ids |= {r[0] for r in con.execute(f"SELECT user_id FROM team_members WHERE team_id IN ({q})", tl)}
    ids.add(uid)
    return sorted(ids)


def _scope_ids(uid: int, scope: str) -> list:
    return [uid] if scope == "personal" else team_user_ids(uid)


def _earn_sum(uids: list, period: str) -> int:
    """Только реальные подтверждённые начисления (CREDIT_KINDS) за период. Резервы/возвраты вывода не считаются."""
    if not uids:
        return 0
    si = _since_iso(_FIN_PERIOD_KEY[period])
    ck = ",".join(f"'{k}'" for k in CREDIT_KINDS)
    q = ",".join("?" * len(uids))
    with ro() as con:
        return con.execute(f"SELECT COALESCE(SUM(amount_cents),0) s FROM wallet_tx WHERE kind IN ({ck}) "
                           f"AND created_at>=? AND user_id IN ({q})", [si, *uids]).fetchone()["s"]


def _fin_adjust_row(uid: int, scope: str, period: str):
    with ro() as con:
        return con.execute("SELECT * FROM fin_adjust WHERE user_id=? AND scope=? AND period=?", (uid, scope, period)).fetchone()


def fin_stat(uid: int, scope: str, period: str) -> dict:
    """auto — расчёт по транзакциям; adj — ручная корректировка админа (mode 'set' заменяет, 'add' прибавляет);
    final — что видит пользователь. Двойного учёта нет: одна корректировка на (пользователь, показатель, период)."""
    auto = _earn_sum(_scope_ids(uid, scope), period)
    adj = _fin_adjust_row(uid, scope, period)
    if not adj:
        final = auto
    elif adj["mode"] == "set":
        final = adj["value_cents"]
    else:
        final = max(0, auto + adj["value_cents"])
    return {"auto": auto, "adj": adj, "final": final, "has_team": bool(team_user_ids(uid)) if scope == "team" else True}


def fin_overview(uid: int) -> dict:
    return {(sc, pr): fin_stat(uid, sc, pr) for sc in FIN_SCOPES for pr in FIN_PERIODS}


def fin_profile_lines(uid: int) -> list:
    """Блок профиля: лично за всё время + команда за 7 дней / 30 дней / всё время."""
    ov = fin_overview(uid)
    L = ["💵 <b>Заработок</b>",
         f"👤 Лично за всё время: <b>{fmt_usd(ov[('personal', 'all')]['final'])} USD</b>"]
    if ov[("team", "all")]["has_team"]:
        L += [f"👥 Команда · 7 дней: <b>{fmt_usd(ov[('team', 'week')]['final'])} USD</b>",
              f"👥 Команда · 30 дней: <b>{fmt_usd(ov[('team', 'month')]['final'])} USD</b>",
              f"👥 Команда · всё время: <b>{fmt_usd(ov[('team', 'all')]['final'])} USD</b>"]
    else:
        L.append("👥 Команда: нет (не состоите в команде)")
    return L


def fin_breakdown(uid: int, scope: str, period: str) -> dict:
    """Из чего сложилась сумма: по типам начислений и по участникам за период."""
    uids = _scope_ids(uid, scope)
    st = fin_stat(uid, scope, period)
    out = {"stat": st, "by_kind": [], "by_member": []}
    if not uids:
        return out
    si = _since_iso(_FIN_PERIOD_KEY[period])
    ck = ",".join(f"'{k}'" for k in CREDIT_KINDS)
    q = ",".join("?" * len(uids))
    with ro() as con:
        out["by_kind"] = [(r["kind"], r["s"], r["n"]) for r in con.execute(
            f"SELECT kind, SUM(amount_cents) s, COUNT(*) n FROM wallet_tx WHERE kind IN ({ck}) AND created_at>=? "
            f"AND user_id IN ({q}) GROUP BY kind ORDER BY s DESC", [si, *uids])]
        out["by_member"] = [dict(r) for r in con.execute(
            f"SELECT t.user_id, u.username, u.first_name, SUM(t.amount_cents) s, COUNT(*) n FROM wallet_tx t "
            f"LEFT JOIN users u ON u.user_id=t.user_id WHERE t.kind IN ({ck}) AND t.created_at>=? "
            f"AND t.user_id IN ({q}) GROUP BY t.user_id ORDER BY s DESC LIMIT 30", [si, *uids])]
    return out


def set_fin_adjust(uid: int, scope: str, period: str, mode: str, value_cents: int, reason: str, admin_id: int) -> dict:
    reason = (reason or "").strip()[:300]
    if not reason:
        return {"ok": False, "error": "no_reason"}
    if scope not in FIN_SCOPES or period not in FIN_PERIODS or mode not in ("set", "add"):
        return {"ok": False, "error": "bad_args"}
    if not get_user(uid):
        return {"ok": False, "error": "no_user"}
    if (mode == "set" and not 0 <= value_cents <= MAX_FIN_CENTS) or (mode == "add" and (value_cents == 0 or abs(value_cents) > MAX_FIN_CENTS)):
        return {"ok": False, "error": "bad_value"}
    old = fin_stat(uid, scope, period)
    with db() as con:
        con.execute("""INSERT INTO fin_adjust(user_id,scope,period,mode,value_cents,reason,set_by,set_at) VALUES(?,?,?,?,?,?,?,?)
                       ON CONFLICT(user_id,scope,period) DO UPDATE SET mode=excluded.mode, value_cents=excluded.value_cents,
                       reason=excluded.reason, set_by=excluded.set_by, set_at=excluded.set_at""",
                    (uid, scope, period, mode, value_cents, reason, admin_id, utcnow()))
    new = fin_stat(uid, scope, period)
    with db() as con:
        con.execute("""INSERT INTO fin_adjust_log(user_id,scope,period,action,value_cents,old_final_cents,new_final_cents,reason,admin_id,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""", (uid, scope, period, mode, value_cents, old["final"], new["final"], reason, admin_id, utcnow()))
    audit(admin_id, "fin_adjust_" + mode, f"{uid}:{scope}:{period}", f"{value_cents} · {reason}")
    return {"ok": True, "old": old["final"], "new": new["final"], "auto": new["auto"]}


def reset_fin_adjust(uid: int, scope: str, period: str, reason: str, admin_id: int) -> dict:
    reason = (reason or "").strip()[:300]
    if not reason:
        return {"ok": False, "error": "no_reason"}
    old = fin_stat(uid, scope, period)
    if not old["adj"]:
        return {"ok": False, "error": "nothing"}
    with db() as con:
        con.execute("DELETE FROM fin_adjust WHERE user_id=? AND scope=? AND period=?", (uid, scope, period))
        con.execute("""INSERT INTO fin_adjust_log(user_id,scope,period,action,value_cents,old_final_cents,new_final_cents,reason,admin_id,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""", (uid, scope, period, "reset", None, old["final"], old["auto"], reason, admin_id, utcnow()))
    audit(admin_id, "fin_adjust_reset", f"{uid}:{scope}:{period}", reason)
    return {"ok": True, "old": old["final"], "new": old["auto"]}


def fin_adjust_log(uid: int, limit: int = 8, offset: int = 0):
    with ro() as con:
        return con.execute("SELECT * FROM fin_adjust_log WHERE user_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
                           (uid, limit, offset)).fetchall()


# ---------------- история выводов ----------------
def wd_entry_text(w, with_admin: bool = False) -> str:
    """Карточка выплаты в формате из ТЗ."""
    name = f"@{w['username']}" if w["username"] else (w["first_name"] or f"ID {w['user_id']}")
    L = [esc(name),
         f"Дата: {fmt_date(w['created_at'])}",
         f"Сумма: {usd_short(w['amount_cents'])} USDT",
         f"Сеть: {esc(w['network'] or 'TRC20')}",
         f"Кошелёк: <code>{esc(w['address'])}</code>",
         f"TXID: <code>{esc(w['txid'])}</code>" if w["txid"] else "TXID: —",
         f"Статус: {WD_STATUS_SHORT.get(w['status'], w['status'])}"]
    if w["status"] == "rejected" and w["reject_reason"]:
        L.append(f"Причина: {esc(w['reject_reason'])}")
    if with_admin:
        L.insert(0, f"<b>#{w['id']}</b>")
    return "\n".join(L)


def parse_wh_query(text: str) -> Optional[dict]:
    """Фильтр истории выплат одной строкой: «@name с 01.11.2026 по 30.11.2026 >100 <500». None — формат неверный."""
    t = (text or "").strip()
    f = {}

    def _day(m):
        try:
            return datetime.strptime(m.group(1), "%d.%m.%Y").replace(tzinfo=_MSK)
        except ValueError:
            return None

    for key, pat in (("date_from", r"(?:\bс|\bот)\s+(\d{1,2}\.\d{1,2}\.\d{4})"), ("date_to", r"(?:\bпо|\bдо)\s+(\d{1,2}\.\d{1,2}\.\d{4})")):
        m = re.search(pat, t, re.I)
        if m:
            d = _day(m)
            if not d:
                return None
            f[key] = d
            t = t.replace(m.group(0), " ")
    for key, pat in (("min_cents", r">\s*(\d+(?:[.,]\d{1,2})?)"), ("max_cents", r"<\s*(\d+(?:[.,]\d{1,2})?)")):
        m = re.search(pat, t)
        if m:
            c = parse_usd(m.group(1))
            if c is None:
                return None
            f[key] = c
            t = t.replace(m.group(0), " ")
    rest = t.replace(",", " ").split()
    if rest:
        f["q"] = rest[0].lstrip("@")[:64]
    return f


def _wd_where(f: dict):
    q, p = " WHERE 1=1", []
    if f.get("status"):
        q += " AND w.status=?"; p.append(f["status"])
    if f.get("user_id"):
        q += " AND w.user_id=?"; p.append(int(f["user_id"]))
    if f.get("q"):
        like = f"%{f['q'].lower()}%"
        q += (" AND (LOWER(COALESCE(u.username, w.username_snap,'')) LIKE ? OR LOWER(COALESCE(u.first_name, w.first_name_snap,'')) LIKE ?"
              " OR CAST(w.user_id AS TEXT)=? OR LOWER(w.address) LIKE ? OR LOWER(COALESCE(w.txid,'')) LIKE ?)")
        p += [like, like, f["q"], like, like]
    if f.get("date_from"):
        q += " AND w.created_at>=?"; p.append(f["date_from"].astimezone(timezone.utc).isoformat(timespec="seconds"))
    if f.get("date_to"):
        q += " AND w.created_at<?"; p.append((f["date_to"] + timedelta(days=1)).astimezone(timezone.utc).isoformat(timespec="seconds"))
    if f.get("min_cents") is not None:
        q += " AND w.amount_cents>=?"; p.append(f["min_cents"])
    if f.get("max_cents") is not None:
        q += " AND w.amount_cents<=?"; p.append(f["max_cents"])
    return q, p


_WD_SELECT = ("SELECT w.*, COALESCE(u.username, w.username_snap) AS username, COALESCE(u.first_name, w.first_name_snap) AS first_name "
              "FROM withdrawals w LEFT JOIN users u ON u.user_id=w.user_id")


def search_withdrawals(f: dict, limit: int = 8, offset: int = 0):
    q, p = _wd_where(f)
    with ro() as con:
        return con.execute(f"{_WD_SELECT}{q} ORDER BY w.id DESC LIMIT ? OFFSET ?", [*p, limit, offset]).fetchall()


def wd_summary(f: dict) -> dict:
    q, p = _wd_where(f)
    with ro() as con:
        r = con.execute(f"""SELECT COUNT(*) total,
            COALESCE(SUM(w.status='paid'),0) paid_n, COALESCE(SUM(CASE WHEN w.status='paid' THEN w.amount_cents END),0) paid_sum,
            COALESCE(SUM(w.status='pending'),0) pend_n, COALESCE(SUM(CASE WHEN w.status='pending' THEN w.amount_cents END),0) pend_sum,
            COALESCE(SUM(w.status='approved'),0) appr_n, COALESCE(SUM(CASE WHEN w.status='approved' THEN w.amount_cents END),0) appr_sum,
            COALESCE(SUM(w.status='rejected'),0) rej_n, COALESCE(SUM(CASE WHEN w.status='rejected' THEN w.amount_cents END),0) rej_sum
            FROM withdrawals w LEFT JOIN users u ON u.user_id=w.user_id{q}""", p).fetchone()
    return dict(r)


def wd_log_entries(wid: int, limit: int = 10):
    with ro() as con:
        return con.execute("SELECT * FROM withdrawal_log WHERE withdrawal_id=? ORDER BY id DESC LIMIT ?", (wid, limit)).fetchall()


# разрешённые ручные переходы (деньги не двигаются, кроме отклонения — оно возвращает резерв ровно один раз)
WD_MANUAL = {"pending": ("approved", "rejected"), "approved": ("pending", "paid", "rejected"),
             "paid": ("approved", "rejected"), "rejected": ()}


def admin_set_withdrawal_status(wid: int, new: str, admin_id: int, reason: str, txid: Optional[str] = None) -> dict:
    reason = (reason or "").strip()[:300]
    if not reason:
        return {"ok": False, "error": "no_reason"}
    try:
        return _admin_set_wd_status(wid, new, admin_id, reason, txid)
    except _Rollback as r:
        return r.res


def _admin_set_wd_status(wid, new, admin_id, reason, txid):
    with db() as con:
        w = con.execute("SELECT * FROM withdrawals WHERE id=?", (wid,)).fetchone()
        if not w:
            return {"ok": False, "error": "not_found"}
        old = w["status"]
        if new not in WD_MANUAL.get(old, ()):
            return {"ok": False, "error": "wrong_status", "old": old}
        new_txid = w["txid"]
        if new == "approved" and not new_txid:
            if not txid or not valid_txid(txid):
                return {"ok": False, "error": "bad_txid"}
            new_txid = txid.strip().lower()
        now = utcnow()
        n = con.execute("""UPDATE withdrawals SET status=?, txid=?,
                           reject_reason=CASE WHEN ?='rejected' THEN ? ELSE reject_reason END,
                           reviewed_by=?, reviewed_at=?,
                           paid_by=CASE WHEN ?='paid' THEN ? ELSE paid_by END,
                           paid_at=CASE WHEN ?='paid' THEN ? ELSE paid_at END
                           WHERE id=? AND status=?""",
                        (new, new_txid, new, reason, admin_id, now, new, admin_id, new, now, wid, old)).rowcount
        if not n:
            return {"ok": False, "error": "wrong_status", "old": old}
        tx = None
        if new == "rejected":                          # возврат резерва; tx_uid уникален → повторно не вернётся
            tx = _apply_tx_con(con, w["user_id"], w["amount_cents"], "withdraw_refund",
                               f"Возврат: заявка на вывод #{wid} отклонена", tx_uid=f"wd:{wid}:refund",
                               created_by=admin_id, ref_type="withdrawal", ref_id=wid)
            if not tx["ok"]:
                raise _Rollback(tx)
        su = con.execute("SELECT username, first_name FROM users WHERE user_id=?", (w["user_id"],)).fetchone()
        if su:                                         # обновляем снимок, пока профиль есть
            con.execute("UPDATE withdrawals SET username_snap=?, first_name_snap=? WHERE id=?", (su["username"], su["first_name"], wid))
        con.execute("INSERT INTO withdrawal_log(withdrawal_id,old_status,new_status,reason,admin_id,created_at) VALUES(?,?,?,?,?,?)",
                    (wid, old, new, reason, admin_id, now))
    audit(admin_id, "withdraw_status_manual", wid, f"{old}->{new} · {reason}")
    return {"ok": True, "old": old, "new": new, "user_id": w["user_id"], "tx": tx}


def export_withdrawals(f: dict, limit: int = 20000):
    """(bytes, filename, mime): Excel, а если openpyxl не установлен — CSV (UTF-8 с BOM, открывается в Excel)."""
    rows = search_withdrawals(f, limit, 0)
    s = wd_summary(f)
    head = ["№", "Telegram username", "Имя", "Telegram ID", "Дата создания (МСК)", "Сумма", "Валюта", "Сеть", "Кошелёк",
            "TXID", "Статус", "Причина отказа", "Дата выплаты (МСК)"]

    def line(w):
        return [w["id"], f"@{w['username']}" if w["username"] else "", w["first_name"] or "", w["user_id"],
                fmt_dt(w["created_at"]), Decimal(w["amount_cents"]) / 100, "USDT", w["network"] or "TRC20", w["address"],
                w["txid"] or "", WD_STATUS_SHORT.get(w["status"], w["status"]), w["reject_reason"] or "",
                fmt_dt(w["paid_at"]) if w["paid_at"] else ""]
    stamp = msk_now().strftime("%Y%m%d_%H%M")
    try:
        import io
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "Выплаты"
        ws.append(head)
        for w in rows:
            ws.append(line(w))
        for r in ws.iter_rows(min_row=2, min_col=6, max_col=6):
            r[0].number_format = "0.00"
        for i, wdt in enumerate((6, 20, 18, 14, 18, 12, 8, 8, 38, 66, 12, 30, 18), start=1):
            ws.column_dimensions[ws.cell(1, i).column_letter].width = wdt
        ws.freeze_panes = "A2"
        sm = wb.create_sheet("Итоги")
        for k, v in [("Всего заявок", s["total"]), ("Выполнено, шт.", s["paid_n"]), ("Выплачено, USDT", Decimal(s["paid_sum"]) / 100),
                     ("Ожидают, шт.", s["pend_n"]), ("Ожидают, USDT", Decimal(s["pend_sum"]) / 100),
                     ("Одобрено (ждут отметки), шт.", s["appr_n"]), ("Отклонено, шт.", s["rej_n"]),
                     ("Отклонено, USDT", Decimal(s["rej_sum"]) / 100)]:
            sm.append([k, v])
        sm.column_dimensions["A"].width = 34
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue(), f"withdrawals_{stamp}.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    except ImportError:
        import csv, io
        sio = io.StringIO()
        cw = csv.writer(sio, delimiter=";")
        cw.writerow(head)
        for w in rows:
            cw.writerow([str(x) if isinstance(x, Decimal) else x for x in line(w)])
        return ("\ufeff" + sio.getvalue()).encode("utf-8"), f"withdrawals_{stamp}.csv", "text/csv"
