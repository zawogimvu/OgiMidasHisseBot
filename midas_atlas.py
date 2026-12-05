import json
import os
import threading
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("OGIMIDAS_DATA_DIR") or BASE_DIR
DATA_FILE = os.path.join(DATA_DIR, "bot_verileri.json")
CONFIG_DEFAULT_FILE = os.path.join(BASE_DIR, "config_default.json")
MIDAS_ATLAS_URL = "https://atlas.getmidas.com/dashboard"

_STATE_LOCK = threading.Lock()


def load_default_config() -> dict:
    with open(CONFIG_DEFAULT_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def load_state() -> dict:
    defaults = load_default_config()
    with _STATE_LOCK:
        if not os.path.exists(DATA_FILE):
            state = {
                "openai_api_key": "",
                "openai_model": defaults["openai_model"],
                "risk_ayarlari": defaults["risk_ayarlari"],
                "izleme_listesi": defaults["izleme_listesi"],
                "ajanlar": defaults["ajanlar"],
                "portfoy": {
                    "nakit_tl": 500.0,
                    "pozisyonlar": {},
                    "korunan_kar_kasasi_tl": 0.0,
                    "haftalik_baslangic_bakiye_tl": 500.0,
                    "haftalik_gerceklesen_kar_tl": 0.0,
                    "haftalik_kar_hafta": datetime.now().strftime("%Y-W%W"),
                    "bakiye_son_teyit": "",
                    "bakiye_kaynak": "Yerel",
                },
                "emir_taslaklari": [],
                "midas_islem_gunlugu": [],
            }
            _write_state_unlocked(state)
            return state

        with open(DATA_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)

        for key in ["openai_model", "risk_ayarlari", "izleme_listesi", "ajanlar"]:
            if key not in state:
                state[key] = defaults[key]
        for rk, rv in defaults["risk_ayarlari"].items():
            if rk not in state["risk_ayarlari"]:
                state["risk_ayarlari"][rk] = rv
        if "portfoy" not in state or not isinstance(state["portfoy"], dict):
            state["portfoy"] = {"nakit_tl": 500.0, "pozisyonlar": {}}
        state["portfoy"].setdefault("nakit_tl", 500.0)
        state["portfoy"].setdefault("pozisyonlar", {})
        # Program her açılışında mevcut ana bakiyeyi komple trade için kullan
        state["portfoy"]["korunan_kar_kasasi_tl"] = 0.0
        state["portfoy"].setdefault("haftalik_baslangic_bakiye_tl", float(state["portfoy"].get("nakit_tl", 500.0)))
        state["portfoy"].setdefault("haftalik_gerceklesen_kar_tl", 0.0)
        week_str = datetime.now().strftime("%Y-W%W")
        if state["portfoy"].get("haftalik_kar_hafta") != week_str:
            state["portfoy"]["haftalik_kar_hafta"] = week_str
            state["portfoy"]["haftalik_gerceklesen_kar_tl"] = 0.0
        state["portfoy"].setdefault("bakiye_son_teyit", "")
        state["portfoy"].setdefault("bakiye_kaynak", "Yerel")
        if "emir_taslaklari" not in state:
            state["emir_taslaklari"] = []
        if "midas_islem_gunlugu" not in state:
            state["midas_islem_gunlugu"] = []
        if "openai_api_key" not in state:
            state["openai_api_key"] = ""
        return state


def _write_state_unlocked(state: dict) -> None:
    tmp_path = DATA_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, DATA_FILE)


def save_state(state: dict) -> None:
    with _STATE_LOCK:
        _write_state_unlocked(state)


