import hashlib
import os
import secrets
import sqlite3
import time
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("OGIMIDAS_DB_PATH") or os.path.join(BASE_DIR, "ogimidas_users.db")
DEKONT_DIR = os.path.join(os.path.dirname(DB_PATH), "dekontlar")

PAYMENT_INFO = {
    "iban": "TR73 0004 6000 5688 8000 6771 60",
    "ad_soyad": "Oğulcan Çakır",
    "banka": "Akbank",
}

PAYMENT_PLANS = {
    "7d": {"id": "7d", "label": "7 Günlük Paket", "days": 7, "tutar_tl": 249},
    "14d": {"id": "14d", "label": "14 Günlük Paket", "days": 14, "tutar_tl": 499},
    "30d": {"id": "30d", "label": "30 Günlük Paket", "days": 30, "tutar_tl": 749},
    "90d": {"id": "90d", "label": "90 Günlük Paket", "days": 90, "tutar_tl": 1999},
}

DEFAULT_ADMIN = {
    "ad_soyad": "Oğulcan Çakır",
    "eposta": "admin@ogimidas.com",
    "telefon": "05000000000",
    "sifre": "Ogulcan2026!",
}


def set_db_path(new_db_path: str) -> None:
    global DB_PATH, DEKONT_DIR
    DB_PATH = os.path.abspath(new_db_path)
    DEKONT_DIR = os.path.join(os.path.dirname(DB_PATH), "dekontlar")
    init_db()


def _conn() -> sqlite3.Connection:
    os.makedirs(DEKONT_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=15.0, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL;")
    return con


def _hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120000)
    return f"{salt}${dk.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
        return secrets.compare_digest(_hash_password(password, salt), stored)
    except Exception:
        return False


