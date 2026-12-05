import base64
import hashlib
import hmac
import os
import platform
import uuid

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_PEPPER = b"OgiMidasHisseBot_VIP_SecGuard_2026_!#98"

SEALED_HASHES = {
    "auth_db.py": "7f3dcf5c0d7d8a254d1e6988f909e4321f2e72cfab94e4cda8350983269c7974",
    "server.py": "96aa1cbb05f9a84ad687fd5bb4952b8c7de9d94aca011d9f6de9f47152eb0e0b",
    "midas_atlas.py": "73c4ebc0981923ee1f8d241a84a4567dd742fac60c8b45d5d3d7c4e7bc673c1d",
    "agents.py": "eb3b0a34e018d5e24845321929e80074bc1ece7cb96e4fa62799a2a97f5058ad",
    "static/index.html": "8538a6506667a3a98d30647912552b2c30dfbaae0f5dd60a9c314091cfd4e601"
}


def get_machine_fingerprint() -> str:
    """Bu bilgisayara özgü donanım/sistem parmak izi üretir (kopyalamaya karşı)."""
    raw = f"{platform.node()}|{platform.machine()}|{platform.system()}|{uuid.getnode()}"
    return hashlib.sha256(raw.encode("utf-8") + _PEPPER).hexdigest()


def _derive_key() -> bytes:
    fp = get_machine_fingerprint().encode("utf-8")
    return hashlib.pbkdf2_hmac("sha256", fp, _PEPPER, 60000)


def encrypt_for_machine(plain_text: str) -> str:
    """Hassas verileri yalnızca bu bilgisayarda çözülebilecek şekilde şifreler."""
    if not plain_text:
        return ""
    key = _derive_key()
    data = plain_text.encode("utf-8")
    out = bytearray()
    for i, b in enumerate(data):
        stream_b = hashlib.sha256(key + i.to_bytes(4, "big")).digest()[0]
        out.append(b ^ stream_b)
    mac = hmac.new(key, bytes(out), hashlib.sha256).digest()[:16]
    return base64.b64encode(mac + bytes(out)).decode("ascii")


def decrypt_for_machine(token: str) -> str:
    """Makineye özel şifrelenmiş veriyi doğrular ve çözer; başka makinede veya müdahalede boş döner."""
    if not token:
        return ""
    try:
        raw = base64.b64decode(token.encode("ascii"))
        if len(raw) < 16:
            return ""
        mac, enc = raw[:16], raw[16:]
        key = _derive_key()
        expected_mac = hmac.new(key, enc, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(mac, expected_mac):
            return ""
        out = bytearray()
        for i, b in enumerate(enc):
            stream_b = hashlib.sha256(key + i.to_bytes(4, "big")).digest()[0]
            out.append(b ^ stream_b)
        return bytes(out).decode("utf-8")
    except Exception:
        return ""


def verify_runtime_integrity() -> tuple[bool, str]:
    """Kırma/crack/bypass girişimlerine karşı kritik dosyaların SHA-256 mührünü doğrular."""
    for rel, expected_sha in SEALED_HASHES.items():
        path = os.path.join(BASE_DIR, rel)
        if not os.path.isfile(path):
            if os.environ.get("OGIMIDAS_CHAQUOPY") == "1" and rel.endswith(".py"):
                continue
            return False, f"Kritik güvenlik dosyası eksik: {rel}"
        try:
            with open(path, "rb") as f:
                actual_sha = hashlib.sha256(f.read()).hexdigest()
            if not hmac.compare_digest(actual_sha, expected_sha):
                return False, f"Güvenlik bütünlüğü ihlali ({rel} değiştirilmiş); program kilitlendi."
        except Exception as exc:
            return False, f"Güvenlik okuma hatası ({rel}): {exc}"
    return True, "Güvenlik mührü doğrulandı."
