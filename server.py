import re
import ctypes
import os
import sys
import threading
import time
from datetime import datetime
from typing import Literal, Optional

import base64
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from security_guard import verify_runtime_integrity
from auth_db import (
    PAYMENT_INFO,
    PAYMENT_PLANS,
    get_user_by_token,
    init_db,
    list_all_users,
    list_payment_notifications,
    login_user,
    logout_token,
    register_user,
    set_user_app_access,
    set_user_ban,
    set_user_duration,
    submit_payment_notification,
)
init_db()

from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from agents import analyze_held_positions_council, generate_human_research_discussion, handle_patron_message, run_six_agents_council
from bist_data import MarketStreamWorker, get_bist_snapshot, scan_bist_watchlist
from midas_atlas import (
    clear_local_midas_creds,
    create_order_draft,
    activate_reserve_if_depleted,
    calc_net_pnl,
    get_tradable_cash_tl,
    load_local_midas_creds,
    load_state,
    record_realized_profit,
    save_local_midas_creds,
    save_state,
    set_weekly_baseline,
)
from midas_browser import MidasBrowserController
from system_doctor import SystemDoctor

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

app = FastAPI(title="OgiMidasHisseBot • VIP Terminal", version="34.0")
if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_PUBLIC_PATHS = {
    "/",
    "/favicon.ico",
    "/api/health",
    "/api/auth/me",
    "/api/auth/login",
    "/api/auth/register",
    "/api/auth/logout",
    "/api/auth/payment-notify",
}


def _require_active_license(token: str) -> dict:
    ok_sec, sec_msg = verify_runtime_integrity()
    if not ok_sec:
        raise HTTPException(status_code=500, detail=sec_msg)
    u = get_user_by_token(token or "")
    if not u or not u.get("access_allowed"):
        raise HTTPException(
            status_code=403,
            detail="E-posta kaydı ve aktif paket ödemesi olmadan program çalıştırılamaz.",
        )
    return u


@app.middleware("http")
async def license_gate_middleware(request: Request, call_next):
    path = request.url.path
    if request.method == "OPTIONS" or path in _PUBLIC_PATHS or path.startswith("/static/"):
        return await call_next(request)
    if path.startswith("/api/"):
        token = request.headers.get("X-Auth-Token") or request.query_params.get("token") or ""
        try:
            _require_active_license(token)
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={"ok": False, "detail": exc.detail})
    return await call_next(request)


def apply_process_priority(game_mode: bool) -> str:
    """Oyun Modu açıkken Windows'ta işlem önceliğini BELOW_NORMAL yaparak oyun FPS'ini korur."""
    try:
        if sys.platform == "win32":
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetCurrentProcess()
            prio = 0x00004000 if game_mode else 0x00000020
            kernel32.SetPriorityClass(handle, prio)
            return "Düşük CPU (Oyun Dostu)" if game_mode else "Normal"
        else:
            if game_mode:
                try:
                    os.nice(5)
                except Exception:
                    pass
                return "Düşük CPU (Nice)"
            return "Normal"
    except Exception:
        return "Normal"