def create_order_draft(sembol: str, karar_json: dict, ajan_sohbeti: list) -> dict:
    fiyat = float(karar_json.get("fiyat") or 0.0)
    lot_raw = float(karar_json.get("lot") or 0.0)
    lot = round(lot_raw, 6) if lot_raw > 0 else 0.0
    if lot == int(lot):
        lot = int(lot)
    toplam_tutar = round(fiyat * lot, 2)
    guven = karar_json.get("guven_puani")
    if guven is None:
        guven = karar_json.get("guven_skoru")

    taslak = {
        "id": datetime.now().strftime("%Y%m%d%H%M%S"),
        "tarih": datetime.now().strftime("%d.%m.%Y %H:%M"),
        "sembol": sembol.upper(),
        "karar": str(karar_json.get("karar", "BEKLE")).upper(),
        "emir_tipi": str(karar_json.get("emir_tipi", "LIMIT")).upper(),
        "fiyat": round(fiyat, 2),
        "lot": lot,
        "toplam_tutar_tl": toplam_tutar,
        "stop_loss": round(float(karar_json.get("stop_loss") or 0.0), 2),
        "take_profit": round(float(karar_json.get("take_profit") or 0.0), 2),
        "guven_puani": int(guven or 0),
        "kisa_ozet": karar_json.get("kisa_ozet") or karar_json.get("gerekce", ""),
        "durum": "ONAY BEKLİYOR" if str(karar_json.get("karar", "")).upper() in ["AL", "SAT"] else "BİLGİ / BEKLE",
        "ajan_sohbeti": ajan_sohbeti,
    }
    return taslak


LOCAL_CREDS_FILE = os.path.join(DATA_DIR, "midas_local_creds.json")


def save_local_midas_creds(phone: str, password: str, keep_logged_in: bool = True) -> None:
    from security_guard import encrypt_for_machine
    payload = {
        "phone_enc": encrypt_for_machine((phone or "").strip()),
        "password_enc": encrypt_for_machine(password or ""),
        "keep_logged_in": bool(keep_logged_in),
        "updated_at": datetime.now().strftime("%d.%m.%Y %H:%M"),
    }
    tmp = LOCAL_CREDS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, LOCAL_CREDS_FILE)


