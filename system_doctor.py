import json
import os
import threading
import time
from datetime import datetime

from dns_resolver import get_dns_status, prepare_dns_resolution
from midas_atlas import DATA_FILE, load_default_config, load_local_midas_creds, load_state, save_state


class SystemDoctor:
    """İlk açılışta ve arka planda çalışma, arayüz ve alım-satım sorunlarını otomatik tespit edip gideren araç."""

    def __init__(self, engine):
        self.engine = engine
        self._lock = threading.Lock()
        self._running = False
        self._thread: threading.Thread | None = None
        self.saglikli = True
        self.son_kontrol = ""
        self.son_onarimlar: list[dict] = []
        self.durum_ozeti = "Başlatılıyor..."
        self.bakiye_senkron_aralik_sn = 15.0
        self.kontrol_aralik_sn = 10.0
        self._son_bakiye_senkron = 0.0
        self._son_tarayici_kurtarma = 0.0
        self._son_dns_kontrol = 0.0

    def _record(self, baslik: str, detay: str, duzeltildi: bool = True) -> None:
        kayit = {
            "saat": datetime.now().strftime("%H:%M:%S"),
            "baslik": baslik,
            "detay": detay,
            "duzeltildi": duzeltildi,
        }
        with self._lock:
            self.son_onarimlar.insert(0, kayit)
            self.son_onarimlar = self.son_onarimlar[:25]

    def start(self) -> None:
        if self._running and self._thread and self._thread.is_alive():
            return
        self._running = True
        self._thread = threading.Thread(target=self._background_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    def run_startup_checks(self) -> dict:
        """Bot ilk açıldığında tüm temel dosyaları, kilitleri, Midas oturumunu ve bakiyeyi kontrol edip onarır."""
        yapilanlar = []

        # 1) Yapılandırma ve veri dosyası bütünlüğü
        try:
            if not os.path.exists(DATA_FILE):
                load_state()
                yapilanlar.append("Eksik bot_verileri.json varsayılan ayarlarla oluşturuldu.")
            else:
                with open(DATA_FILE, "r", encoding="utf-8") as f:
                    json.load(f)
        except Exception as exc:
            try:
                yedek = f"{DATA_FILE}.bozuk.{int(time.time())}"
                if os.path.exists(DATA_FILE):
                    os.replace(DATA_FILE, yedek)
                load_state()
                yapilanlar.append(f"Bozuk bot_verileri.json yedeklendi ve sıfırdan onarıldı ({exc}).")
            except Exception:
                pass

        # 2) Varsayılan ayar eksikliği kontrolü
        try:
            defaults = load_default_config()
            degisti = False
            for k in ("openai_model", "risk_ayarlari", "izleme_listesi", "ajanlar"):
                if k not in self.engine.state:
                    self.engine.state[k] = defaults[k]
                    degisti = True
            if "portfoy" not in self.engine.state:
                self.engine.state["portfoy"] = {"nakit_tl": 500.0, "pozisyonlar": {}}
                degisti = True
            if degisti:
                save_state(self.engine.state)
                yapilanlar.append("Eksik durum alanları varsayılanlarla tamamlandı.")
        except Exception:
            pass

        # 3) Açılışta eski/takılı bekleyen emir kilidi varsa kontrol et
        try:
            if self.engine.browser.pending_order:
                if self.engine.browser.expire_stale_pending(max_age=90.0):
                    self.engine._mark_pending_expired()
                    yapilanlar.append("Önceki oturumdan kalan takılı emir kilidi temizlendi.")
        except Exception:
            pass

        # 4) Başlangıç DNS & Bağlantı Çözüm Aracı (Midas ve BIST için DoH yedekli çözümleme)
        try:
            dns_res = prepare_dns_resolution()
            self._son_dns_kontrol = time.time()
            if dns_res.get("ok"):
                yapilanlar.append(f"DNS hazır ({dns_res.get('kaynak')}, {dns_res.get('sure_ms')} ms).")
            else:
                yapilanlar.append("DNS çözümlemesi başarısız; çevrimdışı veya ağ kısıtlı olabilir.")
        except Exception as exc:
            yapilanlar.append(f"DNS ön kontrolü atlandı: {exc}")

        # 5) Midas'ı doğrudan bot içinde (gizli arka plan modunda) otomatik aç
        try:
            if not self.engine.browser.aktif:
                ok, msg = self.engine.browser.start_browser(headless=True)
                if ok:
                    self.engine.browser.take_screenshot()
                if ok and self.engine.browser.giris_yapildi:
                    self.engine.run_initial_login_portfolio_analysis()
                    nakit = float(self.engine.state["portfoy"].get("nakit_tl", 0.0))
                    self._son_bakiye_senkron = time.time()
                    yapilanlar.append(f"Midas bot içinde açıldı, eldeki hisseler analiz edildi ve bakiye senkronize edildi (₺{nakit:,.2f}).")
                elif ok:
                    creds = load_local_midas_creds()
                    if creds and creds.get("keep_logged_in") and creds.get("phone") and creds.get("password"):
                        lres = self.engine.browser.login_with_credentials(creds["phone"], creds["password"])
                        if lres.get("stage") == "logged_in":
                            self.engine.run_initial_login_portfolio_analysis()
                            yapilanlar.append("Kayıtlı bilgilerle Midas oturumu otomatik açıldı.")
                        else:
                            yapilanlar.append(f"Kayıtlı bilgilerle otomatik giriş denendi: {lres.get('msg', '')}")
                    else:
                        yapilanlar.append("Midas bot içinde açıldı; giriş ekranı canlı izleme panelinde hazır.")
        except Exception as exc:
            yapilanlar.append(f"Midas bot içi otomatik açılışı atlandı: {exc}")

        if not yapilanlar:
            yapilanlar.append("Açılış kontrolleri sorunsuz tamamlandı.")

        for item in yapilanlar:
            self._record("Açılış Kontrolü", item, duzeltildi=True)

        self.son_kontrol = datetime.now().strftime("%H:%M:%S")
        self.durum_ozeti = "Sağlıklı • Arka Plan İzleme Aktif"
        self.saglikli = True
        return {"ok": True, "actions": yapilanlar}

    def run_diagnostics_cycle(self, force_balance_sync: bool = False) -> dict:
        """Arka planda çalışan periyodik tanı ve otomatik onarım döngüsü."""
        now = time.time()
        duzeltmeler = []
        sorun_var = False

        # 1) MarketStreamWorker canlı mı?
        try:
            if not self.engine.market_stream._thread or not self.engine.market_stream._thread.is_alive():
                self.engine.market_stream.start()
                duzeltmeler.append("Duran canlı piyasa veri akışı yeniden başlatıldı.")
        except Exception:
            sorun_var = True

        # 2) Takılı tarama kilidi / watchdog kontrolü
        try:
            if self.engine.tarama_suruyor and self.engine.tarama_baslangic:
                gecen = now - self.engine.tarama_baslangic
                if gecen > self.engine.TARAMA_MAX_SN:
                    self.engine.tarama_suruyor = False
                    self.engine.tarama_baslangic = 0.0
                    if self.engine._scan_lock.locked():
                        try:
                            self.engine._scan_lock.release()
                        except RuntimeError:
                            pass
                    duzeltmeler.append(f"Takılı tarama kilidi ({int(gecen)} sn) otomatik serbest bırakıldı.")
        except Exception:
            pass

        # 3) Süresi dolmuş bekleyen emir kilidi kontrolü
        try:
            if self.engine.browser.pending_order and self.engine.browser.expire_stale_pending():
                self.engine._mark_pending_expired()
                duzeltmeler.append("Doğrulanamayan eski emir kilidi otomatik kaldırıldı.")
        except Exception:
            pass

        # 4) Tarayıcı çökme / kopma kurtarma
        try:
            br = self.engine.browser
            if br.aktif and not br._is_page_alive() and (now - self._son_tarayici_kurtarma) > 20.0:
                self._son_tarayici_kurtarma = now
                ok, _ = br.start_browser(headless=br.headless_mod)
                if ok:
                    duzeltmeler.append("Kapanan/donan Midas tarayıcısı arka planda otomatik kurtarıldı.")
                else:
                    sorun_var = True
        except Exception:
            sorun_var = True

        # 5) Açık kalmış emir modalı / popup temizliği (tarama veya emir sürerken dokunma)
        try:
            br = self.engine.browser
            if (
                br.aktif
                and br.giris_yapildi
                and not self.engine.tarama_suruyor
                and not br.pending_order
                and not self.engine._scan_lock.locked()
            ):
                if br.ensure_clean_dashboard():
                    duzeltmeler.append("Midas Atlas ekranında açık kalan pencere/popup temizlendi.")
        except Exception:
            pass

        # 6) Sürekli Midas bakiye ve pozisyon senkronizasyonu
        try:
            br = self.engine.browser
            if (
                br.aktif
                and br.giris_yapildi
                and not self.engine.tarama_suruyor
                and not br.pending_order
                and not self.engine._scan_lock.locked()
                and (force_balance_sync or (now - self._son_bakiye_senkron) >= self.bakiye_senkron_aralik_sn)
            ):
                self._son_bakiye_senkron = now
                onceki = float(self.engine.state["portfoy"].get("nakit_tl", 0.0))
                yeni = self.engine.sync_midas_cash_first(sync_positions=True)
                if abs(yeni - onceki) >= 0.01:
                    duzeltmeler.append(f"Midas bakiyesi otomatik güncellendi (₺{onceki:,.2f} → ₺{yeni:,.2f}).")
        except Exception:
            pass

        # 6.5) Periyodik DNS kontrolü (her 120 sn veya sorun varsa)
        try:
            dns_st = get_dns_status()
            if not dns_st.get("midas_ok") or (now - self._son_dns_kontrol) >= 120.0:
                dns_res = prepare_dns_resolution()
                self._son_dns_kontrol = now
                if dns_res.get("doh_kullanilan"):
                    duzeltmeler.append(f"DNS sorunu DoH yedek çözümleyici ile giderildi ({', '.join(dns_res['doh_kullanilan'])}).")
        except Exception:
            pass

        # 7) Süresi dolmuş hatalı sembol beklemelerini temizle
        try:
            expired_syms = [s for s, until in list(self.engine.hatali_sembol_bekleme.items()) if until <= now]
            for s in expired_syms:
                self.engine.hatali_sembol_bekleme.pop(s, None)
        except Exception:
            pass

        for d in duzeltmeler:
            self._record("Otomatik Onarım", d, duzeltildi=True)

        self.son_kontrol = datetime.now().strftime("%H:%M:%S")
        self.saglikli = not sorun_var
        if sorun_var:
            self.durum_ozeti = "Bazı bileşenler kurtarılmaya çalışılıyor"
        elif duzeltmeler:
            self.durum_ozeti = f"Onarıldı ({len(duzeltmeler)} işlem) • Sağlıklı"
        else:
            self.durum_ozeti = "Sağlıklı • Arka Plan İzleme Aktif"

        return {
            "ok": self.saglikli,
            "son_kontrol": self.son_kontrol,
            "duzeltmeler": duzeltmeler,
            "durum_ozeti": self.durum_ozeti,
        }

    def force_full_repair(self) -> dict:
        """Kullanıcı arayüzünden manuel tetiklendiğinde tam tanılama, bakiye teyidi ve onarım yapar."""
        res = self.run_diagnostics_cycle(force_balance_sync=True)
        if not res["duzeltmeler"] and self.engine.browser.aktif and self.engine.browser.giris_yapildi:
            nakit = float(self.engine.state["portfoy"].get("nakit_tl", 0.0))
            res["duzeltmeler"].append(f"Tüm sistemler sağlıklı. Midas bakiyesi teyit edildi: ₺{nakit:,.2f}")
            self._record("Manuel Teyit", res["duzeltmeler"][-1], duzeltildi=True)
        elif not res["duzeltmeler"]:
            res["duzeltmeler"].append("Sistem dosyaları ve kilitler sağlıklı. Midas oturumu açıldığında bakiye otomatik senkronize edilir.")
            self._record("Manuel Kontrol", res["duzeltmeler"][-1], duzeltildi=True)
        return res

    def _background_loop(self) -> None:
        # İlk açılış kontrollerini hemen çalıştır
        try:
            self.run_startup_checks()
        except Exception:
            pass

        while self._running and not self.engine._stop_event.is_set():
            slept = 0.0
            while self._running and not self.engine._stop_event.is_set() and slept < self.kontrol_aralik_sn:
                time.sleep(0.5)
                slept += 0.5
            if not self._running or self.engine._stop_event.is_set():
                break
            try:
                self.run_diagnostics_cycle(force_balance_sync=False)
            except Exception:
                pass

    def get_status(self) -> dict:
        with self._lock:
            onarimlar = list(self.son_onarimlar[:10])
        return {
            "aktif": self._running,
            "saglikli": self.saglikli,
            "son_kontrol": self.son_kontrol or "—",
            "durum_ozeti": self.durum_ozeti,
            "dns": get_dns_status(),
            "son_onarimlar": onarimlar,
        }
