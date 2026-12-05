import json
import os
import queue
import re
import threading
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation

from dns_resolver import get_chromium_host_resolver_rules, prepare_dns_resolution

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("OGIMIDAS_DATA_DIR") or BASE_DIR
MIDAS_ATLAS_URL = "https://atlas.getmidas.com/dashboard"
PROFILE_DIR = os.path.join(DATA_DIR, "midas_tarayici_profili")
STATE_FILE = os.path.join(DATA_DIR, "midas_oturum_state.json")
PENDING_ORDER_PATH = os.path.join(DATA_DIR, "midas_bekleyen_emir.txt")
# Bir emir bu süre içinde Atlas'ta doğrulanamazsa kilit otomatik kaldırılır.
PENDING_MAX_AGE_SEC = 900.0

DESKTOP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)

STEALTH_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'languages', { get: () => ['tr-TR', 'tr', 'en-US', 'en'] });
window.chrome = window.chrome || { runtime: {} };
"""


class MidasBrowserController:
    """Midas Atlas tarayıcı oturumunu tek iş parçacığında, kalıcı oturum ve düşük CPU ile yönetir."""

    def __init__(self):
        self.preview = None
        self.preview_until = 0.0
        self._last_capture = 0.0
        self.open_path = os.path.join(DATA_DIR, "atlas_takip.json")
        self.open_orders = {}
        if os.path.isfile(self.open_path):
            with open(self.open_path, encoding="utf-8") as stream:
                self.open_orders = json.load(stream)
        self.pending_order = ""
        self.pending_since = 0.0
        if os.path.isfile(PENDING_ORDER_PATH):
            with open(PENDING_ORDER_PATH, encoding="utf-8") as pending:
                self.pending_order = pending.read().strip() or "Atlas emir kaydı kontrol edilmeli."
            # Dosya diskte kaldığı süre boyunca yaşını koru (yeniden başlatmada sıfırlanmasın).
            try:
                self.pending_since = os.path.getmtime(PENDING_ORDER_PATH)
            except OSError:
                self.pending_since = time.time()
        self._worker_lock = threading.Lock()
        self._cmd_queue: queue.Queue = queue.Queue()
        self._worker_thread: threading.Thread | None = None
        self._playwright = None
        self._context = None
        self._page = None
        self.aktif = False
        self.headless_mod = True
        self.giris_yapildi = False
        self.son_durum = "Tarayıcı başlatılmadı."
        self.hareket_gunlugu: list[dict] = []

    def _log_step(self, adim: str, ok: bool = True) -> None:
        self.hareket_gunlugu.insert(0, {
            "saat": datetime.now().strftime("%H:%M:%S"),
            "adim": adim,
            "ok": ok,
        })
        self.hareket_gunlugu = self.hareket_gunlugu[:30]

    def _ensure_worker(self):
        with self._worker_lock:
            if self._worker_thread is None or not self._worker_thread.is_alive():
                self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True)
                self._worker_thread.start()

    def _run_on_worker(self, fn, *args, timeout: float = 45.0, **kwargs):
        self._ensure_worker()
        resp_q: queue.Queue = queue.Queue(maxsize=1)
        self._cmd_queue.put((fn, args, kwargs, resp_q))
        try:
            ok, payload = resp_q.get() if timeout is None else resp_q.get(timeout=timeout)
        except queue.Empty:
            # Sessizce sonsuza kadar beklemek yerine çağırana net hata ver.
            raise TimeoutError(
                f"Tarayıcı işlemi {timeout:.0f} sn içinde yanıt vermedi ({getattr(fn, '__name__', 'işlem')})."
            )
        if not ok:
            raise payload
        return payload

    # --- Bekleyen emir kilidi yönetimi -------------------------------------
    def pending_age(self) -> float:
        """Bekleyen emrin kaç saniyedir kilitli olduğunu döndürür."""
        if not self.pending_order:
            return 0.0
        # Bozuk/eski kayıtta pending_since 0 kalabilir; bu durumda kilit
        # sonsuza kadar takılı kalmasın diye derhal "süresi dolmuş" say.
        if not self.pending_since or self.pending_since <= 0:
            return PENDING_MAX_AGE_SEC + 1.0
        return max(0.0, time.time() - self.pending_since)

    def set_pending(self, summary: str, persist: bool = False) -> None:
        self.pending_order = summary
        self.pending_since = time.time()
        if persist:
            with open(PENDING_ORDER_PATH, "w", encoding="utf-8") as pending:
                pending.write(summary)

    def clear_pending(self, reason: str = "") -> None:
        if os.path.isfile(PENDING_ORDER_PATH):
            try:
                os.remove(PENDING_ORDER_PATH)
            except OSError:
                pass
        self.pending_order = ""
        self.pending_since = 0.0
        if reason:
            self._log_step(reason, ok=False)

    def expire_stale_pending(self, max_age: float = PENDING_MAX_AGE_SEC) -> bool:
        """Doğrulanamayan emir kilidi sonsuza kadar takılı kalmasın.

        Tarayıcı kapalıysa doğrulama hiç yapılamaz; bu durumda kısa süre sonra,
        tarayıcı açıksa azami süre sonunda kilit kaldırılır ve tarama devam eder.
        """
        if not self.pending_order:
            return False
        age = self.pending_age()
        limit = max_age if self.aktif else min(max_age, 120.0)
        if age < limit:
            return False
        summary = self.pending_order
        self.clear_pending(
            f"{summary} | {int(age)} sn içinde Atlas'ta doğrulanamadı; "
            "emir kilidi kaldırıldı, tarama ve analiz devam ediyor."
        )
        return True

    def _worker_loop(self):
        while True:
            try:
                fn, args, kwargs, resp_q = self._cmd_queue.get(timeout=0.45)
            except queue.Empty:
                if self.preview_until > time.monotonic():
                    self._capture_preview()
                continue
            try:
                res = fn(*args, **kwargs)
                resp_q.put((True, res))
            except Exception as exc:
                resp_q.put((False, exc))

    def _is_page_alive(self) -> bool:
        try:
            return self._page is not None and not self._page.is_closed()
        except Exception:
            return False

    def has_saved_session(self) -> bool:
        return os.path.exists(STATE_FILE) or os.path.exists(os.path.join(PROFILE_DIR, "Default"))

    def start_browser(self, headless: bool = True) -> tuple[bool, str]:
        try:
            return self._run_on_worker(self._start_browser_impl, headless, timeout=60.0)
        except Exception as e:
            self.aktif = False
            self.son_durum = f"Tarayıcı başlatılamadı: {e}"
            return False, self.son_durum

    def switch_to_headless(self) -> tuple[bool, str]:
        try:
            return self._run_on_worker(self._switch_to_headless_impl, timeout=60.0)
        except Exception as e:
            return False, f"Gizli moda geçiş hatası: {e}"

    def check_login_status(self) -> tuple[bool, str]:
        try:
            return self._run_on_worker(self._check_and_save_login_impl, timeout=8.0)
        except Exception:
            return self.giris_yapildi, self.son_durum

    def stop_browser(self) -> None:
        try:
            self._run_on_worker(self._stop_browser_impl, timeout=15.0)
        except Exception:
            self.aktif = False

    def sync_portfolio_from_atlas(self) -> dict:
        try:
            return self._run_on_worker(self._sync_portfolio_impl, timeout=12.0)
        except Exception:
            return {"ok": False, "nakit_tl": None}

    def ensure_clean_dashboard(self) -> bool:
        try:
            return self._run_on_worker(self._ensure_clean_dashboard_impl, timeout=8.0)
        except Exception:
            return False

    def _ensure_clean_dashboard_impl(self) -> bool:
        if not self._is_page_alive() or not self.giris_yapildi:
            return False
        cleaned = False
        try:
            if self._get_order_modal(self._page) is not None:
                if self._close_existing_order_modal(self._page):
                    cleaned = True
            self._dismiss_popups(self._page)
        except Exception:
            pass
        return cleaned

    def take_screenshot(self) -> bool:
        try:
            return self._run_on_worker(self._capture_preview, True, timeout=4.0)
        except Exception:
            return False

    def interact_click(self, x: float, y: float) -> tuple[bool, str]:
        try:
            return self._run_on_worker(self._interact_click_impl, float(x), float(y), timeout=10.0)
        except Exception as e:
            return False, f"Tıklama hatası: {e}"

    def _interact_click_impl(self, x: float, y: float) -> tuple[bool, str]:
        if not self._is_page_alive():
            return False, "Midas tarayıcısı aktif değil."
        cx = max(0.0, min(1365.0, x))
        cy = max(0.0, min(839.0, y))
        self._page.mouse.click(cx, cy)
        self._page.wait_for_timeout(250)
        self._check_and_save_login_impl()
        self._capture_preview(force=True)
        return True, f"Tıklandı ({int(cx)}, {int(cy)})"

    def interact_type(self, text: str, submit_enter: bool = False) -> tuple[bool, str]:
        try:
            return self._run_on_worker(self._interact_type_impl, text, submit_enter, timeout=10.0)
        except Exception as e:
            return False, f"Yazma hatası: {e}"

    def _interact_type_impl(self, text: str, submit_enter: bool = False) -> tuple[bool, str]:
        if not self._is_page_alive():
            return False, "Midas tarayıcısı aktif değil."
        if text:
            self._page.keyboard.type(text, delay=25)
        if submit_enter:
            self._page.keyboard.press("Enter")
        self._page.wait_for_timeout(350)
        self._check_and_save_login_impl()
        self._capture_preview(force=True)
        return True, "Metin Midas ekranına gönderildi."

    def interact_key(self, key: str) -> tuple[bool, str]:
        try:
            return self._run_on_worker(self._interact_key_impl, key, timeout=10.0)
        except Exception as e:
            return False, f"Tuş hatası: {e}"

    def _interact_key_impl(self, key: str) -> tuple[bool, str]:
        if not self._is_page_alive():
            return False, "Midas tarayıcısı aktif değil."
        allowed = {"Enter", "Backspace", "Tab", "Escape", "ArrowDown", "ArrowUp"}
        k = key if key in allowed else "Enter"
        self._page.keyboard.press(k)
        self._page.wait_for_timeout(300)
        self._check_and_save_login_impl()
        self._capture_preview(force=True)
        return True, f"Tuş gönderildi: {k}"

    def login_with_credentials(self, phone: str, password: str) -> dict:
        try:
            return self._run_on_worker(self._login_with_credentials_impl, phone, password, timeout=30.0)
        except Exception as e:
            return {"ok": False, "stage": "error", "msg": f"Giriş hatası: {e}"}

    def _login_with_credentials_impl(self, phone: str, password: str) -> dict:
        if not self._is_page_alive():
            ok, msg = self._start_browser_impl(headless=True)
            if not ok:
                return {"ok": False, "stage": "error", "msg": msg}

        page = self._page
        logged, _ = self._is_logged_in_impl()
        if logged:
            self._save_session_state_impl()
            self._capture_preview(force=True)
            return {"ok": True, "stage": "logged_in", "msg": "Midas oturumu zaten açık."}

        digits = re.sub(r"\D", "", phone or "")
        if len(digits) > 10:
            digits = digits[-10:]
        if len(digits) < 10:
            return {"ok": False, "stage": "error", "msg": "Lütfen geçerli 10 haneli telefon numarası girin (5XX XXX XX XX)."}
        if not password:
            return {"ok": False, "stage": "error", "msg": "Lütfen Midas parolanızı girin."}

        try:
            # Telefon alanı: type='tel', placeholder, veya şifre dışındaki ilk görünür text/number input
            tel_loc = None
            for sel in [
                "input[type='tel']:visible",
                "input[name*='phone' i]:visible",
                "input[placeholder*='5']:visible",
                "input[inputmode='tel']:visible",
                "input[inputmode='numeric']:visible",
                "input:not([type='password']):not([type='hidden']):visible",
            ]:
                cand = page.locator(sel)
                if cand.count() > 0:
                    # Ülke kodu (+90) select/input'u varsa atla, en geniş/sonraki telefon kutusunu seç
                    for i in range(cand.count()):
                        el = cand.nth(i)
                        val = (el.input_value(timeout=500) or "").strip()
                        if val == "+90" or val == "90":
                            continue
                        tel_loc = el
                        break
                if tel_loc is not None:
                    break

            pass_loc = page.locator("input[type='password']:visible").first
            if tel_loc is None or pass_loc.count() == 0:
                self._capture_preview(force=True)
                return {"ok": False, "stage": "error", "msg": "Midas giriş kutuları ekranda bulunamadı. Sayfayı yenileyip tekrar deneyin."}

            tel_loc.click(timeout=2000)
            tel_loc.press("ControlOrMeta+a", timeout=1000)
            tel_loc.press("Backspace", timeout=1000)
            tel_loc.fill("", timeout=1000)
            tel_loc.press_sequentially(digits, delay=25, timeout=3000)

            pass_loc.click(timeout=2000)
            pass_loc.press("ControlOrMeta+a", timeout=1000)
            pass_loc.press("Backspace", timeout=1000)
            pass_loc.fill(password, timeout=1500)

            submit_btn = None
            for bsel in [
                "button:has-text('Giriş yap'):visible",
                "button:has-text('Giriş Yap'):visible",
                "button[type='submit']:visible",
            ]:
                loc = page.locator(bsel).first
                if loc.count() > 0:
                    submit_btn = loc
                    break

            if submit_btn is not None:
                submit_btn.click(timeout=3000)
            else:
                pass_loc.press("Enter", timeout=1500)

            # Yanıtı bekle (Kısıtlama / Hata / SMS ekranı / Dashboard)
            deadline = time.monotonic() + 7.0
            while time.monotonic() < deadline:
                page.wait_for_timeout(400)
                body = (page.locator("body").inner_text(timeout=1000) or "").lower()
                if "geçici olarak kısıtlandı" in body or "olağan dışı trafik" in body:
                    self._capture_preview(force=True)
                    self._log_step("Midas güvenlik koruması: Bağlantı geçici olarak kısıtlandı.", ok=False)
                    return {
                        "ok": False,
                        "stage": "blocked",
                        "msg": "Midas güvenlik duvarı IP'nizi geçici olarak kısıtladı (olağan dışı trafik). VPN/Proxy varsa kapatın, 2-3 dakika bekleyip 'Sayfayı Yenile' ile tekrar deneyin.",
                    }
                if any(err in body for err in ("hatalı", "yanlış", "bulunamadı", "geçersiz numara", "şifre hatalı")):
                    self._capture_preview(force=True)
                    self._log_step("Midas giriş bilgileri hatalı.", ok=False)
                    return {"ok": False, "stage": "error", "msg": "Telefon numarası veya parola hatalı görünüyor. Lütfen kontrol edin."}

                logged, _ = self._is_logged_in_impl()
                if logged:
                    self._save_session_state_impl()
                    self._capture_preview(force=True)
                    self._log_step("Midas Atlas girişi başarıyla tamamlandı.")
                    return {"ok": True, "stage": "logged_in", "msg": "Midas'a başarıyla bağlanıldı!"}

                # SMS ekranı tespiti: şifre kutusu kaybolmuş ve SMS/OTP kutusu veya doğrulama metni görünmüş olmalı
                pwd_gone = page.locator("input[type='password']:visible").count() == 0
                has_otp_input = page.locator("input[maxlength='1']:visible, input[autocomplete='one-time-code']:visible").count() > 0
                if pwd_gone and (has_otp_input or any(k in body for k in ("sms", "doğrulama kodu", "tek kullanımlık", "onay kodu"))):
                    self._capture_preview(force=True)
                    self._log_step("Midas SMS doğrulama kodu bekleniyor.")
                    return {"ok": True, "stage": "sms_required", "msg": "SMS kodu telefonunuza gönderildi! Açılan kutuya SMS kodunu girin."}

            self._capture_preview(force=True)
            return {
                "ok": False,
                "stage": "error",
                "msg": "Giriş yanıtı alınamadı. Canlı Midas ekranındaki uyarıyı kontrol edin veya Sayfayı Yenile'ye basın.",
            }
        except Exception as exc:
            self._capture_preview(force=True)
            return {"ok": False, "stage": "error", "msg": f"Giriş işlemi başarısız: {str(exc).splitlines()[0]}"}

    def submit_sms_code(self, code: str) -> dict:
        try:
            return self._run_on_worker(self._submit_sms_code_impl, code, timeout=30.0)
        except Exception as e:
            return {"ok": False, "stage": "error", "msg": f"SMS doğrulama hatası: {e}"}

    def _submit_sms_code_impl(self, code: str) -> dict:
        if not self._is_page_alive():
            return {"ok": False, "stage": "error", "msg": "Midas tarayıcısı aktif değil."}

        page = self._page
        clean_code = re.sub(r"\D", "", code or "")
        if len(clean_code) < 4:
            return {"ok": False, "stage": "error", "msg": "Lütfen geçerli SMS doğrulama kodunu girin."}

        try:
            # 1) Birden fazla tek haneli OTP kutusu var mı?
            otp_boxes = page.locator("input[maxlength='1']:visible")
            if otp_boxes.count() >= 4:
                for idx, ch in enumerate(clean_code[:otp_boxes.count()]):
                    box = otp_boxes.nth(idx)
                    box.click(timeout=1000)
                    box.fill(ch, timeout=1000)
            else:
                # 2) Tek OTP/SMS input alanı
                target_inp = None
                for sel in [
                    "input[autocomplete='one-time-code']:visible",
                    "input[inputmode='numeric']:visible",
                    "input[type='tel']:visible",
                    "input[type='text']:visible",
                    "input:not([type='hidden']):visible",
                ]:
                    cand = page.locator(sel)
                    if cand.count() > 0:
                        target_inp = cand.first
                        break
                if target_inp is None:
                    self._capture_preview(force=True)
                    return {"ok": False, "stage": "error", "msg": "SMS kodu kutusu bulunamadı. Canlı ekrana bakarak yenileyin."}
                target_inp.click(timeout=1500)
                target_inp.press("ControlOrMeta+a", timeout=1000)
                target_inp.press("Backspace", timeout=1000)
                target_inp.press_sequentially(clean_code, delay=30, timeout=2500)

            # Varsa Onayla / Doğrula / Devam / Giriş Yap butonuna bas
            for bsel in [
                "button:has-text('Doğrula'):visible",
                "button:has-text('Onayla'):visible",
                "button:has-text('Devam'):visible",
                "button:has-text('Giriş'):visible",
                "button[type='submit']:visible",
            ]:
                btn = page.locator(bsel).first
                if btn.count() > 0 and btn.is_enabled():
                    btn.click(timeout=2000)
                    break

            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                page.wait_for_timeout(400)
                logged, _ = self._is_logged_in_impl()
                if logged:
                    self._save_session_state_impl()
                    self._dismiss_popups(page)
                    self._capture_preview(force=True)
                    self._log_step("SMS doğrulandı! Midas Atlas oturumu açıldı.")
                    return {"ok": True, "stage": "logged_in", "msg": "Midas hesabınız başarıyla bağlandı!"}

            self._capture_preview(force=True)
            return {"ok": False, "stage": "sms_required", "msg": "Kod gönderildi ancak oturum henüz açılmadı. Kodu kontrol edip tekrar deneyin."}
        except Exception as exc:
            self._capture_preview(force=True)
            return {"ok": False, "stage": "error", "msg": f"SMS gönderim hatası: {str(exc).splitlines()[0]}"}

    def reload_page(self) -> tuple[bool, str]:
        try:
            return self._run_on_worker(self._reload_page_impl, timeout=25.0)
        except Exception as e:
            return False, f"Yenileme hatası: {e}"

    def _reload_page_impl(self) -> tuple[bool, str]:
        if not self._is_page_alive():
            return self._start_browser_impl(headless=True)
        prepare_dns_resolution()
        self._page.goto(MIDAS_ATLAS_URL, wait_until="domcontentloaded", timeout=30000)
        self._page.wait_for_timeout(800)
        self._dismiss_popups(self._page)
        self._check_and_save_login_impl()
        self._capture_preview(force=True)
        return True, "Midas Atlas sayfası yenilendi." 

    def _store_open(self, orders):
        temp = self.open_path + ".tmp"
        with open(temp, "w", encoding="utf-8") as stream:
            json.dump(orders, stream, ensure_ascii=False)
        os.replace(temp, self.open_path)
        self.open_orders = orders

    @staticmethod
    def _sound(side):
        def play():
            try:
                import winsound
                for frequency in ((620, 930) if side == "AL" else (930, 620)):
                    winsound.Beep(frequency, 180)
            except (ImportError, RuntimeError, OSError):
                pass
        threading.Thread(target=play, daemon=True).start()

    def _has_marker(self, symbol, side, quantity, price):
        if not self._chart_symbol_button(self._page, symbol):
            return False
        label = "Limit alış" if side == "AL" else "Limit satış"
        markers = self._page.get_by_text(label, exact=True)
        matches = 0
        for item in markers.all():
            if not item.is_visible():
                continue
            # The price can be a sibling of the quantity/side/cancel controls.
            group = item
            for _ in range(5):
                group = group.locator("xpath=..")
                if group.get_by_role("button", name="Emri iptal et", exact=True).count() != 1:
                    continue
                raw = group.inner_text(timeout=800).strip()
                if len(raw) > 100:
                    break
                parts = raw.split(label)
                if len(parts) != 2:
                    continue
                try:
                    units = self._decimal(parts[0].strip().replace(".", ""))
                    limit = self._decimal(parts[1].strip())
                except InvalidOperation:
                    continue
                if units == quantity and limit == price:
                    matches += 1
                break
        return matches == 1

    def _reconcile_pending(self):
        if not self.pending_order or not os.path.isfile(PENDING_ORDER_PATH):
            return False
        match = re.fullmatch(r"([A-Z0-9.]+) (AL|SAT) \| ([0-9.]+) adet @ ([0-9.]+) TL", self.pending_order)
        if not match:
            return False
        symbol, side, units, price = match.groups()
        qty = float(units)
        summary = self.pending_order

        # 1) Grafikte açık limit emri marker'ı var mı?
        if self._has_marker(symbol, side, Decimal(units), Decimal(price)):
            fresh = symbol not in self.open_orders
            self._store_open({**self.open_orders, symbol: summary})
            self.clear_pending()
            if fresh:
                self._sound(side)
                self._log_step(f"{summary} | Atlas’ta açık limit emri doğrulandı.")
            return True

        # 2) Emir anında gerçekleşmiş olabilir: portföy tablosunu kontrol et
        pos_data = self._read_all_positions_with_status()
        if pos_data.get("table_found"):
            positions = pos_data.get("positions", {})
            if side == "AL" and symbol in positions and positions[symbol].get("lot", 0) >= qty:
                self.clear_pending()
                self._sound(side)
                self._log_step(f"{summary} | Emir Atlas portföyünde doğrudan gerçekleşti.")
                return True
            if side == "SAT" and (symbol not in positions or positions[symbol].get("lot", 0) == 0):
                if symbol in self.open_orders:
                    self._finish_tracking({symbol})
                self.clear_pending()
                self._sound(side)
                self._log_step(f"{summary} | Satış Atlas portföyünde gerçekleşti.")
                return True

        return False

    def read_all_positions(self) -> dict:
        try:
            res = self._run_on_worker(self._read_all_positions_with_status, timeout=10.0)
            return res.get("positions", {})
        except Exception:
            return {}

    def read_all_positions_status(self) -> dict:
        try:
            return self._run_on_worker(self._read_all_positions_with_status, timeout=10.0)
        except Exception:
            return {"table_found": False, "positions": {}}

    def _read_all_positions_with_status(self) -> dict:
        if not self._is_page_alive() or not self.giris_yapildi:
            return {"table_found": False, "positions": {}}
        positions = {}
        table_found = False
        for table in self._page.locator("table:visible, [role=grid]:visible, [role=table]:visible").all():
            labels = [v.strip() for v in table.locator("th, [role=columnheader]").all_inner_texts()]
            if not all(labels.count(key) == 1 for key in ("Varlık", "Adet", "Ort. Maliyet")):
                continue
            table_found = True
            for row in table.locator("tr:visible, [role=row]:visible").all():
                cells = row.locator("td, [role=cell], [role=gridcell]").all_inner_texts()
                if len(cells) != len(labels):
                    continue
                symbol = cells[labels.index("Varlık")].strip().split("\n")[0].strip().upper()
                if not symbol or not re.fullmatch(r"[A-Z0-9.]{2,12}", symbol):
                    continue
                try:
                    actual = self._decimal(cells[labels.index("Adet")].replace(".", ""))
                    cost = self._decimal(cells[labels.index("Ort. Maliyet")])
                except InvalidOperation:
                    continue
                if actual > 0 and cost > 0:
                    lot_val = int(actual) if actual == actual.to_integral_value() else float(actual)
                    positions[symbol] = {"lot": lot_val, "maliyet": float(cost)}
        return {"table_found": table_found, "positions": positions}

    def _read_all_positions_impl(self) -> dict:
        return self._read_all_positions_with_status().get("positions", {})

    def confirmed_positions(self):
        return self._run_on_worker(self._confirmed_positions, timeout=12.0)

    def _confirmed_positions(self):
        # Use only rows whose columns are identified by the Atlas table headers.
        if not self._is_page_alive() or not self.giris_yapildi:
            return {}
        confirmed = {}
        for table in self._page.locator("table:visible, [role=grid]:visible, [role=table]:visible").all():
            labels = [v.strip() for v in table.locator("th, [role=columnheader]").all_inner_texts()]
            if not all(labels.count(key) == 1 for key in ("Varlık", "Adet", "Ort. Maliyet")):
                continue
            for row in table.locator("tr:visible, [role=row]:visible").all():
                cells = row.locator("td, [role=cell], [role=gridcell]").all_inner_texts()
                if len(cells) != len(labels):
                    continue
                symbol = cells[labels.index("Varlık")].strip().split("\n")[0].strip()
                summary = self.open_orders.get(symbol)
                if not summary or not summary.startswith(symbol + " AL | "):
                    continue
                units = int(summary.split(" | ")[1].split()[0])
                try:
                    actual = self._decimal(cells[labels.index("Adet")].replace(".", ""))
                    cost = self._decimal(cells[labels.index("Ort. Maliyet")])
                except InvalidOperation:
                    continue
                if actual == units and cost > 0:
                    confirmed[symbol] = {"lot": units, "maliyet": float(cost)}
        return confirmed

    def finish_tracking(self, symbols):
        self._run_on_worker(self._finish_tracking, symbols, timeout=15.0)

    def _finish_tracking(self, symbols):
        self._store_open({k: v for k, v in self.open_orders.items() if k not in symbols})

    def reconcile_pending(self):
        return self._run_on_worker(self._reconcile_pending, timeout=8.0)

    def acknowledge_order(self) -> None:
        self._run_on_worker(self._acknowledge_order_impl, timeout=15.0)

    def _acknowledge_order_impl(self) -> None:
        self.clear_pending()

    def execute_order_on_atlas(self, taslak: dict, auto_submit: bool = False) -> tuple[bool, str]:
        try:
            # Sınırlı süre: tarayıcı yanıt vermezse tarama kilidi sonsuza kadar kapanmasın.
            return self._run_on_worker(self._execute_order_impl, taslak, auto_submit, timeout=120.0)
        except TimeoutError as e:
            return False, f"Midas Atlas otomasyon zaman aşımı: {e}"
        except Exception as e:
            return False, f"Midas Atlas otomasyon hatası: {e}"

    def _save_session_state_impl(self) -> bool:
        try:
            if self._context and self._is_page_alive():
                self._context.storage_state(path=STATE_FILE)
                return True
        except Exception:
            pass
        return False

    def _restore_session_cookies_impl(self) -> None:
        if not os.path.exists(STATE_FILE) or not self._context:
            return
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                state_data = json.load(f)
            cookies = state_data.get("cookies") or []
            if cookies:
                self._context.add_cookies(cookies)
        except Exception:
            pass

    def _build_launch_args(self, headless: bool) -> list[str]:
        args = [
            "--disable-blink-features=AutomationControlled",
            "--mute-audio",
            "--no-first-run",
            "--disable-sync",
            "--disable-translate",
            "--disable-background-networking",
            "--disable-extensions",
        ]
        args.append("--disable-features=AsyncDns")
        resolver_rules = get_chromium_host_resolver_rules()
        if resolver_rules:
            args.append(f"--host-resolver-rules={resolver_rules}")
        if headless:
            args.extend([
                "--headless=new",
                "--disable-gpu",
                "--disable-software-rasterizer",
                "--renderer-process-limit=1",
                "--js-flags=--max-old-space-size=256",
            ])
        return args

    def _start_browser_impl(self, headless: bool = True) -> tuple[bool, str]:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return False, 'Mobil APK modunda tarayıcı otomasyonu yerine Demo, BIST/Fon Tarama ve Konsey motoru aktiftir.'
        if not get_chromium_host_resolver_rules():
            prepare_dns_resolution()

        if self._is_page_alive():
            if self.headless_mod == headless:
                if not headless:
                    self._page.bring_to_front()
                self.aktif = True
                return True, "Midas Atlas oturumu zaten açık."
            else:
                self._save_session_state_impl()
                self._stop_browser_impl()

        self._stop_browser_impl()
        os.makedirs(PROFILE_DIR, exist_ok=True)
        self._playwright = sync_playwright().start()
        launch_kwargs = dict(
            user_data_dir=PROFILE_DIR,
            headless=headless,
            user_agent=DESKTOP_USER_AGENT,
            locale="tr-TR",
            timezone_id="Europe/Istanbul",
            viewport={"width": 1366, "height": 840},
            args=self._build_launch_args(headless),
        )
        self._context = None
        for ch in ("msedge", "chrome", None):
            try:
                kw = dict(launch_kwargs)
                if ch:
                    kw["channel"] = ch
                self._context = self._playwright.chromium.launch_persistent_context(**kw)
                break
            except Exception:
                continue
        if self._context is None:
            self._context = self._playwright.chromium.launch_persistent_context(**launch_kwargs)
        try:
            self._context.add_init_script(STEALTH_INIT_SCRIPT)
        except Exception:
            pass
        self._restore_session_cookies_impl()
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
        self._page.goto(MIDAS_ATLAS_URL, wait_until="domcontentloaded", timeout=35000)

        self.headless_mod = headless
        self.aktif = True
        time.sleep(1.2)
        self._dismiss_popups(self._page)
        logged_in, _ = self._check_and_save_login_impl()
        mod_txt = "Gizli Arka Plan" if headless else "Görünür Giriş Penceresi"
        if logged_in:
            self.son_durum = f"Midas Atlas ({mod_txt}) aktif ve oturum açık."
        else:
            self.son_durum = f"Midas Atlas ({mod_txt}) açıldı — giriş bekleniyor."
        self._log_step(self.son_durum, ok=logged_in or not headless)
        return True, self.son_durum

    def _switch_to_headless_impl(self) -> tuple[bool, str]:
        if self._is_page_alive():
            self._save_session_state_impl()
        ok, msg = self._start_browser_impl(headless=True)
        if ok and self.giris_yapildi:
            self._capture_preview(force=True)
            return True, "Giriş kaydedildi! Ekstra pencere kapatıldı ve bot gizli arka plan moduna geçti."
        elif ok:
            return False, "Gizli moda geçildi ancak henüz giriş algılanmadı. Lütfen önce Görünür Giriş Penceresi'nden giriş yapın."
        return False, msg

    def _stop_browser_impl(self) -> None:
        self._save_session_state_impl()
        try:
            if self._context:
                self._context.close()
        except Exception:
            pass
        try:
            if self._playwright:
                self._playwright.stop()
        except Exception:
            pass
        self._context = None
        self._playwright = None
        self._page = None
        self.aktif = False
        self.giris_yapildi = False
        self.preview = None
        self.son_durum = "Tarayıcı kapatıldı (oturum korundu)."

    def _is_logged_in_impl(self) -> tuple[bool, str]:
        if not self._is_page_alive():
            if self._context or self._playwright:
                self._stop_browser_impl()
            self.aktif = False
            self.giris_yapildi = False
            return False, "Tarayıcı penceresi kapalı."
        url = self._page.url.lower()
        try:
            body_low = (self._page.locator("body").inner_text(timeout=800) or "").lower()
            if "geçici olarak kısıtlandı" in body_low or "olağan dışı trafik" in body_low:
                self.giris_yapildi = False
                return False, "Midas güvenlik koruması: Bağlantı geçici olarak kısıtlandı. Birkaç dakika bekleyip Sayfayı Yenile'ye basın."
        except Exception:
            pass
        if not url.startswith("https://atlas.getmidas.com/") or any(
            part in url for part in ("/login", "/giris", "/auth")
        ) or self._page.locator("input[type=password]:visible").count():
            self.giris_yapildi = False
            return False, "Henüz giriş yapılmamış. Bot içindeki Midas ekranından telefon + şifre ile giriş yapın."
        self.giris_yapildi = True
        return True, f"Oturum aktif: {self._page.url}"

    def _check_and_save_login_impl(self) -> tuple[bool, str]:
        ok, msg = self._is_logged_in_impl()
        if ok:
            self._save_session_state_impl()
        return ok, msg

    def _dismiss_popups(self, page) -> None:
        try:
            for txt in ["Anladım", "Tamam", "Kapat", "Geç", "Atla"]:
                btn = page.locator(f"button:text-is('{txt}')").first
                if btn.count() > 0 and btn.is_visible():
                    btn.click(force=True)
                    time.sleep(0.2)
        except Exception:
            pass

    def _parse_alim_gucu(self, text: str) -> float | None:
        if not text:
            return None
        temiz = re.sub(r"\s+", " ", text.replace("\xa0", " "))
        # Önce açıkça ₺ veya TL geçen alım gücü ifadelerini ara (USD $ ile karışmasın!)
        tl_patterns = [
            r"₺\s*([0-9\.]+,[0-9]{2})\s*alım\s*gücü",
            r"([0-9\.]+,[0-9]{2})\s*(?:₺|TL)\s*alım\s*gücü",
            r"alım\s*gücü[:\s]*(?:₺|TL)\s*([0-9\.]+,[0-9]{2})",
            r"alım\s*gücü[:\s]*([0-9\.]+,[0-9]{2})\s*(?:₺|TL)",
            r"kullanılabilir\s*(?:nakit|bakiye|tl)[:\s]*₺?\s*([0-9\.]+,[0-9]{2})\s*(?:₺|TL)?",
        ]
        for pat in tl_patterns:
            matches = re.findall(pat, temiz, re.IGNORECASE)
            if matches:
                # Birden fazla eşleşme varsa en büyük TL değerini veya son geçerliyi al
                vals = []
                for raw in matches:
                    try:
                        vals.append(float(raw.replace(".", "").replace(",", ".")))
                    except Exception:
                        pass
                if vals:
                    return max(vals)

        # Yedek: dolar ($) işareti içermeyen genel alım gücü eşleşmesi
        for m in re.finditer(r"([^$\n]{0,12})([0-9\.]+,[0-9]{2})\s*alım\s*gücü", temiz, re.IGNORECASE):
            prefix = m.group(1)
            if "$" in prefix or "USD" in prefix.upper():
                continue
            try:
                return float(m.group(2).replace(".", "").replace(",", "."))
            except Exception:
                continue
        return None

    def read_atlas_open_orders(self) -> list[dict]:
        try:
            return self._run_on_worker(self._read_atlas_open_orders_impl, timeout=10.0)
        except Exception:
            return []

    def _read_atlas_open_orders_impl(self) -> list[dict]:
        """Midas Atlas'taki bekleyen açık emirleri (iptal edilebilir satırlar veya Emirler sekmesi) okur."""
        if not self._is_page_alive() or not self.giris_yapildi:
            return []
        page = self._page
        bekleyenler: list[dict] = []
        try:
            # 1) Önce görünür 'Emri iptal et' düğmelerinin satırlarını kontrol et
            cancels = page.get_by_role("button", name=re.compile(r"Emri iptal et|İptal", re.I))
            for i in range(min(cancels.count(), 15)):
                btn = cancels.nth(i)
                if not btn.is_visible():
                    continue
                row = btn.locator("xpath=./ancestor::*[self::tr or @role='row' or string-length(normalize-space(.)) < 160][1]")
                txt = (row.inner_text(timeout=600) or "").strip() if row.count() else ""
                m_sym = re.search(r"\b([A-Z]{4,5})\b", txt.upper())
                m_qty = re.search(r"(\d+)\s*(?:adet|lot)", txt, re.I)
                m_prc = re.search(r"([0-9\.]+,[0-9]{2})", txt)
                if m_sym:
                    adet = int(m_qty.group(1)) if m_qty else 0
                    fiyat = float(m_prc.group(1).replace(".", "").replace(",", ".")) if m_prc else 0.0
                    yon = "SAT" if "sat" in txt.lower() else "AL"
                    bekleyenler.append({
                        "sembol": m_sym.group(1),
                        "yon": yon,
                        "adet": adet,
                        "fiyat": fiyat,
                        "tutar_tl": round(adet * fiyat, 2),
                        "ozet": re.sub(r"\s+", " ", txt)[:90],
                    })
        except Exception:
            pass
        return bekleyenler

    def _sync_portfolio_impl(self) -> dict:
        if not self._is_page_alive():
            return {"ok": False, "nakit_tl": None, "acik_emirler": []}
        page = self._page
        nakit_tl = None
        try:
            body_text = page.locator("body").inner_text(timeout=3000)
            nakit_tl = self._parse_alim_gucu(body_text)
            # Eğer sayfa gövdesinde TL alım gücü bulunamadıysa veya düşük görünüyorsa emir penceresinden kesin TL alım gücünü oku
            if (nakit_tl is None or nakit_tl < 1.0) and not self.pending_order:
                if self._open_order_modal(page, "AL"):
                    try:
                        def read_cash():
                            nonlocal nakit_tl
                            modal = self._get_order_modal(page)
                            txt = modal.inner_text(timeout=1500) if modal is not None else page.locator("body").inner_text(timeout=1500)
                            val = self._parse_alim_gucu(txt)
                            if val is not None:
                                nakit_tl = val
                                return True
                            return False

                        self._wait_for(page, read_cash, 2.5)
                    finally:
                        if not self._close_existing_order_modal(page):
                            self._log_step("Bakiye kontrolü sonrası Atlas formu açık kaldı.", ok=False)
        except Exception:
            pass
        acik_emirler = self._read_atlas_open_orders_impl()
        if nakit_tl is not None:
            self._save_session_state_impl()
            self._log_step(f"Alım gücü okundu: ₺{nakit_tl:,.2f}" + (f" ({len(acik_emirler)} bekleyen emir)" if acik_emirler else ""))
        return {"ok": nakit_tl is not None, "nakit_tl": nakit_tl, "acik_emirler": acik_emirler}

    def _capture_preview(self, force: bool = False) -> bool:
        if not self._is_page_alive():
            return False
        now = time.monotonic()
        if not force and now - self._last_capture < 0.45:
            return False
        self._last_capture = now
        try:
            data = self._page.screenshot(type="jpeg", quality=66, scale="css", timeout=1200)
            self.preview = (time.time_ns(), time.time(), data)
            return True
        except Exception:
            return False

    @staticmethod
    def _one_visible(locator):
        matches = [item for item in locator.all() if item.is_visible()]
        return matches[0] if len(matches) == 1 else None

    def _get_order_modal(self, page):
        action = page.get_by_role("button", name=re.compile(r"^Emir [Vv]er$"))
        semantic = page.locator("[role=dialog], dialog, [aria-modal=true]").filter(has=action)
        modal = self._one_visible(semantic)
        if modal is not None and modal.get_by_role("button", name="Kapat", exact=True).count():
            return modal
        button = self._one_visible(action)
        if button is None:
            return None
        # The floating Atlas window places its header next to the form body.
        panels = button.locator(
            "xpath=./ancestor::*[not(self::body or self::html) and .//*[@id='order-type-select']"
            " and .//*[@role='tab'] and .//input]"
        ).filter(has=page.get_by_role("button", name="Kapat", exact=True))
        if panels.count():
            return panels.last
        if modal is not None:
            return modal
        return self._one_visible(button.locator(
            "xpath=./ancestor::*[.//*[@id='order-type-select'] and .//*[@role='tab']"
            " and .//input][1]"
        ))

    def _open_order_modal(self, page, karar: str = "AL") -> bool:
        if self._get_order_modal(page) is not None:
            return False
        self._dismiss_popups(page)
        # Midas Atlas ana grafik araç çubuğunda her zaman 'Al' düğmesi bulunur; 'Sat' sekmesi modal içindedir.
        label = "Al" if karar == "AL" else "Sat"
        button = self._one_visible(page.get_by_role("button", name=label, exact=True))
        if button is None and karar == "SAT":
            button = self._one_visible(page.get_by_role("button", name="Al", exact=True))
        if button is None:
            button = self._one_visible(page.locator("button:text-is('Al')"))
        if button is None:
            return False
        button.click(timeout=2000)
        modal = self._wait_for(page, lambda: self._get_order_modal(page))
        if modal is None:
            return False
        target_tab = "Al" if karar == "AL" else "Sat"
        tab = self._one_visible(modal.get_by_role("tab", name=re.compile(rf"^\s*{target_tab}\s*$")))
        if tab is not None:
            tab.click(timeout=1500)
            page.wait_for_timeout(250)
        return True

    def _close_existing_order_modal(self, page) -> bool:
        modal = self._get_order_modal(page)
        if modal is None:
            return True
        close = self._one_visible(modal.get_by_role("button", name="Kapat", exact=True))
        if close is not None:
            close.click(timeout=1500)
        else:
            page.keyboard.press("Escape")
        if self._wait_for(page, lambda: self._get_order_modal(page) is None, 2.5):
            return True
        self._log_step("Atlas emir penceresi kapanmadı. Form başlığındaki Kapat düğmesini kontrol edin.", ok=False)
        return False

    @staticmethod
    def _wait_for(page, check, seconds: float = 4.0):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            result = check()
            if result:
                return result
            page.wait_for_timeout(100)
        return None

    @staticmethod
    def _symbol_pattern(symbol: str):
        return re.compile(rf"(?<![A-Z0-9.]){re.escape(symbol)}(?![A-Z0-9.])")

    def _chart_symbol_button(self, page, symbol: str | None = None):
        # 1. Öncelik: Grafik araç çubuğu rolü üzerinden tam eşleşme
        try:
            toolbar = page.get_by_role("toolbar").filter(
                has=page.get_by_role("combobox", name="Grafik tipi", exact=True)
            )
            code = re.escape(symbol) if symbol else r"[A-Z0-9./-]+"
            btn = self._one_visible(toolbar.get_by_role(
                "button", name=re.compile(rf"^{code}(?:\s|$)")
            ))
            if btn is not None:
                return btn
        except Exception:
            pass

        # 2. Yedek: Grafik sol üst bölgesinde (x < 320, 100 < y < 190) sembol düğmesini bul
        try:
            btns = page.locator("button, [role='button']")
            for i in range(min(btns.count(), 60)):
                el = btns.nth(i)
                if not el.is_visible():
                    continue
                box = el.bounding_box()
                if not box or not (box["x"] < 320 and 100 < box["y"] < 190 and box["width"] >= 45):
                    continue
                txt = (el.inner_text() or "").strip()
                if not txt or txt in ("Al", "Sat", "TL"):
                    continue
                if symbol:
                    if self._symbol_pattern(symbol).search(txt.upper()):
                        return el
                elif "₺" in txt or re.search(r"\b[A-Z]{4,5}\b", txt):
                    return el
        except Exception:
            pass
        return None

    def _find_search_field(self, page):
        selectors = [
            page.get_by_role("combobox", name=re.compile(r"Varlıkları ara|Ara", re.I)),
            page.get_by_placeholder(re.compile(r"Varlıkları ara|Hisse|Sembol|Ara", re.I)),
            page.locator("input[type='search']"),
        ]
        for loc in selectors:
            f = self._one_visible(loc)
            if f is not None:
                return f
        return None

    def _find_bist_search_result(self, page, sembol: str):
        pat_strict = re.compile(rf"^{re.escape(sembol)}\b.*(?:BIST|BYF|FON)", re.I | re.S)
        pat_code = re.compile(rf"^\s*{re.escape(sembol)}\b", re.I)

        # 1. role="option" içinde önce BIST içeren, yoksa tam kodla başlayan
        opts = page.get_by_role("option")
        bist_matches = []
        code_matches = []
        for item in opts.all():
            try:
                if not item.is_visible():
                    continue
                txt = (item.inner_text() or "").strip()
                if pat_strict.search(txt):
                    bist_matches.append(item)
                elif pat_code.search(txt):
                    code_matches.append(item)
            except Exception:
                continue
        if bist_matches:
            return bist_matches[0]
        if code_matches:
            return code_matches[0]

        # 2. Yedek: açılır listede tam sembol metni (y > 120)
        exact = page.locator(f"xpath=//*[normalize-space(text())='{sembol}']")
        for item in exact.all():
            try:
                if not item.is_visible():
                    continue
                box = item.bounding_box()
                if box and box["y"] > 120:
                    return item
            except Exception:
                continue
        return None

    def _select_symbol_on_atlas(self, page, sembol: str) -> bool:
        self._dismiss_popups(page)
        if self._chart_symbol_button(page, sembol) is not None:
            return True

        field = self._find_search_field(page)
        if field is None:
            launcher = self._chart_symbol_button(page)
            if launcher is not None:
                launcher.click(timeout=2200)
                field = self._wait_for(page, lambda: self._find_search_field(page), 3.0)

        if field is None:
            # Üst sağdaki büyüteç/arama ikonunu dene
            for sel in ["[aria-label*='Ara']", "[data-testid*='search']", "button:has(svg)"]:
                try:
                    for el in page.locator(sel).all()[:25]:
                        if not el.is_visible():
                            continue
                        box = el.bounding_box()
                        if box and ((box["x"] > 700 and box["y"] < 120) or (box["x"] < 140 and 105 < box["y"] < 170)):
                            el.click(timeout=1500)
                            field = self._wait_for(page, lambda: self._find_search_field(page), 1.5)
                            if field is not None:
                                break
                    if field is not None:
                        break
                except Exception:
                    continue

        if field is None:
            self._log_step("Grafikte Varlıkları ara alanı açılmadı.", ok=False)
            return False

        field.click(timeout=1500)
        field.fill("", timeout=1500)
        field.press_sequentially(sembol, delay=35, timeout=2500)
        self._capture_preview()

        result = self._wait_for(page, lambda: self._find_bist_search_result(page, sembol), 7.0)
        if result is not None:
            result.click(timeout=2200)
        else:
            # Son çare: klavye ile ilk sonucu seç
            field.press("ArrowDown", timeout=1000)
            page.wait_for_timeout(150)
            field.press("Enter", timeout=1000)

        if not self._wait_for(page, lambda: self._chart_symbol_button(page, sembol) is not None, 5.0):
            self._log_step(f"{sembol}: Seçim grafik başlığında doğrulanamadı.", ok=False)
            return False
        self._log_step(f"{sembol}: Hisse / Fon arama sonucu grafikte seçildi.")
        return True

    @staticmethod
    def _decimal(text: str) -> Decimal:
        value = re.sub(r"[\s₺]", "", str(text)).removesuffix("TL")
        if "," in value:
            if "." in value:
                value = value.replace(".", "")
            value = value.replace(",", ".")
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
            raise InvalidOperation
        return Decimal(value)

    def _modal_input(self, modal, label: str):
        pattern = re.compile(label, re.I)
        loc = self._one_visible(modal.get_by_label(pattern).and_(modal.locator("input")))
        if loc is not None:
            return loc
        label_loc = self._one_visible(modal.get_by_text(pattern))
        if label_loc is None:
            return None
        return self._one_visible(label_loc.locator(
            "xpath=./ancestor::*[count(.//input[not(@type='hidden')])=1][1]//input[not(@type='hidden')]"
        ).and_(modal.locator("input")))

    def _fill_react_input(self, loc, amount: Decimal, price: bool = False) -> bool:
        if price:
            value = format(amount, ".2f")
        else:
            norm = amount.normalize()
            value = format(norm, "f") if norm != norm.to_integral_value() else format(norm, ".0f")
        is_dec = price or ("." in value)
        values = [value.replace(".", ","), value] if is_dec and loc.get_attribute("type") != "number" else [value]
        for candidate in dict.fromkeys(values):
            loc.fill(candidate, timeout=1400)
            loc.press("Tab", timeout=1000)
            if self._input_matches(loc, amount, price):
                return True
        for candidate in dict.fromkeys(values):
            loc.press("ControlOrMeta+a", timeout=1000)
            loc.press("Backspace", timeout=1000)
            loc.press_sequentially(candidate, delay=40, timeout=1800)
            loc.press("Tab", timeout=1000)
            if self._input_matches(loc, amount, price):
                return True
        return False

    def _input_matches(self, loc, amount: Decimal, price: bool) -> bool:
        try:
            raw = loc.input_value(timeout=1000)
            if not price and re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{3})+", raw):
                raw = raw.replace(".", "")
            if price and loc.get_attribute("type") != "number" and re.fullmatch(r"[0-9]+\.[0-9]{3}", raw):
                return False
            return self._decimal(raw) == amount
        except InvalidOperation:
            return False

    def _execute_order_impl(self, taslak: dict, auto_submit: bool = False) -> tuple[bool, str]:
        karar = taslak.get("karar")
        if karar not in {"AL", "SAT"}:
            return True, "Emir kararı yok."
        sembol = str(taslak.get("sembol", "")).strip().upper().removesuffix(".IS")
        try:
            lot = self._decimal(taslak.get("lot", ""))
            fiyat = self._decimal(taslak.get("fiyat", ""))
            if (not re.fullmatch(r"[A-Z0-9]{1,12}(?:\.[A-Z0-9]{1,4})?", sembol) or lot <= 0
                    or fiyat <= 0):
                raise InvalidOperation
        except InvalidOperation:
            return False, "Geçersiz hisse/fon kodu, adet veya limit fiyatı."

        page = self._page
        stage = "Oturum"
        try:
            logged_in, message = self._is_logged_in_impl()
            if not logged_in:
                return False, message
            if self.pending_order:
                return False, "Önceki emir Atlas'ta kontrol edilmeyi bekliyor. Yeni emir durduruldu."

            if sembol in self.open_orders:
                return False, f"{sembol}: Atlas’ta takip edilen emir var. Yeni emir engellendi."
            stage = "Hisse seçimi"
            if not self._close_existing_order_modal(page):
                return False, f"{sembol}: Önceki Atlas emir penceresi kapatılamadı."
            if not self._select_symbol_on_atlas(page, sembol):
                return False, f"{sembol}: Atlas aramasında tek ve kesin eşleşme seçilemedi."
            if page.get_by_role("button", name="Emri iptal et", exact=True).count():
                # Atlas'ta önceden kalmış açık emri takibe al ki bot aynı hisseyi tekrar denemesin
                if sembol not in self.open_orders:
                    self._store_open({**self.open_orders, sembol: f"{sembol} AL | {lot:.0f} adet @ {fiyat:.2f} TL (Mevcut)"})
                return False, f"{sembol}: Atlas'ta zaten açık emir bulundu; takibe alındı, sonraki hisse/fona geçiliyor."
            stage = f"{karar} penceresi"
            if not self._open_order_modal(page, karar):
                return False, f"{sembol}: {karar} düğmesi veya emir penceresi bulunamadı."
            modal = self._get_order_modal(page)
            if modal is None or not self._symbol_pattern(sembol).search(modal.inner_text(timeout=1500).upper()):
                return False, f"{sembol}: Emir penceresindeki hisse/fon kodu doğrulanamadı."
            side = modal.locator("[aria-selected=true], [aria-pressed=true], [data-state=active]")
            expected = "Al" if karar == "AL" else "Sat"
            other = "Sat" if karar == "AL" else "Al"
            if side.filter(has_text=re.compile(rf"^\s*{other}\s*$")).count():
                return False, f"{sembol}: Emir yönü {expected} ile eşleşmiyor."
            tabs = modal.get_by_role("tab", name=re.compile(r"^(Al|Sat)$"))
            if tabs.count() and not tabs.and_(side).filter(has_text=re.compile(rf"^\s*{expected}\s*$")).count():
                return False, f"{sembol}: Aktif emir yönü doğrulanamadı."
            self._log_step(f"{sembol} {karar} penceresi açıldı")
            self._capture_preview()

            stage = "Limit fiyatı ve adet"
            price_input = self._modal_input(modal, r"^(?:Limit\s+)?Fiyat[ıi]?(?:\s*\(TL\))?$")
            lot_input = self._modal_input(modal, r"^(?:Adet|Lot)(?:\s*\(Lot\))?$")
            if price_input is None or lot_input is None or price_input.and_(lot_input).count():
                return False, f"{sembol}: Ayrı limit fiyatı ve adet kutuları bulunamadı."
            if not self._fill_react_input(price_input, fiyat, price=True):
                return False, f"{sembol}: Limit fiyatı Atlas'ta doğrulanamadı."
            if not self._fill_react_input(lot_input, lot):
                return False, f"{sembol}: Adet Atlas'ta doğrulanamadı."
            if not self._input_matches(price_input, fiyat, True) or not self._input_matches(lot_input, lot, False):
                return False, f"{sembol}: Formdaki fiyat veya adet son kontrolde değişti."
            if not self._symbol_pattern(sembol).search(modal.inner_text(timeout=1500).upper()):
                return False, f"{sembol}: Formdaki hisse/fon kodu son kontrolde değişti."

            lot_str = format(lot.normalize(), "f") if lot != lot.to_integral_value() else f"{lot:.0f}"
            summary = f"{sembol} {karar} | {lot_str} adet @ {fiyat:.2f} TL"
            if not auto_submit:
                self.set_pending(summary)
                return True, f"{summary} | Taslak hazır. Emri Atlas'ta inceleyin."
            stage = "Emir ver"
            button = self._one_visible(modal.get_by_role("button", name=re.compile(r"^Emir ver$", re.I)))
            if button is None or not button.is_enabled():
                return False, f"{sembol}: Emir ver düğmesi pasif veya belirsiz."
            # Once attempted, require reconciliation before any retry.
            self.set_pending(summary, persist=True)
            button.click(timeout=2200)
            if self._wait_for(page, self._reconcile_pending, 6.0):
                return True, f"{summary} | Atlas’ta açık limit emri doğrulandı."
            return False, f"{summary} | Atlas sonucu doğrulanamadı. Yeni emirler beklemede, analiz açık."
        except Exception as exc:
            detail = str(exc).splitlines()[0]
            return False, f"{stage} ({sembol}): {detail}"
        finally:
            if auto_submit:
                try:
                    if self._get_order_modal(page) is not None:
                        self._close_existing_order_modal(page)
                except Exception:
                    pass
            self._capture_preview(force=True)