def load_local_midas_creds() -> dict | None:
    from security_guard import decrypt_for_machine
    if not os.path.exists(LOCAL_CREDS_FILE):
        return None
    try:
        with open(LOCAL_CREDS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        phone = decrypt_for_machine(data.get("phone_enc", ""))
        pwd = decrypt_for_machine(data.get("password_enc", ""))
        if not phone and not pwd:
            return None
        return {
            "phone": phone,
            "password": pwd,
            "keep_logged_in": bool(data.get("keep_logged_in", True)),
        }
    except Exception:
        return None


def clear_local_midas_creds() -> None:
    if os.path.exists(LOCAL_CREDS_FILE):
        try:
            os.remove(LOCAL_CREDS_FILE)
        except OSError:
            pass


def get_tradable_cash_tl(portfoy: dict) -> float:
    """Korunan kâr kasası (%50) düşüldükten sonra aktif trade için kullanılabilen nakit (TL)."""
    nakit = float(portfoy.get("nakit_tl", 0.0))
    korunan = float(portfoy.get("korunan_kar_kasasi_tl", 0.0))
    # Eğer korunan kasa nakitten büyükse (ör. harici çekim olduysa) korunanı nakitle sınırla
    etkin_korunan = min(korunan, nakit) if nakit > 0 else 0.0
    return round(max(0.0, nakit - etkin_korunan), 2)


def set_weekly_baseline(portfoy: dict, ana_bakiye_tl: float | None = None) -> float:
    """Her yeni otopilot başlangıcında mevcut ana bakiyeyi baz alır (haftalık hedef = 2x)."""
    week_str = datetime.now().strftime("%Y-W%W")
    if portfoy.get("haftalik_kar_hafta") != week_str:
        portfoy["haftalik_kar_hafta"] = week_str
        portfoy["haftalik_gerceklesen_kar_tl"] = 0.0
    bakiye = float(ana_bakiye_tl if ana_bakiye_tl is not None else portfoy.get("nakit_tl", 0.0))
    if bakiye > 0:
        portfoy["haftalik_baslangic_bakiye_tl"] = round(bakiye, 2)
    return float(portfoy.get("haftalik_baslangic_bakiye_tl", 0.0))


def record_realized_profit(portfoy: dict, net_kar_tl: float, koruma_yuzde: float = 50.0) -> dict:
    """Gerçekleşen kârı haftalık 2x hedefine işler; kârın %50'sini korur, %50'sini trade'e bırakır."""
    week_str = datetime.now().strftime("%Y-W%W")
    if portfoy.get("haftalik_kar_hafta") != week_str:
        portfoy["haftalik_kar_hafta"] = week_str
        portfoy["haftalik_gerceklesen_kar_tl"] = 0.0

    korunan_ek = 0.0
    trade_ek = 0.0
    if net_kar_tl > 0:
        oran = max(0.0, min(100.0, float(koruma_yuzde))) / 100.0
        korunan_ek = round(net_kar_tl * oran, 2)
        trade_ek = round(net_kar_tl - korunan_ek, 2)
        portfoy["korunan_kar_kasasi_tl"] = round(float(portfoy.get("korunan_kar_kasasi_tl", 0.0)) + korunan_ek, 2)

    portfoy["haftalik_gerceklesen_kar_tl"] = round(float(portfoy.get("haftalik_gerceklesen_kar_tl", 0.0)) + net_kar_tl, 2)
    return {
        "net_kar_tl": round(net_kar_tl, 2),
        "korunan_ek_tl": korunan_ek,
        "trade_ek_tl": trade_ek,
        "haftalik_toplam_kar_tl": portfoy["haftalik_gerceklesen_kar_tl"],
        "toplam_korunan_tl": float(portfoy.get("korunan_kar_kasasi_tl", 0.0)),
    }


def activate_reserve_if_depleted(portfoy: dict) -> float:
    """Aktif trade bakiyesi (< 10 TL) tükendiyse ve açık pozisyon yoksa, saklanan %50 kâr kasasını yeni analizler için devreye alır."""
    korunan = float(portfoy.get("korunan_kar_kasasi_tl", 0.0))
    if korunan < 10.0:
        return 0.0
    pozlar = portfoy.get("pozisyonlar") or {}
    acik_poz_var = any(float(v.get("lot", 0.0) or 0.0) > 1e-6 for v in pozlar.values())
    if acik_poz_var:
        return 0.0
    aktif = get_tradable_cash_tl(portfoy)
    if aktif < 10.0:
        portfoy["korunan_kar_kasasi_tl"] = 0.0
        return round(korunan, 2)
    return 0.0


def calc_net_pnl(maliyet: float, guncel_fiyat: float, lot: float, komisyon_yuzde: float = 0.20) -> dict:
    """Alış ve satış komisyonlarını (tek yön komisyon_yuzde) dahil ederek net K/Z oranını ve TL tutarını hesaplar."""
    mal = float(maliyet or 0.0)
    fiyat = float(guncel_fiyat or 0.0)
    adet = float(lot or 0.0)
    if mal <= 0 or fiyat <= 0 or adet <= 0:
        return {"net_kar_tl": 0.0, "net_kar_pct": 0.0, "komisyon_tl": 0.0}
    oran = max(0.0, float(komisyon_yuzde)) / 100.0
    alis_tutar = mal * adet
    satis_tutar = fiyat * adet
    komisyon_tl = round((alis_tutar * oran) + (satis_tutar * oran), 4)
    net_kar_tl = round((satis_tutar - alis_tutar) - komisyon_tl, 2)
    etkin_alis = alis_tutar * (1.0 + oran)
    net_kar_pct = round((net_kar_tl / etkin_alis) * 100.0, 2) if etkin_alis > 0 else 0.0
    return {
        "net_kar_tl": net_kar_tl,
        "net_kar_pct": net_kar_pct,
        "komisyon_tl": round(komisyon_tl, 2),
    }