class BotEngine:
    # Bir tarama turu bu süreyi aşarsa kilit zorla bırakılır (watchdog).
    TARAMA_MAX_SN = 300.0

    def __init__(self):
        self.state = load_state()
        self.browser = MidasBrowserController()
        self.oyun_modu = bool(self.state.get("risk_ayarlari", {}).get("oyun_modu", True))
        self.market_stream = MarketStreamWorker(interval_sec=10.0 if self.oyun_modu else 5.0)
        self.market_stream.start()
        apply_process_priority(self.oyun_modu)

        self.otopilot_aktif = False
        self.otopilot_aralik_sn = 15
        self.son_otopilot_zamani = 0.0
        self.tarama_suruyor = False
        self.tarama_baslangic = 0.0
        self._scan_thread: threading.Thread | None = None
        self.son_hata = ""
        self.tarama_sonucu: list[dict] = []
        self.son_snapshot: dict | None = None
        self.son_taslak: dict | None = (
            self.state["emir_taslaklari"][0] if self.state.get("emir_taslaklari") else None
        )
        self.kullanici_sohbeti: list[dict] = []
        self.hatali_sembol_bekleme: dict[str, float] = {}
        self.active_user_token: str = ''
        self._login_analysis_done = False
        self.demo_state = {
            "nakit_tl": 10000.0,
            "korunan_kar_kasasi_tl": 0.0,
            "haftalik_baslangic_bakiye_tl": 10000.0,
            "haftalik_gerceklesen_kar_tl": 0.0,
            "haftalik_kar_hafta": datetime.now().strftime("%Y-W%W"),
            "pozisyonlar": {},
            "gunluk": [],
            "emir_taslaklari": [],
            "son_taslak": None,
            "kullanici_sohbeti": [],
            "tarama_sonucu": [],
            "hareket_gunlugu": [],
            "otopilot_aktif": False,
            "otopilot_aralik_sn": 15,
            "son_otopilot_zamani": 0.0,
            "tarama_suruyor": False,
            "son_hata": "",
        }
        self._demo_lock = threading.Lock()
        self.admin_bist_url: str = os.environ.get('OGIMIDAS_BIST_URL', 'http://127.0.0.1:8786')
        self._scan_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._autopilot_thread = threading.Thread(target=self._autopilot_loop, daemon=True)
        self._autopilot_thread.start()
        self.doctor = SystemDoctor(self)
        self.doctor.start()

    def stop(self):
        self._stop_event.set()
        self.doctor.stop()
        self.market_stream.stop()
        self.browser.stop_browser()

    def _autopilot_loop(self):
        last_login_check = 0.0
        last_order_check = 0.0
        last_bg_analysis = 0.0
        while not self._stop_event.is_set():
            now = time.time()
            if self.browser.aktif and not self.browser.giris_yapildi and (now - last_login_check >= 2.5):
                try:
                    logged, _ = self.browser.check_login_status()
                    if logged and not self._login_analysis_done:
                        threading.Thread(target=self.run_initial_login_portfolio_analysis, daemon=True).start()
                except Exception:
                    pass
                last_login_check = now

            # 1) Takılı kalan tarama kilidini (watchdog) serbest bırak.
            if self.tarama_suruyor and self.tarama_baslangic and (now - self.tarama_baslangic) > self.TARAMA_MAX_SN:
                self.son_hata = (
                    f"Tarama {int(now - self.tarama_baslangic)} sn'yi aştı; kilit sıfırlandı, "
                    "otopilot taramaya devam ediyor."
                )
                self.tarama_suruyor = False
                self.tarama_baslangic = 0.0
                try:
                    if self._scan_lock.locked():
                        self._scan_lock.release()
                except RuntimeError:
                    pass

            # 2) Doğrulanamayan bekleyen emir kilidini süresi dolunca kaldır.
            #    (Tarayıcı kapalıyken de çalışır; aksi halde kilit sonsuza kadar kalır.)
            if self.browser.pending_order:
                try:
                    if self.browser.expire_stale_pending():
                        self._mark_pending_expired()
                except Exception as exc:
                    self.son_hata = f"Bekleyen emir kontrolü: {exc}"

            if self.browser.aktif and self.browser.pending_order and not self.tarama_suruyor:
                if now - last_order_check >= 5:
                    last_order_check = now
                    try:
                        pending = self.browser.pending_order
                        if self.browser.reconcile_pending():
                            onceki = float(self.state["portfoy"]["nakit_tl"])
                            self.verify_and_sync_balance_after_trade(onceki, "ONAY", pending.split(" ")[0])
                            for entry in self.state.get("midas_islem_gunlugu", []):
                                if entry.get("Durum", "").startswith(pending):
                                    entry["Durum"] = "Atlas’ta açık limit emri doğrulandı & bakiye senkronize edildi."
                                    entry["AtlasHata"] = False
                                    break
                            save_state(self.state)
                    except Exception as exc:
                        self.son_hata = f"Emir izleme: {exc}"
            # Kullanım süresi dolan kullanıcının otopilotunu otomatik durdur
            if self.active_user_token:
                _u = get_user_by_token(self.active_user_token)
                if not _u or not _u.get("access_allowed"):
                    self.otopilot_aktif = False
                    self.active_user_token = ""
            if self.otopilot_aktif and not self.tarama_suruyor:
                if (now - self.son_otopilot_zamani) >= self.otopilot_aralik_sn:
                    self.trigger_scan_async()
            if self.demo_state.get("otopilot_aktif") and not self.demo_state.get("tarama_suruyor"):
                if (now - float(self.demo_state.get("son_otopilot_zamani", 0.0))) >= int(self.demo_state.get("otopilot_aralik_sn", 30)):
                    self.trigger_demo_scan_async()
            # Satışı beklerken bile ajanlar yeni kazançlı hisse ve fon hedeflerini tarayıp insan gibi tartışmaya devam etsin
            if not self.tarama_suruyor and (now - last_bg_analysis >= 22.0):
                last_bg_analysis = now
                if not self.tarama_sonucu:
                    try:
                        _df_bg = scan_bist_watchlist(self.state.get("izleme_listesi", [])[:12], budget_tl=get_tradable_cash_tl(self.state["portfoy"]))
                        if not _df_bg.empty:
                            self.tarama_sonucu = _df_bg.to_dict("records")
                    except Exception:
                        pass
                if self.tarama_sonucu:
                    try:
                        disc = generate_human_research_discussion(
                            self.tarama_sonucu, self.state["portfoy"], self.state["risk_ayarlari"]
                        )
                        for m in disc:
                            self.kullanici_sohbeti.append({"role": "assistant", **m})
                        self.kullanici_sohbeti = self.kullanici_sohbeti[-30:]
                    except Exception:
                        pass
                if self.demo_state.get("tarama_sonucu") and not self.demo_state.get("tarama_suruyor"):
                    try:
                        d_disc = generate_human_research_discussion(
                            self.demo_state["tarama_sonucu"], self.demo_state, self.state["risk_ayarlari"]
                        )
                        for m in d_disc:
                            self.demo_state["kullanici_sohbeti"].append({"role": "assistant", **m})
                        self.demo_state["kullanici_sohbeti"] = self.demo_state["kullanici_sohbeti"][-30:]
                    except Exception:
                        pass
            time.sleep(0.5)

    # Günlükte "takılı" sayılan durum metinleri. Gerçek kod bu metinleri
    # farklı yazdığı için eskiden hiçbiri eşleşmiyor ve arayüz takılı kalıyordu.
    _PENDING_DURUM_ISARETLERI = (
        "Otomatik kontrol sürüyor",
        "Atlas sonucu bekleniyor",
        "Atlas sonucu doğrulanamadı",
        "Yeni emirler beklemede",
        "Emir sonucu belirsiz",
    )

    def _mark_pending_expired(self) -> None:
        """Süresi dolan bekleyen emri işlem günlüğünde de işaretle."""
        degisti = False
        for entry in self.state.get("midas_islem_gunlugu", []):
            durum = entry.get("Durum", "")
            if any(isaret in durum for isaret in self._PENDING_DURUM_ISARETLERI):
                entry["Durum"] = (
                    "Atlas sonucu doğrulanamadı; emir kilidi kaldırıldı, "
                    "tarama ve analiz devam ediyor."
                )
                entry["AtlasHata"] = True
                degisti = True
                break
        if degisti:
            save_state(self.state)

    def sync_midas_cash_first(self, sync_positions: bool = True) -> float:
        if self.browser.aktif:
            sync_res = self.browser.sync_portfolio_from_atlas()
            degisti = False
            if sync_res.get("ok") and sync_res.get("nakit_tl") is not None:
                self.state["portfoy"]["nakit_tl"] = float(sync_res["nakit_tl"])
                self.state["portfoy"]["bakiye_son_teyit"] = datetime.now().strftime("%H:%M:%S")
                self.state["portfoy"]["bakiye_kaynak"] = "Midas Canlı"
                degisti = True
            if "acik_emirler" in sync_res:
                acik = sync_res.get("acik_emirler") or []
                self.state["portfoy"]["acik_emirler"] = acik
                self.state["portfoy"]["bloke_tl"] = round(sum(float(e.get("tutar_tl", 0.0) or 0.0) for e in acik), 2)
                degisti = True
            if sync_positions and self.browser.giris_yapildi:
                pos_status = self.browser.read_all_positions_status()
                if pos_status.get("table_found"):
                    # Atlas tablosu okunduysa satılan hisseler de temizlensin
                    self.state["portfoy"]["pozisyonlar"] = pos_status.get("positions", {})
                    degisti = True
            if degisti:
                save_state(self.state)
        return float(self.state["portfoy"]["nakit_tl"])

    def run_initial_login_portfolio_analysis(self) -> None:
        """Her Midas girişi yapıldığında önce bakiye, bekleyen işlemler ve eldeki hisseleri tarayıp ajan konseyinde analiz eder."""
        if self._login_analysis_done:
            return
        self._login_analysis_done = True
        try:
            nakit = self.sync_midas_cash_first(sync_positions=True)
            pozisyonlar = self.state.get("portfoy", {}).get("pozisyonlar", {}) or {}
            held_snaps = []
            for kod, v in list(pozisyonlar.items()):
                lot = float(v.get("lot", 0))
                mal = float(v.get("maliyet", 0.0))
                if lot <= 0:
                    continue
                try:
                    snap = get_bist_snapshot(kod, include_index=False)
                    held_snaps.append({
                        "sembol": kod,
                        "lot": lot,
                        "maliyet": mal,
                        "guncel_fiyat": float(snap["son_fiyat"]),
                        "rsi14": snap.get("rsi14", 50.0),
                        "son_20g_destek": snap.get("son_20g_destek", mal),
                        "son_20g_direnc": snap.get("son_20g_direnc", mal),
                    })
                except Exception:
                    held_snaps.append({
                        "sembol": kod, "lot": lot, "maliyet": mal, "guncel_fiyat": mal,
                        "rsi14": 50.0, "son_20g_destek": mal, "son_20g_direnc": mal,
                    })

            top_scan = None
            try:
                df_scan = scan_bist_watchlist(
                    self.state.get("izleme_listesi", [])[:12],
                    budget_tl=nakit,
                    stop_loss_pct=float(self.state["risk_ayarlari"].get("varsayilan_stop_loss_yuzde", 3.0)),
                )
                if not df_scan.empty:
                    top_scan = df_scan.to_dict("records")
                    if not self.tarama_sonucu:
                        self.tarama_sonucu = top_scan
            except Exception:
                pass

            msgs = analyze_held_positions_council(
                held_snapshots=held_snaps,
                portfoy=self.state["portfoy"],
                risk=self.state["risk_ayarlari"],
                top_scan=top_scan,
            )
            for m in msgs:
                self.kullanici_sohbeti.append({"role": "assistant", **m})
            self.kullanici_sohbeti = self.kullanici_sohbeti[-30:]

            acik = self.state["portfoy"].get("acik_emirler") or []
            bloke = float(self.state["portfoy"].get("bloke_tl", 0.0) or 0.0)
            if nakit < 5.0 and acik:
                self.son_hata = (
                    f"Midas alım gücü ({nakit:.2f} TL); bekleyen {len(acik)} adet açık emirde "
                    f"~{bloke:,.2f} TL bloke görünüyor."
                )
        except Exception as exc:
            self.son_hata = f"Açılış portföy analizi hatası: {exc}" 

    def verify_and_sync_balance_after_trade(self, onceki_nakit: float, islem: str, sembol: str) -> tuple[float, str]:
        """Her AL/SAT sonrası bakiyeyi ve pozisyonları otomatik senkronize eder; ajanlar teyit için 3 aşamalı kontrol yapar."""
        if not self.browser.aktif:
            return float(self.state["portfoy"]["nakit_tl"]), "Tarayıcı kapalı; yerel bakiye korundu."
        time.sleep(1.2)
        yeni_nakit = self.sync_midas_cash_first(sync_positions=True)
        acik_emirden_teyit = sembol.upper() in (self.browser.open_orders or {})
        poz_teyit = sembol.upper() in (self.state.get("portfoy", {}).get("pozisyonlar") or {})

        if abs(yeni_nakit - onceki_nakit) < 0.01:
            time.sleep(1.5)
            yeni_nakit = self.sync_midas_cash_first(sync_positions=True)
            if abs(yeni_nakit - onceki_nakit) < 0.01:
                self.browser.ensure_clean_dashboard()
                time.sleep(0.8)
                yeni_nakit = self.sync_midas_cash_first(sync_positions=True)

        if abs(yeni_nakit - onceki_nakit) >= 0.01:
            rapor = (
                f"Ajan Bakiye & Pozisyon Teyidi ({sembol} {islem}): Bakiye güncellendi "
                f"(₺{onceki_nakit:,.2f} -> ₺{yeni_nakit:,.2f})."
            )
        elif acik_emirden_teyit:
            rapor = (
                f"Ajan Bakiye & Emir Teyidi ({sembol} {islem}): Bakiye ₺{yeni_nakit:,.2f}, "
                f"{sembol} açık limit emri Atlas'ta doğrulandı."
            )
        elif islem == "AL" and poz_teyit:
            rapor = (
                f"Ajan Bakiye & Pozisyon Teyidi ({sembol} {islem}): {sembol} portföye geçti, "
                f"güncel bakiye ₺{yeni_nakit:,.2f}."
            )
        else:
            rapor = (
                f"Ajan Bakiye Kontrolü ({sembol} {islem}): Güncel bakiye ₺{yeni_nakit:,.2f} olarak teyit edildi; "
                "limit emri gerçekleşince otomatik güncellenecek."
            )
        self.kullanici_sohbeti.append({
            "role": "assistant",
            "saat": datetime.now().strftime("%H:%M:%S"),
            "ajan_ad": "5. Risk Yönetimi Denetçisi",
            "mesaj": rapor,
        })
        return yeni_nakit, rapor

    def run_full_pipeline_once(
        self,
        sembol: str,
        apply_to_midas: bool = True,
        top_candidates: list | None = None,
        all_candidates: list | None = None,
        held_summaries: list | None = None,
        zorla_karar: str | None = None,
        zorla_lot: float | None = None,
        teknik_puan: int | None = None,
    ):
        if apply_to_midas:
            self.sync_midas_cash_first()
        nakit = get_tradable_cash_tl(self.state["portfoy"])
        snapshot = get_bist_snapshot(sembol)
        self.son_snapshot = snapshot

        sohbet, karar_json = run_six_agents_council(
            ajanlar=self.state["ajanlar"],
            snapshot=snapshot,
            portfoy=self.state["portfoy"],
            risk=self.state["risk_ayarlari"],
            top_candidates=top_candidates,
            all_candidates=all_candidates,
            held_summaries=held_summaries,
            teknik_puan=teknik_puan,
        )
        if zorla_karar in ["AL", "SAT"]:
            karar_json["karar"] = zorla_karar
        if zorla_lot and zorla_lot > 0:
            karar_json["lot"] = float(zorla_lot)

        if karar_json["karar"] == "AL" and (
            karar_json["lot"] <= 0 or karar_json["lot"] * karar_json["fiyat"] > nakit
        ):
            karar_json["karar"] = "BEKLE"
            karar_json["lot"] = 0
            karar_json["gerekce"] = f"Bakiye yetersiz ({nakit:.2f} TL); emir gönderilmedi."

        taslak = create_order_draft(sembol, karar_json, sohbet)
        self.state["emir_taslaklari"].insert(0, taslak)
        self.state["emir_taslaklari"] = self.state["emir_taslaklari"][:30]

        if not apply_to_midas:
            taslak["durum"] = "Yalnızca analiz"
            self.son_taslak = taslak
            save_state(self.state)
            return snapshot, taslak, None

        midas_sonuc = None
        midas_durum_metni = "Analiz (Emir yok)"
        tam_oto = bool(self.state.get("risk_ayarlari", {}).get("tam_otomatik_emir", True))
        if taslak["karar"] in ["AL", "SAT"]:
            if apply_to_midas and self.browser.aktif:
                ok, msg = self.browser.execute_order_on_atlas(taslak, auto_submit=tam_oto)
                midas_sonuc = (ok, msg)
                midas_durum_metni = msg
                if ok:
                    if taslak["karar"] == "SAT":
                        poz_once = (self.state.get("portfoy", {}).get("pozisyonlar") or {}).get(sembol, {})
                        mal_once = float(poz_once.get("maliyet", 0.0) or 0.0)
                        if mal_once > 0:
                            kom_pct = float(self.state["risk_ayarlari"].get("komisyon_yuzde", 0.20))
                            net_kar = calc_net_pnl(mal_once, float(taslak["fiyat"]), float(taslak["lot"]), kom_pct)["net_kar_tl"]
                            kor_pct = float(self.state["risk_ayarlari"].get("kar_koruma_yuzde", 50.0))
                            record_realized_profit(self.state["portfoy"], net_kar, koruma_yuzde=kor_pct)
                            save_state(self.state)
                    _, bakiye_rapor = self.verify_and_sync_balance_after_trade(nakit, taslak["karar"], sembol)
                    midas_durum_metni = f"{msg} | {bakiye_rapor}"
                    taslak["ajan_sohbeti"].append({
                        "saat": datetime.now().strftime("%H:%M:%S"),
                        "ajan_ad": "5. Risk Yönetimi Denetçisi (Bakiye Kontrolü)",
                        "mesaj": bakiye_rapor,
                    })
                else:
                    self.hatali_sembol_bekleme[sembol] = time.time() + 300.0
            else:
                midas_durum_metni = "Midas oturumu kapalı (Taslak)"

        self.state["midas_islem_gunlugu"].insert(
            0,
            {
                "Saat": datetime.now().strftime("%d.%m %H:%M"),
                "Hisse": taslak["sembol"],
                "İşlem": taslak["karar"],
                "Adet": taslak["lot"],
                "Fiyat": taslak["fiyat"],
                "Tutar": taslak["toplam_tutar_tl"],
                "Durum": midas_durum_metni,
                "AtlasHata": midas_sonuc is not None and (not midas_sonuc[0]) and ("zaten açık emir bulundu" not in midas_sonuc[1]),
            },
        )
        self.state["midas_islem_gunlugu"] = self.state["midas_islem_gunlugu"][:40]
        save_state(self.state)
        self.son_taslak = taslak
        return snapshot, taslak, midas_sonuc

    def check_held_positions_for_exit(self, apply_to_midas: bool = True, df_scan=None) -> list[str]:
        pozisyonlar = self.state.get("portfoy", {}).get("pozisyonlar", {})
        hedef_kar_pct = float(self.state["risk_ayarlari"].get("varsayilan_take_profit_yuzde", 2.0))
        stop_pct = float(self.state["risk_ayarlari"].get("varsayilan_stop_loss_yuzde", 3.0))
        held_summaries: list[str] = []

        en_iyi_aday = None
        if df_scan is not None and not df_scan.empty:
            uygun = df_scan[df_scan["Bütçeye Uygun"] == "Evet"] if "Bütçeye Uygun" in df_scan else df_scan
            if not uygun.empty:
                en_iyi_aday = uygun.iloc[0]

        bekleyenler = {kod for kod, until in self.hatali_sembol_bekleme.items() if until > time.time()}
        for kod, poz in list(pozisyonlar.items()):
            lot = float(poz.get("lot", 0))
            maliyet = float(poz.get("maliyet", 0.0))
            if lot <= 0 or maliyet <= 0:
                continue
            try:
                snap = get_bist_snapshot(kod, include_index=False)
                guncel = float(snap["son_fiyat"])
                kom_pct = float(self.state["risk_ayarlari"].get("komisyon_yuzde", 0.20))
                kar_yuzde = calc_net_pnl(maliyet, guncel, lot, kom_pct)["net_kar_pct"]
                held_summaries.append(f"{kod} ({lot} adet, maliyet {maliyet} -> {guncel} TL, %{kar_yuzde:+.2f})")
                neden = None
                zayif = float(snap.get("rsi14", 50.0)) > 62 or float(snap.get("ema9", 0)) < float(snap.get("ema21", 0)) or float(snap.get("macd", 0)) < float(snap.get("macd_sinyal", 0))
                if kar_yuzde >= hedef_kar_pct:
                    neden = f"Net Kâr Hedefi (+%{kar_yuzde:.2f})"
                elif 0.35 <= kar_yuzde and zayif:
                    neden = f"Ufak Pay Kâr Realizasyonu (Net +%{kar_yuzde:.2f})"
                elif kar_yuzde <= -stop_pct:
                    neden = f"Stop-Loss (%{kar_yuzde:.2f})"
                elif kar_yuzde >= 0.0 and en_iyi_aday is not None and str(en_iyi_aday["Hisse"]) != kod:
                    mevcut_puan = 55
                    if df_scan is not None and not df_scan.empty:
                        m_rows = df_scan[df_scan["Hisse"] == kod]
                        if not m_rows.empty:
                            mevcut_puan = int(m_rows.iloc[0]["Teknik Puan"])
                    aday_puan = int(en_iyi_aday["Teknik Puan"])
                    aday_gun = float(en_iyi_aday.get("Günlük (%)", 0.0))
                    if (aday_puan >= mevcut_puan + 8 or aday_puan >= 78) and aday_gun > 0:
                        neden = f"Yükselişte Değerli Coin ({en_iyi_aday['Hisse']} Puan:{aday_puan}, %{aday_gun:+.2f}) -> Kârda/Zararsız {kod} satılıyor"
                if neden and not self.browser.pending_order and kod not in bekleyenler and kod not in self.browser.open_orders:
                    self.run_full_pipeline_once(
                        kod,
                        apply_to_midas=apply_to_midas,
                        all_candidates=df_scan.head(8).to_dict("records") if df_scan is not None else None,
                        held_summaries=held_summaries,
                        zorla_karar="SAT",
                        zorla_lot=lot,
                    )
            except Exception:
                held_summaries.append(f"{kod} ({lot} adet @ {maliyet} TL)")
                continue
        return held_summaries

    def _analyze_only(self, df_scan):
        records = df_scan.to_dict("records")
        waiting = self.browser.pending_order.split(" ", 1)[0]
        candidate = next((row for row in records if row["Hisse"] != waiting), records[0])
        self.run_full_pipeline_once(
            candidate["Hisse"], apply_to_midas=False,
            top_candidates=records[:3], all_candidates=records[:8],
            teknik_puan=int(candidate["Teknik Puan"]),
        )

    def execute_scan_and_trade(self, flag_already_set: bool = False):
        if not self._scan_lock.acquire(blocking=False):
            # Kilit başka bir işlemde (ör. Atlas taslağı) tutuluyor.
            # Bayrağı açık bırakırsak arayüz sonsuza kadar "Taranıyor"da kalır.
            if flag_already_set:
                self.tarama_suruyor = False
                self.tarama_baslangic = 0.0
            return
        self.tarama_suruyor = True
        self.tarama_baslangic = time.time()
        self.son_hata = ""
        try:
            if self.browser.aktif and self.browser.open_orders and not self.browser.pending_order:
                positions = self.browser.confirmed_positions()
                if positions:
                    self.state["portfoy"]["pozisyonlar"].update(positions)
                    save_state(self.state)
                    self.browser.finish_tracking(set(positions))
            semboller = self.state.get("izleme_listesi", [])
            if not self.browser.pending_order:
                self.sync_midas_cash_first()
            serbest = activate_reserve_if_depleted(self.state["portfoy"])
            if serbest > 0:
                save_state(self.state)
                self.kullanici_sohbeti.append({
                    "role": "assistant",
                    "saat": datetime.now().strftime("%H:%M:%S"),
                    "ajan_ad": "5. Risk & Kasa Koruma Denetçisi",
                    "mesaj": f"Kalan %50 trade bakiyesi tükendi; saklanan %50 kasa (**₺{serbest:,.2f}**) yeni analizler için devreye alındı!",
                })
            mevcut_nakit = get_tradable_cash_tl(self.state["portfoy"])
            df_scan = scan_bist_watchlist(
                semboller,
                budget_tl=mevcut_nakit,
                stop_loss_pct=float(self.state["risk_ayarlari"]["varsayilan_stop_loss_yuzde"]),
            )
            if df_scan.empty:
                self.son_hata = "Borsa / Fon verisi çekilemedi."
                return

            self.tarama_sonucu = df_scan.to_dict("records")
            if self.browser.pending_order:
                self._analyze_only(df_scan)
                return
            held_summaries = self.check_held_positions_for_exit(apply_to_midas=True, df_scan=df_scan)
            if self.browser.pending_order:
                return
            mevcut_nakit = get_tradable_cash_tl(self.state["portfoy"])
            all_top = df_scan[df_scan["Bütçeye Uygun"] == "Evet"].head(5).to_dict("records") + df_scan[df_scan["Bütçeye Uygun"] != "Evet"].head(3).to_dict("records")

            uygun_df = df_scan[df_scan["Bütçeye Uygun"] == "Evet"]
            if uygun_df.empty or mevcut_nakit <= 0:
                en_iyi = str(df_scan.iloc[0]["Hisse"])
                self.run_full_pipeline_once(
                    en_iyi,
                    apply_to_midas=False,
                    top_candidates=df_scan.head(3).to_dict("records"),
                    all_candidates=all_top,
                    held_summaries=held_summaries,
                )
                acik_list = self.state.get("portfoy", {}).get("acik_emirler") or []
                bloke_tl = float(self.state.get("portfoy", {}).get("bloke_tl", 0.0) or 0.0)
                if acik_list:
                    self.son_hata = (
                        f"Midas alım gücü ({mevcut_nakit:.2f} TL); bekleyen {len(acik_list)} açık emirde "
                        f"~{bloke_tl:,.2f} TL bloke. Eldeki hisse/fonlar ve açık emirler izleniyor."
                    )
                else:
                    self.son_hata = (
                        f"Midas alım gücü ({mevcut_nakit:.2f} TL) yeni alış için yetersiz (bekleyen işlem yok); "
                        "yalnızca tarama ve eldeki hisse/fonlar izleniyor."
                    )
                return

            eldeki_kodlar = {k.upper() for k, v in self.state.get("portfoy", {}).get("pozisyonlar", {}).items() if float(v.get("lot", 0)) > 0}
            simdi_t = time.time()
            bekleyenler = {k for k, t_until in self.hatali_sembol_bekleme.items() if t_until > simdi_t}
            bekleyenler.update(self.browser.open_orders)
            max_pay_pct = float(self.state["risk_ayarlari"].get("max_tek_hisse_yuzde", 40.0))
            max_islem = float(self.state["risk_ayarlari"].get("max_islem_tl", 500.0))
            bolunmus_tavan = min(mevcut_nakit, max_islem)
            if mevcut_nakit >= 150.0:
                bolunmus_tavan = min(bolunmus_tavan, mevcut_nakit * (max_pay_pct / 100.0))

            yeni_uygun = uygun_df[
                (~uygun_df["Hisse"].isin(eldeki_kodlar))
                & (~uygun_df["Hisse"].isin(bekleyenler))
            ]
            if yeni_uygun.empty:
                self._analyze_only(df_scan)
                return
            secimler = yeni_uygun.head(3).to_dict("records")
            gmstr_top = bool(secimler and str(secimler[0].get("Hisse", "")).upper() == "GMSTR" and float(secimler[0].get("Potansiyel (%)", 0)) >= 3.0)
            if len(secimler) == 1:
                oranlar = [1.0]
            elif len(secimler) == 2:
                oranlar = [0.70, 0.30] if gmstr_top else [0.55, 0.45]
            else:
                oranlar = [0.65, 0.20, 0.15] if gmstr_top else [0.35, 0.35, 0.30]
            toplam_butce = get_tradable_cash_tl(self.state["portfoy"])
            for idx_s, secim in enumerate(secimler):
                if self.browser.pending_order:
                    break
                hedef_tl = round(toplam_butce * oranlar[idx_s], 2)
                if idx_s == len(secimler) - 1:
                    hedef_tl = min(hedef_tl, get_tradable_cash_tl(self.state["portfoy"]))
                f_coin = float(secim["Fiyat (TL)"])
                if hedef_tl < f_coin or f_coin <= 0:
                    continue
                m_coin = int(hedef_tl // f_coin)
                self.run_full_pipeline_once(
                    str(secim["Hisse"]),
                    apply_to_midas=True,
                    top_candidates=secimler,
                    all_candidates=all_top,
                    held_summaries=held_summaries,
                    zorla_karar="AL",
                    zorla_lot=m_coin,
                    teknik_puan=int(secim["Teknik Puan"]),
                )
        except Exception as exc:
            self.son_hata = f"Çalışma hatası: {exc}"
        finally:
            self.son_otopilot_zamani = time.time()
            self.tarama_suruyor = False
            self.tarama_baslangic = 0.0
            try:
                self._scan_lock.release()
            except RuntimeError:
                pass

    def _demo_log(self, adim: str, ok: bool = True) -> None:
        self.demo_state["hareket_gunlugu"].insert(0, {
            "saat": datetime.now().strftime("%H:%M:%S"),
            "adim": adim,
            "ok": ok,
        })
        self.demo_state["hareket_gunlugu"] = self.demo_state["hareket_gunlugu"][:30]

    def execute_demo_order(self, sembol: str, karar: str, lot: float, fiyat: float | None = None, kaynak: str = "Manuel") -> tuple[bool, str]:
        kod = sembol.strip().upper().removesuffix(".IS")
        if not kod or lot <= 0:
            return False, "Geçerli hisse kodu ve 0'dan büyük adet girin."
        fiyat_f = float(fiyat or 0.0)
        if fiyat_f <= 0:
            try:
                snap = get_bist_snapshot(kod, include_index=False)
                fiyat_f = float(snap["son_fiyat"])
            except Exception:
                for r in self.demo_state.get("tarama_sonucu", []):
                    if str(r.get("Hisse", "")).upper() == kod:
                        fiyat_f = float(r.get("Fiyat (TL)", 0.0))
                        break
        if fiyat_f <= 0:
            return False, f"{kod} için fiyat alınamadı; test fiyatı girin."

        tutar = round(fiyat_f * lot, 2)
        pozlar = self.demo_state["pozisyonlar"]
        if karar == "AL":
            nakit = get_tradable_cash_tl(self.demo_state)
            kom_pct = float(self.state["risk_ayarlari"].get("komisyon_yuzde", 0.20))
            alis_kom = round(tutar * (kom_pct / 100.0), 2)
            toplam_maliyet_tl = round(tutar + alis_kom, 2)
            if toplam_maliyet_tl > nakit:
                if nakit >= 10.0 and tutar <= nakit * 1.02:
                    # Komisyon ve yuvarlama payı kadar miktarı aşağı ayarla ki tam bakiye harcansın
                    import math as _math
                    lot = _math.floor(((nakit / (1.0 + kom_pct / 100.0)) / fiyat_f) * 1e6) / 1e6
                    tutar = round(fiyat_f * lot, 2)
                    alis_kom = round(tutar * (kom_pct / 100.0), 2)
                    toplam_maliyet_tl = round(tutar + alis_kom, 2)
                else:
                    msg = f"{kod} AL ({lot} adet) reddedildi: Komisyon dahil demo bakiye yetersiz (₺{nakit:,.2f} < ₺{toplam_maliyet_tl:,.2f})."
                    self._demo_log(msg, ok=False)
                    return False, msg
            self.demo_state["nakit_tl"] = round(float(self.demo_state["nakit_tl"]) - toplam_maliyet_tl, 2)
            mevcut = pozlar.get(kod, {"lot": 0.0, "maliyet": 0.0})
            eski_lot = float(mevcut.get("lot", 0.0))
            eski_mal = float(mevcut.get("maliyet", 0.0))
            yeni_lot = round(eski_lot + lot, 6)
            yeni_mal = round(((eski_lot * eski_mal) + tutar) / yeni_lot, 4 if fiyat_f < 10 else 2)
            pozlar[kod] = {"lot": yeni_lot, "maliyet": yeni_mal, "son_fiyat": fiyat_f}
            durum = f"Demo AL gerçekleşti ({kaynak}) • Aktif Trade: ₺{get_tradable_cash_tl(self.demo_state):,.2f}"
        else:
            mevcut = pozlar.get(kod)
            if not mevcut or float(mevcut.get("lot", 0.0)) + 1e-9 < lot:
                eldeki = float(mevcut.get("lot", 0.0)) if mevcut else 0.0
                msg = f"{kod} SAT ({lot} adet) reddedildi: Eldeki adet yetersiz ({eldeki} adet)."
                self._demo_log(msg, ok=False)
                return False, msg
            kalan_lot = round(float(mevcut["lot"]) - lot, 6)
            eski_mal = float(mevcut.get("maliyet", 0.0))
            kom_pct = float(self.state["risk_ayarlari"].get("komisyon_yuzde", 0.20))
            pnl = calc_net_pnl(eski_mal, fiyat_f, lot, kom_pct)
            net_kar = pnl["net_kar_tl"]
            satis_kom = round(tutar * (kom_pct / 100.0), 2)
            self.demo_state["nakit_tl"] = round(float(self.demo_state["nakit_tl"]) + tutar - satis_kom, 2)
            kor_pct = float(self.state["risk_ayarlari"].get("kar_koruma_yuzde", 50.0))
            prof = record_realized_profit(self.demo_state, net_kar, koruma_yuzde=kor_pct)
            if kalan_lot <= 1e-6:
                pozlar.pop(kod, None)
            else:
                pozlar[kod]["lot"] = kalan_lot
                pozlar[kod]["son_fiyat"] = fiyat_f
            durum = (
                f"Demo SAT ({kaynak}) • K/Z: ₺{net_kar:+,.2f} | "
                f"Korunan (%50): ₺{prof['toplam_korunan_tl']:,.2f} | "
                f"Aktif Trade: ₺{get_tradable_cash_tl(self.demo_state):,.2f}"
            )

        self.demo_state["gunluk"].insert(0, {
            "Saat": datetime.now().strftime("%d.%m %H:%M"),
            "Hisse": kod,
            "İşlem": karar,
            "Adet": lot,
            "Fiyat": round(fiyat_f, 2),
            "Tutar": tutar,
            "Durum": durum,
            "AtlasHata": False,
        })
        self.demo_state["gunluk"] = self.demo_state["gunluk"][:40]
        self._demo_log(f"{kod} {karar} | {lot} adet @ {fiyat_f:.2f} TL ({kaynak})")
        return True, durum

    def run_demo_pipeline_once(
        self,
        sembol: str,
        apply_order: bool = True,
        top_candidates: list | None = None,
        all_candidates: list | None = None,
        held_summaries: list | None = None,
        zorla_karar: str | None = None,
        zorla_lot: float | None = None,
        teknik_puan: int | None = None,
    ):
        nakit = get_tradable_cash_tl(self.demo_state)
        try:
            snapshot = get_bist_snapshot(sembol)
        except Exception:
            fiyat_fb = 100.0
            for r in self.demo_state.get("tarama_sonucu", []):
                if str(r.get("Hisse", "")).upper() == sembol.upper():
                    fiyat_fb = float(r.get("Fiyat (TL)", 100.0))
                    break
            snapshot = {
                "sembol": sembol.upper(), "son_fiyat": fiyat_fb, "rsi14": 45.0,
                "ema9": round(fiyat_fb * 1.01, 2), "ema21": round(fiyat_fb * 0.99, 2),
                "ema_kesisim": "YUKARI", "sma20": round(fiyat_fb * 0.98, 2), "sma50": round(fiyat_fb * 0.95, 2),
                "macd": 0.8, "macd_sinyal": 0.5, "son_20g_destek": round(fiyat_fb * 0.93, 2),
                "son_20g_direnc": round(fiyat_fb * 1.12, 2), "gunluk_degisim_yuzde": 1.2,
                "bes_gunluk_degisim_yuzde": 2.8, "hacim": 1400000, "ort_hacim_20": 1100000, "bist100_ozet": "Demo",
            }
        demo_portfoy = {
            "nakit_tl": float(self.demo_state["nakit_tl"]),
            "korunan_kar_kasasi_tl": float(self.demo_state.get("korunan_kar_kasasi_tl", 0.0)),
            "gunluk_gerceklesen_kar_tl": float(self.demo_state.get("gunluk_gerceklesen_kar_tl", 0.0)),
            "pozisyonlar": self.demo_state["pozisyonlar"],
            "bakiye_kaynak": "Demo Sanal Bakiye",
            "bakiye_son_teyit": datetime.now().strftime("%H:%M:%S"),
        }
        demo_risk = dict(self.state["risk_ayarlari"])
        demo_risk["max_islem_tl"] = max(float(demo_risk.get("max_islem_tl", 500)), nakit * 0.5)

        sohbet, karar_json = run_six_agents_council(
            ajanlar=self.state["ajanlar"],
            snapshot=snapshot,
            portfoy=demo_portfoy,
            risk=demo_risk,
            top_candidates=top_candidates,
            all_candidates=all_candidates,
            held_summaries=held_summaries,
            teknik_puan=teknik_puan,
        )
        if zorla_karar in ("AL", "SAT"):
            karar_json["karar"] = zorla_karar
        if zorla_lot and zorla_lot > 0:
            karar_json["lot"] = float(zorla_lot)

        taslak = create_order_draft(sembol, karar_json, sohbet)
        self.demo_state["emir_taslaklari"].insert(0, taslak)
        self.demo_state["emir_taslaklari"] = self.demo_state["emir_taslaklari"][:30]
        self.demo_state["son_taslak"] = taslak

        if apply_order and taslak["karar"] in ("AL", "SAT") and taslak["lot"] > 0:
            ok, msg = self.execute_demo_order(taslak["sembol"], taslak["karar"], taslak["lot"], taslak["fiyat"], kaynak="Demo Ajan")
            taslak["durum"] = msg if ok else f"Reddedildi: {msg}"
        else:
            taslak["durum"] = "Analiz (Emir yok)"
        return snapshot, taslak

    def execute_demo_scan_and_trade(self):
        if not self._demo_lock.acquire(blocking=False):
            return
        self.demo_state["tarama_suruyor"] = True
        self.demo_state["son_hata"] = ""
        try:
            semboller = self.state.get("izleme_listesi", [])
            serbest_d = activate_reserve_if_depleted(self.demo_state)
            if serbest_d > 0:
                msg_d = f"Kalan %50 demo trade bakiyesi tükendi; saklanan %50 kasa (₺{serbest_d:,.2f}) yeni analizler için devreye alındı!"
                self._demo_log(msg_d, ok=True)
                self.demo_state["kullanici_sohbeti"].append({
                    "role": "assistant", "saat": datetime.now().strftime("%H:%M:%S"),
                    "ajan_ad": "5. Risk & Kasa Koruma Denetçisi", "mesaj": msg_d,
                })
            mevcut_nakit = get_tradable_cash_tl(self.demo_state)
            df_scan = scan_bist_watchlist(
                semboller,
                budget_tl=mevcut_nakit,
                stop_loss_pct=float(self.state["risk_ayarlari"]["varsayilan_stop_loss_yuzde"]),
            )
            if df_scan.empty:
                # Çevrimdışı / ağ erişimsiz test ortamında örnek tarama tablosu üret
                import pandas as _pd
                import random as _rnd
                base_items = [
                    ("GMSTR", "FON", True, 225.0, 2.4, 44.0, "YUKARI", 5.8, 88),
                    ("THYAO", "HİSSE", False, 290.0, 2.1, 45.0, "YUKARI", 6.2, 85),
                    ("GLDTR", "FON", False, 310.0, 1.8, 46.0, "YUKARI", 5.0, 82),
                    ("PETKM", "HİSSE", False, 21.5, 3.0, 48.0, "Üstünde", 6.8, 80),
                    ("ASELS", "HİSSE", False, 72.4, 1.5, 50.0, "Üstünde", 5.5, 76),
                ]
                prev_map = {r["Hisse"]: float(r["Fiyat (TL)"]) for r in self.demo_state.get("tarama_sonucu", []) if r.get("Hisse")}
                rows = []
                for sym, tip, fav, base_p, chg, rsi, ema, pot, pt in base_items:
                    p_cur = prev_map.get(sym, base_p)
                    if sym in prev_map:
                        p_cur = round(p_cur * (1.0 + _rnd.uniform(-0.008, 0.022)), 2)
                    lot_c = int(mevcut_nakit // p_cur) if p_cur > 0 else 0
                    rows.append({
                        "Hisse": sym, "Tip": tip, "Favori": fav, "Fiyat (TL)": p_cur,
                        "Günlük (%)": round(chg + _rnd.uniform(-0.4, 0.8), 2), "RSI(14)": rsi,
                        "EMA9/21": ema, "Bütçeye Uygun": "Evet" if lot_c >= 1 else "Hayır (Pahalı)",
                        "Alınabilir Lot": lot_c, "Toplam Tutar (TL)": round(lot_c * p_cur, 2),
                        "%3 Stop-Loss (TL)": round(p_cur * 0.98, 2), "Potansiyel (%)": pot, "Teknik Puan": pt,
                    })
                df_scan = _pd.DataFrame(rows)

            records = df_scan.to_dict("records")
            self.demo_state["tarama_sonucu"] = records
            self._demo_log(f"Borsa & Fon demo taraması tamamlandı ({len(records)} hisse).")

            # 1) Eldeki demo pozisyonları kâr hedefi / stop-loss için kontrol et
            tp_pct = float(self.state["risk_ayarlari"].get("varsayilan_take_profit_yuzde", 2.0))
            sl_pct = float(self.state["risk_ayarlari"].get("varsayilan_stop_loss_yuzde", 3.0))
            fiyat_map = {r["Hisse"]: float(r["Fiyat (TL)"]) for r in records if r.get("Hisse")}
            held_summaries = []
            en_iyi_aday = records[0] if records else None
            for kod, poz in list(self.demo_state["pozisyonlar"].items()):
                lot = float(poz.get("lot", 0))
                mal = float(poz.get("maliyet", 0.0))
                if lot <= 0:
                    continue
                guncel = fiyat_map.get(kod, float(poz.get("son_fiyat", mal)))
                poz["son_fiyat"] = guncel
                kom_pct = float(self.state["risk_ayarlari"].get("komisyon_yuzde", 0.20))
                kz = calc_net_pnl(mal, guncel, lot, kom_pct)["net_kar_pct"]
                held_summaries.append(f"{kod} ({lot} adet, %{kz:+.2f})")
                sat_neden = False
                row_r = next((r for r in records if str(r.get("Hisse", "")).upper() == kod), {})
                zayif_d = float(row_r.get("RSI(14)", 50.0)) > 62 or str(row_r.get("EMA9/21", "")) in ("ASAGI", "Altında")
                if kz >= tp_pct or kz <= -sl_pct or (0.35 <= kz and zayif_d):
                    sat_neden = True
                elif kz >= 0.0 and en_iyi_aday is not None and str(en_iyi_aday["Hisse"]) != kod:
                    aday_puan = int(en_iyi_aday.get("Teknik Puan", 0))
                    aday_gun = float(en_iyi_aday.get("Günlük (%)", 0.0))
                    if aday_puan >= 78 and aday_gun > 0:
                        sat_neden = True
                if sat_neden:
                    self.run_demo_pipeline_once(kod, apply_order=True, all_candidates=records[:8], held_summaries=held_summaries, zorla_karar="SAT", zorla_lot=lot)

            # 2) Aktif trade bakiyesinin TAMAMINI en karli 3 coine dagit (%35 / %35 / %30)
            eldeki_kodlar = {k.upper() for k, v in self.demo_state["pozisyonlar"].items() if float(v.get("lot", 0)) > 0}
            uygun_df = df_scan[(df_scan["Bütçeye Uygun"] == "Evet") & (~df_scan["Hisse"].isin(eldeki_kodlar))]
            aktif_butce = get_tradable_cash_tl(self.demo_state)
            if uygun_df.empty or aktif_butce < 10.0:
                hedef = str(records[0]["Hisse"])
                self.run_demo_pipeline_once(hedef, apply_order=False, top_candidates=records[:3], all_candidates=records[:8], held_summaries=held_summaries)
                if aktif_butce < 10.0:
                    self.demo_state["son_hata"] = f"Aktif demo trade bakiyesi ({aktif_butce:.2f} TL) yeni alış için yetersiz."
                return
            secimler = uygun_df.head(3).to_dict("records")
            gmstr_top = bool(secimler and str(secimler[0].get("Hisse", "")).upper() == "GMSTR" and float(secimler[0].get("Potansiyel (%)", 0)) >= 3.0)
            if len(secimler) == 1:
                oranlar = [1.0]
            elif len(secimler) == 2:
                oranlar = [0.70, 0.30] if gmstr_top else [0.55, 0.45]
            else:
                oranlar = [0.65, 0.20, 0.15] if gmstr_top else [0.35, 0.35, 0.30]
            for idx_s, secim in enumerate(secimler):
                hedef_tl = round(aktif_butce * oranlar[idx_s], 2)
                if idx_s == len(secimler) - 1:
                    hedef_tl = get_tradable_cash_tl(self.demo_state)
                f_coin = float(secim["Fiyat (TL)"])
                if hedef_tl < f_coin or f_coin <= 0:
                    continue
                m_coin = int(hedef_tl // f_coin)
                self.run_demo_pipeline_once(
                    str(secim["Hisse"]),
                    apply_order=True,
                    top_candidates=secimler,
                    all_candidates=records[:8],
                    held_summaries=held_summaries,
                    zorla_karar="AL",
                    zorla_lot=m_coin,
                    teknik_puan=int(secim["Teknik Puan"]),
                )
        except Exception as exc:
            self.demo_state["son_hata"] = f"Demo tarama hatası: {exc}"
        finally:
            self.demo_state["son_otopilot_zamani"] = time.time()
            self.demo_state["tarama_suruyor"] = False
            try:
                self._demo_lock.release()
            except RuntimeError:
                pass

    def trigger_demo_scan_async(self) -> bool:
        if self.demo_state.get("tarama_suruyor"):
            return False
        self.demo_state["tarama_suruyor"] = True
        threading.Thread(target=self.execute_demo_scan_and_trade, daemon=True).start()
        return True

    def trigger_scan_async(self) -> bool:
        if self.tarama_suruyor:
            return False
        # Bayrağı thread başlamadan önce kaldır: otopilot döngüsü 0.5 sn'de bir
        # çağırdığı için aynı anda birden fazla tarama thread'i birikmesin.
        self.tarama_suruyor = True
        self.tarama_baslangic = time.time()
        t = threading.Thread(target=self.execute_scan_and_trade, kwargs={"flag_already_set": True}, daemon=True)
        self._scan_thread = t
        t.start()
        return True


shutdown_event = threading.Event()
engine = BotEngine()


class AutopilotReq(BaseModel):
    aktif: bool
    aralik_sn: Optional[int] = None


class GameModeReq(BaseModel):
    oyun_modu: bool


class PatronMsgReq(BaseModel):
    mesaj: str


class OrderDraftReq(BaseModel):
    sembol: str
    karar: Literal["AL", "SAT"]
    lot: str
    fiyat: str


class RiskReq(BaseModel):
    max_islem_tl: int
    max_tek_hisse_yuzde: float = 35.0
    min_teknik_puan: int = 65
    varsayilan_stop_loss_yuzde: float = 2.0
    varsayilan_take_profit_yuzde: float = 3.5
    haftalik_hedef_carpan: float = 2.0
    kar_koruma_yuzde: float = 50.0
    komisyon_yuzde: float = 0.20
    iz_suren_stop_aktif: bool
    tam_otomatik_emir: bool


class CashReq(BaseModel):
    nakit_tl: float


class PositionReq(BaseModel):
    kod: str
    lot: float
    maliyet: float


class WatchlistReq(BaseModel):
    semboller: list[str]


@app.get("/favicon.ico")
def serve_favicon():
    ico_path = os.path.join(BASE_DIR, "app_icon.ico")
    if os.path.exists(ico_path):
        return FileResponse(ico_path, media_type="image/x-icon")
    png_path = os.path.join(STATIC_DIR, "app_icon.png")
    if os.path.exists(png_path):
        return FileResponse(png_path, media_type="image/png")
    raise HTTPException(status_code=404)


@app.get("/", response_class=HTMLResponse)
def serve_home():
    index_path = os.path.join(STATIC_DIR, "index.html")
    if not os.path.exists(index_path):
        raise HTTPException(status_code=404, detail="UI dosyası bulunamadı.")
    with open(index_path, "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read())


@app.get("/api/health")
def api_health():
    return {"ok": True, "version": "34.1"}


@app.get("/api/state")
def api_state(x_auth_token: Optional[str] = Header(default=None)):
    auth_user = get_user_by_token(x_auth_token or "") if x_auth_token else None
    if auth_user and not auth_user.get("access_allowed") and engine.active_user_token == x_auth_token:
        engine.otopilot_aktif = False
        engine.active_user_token = ""
    fiyat_map = {r["Hisse"]: float(r["Fiyat (TL)"]) for r in engine.tarama_sonucu if r.get("Hisse") and r.get("Fiyat (TL)")}
    sl_pct = float(engine.state["risk_ayarlari"].get("varsayilan_stop_loss_yuzde", 3.0))
    tp_pct = float(engine.state["risk_ayarlari"].get("varsayilan_take_profit_yuzde", 2.0))
    poz_list = []
    ekli_kodlar = set()
    for kod, v in list((engine.state["portfoy"].get("pozisyonlar") or {}).items()):
        lot = float(v.get("lot", 0))
        mal = float(v.get("maliyet", 0.0))
        if lot <= 0:
            continue
        ekli_kodlar.add(kod.upper())
        guncel = fiyat_map.get(kod, mal)
        toplam_deger = round(lot * guncel, 2)
        kom_pct = float(engine.state["risk_ayarlari"].get("komisyon_yuzde", 0.20))
        _pnl = calc_net_pnl(mal, guncel, lot, kom_pct)
        kz_tl = _pnl["net_kar_tl"]
        kz_pct = _pnl["net_kar_pct"]
        poz_list.append({
            "sembol": kod,
            "durum": "Portföyde",
            "lot": lot,
            "maliyet": round(mal, 2),
            "guncel_fiyat": round(guncel, 2),
            "toplam_deger": toplam_deger,
            "kar_zarar_tl": kz_tl,
            "kar_zarar_pct": kz_pct,
            "komisyon_tl": _pnl["komisyon_tl"],
            "hedef": round(mal * (1 + tp_pct / 100.0), 2),
            "stop": round(mal * (1 - sl_pct / 100.0), 2),
        })
    # Midas Atlas'taki açık / bekleyen limit emirlerini de tabloda göster
    for e in list(engine.state["portfoy"].get("acik_emirler") or []):
        kod = str(e.get("sembol", "")).upper()
        if not kod or kod in ekli_kodlar:
            continue
        ekli_kodlar.add(kod)
        lot = int(e.get("adet", 0) or 0)
        mal = float(e.get("fiyat", 0.0) or 0.0)
        guncel = fiyat_map.get(kod, mal)
        toplam_deger = round(lot * guncel, 2)
        kom_pct = float(engine.state["risk_ayarlari"].get("komisyon_yuzde", 0.20))
        _pnl = calc_net_pnl(mal, guncel, lot, kom_pct)
        kz_tl = _pnl["net_kar_tl"]
        kz_pct = _pnl["net_kar_pct"]
        poz_list.append({
            "sembol": kod,
            "durum": f"Bekleyen {e.get('yon', 'AL')}",
            "lot": lot,
            "maliyet": round(mal, 2),
            "guncel_fiyat": round(guncel, 2),
            "toplam_deger": toplam_deger,
            "kar_zarar_tl": kz_tl,
            "kar_zarar_pct": kz_pct,
            "komisyon_tl": _pnl["komisyon_tl"],
            "hedef": round(mal * (1 + tp_pct / 100.0), 2),
            "stop": round(mal * (1 - sl_pct / 100.0), 2),
        })
    for kod, summary in list((engine.browser.open_orders or {}).items()):
        if kod.upper() in ekli_kodlar:
            continue
        m_ord = re.search(r"\|\s*(\d+)\s*adet\s*@\s*([0-9\.]+)\s*TL", str(summary))
        if not m_ord:
            continue
        lot = int(m_ord.group(1))
        mal = float(m_ord.group(2))
        guncel = fiyat_map.get(kod, mal)
        toplam_deger = round(lot * guncel, 2)
        kom_pct = float(engine.state["risk_ayarlari"].get("komisyon_yuzde", 0.20))
        _pnl = calc_net_pnl(mal, guncel, lot, kom_pct)
        kz_tl = _pnl["net_kar_tl"]
        kz_pct = _pnl["net_kar_pct"]
        poz_list.append({
            "sembol": kod,
            "durum": "Açık Emir",
            "lot": lot,
            "maliyet": round(mal, 2),
            "guncel_fiyat": round(guncel, 2),
            "toplam_deger": toplam_deger,
            "kar_zarar_tl": kz_tl,
            "kar_zarar_pct": kz_pct,
            "komisyon_tl": _pnl["komisyon_tl"],
            "hedef": round(mal * (1 + tp_pct / 100.0), 2),
            "stop": round(mal * (1 - sl_pct / 100.0), 2),
        })
    portfoy_out = dict(engine.state["portfoy"])
    portfoy_out["pozisyon_listesi"] = poz_list
    portfoy_out["aktif_trade_bakiyesi_tl"] = get_tradable_cash_tl(engine.state["portfoy"])
    carpan = float(engine.state["risk_ayarlari"].get("haftalik_hedef_carpan", 2.0))
    bas_bakiye = float(portfoy_out.get("haftalik_baslangic_bakiye_tl") or portfoy_out.get("nakit_tl", 0.0))
    haf_hedef = round(bas_bakiye * carpan, 2)
    haf_kar = float(portfoy_out.get("haftalik_gerceklesen_kar_tl", 0.0))
    portfoy_out["haftalik_hedef_tl"] = haf_hedef
    portfoy_out["haftalik_kalan_hedef_tl"] = max(0.0, round(haf_hedef - haf_kar, 2))
    return {
        "piyasa": engine.market_stream.get_latest(),
        "portfoy": portfoy_out,
        "risk": engine.state["risk_ayarlari"],
        "izleme_listesi": engine.state["izleme_listesi"],
        "gunluk": engine.state.get("midas_islem_gunlugu", [])[:20],
        "tarama_sonucu": engine.tarama_sonucu,
        "son_taslak": engine.son_taslak,
        "kullanici_sohbeti": engine.kullanici_sohbeti[-20:],
        "otopilot_aktif": engine.otopilot_aktif,
        "otopilot_aralik_sn": engine.otopilot_aralik_sn,
        "tarama_suruyor": engine.tarama_suruyor,
        "son_tur": engine.son_otopilot_zamani,
        "oyun_modu": engine.oyun_modu,
        "son_hata": engine.son_hata,
        "auth_user": auth_user,
        "doctor": engine.doctor.get_status(),
        "browser": {
            "aktif": engine.browser.aktif,
            "headless_mod": engine.browser.headless_mod,
            "giris_yapildi": engine.browser.giris_yapildi,
            "has_saved_session": engine.browser.has_saved_session(),
            "son_durum": engine.browser.son_durum,
            "hareket_gunlugu": engine.browser.hareket_gunlugu[:10],
            "pending_order": engine.browser.pending_order,
            "pending_age_sn": round(engine.browser.pending_age(), 1),
            "tracked": list(engine.browser.open_orders.values()),
            "checking": bool(engine.browser.pending_order and os.path.isfile(os.path.join(BASE_DIR, "midas_bekleyen_emir.txt"))),
        },
    }


@app.get("/api/screenshot")
def api_screenshot(after: int = 0):
    browser = engine.browser
    browser.preview_until = time.monotonic() + 3.0
    frame = browser.preview if browser.aktif else None
    headers = {"Cache-Control": "no-store"}
    if not frame:
        return Response(status_code=204, headers=headers)
    version, captured_at, image = frame
    headers["X-Frame-Version"] = str(version)
    headers["X-Frame-Age-Ms"] = str(max(0, int((time.time() - captured_at) * 1000)))
    if version == after:
        return Response(status_code=204, headers=headers)
    return Response(image, media_type="image/jpeg", headers=headers)


@app.post("/api/browser/prepare-order")
def api_prepare_order(req: OrderDraftReq):
    if not engine.browser.aktif or not engine.browser.giris_yapildi:
        raise HTTPException(status_code=409, detail="Taslağı incelemek için önce bot içindeki Midas oturumuna giriş yapın.")
    if not engine._scan_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Devam eden tarama bittikten sonra tekrar deneyin.")
    try:
        engine.otopilot_aktif = False
        ok, msg = engine.browser.execute_order_on_atlas((req.model_dump() if hasattr(req, "model_dump") else req.dict()), auto_submit=False)
        return {"ok": ok, "msg": msg}
    finally:
        engine._scan_lock.release()


@app.post("/api/browser/acknowledge-order")
def api_acknowledge_order():
    if engine.tarama_suruyor:
        raise HTTPException(status_code=409, detail="Devam eden tarama bittikten sonra tekrar deneyin.")
    engine.browser.acknowledge_order()
    return {"ok": True, "msg": "Emir kontrolü kaydedildi."}


@app.post("/api/browser/clear-pending")
def api_clear_pending():
    """Takılı kalan 'otomatik kontrol sürüyor' kilidini elle kaldırır."""
    engine.browser.clear_pending("Bekleyen emir kilidi kullanıcı tarafından kaldırıldı.")
    engine._mark_pending_expired()
    return {"ok": True, "msg": "Bekleyen emir kilidi kaldırıldı; tarama devam ediyor."}


@app.post("/api/scan-now")
def api_scan_now():
    started = engine.trigger_scan_async()
    return {"ok": True, "started": started}


@app.post("/api/autopilot/toggle")
def api_autopilot_toggle(req: AutopilotReq):
    engine.otopilot_aktif = req.aktif
    if req.aralik_sn is not None and req.aralik_sn >= 10:
        engine.otopilot_aralik_sn = int(req.aralik_sn)
    if req.aktif:
        set_weekly_baseline(engine.state["portfoy"])
        save_state(engine.state)
        engine.son_otopilot_zamani = 0.0
    return {"ok": True, "otopilot_aktif": engine.otopilot_aktif, "aralik_sn": engine.otopilot_aralik_sn}


@app.post("/api/game-mode/toggle")
def api_game_mode_toggle(req: GameModeReq):
    engine.oyun_modu = req.oyun_modu
    engine.state["risk_ayarlari"]["oyun_modu"] = req.oyun_modu
    save_state(engine.state)
    engine.market_stream.set_interval(10.0 if req.oyun_modu else 5.0)
    prio_txt = apply_process_priority(req.oyun_modu)
    return {"ok": True, "oyun_modu": engine.oyun_modu, "priority": prio_txt}


@app.post("/api/sync-cash")
def api_sync_cash():
    nakit = engine.sync_midas_cash_first(sync_positions=True)
    return {
        "ok": True,
        "nakit_tl": nakit,
        "bakiye_son_teyit": engine.state["portfoy"].get("bakiye_son_teyit", ""),
        "bakiye_kaynak": engine.state["portfoy"].get("bakiye_kaynak", "Yerel"),
    }


@app.get("/api/doctor/status")
def api_doctor_status():
    return engine.doctor.get_status()


@app.post("/api/doctor/repair")
def api_doctor_repair():
    return engine.doctor.force_full_repair()


@app.post("/api/doctor/dns-refresh")
def api_doctor_dns_refresh():
    from dns_resolver import prepare_dns_resolution
    res = prepare_dns_resolution()
    return res


@app.post("/api/browser/start-login")
def api_browser_start_login():
    ok, msg = engine.browser.start_browser(headless=True)
    if ok:
        engine.browser.take_screenshot()
    return {"ok": ok, "msg": msg}


@app.post("/api/browser/start-headless")
def api_browser_start_headless():
    ok, msg = engine.browser.start_browser(headless=True)
    if ok:
        engine.browser.take_screenshot()
    return {"ok": ok, "msg": msg}


@app.post("/api/browser/switch-headless")
def api_browser_switch_headless():
    ok, msg = engine.browser.start_browser(headless=True)
    if ok:
        engine.browser.take_screenshot()
    return {"ok": ok, "msg": msg}


class BrowserInteractReq(BaseModel):
    action: Literal["click", "type", "key", "reload"]
    x: Optional[float] = None
    y: Optional[float] = None
    text: Optional[str] = None
    submit_enter: bool = False
    key: Optional[str] = None


class MidasLoginReq(BaseModel):
    phone: str
    password: str
    remember: bool = True


class MidasSmsReq(BaseModel):
    code: str


@app.get("/api/browser/saved-creds")
def api_browser_get_saved_creds():
    creds = load_local_midas_creds()
    if not creds:
        return {"has_creds": False}
    return {"has_creds": True, **creds}


@app.delete("/api/browser/saved-creds")
def api_browser_delete_saved_creds():
    clear_local_midas_creds()
    return {"ok": True}


@app.post("/api/browser/login-credentials")
def api_browser_login_credentials(req: MidasLoginReq):
    if req.remember:
        save_local_midas_creds(req.phone, req.password, keep_logged_in=True)
    else:
        clear_local_midas_creds()
    res = engine.browser.login_with_credentials(req.phone, req.password)
    if res.get("stage") == "logged_in":
        engine._login_analysis_done = False
        threading.Thread(target=engine.run_initial_login_portfolio_analysis, daemon=True).start()
    return res


@app.post("/api/browser/submit-sms")
def api_browser_submit_sms(req: MidasSmsReq):
    res = engine.browser.submit_sms_code(req.code)
    if res.get("stage") == "logged_in":
        engine._login_analysis_done = False
        threading.Thread(target=engine.run_initial_login_portfolio_analysis, daemon=True).start()
    return res


@app.post("/api/browser/interact")
def api_browser_interact(req: BrowserInteractReq):
    if req.action == "click" and req.x is not None and req.y is not None:
        ok, msg = engine.browser.interact_click(req.x, req.y)
        return {"ok": ok, "msg": msg}
    if req.action == "type":
        ok, msg = engine.browser.interact_type(req.text or "", submit_enter=req.submit_enter)
        return {"ok": ok, "msg": msg}
    if req.action == "key":
        ok, msg = engine.browser.interact_key(req.key or "Enter")
        return {"ok": ok, "msg": msg}
    if req.action == "reload":
        ok, msg = engine.browser.reload_page()
        return {"ok": ok, "msg": msg}
    return {"ok": False, "msg": "Geçersiz etkileşim isteği."}


@app.post("/api/browser/stop")
def api_browser_stop():
    engine.browser.stop_browser()
    return {"ok": True, "msg": "Tarayıcı kapatıldı (oturum korundu)."}


@app.post("/api/browser/screenshot")
def api_browser_screenshot():
    ok = engine.browser.take_screenshot()
    return {"ok": ok, "msg": "Ekran görüntüsü yenilendi." if ok else "Atlas oturumu veya görüntüsü hazır değil."}


@app.post("/api/patron-message")
def api_patron_message(req: PatronMsgReq):
    msg = req.mesaj.strip()
    if not msg:
        return {"ok": False}
    engine.kullanici_sohbeti.append({"role": "user", "saat": datetime.now().strftime("%H:%M:%S"), "mesaj": msg})
    engine.sync_midas_cash_first()

    hedef_snap = engine.son_snapshot
    for kelime in msg.upper().replace("?", "").replace(",", " ").split():
        if kelime.isalpha() and 4 <= len(kelime) <= 5 and kelime in engine.state.get("izleme_listesi", []):
            try:
                hedef_snap = get_bist_snapshot(kelime, include_index=False)
            except Exception:
                pass
            break

    tarama_ozet = engine.tarama_sonucu[:5] if engine.tarama_sonucu else None
    res = handle_patron_message(
        mesaj=msg,
        portfoy=engine.state["portfoy"],
        risk=engine.state["risk_ayarlari"],
        izleme_listesi=engine.state.get("izleme_listesi", []),
        snapshot=hedef_snap,
        tarama_ozet=tarama_ozet,
    )
    for y in res.get("yanitlar", []):
        engine.kullanici_sohbeti.append({
            "role": "assistant",
            "saat": y.get("saat", datetime.now().strftime("%H:%M:%S")),
            "ajan_ad": y["ajan_ad"],
            "mesaj": y["mesaj"],
        })

    aks = res.get("aksiyon")
    if aks == "AYAR_TP":
        engine.state["risk_ayarlari"]["varsayilan_take_profit_yuzde"] = float(res["deger"])
        save_state(engine.state)
    elif aks == "AYAR_SL":
        engine.state["risk_ayarlari"]["varsayilan_stop_loss_yuzde"] = float(res["deger"])
        save_state(engine.state)
    elif aks == "OTOPILOT_DURDUR":
        engine.otopilot_aktif = False
    elif aks == "OTOPILOT_BASLAT":
        engine.otopilot_aktif = True
        engine.son_otopilot_zamani = 0.0
    elif aks in ["AL_EMRI", "SAT_EMRI"] and res.get("sembol"):
        karar_tip = "AL" if aks == "AL_EMRI" else "SAT"

        def _run_cmd():
            _, _, m_res = engine.run_full_pipeline_once(
                res["sembol"],
                apply_to_midas=True,
                all_candidates=engine.tarama_sonucu[:8] if engine.tarama_sonucu else None,
                zorla_karar=karar_tip,
                zorla_lot=res.get("lot"),
            )
            if m_res:
                engine.kullanici_sohbeti.append({
                    "role": "assistant",
                    "saat": datetime.now().strftime("%H:%M:%S"),
                    "ajan_ad": "6. Baş Koordinatör",
                    "mesaj": f"Midas sonucu: {m_res[1]}",
                })

        threading.Thread(target=_run_cmd, daemon=True).start()

    return {"ok": True}


@app.post("/api/settings/risk")
def api_settings_risk(req: RiskReq):
    engine.state["risk_ayarlari"]["max_islem_tl"] = req.max_islem_tl
    engine.state["risk_ayarlari"]["max_tek_hisse_yuzde"] = req.max_tek_hisse_yuzde
    engine.state["risk_ayarlari"]["min_teknik_puan"] = req.min_teknik_puan
    engine.state["risk_ayarlari"]["varsayilan_stop_loss_yuzde"] = req.varsayilan_stop_loss_yuzde
    engine.state["risk_ayarlari"]["varsayilan_take_profit_yuzde"] = req.varsayilan_take_profit_yuzde
    engine.state["risk_ayarlari"]["haftalik_hedef_carpan"] = req.haftalik_hedef_carpan
    engine.state["risk_ayarlari"]["kar_koruma_yuzde"] = req.kar_koruma_yuzde
    engine.state["risk_ayarlari"]["komisyon_yuzde"] = req.komisyon_yuzde
    engine.state["risk_ayarlari"]["iz_suren_stop_aktif"] = req.iz_suren_stop_aktif
    engine.state["risk_ayarlari"]["tam_otomatik_emir"] = req.tam_otomatik_emir
    save_state(engine.state)
    return {"ok": True}


@app.post("/api/settings/cash")
def api_settings_cash(req: CashReq):
    engine.state["portfoy"]["nakit_tl"] = float(req.nakit_tl)
    save_state(engine.state)
    return {"ok": True}


@app.post("/api/settings/position")
def api_settings_position(req: PositionReq):
    kod = req.kod.strip().upper()
    if not kod:
        return {"ok": False}
    if req.lot <= 0:
        engine.state["portfoy"]["pozisyonlar"].pop(kod, None)
    else:
        engine.state["portfoy"]["pozisyonlar"][kod] = {"lot": float(req.lot), "maliyet": float(req.maliyet)}
    save_state(engine.state)
    return {"ok": True}


@app.post("/api/settings/watchlist")
def api_settings_watchlist(req: WatchlistReq):
    engine.state["izleme_listesi"] = [s.strip().upper() for s in req.semboller if s.strip()]
    save_state(engine.state)
    return {"ok": True}


@app.post("/api/shutdown")
def api_shutdown():
    shutdown_event.set()
    return {"ok": True}


class RegisterReq(BaseModel):
    ad_soyad: str
    eposta: str
    telefon: str
    sifre: str


class LoginReq(BaseModel):
    eposta: str
    sifre: str


class PaymentNotifyReq(BaseModel):
    gonderen_ad_soyad: str
    gonderen_eposta: str
    plan_id: str = '30d'
    dekont_filename: str
    dekont_base64: str


@app.get("/api/auth/me")
def api_auth_me(x_auth_token: Optional[str] = Header(default=None)):
    if not x_auth_token:
        return {"authenticated": False, "payment_info": PAYMENT_INFO, "payment_plans": list(PAYMENT_PLANS.values())}
    user = get_user_by_token(x_auth_token)
    if not user:
        if engine.active_user_token == x_auth_token:
            engine.otopilot_aktif = False
            engine.active_user_token = ""
        return {"authenticated": False, "expired": True, "payment_info": PAYMENT_INFO, "payment_plans": list(PAYMENT_PLANS.values())}
    if user.get("access_allowed"):
        engine.active_user_token = x_auth_token
    elif engine.active_user_token == x_auth_token:
        engine.otopilot_aktif = False
        engine.active_user_token = ""
    return {"authenticated": True, "user": user, "payment_info": PAYMENT_INFO, "payment_plans": list(PAYMENT_PLANS.values())}


@app.post("/api/auth/register")
def api_auth_register(req: RegisterReq):
    ok, msg, user = register_user(req.ad_soyad, req.eposta, req.telefon, req.sifre)
    return {"ok": ok, "msg": msg, "user": user, "payment_info": PAYMENT_INFO, "payment_plans": list(PAYMENT_PLANS.values())}


@app.post("/api/auth/login")
def api_auth_login(req: LoginReq):
    ok, msg, user = login_user(req.eposta, req.sifre)
    if ok and user and user.get("access_allowed"):
        engine.active_user_token = user["token"]
    return {"ok": ok, "msg": msg, "user": user, "payment_info": PAYMENT_INFO, "payment_plans": list(PAYMENT_PLANS.values())}


@app.post("/api/auth/logout")
def api_auth_logout(x_auth_token: Optional[str] = Header(default=None)):
    if x_auth_token == engine.active_user_token:
        engine.otopilot_aktif = False
        engine.active_user_token = ""
    logout_token(x_auth_token or "")
    return {"ok": True}


@app.post("/api/auth/payment-notify")
def api_auth_payment_notify(req: PaymentNotifyReq, x_auth_token: Optional[str] = Header(default=None)):
    user = get_user_by_token(x_auth_token or "")
    if not user:
        raise HTTPException(status_code=401, detail="Önce giriş yapın veya kayıt olun.")
    b64 = req.dekont_base64.split(",", 1)[-1]
    try:
        raw = base64.b64decode(b64)
    except Exception:
        return {"ok": False, "msg": "Dekont dosyası okunamadı."}
    ok, msg = submit_payment_notification(
        user_id=user["id"],
        gonderen_ad_soyad=req.gonderen_ad_soyad,
        gonderen_eposta=req.gonderen_eposta,
        plan_id=req.plan_id,
        dekont_bytes=raw,
        orig_filename=req.dekont_filename,
    )
    updated = get_user_by_token(x_auth_token or "")
    if ok and updated and updated.get("access_allowed"):
        engine.active_user_token = x_auth_token or ""
    return {"ok": ok, "msg": msg, "user": updated}


class DemoOrderReq(BaseModel):
    sembol: str
    karar: Literal["AL", "SAT"]
    lot: float
    fiyat: Optional[float] = None


class DemoAnalyzeReq(BaseModel):
    sembol: str


class DemoResetReq(BaseModel):
    nakit_tl: float = 10000.0


class DemoAutopilotReq(BaseModel):
    aktif: bool
    aralik_sn: Optional[int] = None


class DemoPatronReq(BaseModel):
    mesaj: str


@app.get("/api/demo/state")
def api_demo_state():
    fiyat_map = {r["Hisse"]: float(r["Fiyat (TL)"]) for r in engine.demo_state.get("tarama_sonucu", []) if r.get("Hisse") and r.get("Fiyat (TL)")}
    sl_pct = float(engine.state["risk_ayarlari"].get("varsayilan_stop_loss_yuzde", 3.0))
    tp_pct = float(engine.state["risk_ayarlari"].get("varsayilan_take_profit_yuzde", 2.0))
    poz_list = []
    for kod, v in list((engine.demo_state.get("pozisyonlar") or {}).items()):
        lot = float(v.get("lot", 0))
        mal = float(v.get("maliyet", 0.0))
        if lot <= 0:
            continue
        guncel = float(fiyat_map.get(kod) or v.get("son_fiyat") or mal)
        toplam_deger = round(lot * guncel, 2)
        kom_pct = float(engine.state["risk_ayarlari"].get("komisyon_yuzde", 0.20))
        _pnl = calc_net_pnl(mal, guncel, lot, kom_pct)
        kz_tl = _pnl["net_kar_tl"]
        kz_pct = _pnl["net_kar_pct"]
        poz_list.append({
            "sembol": kod,
            "durum": "Demo Portföy",
            "lot": lot,
            "maliyet": round(mal, 2),
            "guncel_fiyat": round(guncel, 2),
            "toplam_deger": toplam_deger,
            "kar_zarar_tl": kz_tl,
            "kar_zarar_pct": kz_pct,
            "komisyon_tl": _pnl["komisyon_tl"],
            "hedef": round(mal * (1 + tp_pct / 100.0), 2),
            "stop": round(mal * (1 - sl_pct / 100.0), 2),
        })
    carpan = float(engine.state["risk_ayarlari"].get("haftalik_hedef_carpan", 2.0))
    bas_bakiye = float(engine.demo_state.get("haftalik_baslangic_bakiye_tl") or engine.demo_state.get("nakit_tl", 0.0))
    haf_hedef = round(bas_bakiye * carpan, 2)
    haf_kar = float(engine.demo_state.get("haftalik_gerceklesen_kar_tl", 0.0))
    return {
        "piyasa": engine.market_stream.get_latest(),
        "nakit_tl": round(float(engine.demo_state["nakit_tl"]), 2),
        "aktif_trade_bakiyesi_tl": get_tradable_cash_tl(engine.demo_state),
        "korunan_kar_kasasi_tl": round(float(engine.demo_state.get("korunan_kar_kasasi_tl", 0.0)), 2),
        "haftalik_baslangic_bakiye_tl": round(bas_bakiye, 2),
        "haftalik_gerceklesen_kar_tl": round(haf_kar, 2),
        "haftalik_hedef_tl": haf_hedef,
        "haftalik_kalan_hedef_tl": max(0.0, round(haf_hedef - haf_kar, 2)),
        "pozisyon_listesi": poz_list,
        "gunluk": engine.demo_state["gunluk"][:20],
        "tarama_sonucu": engine.demo_state["tarama_sonucu"],
        "son_taslak": engine.demo_state["son_taslak"],
        "kullanici_sohbeti": engine.demo_state["kullanici_sohbeti"][-20:],
        "hareket_gunlugu": engine.demo_state["hareket_gunlugu"][:10],
        "otopilot_aktif": engine.demo_state["otopilot_aktif"],
        "otopilot_aralik_sn": engine.demo_state["otopilot_aralik_sn"],
        "tarama_suruyor": engine.demo_state["tarama_suruyor"],
        "son_tur": engine.demo_state["son_otopilot_zamani"],
        "son_hata": engine.demo_state["son_hata"],
    }


@app.get("/api/demo/price/{sembol}")
def api_demo_price(sembol: str):
    kod = sembol.strip().upper().removesuffix(".IS")
    if not kod:
        return {"ok": False, "msg": "Hisse veya fon kodu girin."}
    for r in engine.demo_state.get("tarama_sonucu", []) + engine.tarama_sonucu:
        if str(r.get("Hisse", "")).upper() == kod and r.get("Fiyat (TL)"):
            return {"ok": True, "sembol": kod, "fiyat": float(r["Fiyat (TL)"])}
    try:
        snap = get_bist_snapshot(kod, include_index=False)
        return {"ok": True, "sembol": kod, "fiyat": float(snap["son_fiyat"])}
    except Exception as exc:
        return {"ok": False, "sembol": kod, "msg": f"Fiyat alınamadı ({exc}); test fiyatı girebilirsiniz."}


@app.post("/api/demo/scan-now")
def api_demo_scan_now():
    started = engine.trigger_demo_scan_async()
    return {"ok": True, "started": started}


@app.post("/api/demo/autopilot")
def api_demo_autopilot(req: DemoAutopilotReq):
    engine.demo_state["otopilot_aktif"] = req.aktif
    if req.aralik_sn is not None and req.aralik_sn >= 10:
        engine.demo_state["otopilot_aralik_sn"] = int(req.aralik_sn)
    if req.aktif:
        set_weekly_baseline(engine.demo_state)
        engine.demo_state["son_otopilot_zamani"] = 0.0
    return {"ok": True, "otopilot_aktif": engine.demo_state["otopilot_aktif"], "aralik_sn": engine.demo_state["otopilot_aralik_sn"]}


@app.post("/api/demo/order")
def api_demo_order(req: DemoOrderReq):
    ok, msg = engine.execute_demo_order(req.sembol, req.karar, req.lot, req.fiyat, kaynak="Demo Manuel")
    return {"ok": ok, "msg": msg, "nakit_tl": engine.demo_state["nakit_tl"]}


@app.post("/api/demo/analyze")
def api_demo_analyze(req: DemoAnalyzeReq):
    kod = req.sembol.strip().upper().removesuffix(".IS")
    if not kod:
        return {"ok": False, "msg": "Hisse veya fon kodu girin."}
    _, taslak = engine.run_demo_pipeline_once(kod, apply_order=False)
    return {"ok": True, "taslak": taslak}


@app.post("/api/demo/patron-message")
def api_demo_patron_message(req: DemoPatronReq):
    msg = req.mesaj.strip()
    if not msg:
        return {"ok": False}
    engine.demo_state["kullanici_sohbeti"].append({"role": "user", "saat": datetime.now().strftime("%H:%M:%S"), "mesaj": msg})
    demo_portfoy = {
        "nakit_tl": engine.demo_state["nakit_tl"],
        "pozisyonlar": engine.demo_state["pozisyonlar"],
        "bakiye_kaynak": "Demo Sanal Bakiye",
        "bakiye_son_teyit": datetime.now().strftime("%H:%M:%S"),
    }
    res = handle_patron_message(
        mesaj=msg,
        portfoy=demo_portfoy,
        risk=engine.state["risk_ayarlari"],
        izleme_listesi=engine.state.get("izleme_listesi", []),
        snapshot=None,
        tarama_ozet=engine.demo_state.get("tarama_sonucu", [])[:5] or None,
    )
    for y in res.get("yanitlar", []):
        engine.demo_state["kullanici_sohbeti"].append({
            "role": "assistant",
            "saat": y.get("saat", datetime.now().strftime("%H:%M:%S")),
            "ajan_ad": y["ajan_ad"],
            "mesaj": y["mesaj"],
        })
    aks = res.get("aksiyon")
    if aks == "OTOPILOT_DURDUR":
        engine.demo_state["otopilot_aktif"] = False
    elif aks == "OTOPILOT_BASLAT":
        engine.demo_state["otopilot_aktif"] = True
        engine.demo_state["son_otopilot_zamani"] = 0.0
    elif aks in ("AL_EMRI", "SAT_EMRI") and res.get("sembol"):
        karar_tip = "AL" if aks == "AL_EMRI" else "SAT"
        _, taslak = engine.run_demo_pipeline_once(
            res["sembol"],
            apply_order=True,
            zorla_karar=karar_tip,
            zorla_lot=res.get("lot"),
        )
        engine.demo_state["kullanici_sohbeti"].append({
            "role": "assistant",
            "saat": datetime.now().strftime("%H:%M:%S"),
            "ajan_ad": "6. Baş Koordinatör (Demo)",
            "mesaj": f"Demo işlem sonucu: {taslak['durum']}",
        })
    return {"ok": True}


@app.post("/api/demo/simulate-tick")
def api_demo_simulate_tick():
    import random as _rnd
    pozlar = engine.demo_state.get("pozisyonlar") or {}
    if not pozlar:
        engine.trigger_demo_scan_async()
        return {"ok": True, "msg": "Demo portföy boş; gerçekçi tarama ve alım başlatıldı."}
    degisen = []
    for kod, v in list(pozlar.items()):
        cur = float(v.get("son_fiyat") or v.get("maliyet") or 100.0)
        oran = _rnd.uniform(-0.015, 0.038)
        yeni = round(cur * (1.0 + oran), 2)
        v["son_fiyat"] = yeni
        degisen.append(f"{kod}: ₺{yeni:,.2f} (%{oran*100:+.2f})")
    engine._demo_log("Seans hareketi güncellendi: " + ", ".join(degisen))
    engine.trigger_demo_scan_async()
    return {"ok": True, "msg": "Fiyatlar güncellendi ve ajanlar değerlendiriyor: " + ", ".join(degisen)}


@app.post("/api/demo/reset")
def api_demo_reset(req: DemoResetReq):
    engine.demo_state = {
        "nakit_tl": max(0.0, float(req.nakit_tl)),
        "korunan_kar_kasasi_tl": 0.0,
        "haftalik_baslangic_bakiye_tl": max(0.0, float(req.nakit_tl)),
        "haftalik_gerceklesen_kar_tl": 0.0,
        "haftalik_kar_hafta": datetime.now().strftime("%Y-W%W"),
        "pozisyonlar": {},
        "gunluk": [],
        "emir_taslaklari": [],
        "son_taslak": None,
        "kullanici_sohbeti": [],
        "tarama_sonucu": [],
        "hareket_gunlugu": [],
        "otopilot_aktif": False,
        "otopilot_aralik_sn": 15,
        "son_otopilot_zamani": 0.0,
        "tarama_suruyor": False,
        "son_hata": "",
    }
    return {"ok": True, "msg": f"Demo terminal ₺{engine.demo_state['nakit_tl']:,.2f} ile sıfırlandı."}


def _require_admin(x_auth_token: Optional[str]) -> dict:
    u = get_user_by_token(x_auth_token or "")
    if not u or u.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Bu işlem için yönetici yetkisi gereklidir.")
    return u


def _fetch_remote_bist_summary(bist_url: str) -> dict:
    import urllib.request as _ur
    import json as _js
    base = (bist_url or "").strip().rstrip("/")
    if not base:
        return {"online": False, "url": ""}
    try:
        with _ur.urlopen(f"{base}/api/state", timeout=1.5) as resp:
            st = _js.loads(resp.read().decode("utf-8"))
        port = st.get("portfoy") or {}
        return {
            "online": True,
            "url": base,
            "otopilot_aktif": bool(st.get("otopilot_aktif")),
            "nakit_tl": float(port.get("nakit_tl", 0.0)),
            "pozisyon_sayisi": len(port.get("pozisyon_listesi") or []),
            "son_hata": st.get("son_hata", ""),
        }
    except Exception:
        return {"online": False, "url": base}


class AdminUserDurationReq(BaseModel):
    user_id: int
    days: Optional[float] = None
    unlimited: bool = False
    expire_now: bool = False


class AdminUserBanReq(BaseModel):
    user_id: int
    ban: bool
    reason: str = "Yönetici tarafından banlandı."


class AdminUserAppReq(BaseModel):
    user_id: int
    allowed_app: Literal["coin", "bist", "both"]


class AdminBistUrlReq(BaseModel):
    bist_url: str


class AdminProgramControlReq(BaseModel):
    program: Literal["coin", "bist"]
    action: Literal["start_autopilot", "stop_autopilot", "scan_now", "sync_cash"]


@app.get("/api/admin/overview")
def api_admin_overview(x_auth_token: Optional[str] = Header(default=None)):
    _require_admin(x_auth_token)
    users = list_all_users()
    payments = list_payment_notifications()
    coin_port = engine.state.get("portfoy", {})
    coin_summary = {
        "program": "coin",
        "ad": "OgiMidasHisseBot (Borsa & Fon)",
        "online": True,
        "otopilot_aktif": engine.otopilot_aktif,
        "nakit_tl": float(coin_port.get("nakit_tl", 0.0)),
        "aktif_trade_tl": get_tradable_cash_tl(coin_port),
        "korunan_kasa_tl": float(coin_port.get("korunan_kar_kasasi_tl", 0.0)),
        "gunluk_kar_tl": float(coin_port.get("gunluk_gerceklesen_kar_tl", 0.0)),
        "gunluk_hedef_tl": float(engine.state["risk_ayarlari"].get("gunluk_kar_hedefi_tl", 3000.0)),
        "pozisyon_sayisi": len([v for v in (coin_port.get("pozisyonlar") or {}).values() if float(v.get("lot", 0)) > 0]),
        "kullanici_sayisi": len([u for u in users if u.get("allowed_app") in ("coin", "both")]),
        "doctor": engine.doctor.get_status(),
    }
    bist_remote = _fetch_remote_bist_summary(engine.admin_bist_url)
    bist_summary = {
        "program": "bist",
        "ad": "OgiMidas BIST Bot (Hisse Senedi)",
        "kullanici_sayisi": len([u for u in users if u.get("allowed_app") in ("bist", "both")]),
        **bist_remote,
    }
    return {
        "ok": True,
        "users": users,
        "payments": payments[:30],
        "coin_program": coin_summary,
        "bist_program": bist_summary,
    }


@app.post("/api/admin/bist-url")
def api_admin_set_bist_url(req: AdminBistUrlReq, x_auth_token: Optional[str] = Header(default=None)):
    _require_admin(x_auth_token)
    engine.admin_bist_url = req.bist_url.strip().rstrip("/")
    return {"ok": True, "bist_url": engine.admin_bist_url}


@app.post("/api/admin/program-control")
def api_admin_program_control(req: AdminProgramControlReq, x_auth_token: Optional[str] = Header(default=None)):
    _require_admin(x_auth_token)
    if req.program == "coin":
        if req.action == "start_autopilot":
            engine.otopilot_aktif = True
            engine.son_otopilot_zamani = 0.0
            return {"ok": True, "msg": "Coin Bot otopilotu başlatıldı."}
        if req.action == "stop_autopilot":
            engine.otopilot_aktif = False
            return {"ok": True, "msg": "Coin Bot otopilotu durduruldu."}
        if req.action == "scan_now":
            engine.trigger_scan_async()
            return {"ok": True, "msg": "Coin Bot taraması başlatıldı."}
        if req.action == "sync_cash":
            n = engine.sync_midas_cash_first()
            return {"ok": True, "msg": f"Coin Bot bakiyesi senkronize edildi: ₺{n:,.2f}"}
    else:
        import urllib.request as _ur
        import json as _js
        base = (engine.admin_bist_url or "").strip().rstrip("/")
        if not base:
            return {"ok": False, "msg": "BIST Bot URL tanımlı değil."}
        ep_map = {
            "start_autopilot": ("/api/autopilot/toggle", {"aktif": True}),
            "stop_autopilot": ("/api/autopilot/toggle", {"aktif": False}),
            "scan_now": ("/api/scan-now", {}),
            "sync_cash": ("/api/sync-cash", {}),
        }
        path, payload = ep_map[req.action]
        try:
            r = _ur.Request(f"{base}{path}", data=_js.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
            with _ur.urlopen(r, timeout=3.0):
                pass
            return {"ok": True, "msg": f"BIST Bot komutu gönderildi: {req.action}"}
        except Exception as exc:
            return {"ok": False, "msg": f"BIST Bot ({base}) çevrimdışı veya erişilemiyor: {exc}"}
    return {"ok": False, "msg": "Geçersiz komut."}


@app.post("/api/admin/user/duration")
def api_admin_user_duration(req: AdminUserDurationReq, x_auth_token: Optional[str] = Header(default=None)):
    _require_admin(x_auth_token)
    ok, msg = set_user_duration(req.user_id, days=req.days, unlimited=req.unlimited, expire_now=req.expire_now)
    return {"ok": ok, "msg": msg}


@app.post("/api/admin/user/ban")
def api_admin_user_ban(req: AdminUserBanReq, x_auth_token: Optional[str] = Header(default=None)):
    _require_admin(x_auth_token)
    ok, msg = set_user_ban(req.user_id, ban=req.ban, reason=req.reason)
    return {"ok": ok, "msg": msg}


@app.post("/api/admin/user/app-access")
def api_admin_user_app_access(req: AdminUserAppReq, x_auth_token: Optional[str] = Header(default=None)):
    _require_admin(x_auth_token)
    ok, msg = set_user_app_access(req.user_id, req.allowed_app)
    return {"ok": ok, "msg": msg}