def init_db() -> None:
    with _conn() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ad_soyad TEXT NOT NULL,
                eposta TEXT NOT NULL UNIQUE,
                telefon TEXT NOT NULL,
                sifre_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                status TEXT NOT NULL DEFAULT 'pending_payment',
                is_unlimited INTEGER NOT NULL DEFAULT 0,
                is_banned INTEGER NOT NULL DEFAULT 0,
                ban_reason TEXT DEFAULT '',
                expires_at REAL DEFAULT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS payment_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                gonderen_ad_soyad TEXT NOT NULL,
                gonderen_eposta TEXT NOT NULL,
                plan_id TEXT NOT NULL DEFAULT '30d',
                days INTEGER NOT NULL DEFAULT 30,
                tutar_tl REAL NOT NULL DEFAULT 749.0,
                iban TEXT NOT NULL,
                dekont_filename TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'auto_approved',
                admin_note TEXT DEFAULT '',
                created_at REAL NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id)
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at REAL NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id)
            );
            """
        )
        # Eski DB şemasından göç
        for col_sql in [
            "ALTER TABLE users ADD COLUMN is_banned INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE users ADD COLUMN ban_reason TEXT DEFAULT ''",
            "ALTER TABLE payment_notifications ADD COLUMN plan_id TEXT NOT NULL DEFAULT '30d'",
            "ALTER TABLE payment_notifications ADD COLUMN days INTEGER NOT NULL DEFAULT 30",
            "ALTER TABLE users ADD COLUMN allowed_app TEXT NOT NULL DEFAULT 'coin'",
        ]:
            try:
                con.execute(col_sql)
            except sqlite3.OperationalError:
                pass

        cur = con.execute("SELECT id FROM users WHERE role='admin' LIMIT 1").fetchone()
        if not cur:
            con.execute(
                """
                INSERT INTO users (ad_soyad, eposta, telefon, sifre_hash, role, status, is_unlimited, is_banned, expires_at, created_at)
                VALUES (?, ?, ?, ?, 'admin', 'active', 1, 0, NULL, ?)
                """,
                (
                    DEFAULT_ADMIN["ad_soyad"],
                    DEFAULT_ADMIN["eposta"],
                    DEFAULT_ADMIN["telefon"],
                    _hash_password(DEFAULT_ADMIN["sifre"]),
                    time.time(),
                ),
            )
        con.commit()


def register_user(ad_soyad: str, eposta: str, telefon: str, sifre: str) -> tuple[bool, str, dict | None]:
    init_db()
    ad = (ad_soyad or "").strip()
    mail = (eposta or "").strip().lower()
    tel = (telefon or "").strip()
    if not ad or not mail or not tel or len(sifre or "") < 4:
        return False, "Lütfen isim soyisim, e-posta, cep telefonu ve en az 4 karakterli şifre girin.", None
    with _conn() as con:
        existing = con.execute("SELECT id FROM users WHERE eposta=?", (mail,)).fetchone()
        if existing:
            return False, "Bu e-posta adresi zaten kayıtlı. Giriş yapabilirsiniz.", None
        cur = con.execute(
            """
            INSERT INTO users (ad_soyad, eposta, telefon, sifre_hash, role, status, is_unlimited, is_banned, expires_at, created_at)
            VALUES (?, ?, ?, ?, 'user', 'pending_payment', 0, 0, NULL, ?)
            """,
            (ad, mail, tel, _hash_password(sifre), time.time()),
        )
        uid = cur.lastrowid
        token = secrets.token_urlsafe(32)
        con.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)", (token, uid, time.time()))
        con.commit()
        user = _user_dict(con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())
        user["token"] = token
        return True, "Kayıt tamamlandı! Paket seçip ödemenizi bildirdiğinizde hesabınız otomatik açılacaktır.", user


def login_user(eposta: str, sifre: str) -> tuple[bool, str, dict | None]:
    init_db()
    mail = (eposta or "").strip().lower()
    with _conn() as con:
        row = con.execute("SELECT * FROM users WHERE eposta=?", (mail,)).fetchone()
        if not row or not _verify_password(sifre or "", row["sifre_hash"]):
            return False, "E-posta veya şifre hatalı.", None
        if row["is_banned"]:
            return False, f"Hesabınız yönetici tarafından banlanmıştır. ({row['ban_reason'] or 'Erişim engellendi'})", None
        user = _user_dict(row)
        token = secrets.token_urlsafe(32)
        con.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)", (token, row["id"], time.time()))
        con.commit()
        user["token"] = token
        return True, "Giriş başarılı.", user


def logout_token(token: str) -> None:
    if not token:
        return
    init_db()
    with _conn() as con:
        con.execute("DELETE FROM sessions WHERE token=?", (token,))
        con.commit()


def get_user_by_token(token: str) -> dict | None:
    if not token:
        return None
    init_db()
    with _conn() as con:
        row = con.execute(
            """
            SELECT u.* FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token=?
            """,
            (token,),
        ).fetchone()
        if not row:
            return None
        user = _user_dict(row)
        if user["is_banned"]:
            con.execute("DELETE FROM sessions WHERE token=?", (token,))
            con.commit()
            user["access_allowed"] = False
            return user
        if not user["is_unlimited"] and user["status"] == "active" and user["expires_at"] is not None:
            if time.time() >= float(user["expires_at"]):
                con.execute("UPDATE users SET status='expired' WHERE id=?", (row["id"],))
                con.execute("DELETE FROM sessions WHERE token=?", (token,))
                con.commit()
                user["status"] = "expired"
                user["access_allowed"] = False
                user["remaining_seconds"] = 0
        return user


def submit_payment_notification(
    user_id: int,
    gonderen_ad_soyad: str,
    gonderen_eposta: str,
    plan_id: str,
    dekont_bytes: bytes,
    orig_filename: str,
) -> tuple[bool, str]:
    """Ödeme bildirimi sonrası seçilen paketi (7/14/30/90 gün) hesaba OTOMATİK tanımlar."""
    init_db()
    plan = PAYMENT_PLANS.get(plan_id) or PAYMENT_PLANS["30d"]
    ad = (gonderen_ad_soyad or "").strip()
    mail = (gonderen_eposta or "").strip().lower()
    if not ad or not mail or not dekont_bytes:
        return False, "Gönderen ad soyad, e-posta ve dekont dosyası zorunludur."

    ext = os.path.splitext(orig_filename or "dekont.png")[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".pdf", ".webp"):
        ext = ".png"
    safe_name = f"dekont_u{user_id}_{int(time.time())}{ext}"
    full_path = os.path.join(DEKONT_DIR, safe_name)
    with open(full_path, "wb") as f:
        f.write(dekont_bytes)

    with _conn() as con:
        u = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not u:
            return False, "Kullanıcı bulunamadı."
        if u["is_banned"]:
            return False, "Banlı hesaplara süre tanımlanamaz."

        now = time.time()
        base_time = max(now, float(u["expires_at"] or 0)) if u["status"] == "active" and u["expires_at"] else now
        new_exp = base_time + (plan["days"] * 86400.0)

        con.execute(
            """
            INSERT INTO payment_notifications
            (user_id, gonderen_ad_soyad, gonderen_eposta, plan_id, days, tutar_tl, iban, dekont_filename, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'auto_approved', ?)
            """,
            (user_id, ad, mail, plan["id"], plan["days"], float(plan["tutar_tl"]), PAYMENT_INFO["iban"], safe_name, now),
        )
        con.execute(
            "UPDATE users SET status='active', is_unlimited=0, expires_at=? WHERE id=? AND role!='admin'",
            (new_exp, user_id),
        )
        con.commit()
    return True, f"Ödeme bildiriminiz alındı! {plan['label']} ({plan['tutar_tl']} TL) hesabınıza otomatik tanımlandı."


def list_all_users() -> list[dict]:
    init_db()
    with _conn() as con:
        rows = con.execute("SELECT * FROM users ORDER BY role='admin' DESC, id DESC").fetchall()
        out = []
        now = time.time()
        for r in rows:
            u = _user_dict(r)
            if not u["is_unlimited"] and not u["is_banned"] and u["status"] == "active" and u["expires_at"] and now >= u["expires_at"]:
                con.execute("UPDATE users SET status='expired' WHERE id=?", (r["id"],))
                u["status"] = "expired"
                u["access_allowed"] = False
                u["remaining_seconds"] = 0
            out.append(u)
        con.commit()
        return out


def list_payment_notifications() -> list[dict]:
    init_db()
    with _conn() as con:
        rows = con.execute(
            """
            SELECT p.*, u.ad_soyad AS kayit_ad_soyad, u.eposta AS kayit_eposta, u.telefon AS kayit_telefon
            FROM payment_notifications p
            JOIN users u ON u.id = p.user_id
            ORDER BY p.id DESC
            """
        ).fetchall()
        return [
            {
                "id": r["id"],
                "user_id": r["user_id"],
                "gonderen_ad_soyad": r["gonderen_ad_soyad"],
                "gonderen_eposta": r["gonderen_eposta"],
                "kayit_telefon": r["kayit_telefon"],
                "plan_id": r["plan_id"],
                "days": r["days"],
                "tutar_tl": r["tutar_tl"],
                "iban": r["iban"],
                "dekont_filename": r["dekont_filename"],
                "status": r["status"],
                "admin_note": r["admin_note"] or "",
                "tarih": datetime.fromtimestamp(r["created_at"]).strftime("%d.%m.%Y %H:%M"),
            }
            for r in rows
        ]


def set_user_ban(user_id: int, ban: bool, reason: str = "Yönetici tarafından banlandı.") -> tuple[bool, str]:
    init_db()
    with _conn() as con:
        u = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not u:
            return False, "Kullanıcı bulunamadı."
        if u["role"] == "admin":
            return False, "Yönetici hesabı banlanamaz."
        if ban:
            con.execute("UPDATE users SET is_banned=1, status='banned', ban_reason=? WHERE id=?", (reason, user_id))
            con.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
            con.commit()
            return True, f"{u['ad_soyad']} banlandı ve aktif oturumu kapatıldı."
        else:
            new_st = "active" if (u["expires_at"] and float(u["expires_at"]) > time.time()) else "pending_payment"
            con.execute("UPDATE users SET is_banned=0, status=?, ban_reason='' WHERE id=?", (new_st, user_id))
            con.commit()
            return True, f"{u['ad_soyad']} banı kaldırıldı."


def set_user_duration(user_id: int, days: float | None = None, unlimited: bool = False, expire_now: bool = False) -> tuple[bool, str]:
    init_db()
    with _conn() as con:
        u = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not u:
            return False, "Kullanıcı bulunamadı."
        if unlimited:
            con.execute("UPDATE users SET status='active', is_unlimited=1, is_banned=0, expires_at=NULL WHERE id=?", (user_id,))
            con.commit()
            return True, f"{u['ad_soyad']} için sınırsız kullanım hakkı tanımlandı."
        if expire_now:
            con.execute("UPDATE users SET status='expired', is_unlimited=0, expires_at=? WHERE id=?", (time.time() - 1, user_id))
            con.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
            con.commit()
            return True, f"{u['ad_soyad']} süresi sonlandırıldı ve bot oturumu kapatıldı."
        if days is not None:
            now = time.time()
            base_time = max(now, float(u["expires_at"] or 0)) if u["status"] == "active" and u["expires_at"] else now
            new_exp = base_time + (float(days) * 86400.0)
            con.execute("UPDATE users SET status='active', is_unlimited=0, is_banned=0, expires_at=? WHERE id=?", (new_exp, user_id))
            con.commit()
            return True, f"{u['ad_soyad']} için +{days:g} gün süre eklendi."
    return False, "Geçersiz işlem."


def _user_dict(row: sqlite3.Row) -> dict:
    now = time.time()
    is_unlim = bool(row["is_unlimited"]) or row["role"] == "admin"
    is_banned = bool(row["is_banned"])
    exp = row["expires_at"]
    rem = None
    if not is_unlim and exp is not None:
        rem = max(0, int(float(exp) - now))
    allowed = (not is_banned) and (is_unlim or (row["status"] == "active" and (exp is None or now < float(exp))))
    return {
        "id": row["id"],
        "ad_soyad": row["ad_soyad"],
        "eposta": row["eposta"],
        "telefon": row["telefon"],
        "role": row["role"],
        "allowed_app": ("both" if row["role"] == "admin" else (row["allowed_app"] if "allowed_app" in row.keys() and row["allowed_app"] else "coin")),
        "status": "banned" if is_banned else row["status"],
        "is_banned": is_banned,
        "ban_reason": row["ban_reason"] or "",
        "is_unlimited": is_unlim,
        "expires_at": exp,
        "expires_str": "Sınırsız" if is_unlim else (datetime.fromtimestamp(exp).strftime("%d.%m.%Y %H:%M") if exp else "—"),
        "remaining_seconds": rem,
        "access_allowed": allowed,
        "created_str": datetime.fromtimestamp(row["created_at"]).strftime("%d.%m.%Y %H:%M"),
    }


def set_user_app_access(user_id: int, allowed_app: str) -> tuple[bool, str]:
    init_db()
    val = allowed_app if allowed_app in ("coin", "bist", "both") else "coin"
    with _conn() as con:
        u = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not u:
            return False, "Kullanıcı bulunamadı."
        con.execute("UPDATE users SET allowed_app=? WHERE id=?", (val, user_id))
        con.commit()
        etiket = {"coin": "Coin Botu", "bist": "BIST Botu", "both": "Her İki Program (BIST + Coin)"}[val]
        return True, f"{u['ad_soyad']} için program yetkisi güncellendi: {etiket}"
