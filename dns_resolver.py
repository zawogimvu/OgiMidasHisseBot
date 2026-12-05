import json
import socket
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

CRITICAL_HOSTS = [
    "atlas.getmidas.com",
    "www.getmidas.com",
    "getmidas.com",
    "query1.finance.yahoo.com",
    "query2.finance.yahoo.com",
]

_DNS_LOCK = threading.Lock()
_RESOLVED_MAP: dict[str, str] = {}
_LAST_REPORT: dict = {
    "ok": True,
    "kaynak": "Henüz kontrol edilmedi",
    "cozulenler": {},
    "hatalar": [],
    "sure_ms": 0,
    "guncelleme": "",
}


def _resolve_system(host: str, timeout: float = 2.0) -> str | None:
    """Sistem DNS üzerinden IPv4 çözer; kilitlenmeyi önlemek için zaman aşımı uygular."""
    res_box: list[str | None] = [None]

    def _job():
        try:
            infos = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
            if infos:
                res_box[0] = infos[0][4][0]
        except Exception:
            pass

    t = threading.Thread(target=_job, daemon=True)
    t.start()
    t.join(timeout=timeout)
    return res_box[0]


def _resolve_doh(host: str, timeout: float = 3.0) -> str | None:
    """Sistem DNS başarısız olursa Cloudflare (1.1.1.1) ve Google (8.8.8.8) DoH üzerinden çözer."""
    endpoints = [
        (f"https://1.1.1.1/dns-query?name={host}&type=A", {"Accept": "application/dns-json"}),
        (f"https://dns.google/resolve?name={host}&type=A", {"Accept": "application/json"}),
    ]
    for url, headers in endpoints:
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    continue
                data = json.loads(resp.read().decode("utf-8"))
                for ans in data.get("Answer") or []:
                    if ans.get("type") == 1 and ans.get("data"):
                        return str(ans["data"]).strip()
        except Exception:
            continue
    return None


def prepare_dns_resolution(hosts: list[str] | None = None) -> dict:
    """Başlangıçta ve arka planda kritik Midas/BIST alan adlarını çözer, DNS sorunlarını giderir."""
    targets = list(hosts or CRITICAL_HOSTS)
    t0 = time.monotonic()
    cozulenler: dict[str, str] = {}
    doh_kullanilan: list[str] = []
    hatalar: list[str] = []

    def _resolve_one(h: str):
        ip = _resolve_system(h, timeout=1.8)
        if ip:
            return h, ip, "system"
        ip_doh = _resolve_doh(h, timeout=2.8)
        if ip_doh:
            return h, ip_doh, "doh"
        return h, None, "fail"

    with ThreadPoolExecutor(max_workers=min(6, len(targets) or 1)) as ex:
        futs = [ex.submit(_resolve_one, h) for h in targets]
        for fut in as_completed(futs):
            try:
                h, ip, src = fut.result()
                if ip:
                    cozulenler[h] = ip
                    if src == "doh":
                        doh_kullanilan.append(h)
                else:
                    hatalar.append(h)
            except Exception:
                pass

    sure_ms = int((time.monotonic() - t0) * 1000)
    if doh_kullanilan:
        kaynak = f"DoH Yedek DNS ({len(doh_kullanilan)} alan adı kurtarıldı)"
    elif cozulenler:
        kaynak = "Sistem DNS (Sağlıklı)"
    else:
        kaynak = "Çevrimdışı / DNS Erişilemedi"

    report = {
        "ok": "atlas.getmidas.com" in cozulenler or len(cozulenler) > 0,
        "midas_ok": "atlas.getmidas.com" in cozulenler,
        "kaynak": kaynak,
        "cozulenler": cozulenler,
        "doh_kullanilan": doh_kullanilan,
        "hatalar": hatalar,
        "sure_ms": sure_ms,
        "guncelleme": time.strftime("%H:%M:%S"),
    }

    with _DNS_LOCK:
        _RESOLVED_MAP.update(cozulenler)
        _LAST_REPORT.clear()
        _LAST_REPORT.update(report)

    return report


def get_chromium_host_resolver_rules() -> str | None:
    """Sadece sistem DNS başarısız olup DoH kullanıldığında Chromium --host-resolver-rules üretir."""
    with _DNS_LOCK:
        doh_hosts = set(_LAST_REPORT.get("doh_kullanilan") or [])
        if not doh_hosts:
            return None
        items = [f"MAP {host} {ip}" for host, ip in _RESOLVED_MAP.items() if ip and host in doh_hosts]
    if not items:
        return None
    return ",".join(items)


def get_dns_status() -> dict:
    with _DNS_LOCK:
        return dict(_LAST_REPORT)
