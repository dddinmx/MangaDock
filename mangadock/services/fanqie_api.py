# -*- coding: utf-8 -*-
"""Direct Fanqie (番茄漫画) upstream client.

Ported from the verified MangaDock-extensions recipe (Android 1.4.3 /
Aidoku v2, 2026-12-23): a real ttEncrypt device registration (aid=1967)
instead of a burned fixed identity, Argus (0.0.8 shape) + Ladon signing on
every request, directory via bookapi/directory/all_items/v, chapter content
via crypt/registerkey + reader/batch_full/v, and page images decrypted with
AES-256-GCM (IV12 + ciphertext + tag16).

This replaces the old private relay API (fanqie.dddinmx.cn, NXDOMAIN since
2026-12): MangaDock now talks to the Fanqie upstream directly, so no relay
URL/token configuration remains. The device identity (device_id/iid/model/
brand + chapter key) is persisted in ``instance/fanqie_device.json`` (0600,
override with MANGADOCK_FANQIE_DEVICE_FILE) and reused across restarts. An
empty HTTP 200 body means the identity is throttled or unregistered: retry
on the backup host, then rotate to a freshly registered identity.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import random
import re
import secrets
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

import requests
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

from mangadock.settings import FANQIE_DEVICE_FILE


HOSTS = (
    "https://reading.snssdk.com/reading",
    "https://api5-normal-sinfonlinec.fqnovel.com/reading",
)
REGISTER_URL = "https://i.snssdk.com/service/2/device_register/?tt_data=a"
AID = "1967"
LICENSE_ID = "1611921764"
_SIGN_KEY = bytes([
    0xAC, 0x1A, 0xDA, 0xAE, 0x95, 0xA7, 0xAF, 0x94, 0xA5, 0x11, 0x4A, 0xB3,
    0xB3, 0xA9, 0x7D, 0xD8, 0x00, 0x50, 0xAA, 0x0A, 0x39, 0x31, 0x4C, 0x40,
    0x52, 0x8C, 0xAE, 0xC9, 0x52, 0x56, 0xC2, 0x8C,
])
_SHARED_KEY = bytes([
    172, 37, 198, 125, 221, 143, 56, 193, 179, 122, 35, 72, 130, 142, 34, 46,
])
# base64 fixed blob mixed into the ttEncrypt key derivation (extensions recipe).
_REG_FIXED_B64 = (
    "TdTC5rgxYgkOUrPHpnM7pByyRiuCmrWKGWs521cXdST0m69/COjWjSanLjfBqVovHwWlGJKu8pSXMrYqOKrdWA=="
)
_BOOK_ID_RE = re.compile(r"\d{8,24}")
_DIGIT_RUN_RE = re.compile(r"\d+")
_IDENTITY_LOCK = threading.Lock()
_COVER_URL_CACHE: dict[str, str] = {}


class FanqieApiError(RuntimeError):
    def __init__(self, message: str, code: str = "API_ERROR", status_code: int | None = None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def is_configured() -> bool:
    """Direct upstream needs no configuration; always available."""
    return True


# ---------------------------------------------------------------------------
# Crypto primitives (ported from MangaDock-extensions aidoku/fanqie crypto.rs;
# AES/SHA-512/MD5 come from cryptography/hashlib, SM3/Simon/Speck are ported)
# ---------------------------------------------------------------------------

def _sm3_pure(data: bytes) -> bytes:
    def rol(value: int, bits: int) -> int:
        bits %= 32
        return ((value << bits) | (value >> (32 - bits))) & 0xFFFFFFFF if bits else value

    padded = bytearray(data)
    bit_len = len(data) * 8
    padded.append(0x80)
    while len(padded) % 64 != 56:
        padded.append(0)
    padded += bit_len.to_bytes(8, "big")
    state = [
        0x7380166F, 0x4914B2B9, 0x172442D7, 0xDA8A0600,
        0xA96F30BC, 0x163138AA, 0xE38DEE4D, 0xB0FB0E4E,
    ]
    for offset in range(0, len(padded), 64):
        chunk = padded[offset:offset + 64]
        words = [int.from_bytes(chunk[4 * i:4 * i + 4], "big") for i in range(16)]
        for i in range(16, 68):
            x = words[i - 16] ^ words[i - 9] ^ rol(words[i - 3], 15)
            words.append(
                (x ^ rol(x, 15) ^ rol(x, 23) ^ rol(words[i - 13], 7) ^ words[i - 6])
                & 0xFFFFFFFF
            )
        a, b, c, d, e, f, g, h = state
        for i in range(64):
            a12 = rol(a, 12)
            t = 0x79CC4519 if i < 16 else 0x7A879D8A
            s1 = rol((a12 + e + rol(t, i)) & 0xFFFFFFFF, 7)
            s2 = s1 ^ a12
            ff = (a ^ b ^ c) if i < 16 else ((a & b) | (a & c) | (b & c))
            gg = (e ^ f ^ g) if i < 16 else ((e & f) | (~e & g))
            t1 = (ff + d + s2 + (words[i] ^ words[i + 4])) & 0xFFFFFFFF
            t2 = (gg + h + s1 + words[i]) & 0xFFFFFFFF
            d, c, b, a = c, rol(b, 9), a, t1
            h, g, f, e = g, rol(f, 19), e, (t2 ^ rol(t2, 9) ^ rol(t2, 17)) & 0xFFFFFFFF
        state = [s ^ v for s, v in zip(state, (a, b, c, d, e, f, g, h))]
    return b"".join(value.to_bytes(4, "big") for value in state)


def _sm3(data: bytes) -> bytes:
    try:
        return hashlib.new("sm3", data).digest()
    except (ValueError, TypeError):  # OpenSSL build without SM3
        return _sm3_pure(data)


def _pad16(data: bytes) -> bytes:
    pad = 16 - len(data) % 16
    return data + bytes([pad]) * pad


def _unpad16(data: bytes) -> bytes | None:
    if not data:
        return None
    pad = data[-1]
    if pad == 0 or pad > 16 or pad > len(data) or data[-pad:] != bytes([pad]) * pad:
        return None
    return data[:-pad]


def _aes_cbc_encrypt(key: bytes, iv: bytes, plain: bytes) -> bytes:
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(_pad16(plain)) + encryptor.finalize()


def _aes_cbc_decrypt(key: bytes, iv: bytes, cipher: bytes) -> bytes | None:
    if not cipher or len(cipher) % 16:
        return None
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return _unpad16(decryptor.update(cipher) + decryptor.finalize())


def _quote_plus(value: str) -> str:
    out = []
    for byte in value.encode("utf-8"):
        char = chr(byte)
        if char.isascii() and (char.isalnum() or char in "._-~"):
            out.append(char)
        elif byte == 0x20:
            out.append("+")
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def _quote_plus_decode(value: str) -> str:
    raw = bytearray()
    index = 0
    while index < len(value):
        char = value[index]
        if char == "+":
            raw.append(0x20)
            index += 1
        elif char == "%" and index + 2 < len(value):
            try:
                raw.append(int(value[index + 1:index + 3], 16))
                index += 3
            except ValueError:
                raw.extend(char.encode())
                index += 1
        else:
            raw.extend(char.encode())
            index += 1
    return raw.decode("utf-8", "replace")


def _simon_encrypt(x: int, y: int, key: list[int]) -> tuple[int, int]:
    mask = 0xFFFFFFFFFFFFFFFF
    z4 = 0x3DC94C3A046D678B

    def ror(value: int, bits: int) -> int:
        return ((value >> bits) | (value << (64 - bits))) & mask

    def rol(value: int, bits: int) -> int:
        return ((value << bits) | (value >> (64 - bits))) & mask

    round_keys = list(key)
    for i in range(4, 72):
        tmp = ror(round_keys[i - 1], 3) ^ round_keys[i - 3]
        tmp ^= ror(tmp, 1)
        round_keys.append(
            (~round_keys[i - 4] ^ tmp ^ ((z4 >> ((i - 4) % 62)) & 1) ^ 3) & mask
        )
    for round_key in round_keys[:72]:
        x, y = y, x ^ ((rol(y, 1) & rol(y, 8)) ^ rol(y, 2) ^ round_key)
        y &= mask
    return x, y


def _speck_encrypt(key: bytes, plaintext: bytes) -> bytes:
    mask = 0xFFFFFFFFFFFFFFFF

    def le(chunk: bytes) -> int:
        return int.from_bytes(chunk, "little")

    def ror(value: int, bits: int) -> int:
        return ((value >> bits) | (value << (64 - bits))) & mask

    def rol(value: int, bits: int) -> int:
        return ((value << bits) | (value >> (64 - bits))) & mask

    ks = [le(key[0:8])]
    ls = [le(key[8:16]), le(key[16:24]), le(key[24:32])]
    for x in range(33):
        new_x = (x ^ ((ror(ls[x], 8) + ks[x]) & mask)) & mask
        ls.append(new_x)
        ks.append(new_x ^ rol(ks[x], 3))
    out = bytearray()
    padded = _pad16(plaintext)
    for offset in range(0, len(padded), 16):
        chunk = padded[offset:offset + 16]
        y, x = le(chunk[0:8]), le(chunk[8:16])
        for round_key in ks:
            x = (round_key ^ ((ror(x, 8) + y) & mask)) & mask
            y = x ^ rol(y, 3)
        out += y.to_bytes(8, "little") + x.to_bytes(8, "little")
    return bytes(out)


class _Pb:
    """Minimal protobuf writer matching the extensions Argus encoding
    (varints truncated to 32 bits, as in crypto.rs)."""

    def __init__(self):
        self.parts = bytearray()

    def _varint_raw(self, value: int) -> None:
        number = value & 0xFFFFFFFF
        while number >= 0x80:
            self.parts.append((number & 0x7F) | 0x80)
            number >>= 7
        self.parts.append(number)

    def varint(self, field: int, value: int) -> None:
        self._varint_raw(field << 3)
        self._varint_raw(value)

    def bytes(self, field: int, data: bytes) -> None:
        self._varint_raw((field << 3) | 2)
        self._varint_raw(len(data))
        self.parts += data

    def string(self, field: int, value: str) -> None:
        self.bytes(field, value.encode("utf-8"))


def _query_param(query: str, name: str) -> str:
    for part in query.split("&"):
        key, sep, value = part.partition("=")
        if sep and key == name:
            return value
    return ""


def argus(query: str, stub_hex: str, ts: int, rand: int) -> str:
    """Argus header (new 0.0.8 shape). ``stub_hex`` is md5(body) hex or ''."""
    body_hash_input = bytes.fromhex(stub_hex) if stub_hex else bytes(16)
    body_hash = _sm3(body_hash_input)
    query_hash = _sm3(query.encode("utf-8")) if query else _sm3(bytes(16))
    device_type_raw = _query_param(query, "device_type")
    device_type = _quote_plus_decode(device_type_raw) if device_type_raw else "P30"
    os_version = _query_param(query, "os_version") or "10"
    writer = _Pb()
    writer.varint(1, 0x20200929 * 2)
    writer.varint(2, 2)
    writer.varint(3, rand)
    writer.string(4, AID)
    writer.string(5, _query_param(query, "device_id"))
    writer.string(6, LICENSE_ID)
    writer.string(7, _query_param(query, "version_name"))
    writer.string(8, "v04.04.05-ov-android")
    writer.varint(9, 134744640)
    writer.bytes(10, bytes(8))
    writer.varint(11, 0)
    writer.varint(12, ts * 2)
    writer.bytes(13, body_hash[:6])
    writer.bytes(14, query_hash[:6])
    writer.varint(20, 738)
    sub = _Pb()
    sub.string(1, device_type)
    sub.string(2, os_version)
    sub.string(3, "googleplay")
    sub.varint(4, 1342177280)
    writer.bytes(23, bytes(sub.parts))

    protobuf = _pad16(bytes(writer.parts))
    sm3_out = _sm3(_SIGN_KEY + bytes([0xF2, 0x81, 0x61, 0x6F]) + _SIGN_KEY)
    simon_key = [
        int.from_bytes(sm3_out[8 * i:8 * i + 8], "little") for i in range(4)
    ]
    data = bytearray([0xF2, 0xF7, 0xFC, 0xFF, 0xF2, 0xF7, 0xFC, 0xFF])
    for offset in range(0, len(protobuf), 16):
        chunk = protobuf[offset:offset + 16]
        lo = int.from_bytes(chunk[0:8], "little")
        hi = int.from_bytes(chunk[8:16], "little")
        enc_lo, enc_hi = _simon_encrypt(lo, hi, simon_key)
        data += enc_lo.to_bytes(8, "little") + enc_hi.to_bytes(8, "little")
    for i in range(8, len(data)):
        data[i] ^= data[i % 8]
    data.reverse()
    plain = bytes([0xA6, 0x6E, 0xAD, 0x9F, 0x77, 0x01, 0xD0, 0x0C, 0x18])
    plain += bytes(data) + bytes([0x61, 0x6F])
    cipher = _aes_cbc_encrypt(
        hashlib.md5(_SIGN_KEY[:16]).digest(),
        hashlib.md5(_SIGN_KEY[16:32]).digest(),
        plain,
    )
    return base64.b64encode(bytes([0xF2, 0x81]) + cipher).decode("ascii")


def ladon(ts: int, random4: bytes) -> str:
    key_hex = hashlib.md5(random4 + AID.encode()).hexdigest()
    plain = f"{ts}-{LICENSE_ID}-{AID}".encode()
    return base64.b64encode(random4 + _speck_encrypt(key_hex.encode(), plain)).decode("ascii")


def _register_key_content(device_id: int, iv: bytes) -> str:
    cipher = _aes_cbc_encrypt(_SHARED_KEY, iv, device_id.to_bytes(8, "little"))
    return base64.b64encode(iv + cipher).decode("ascii")


def _parse_register_key(value: str) -> bytes | None:
    try:
        buf = base64.b64decode(value)
    except (ValueError, TypeError):
        return None
    if len(buf) <= 16:
        return None
    return _aes_cbc_decrypt(_SHARED_KEY, buf[:16], buf[16:])


def _decrypt_chapter(value: str, key: bytes, compress_status: int) -> bytes | None:
    try:
        buf = base64.b64decode(value)
    except (ValueError, TypeError):
        return None
    if len(buf) <= 16:
        return None
    plain = _aes_cbc_decrypt(key, buf[:16], buf[16:])
    if plain is None:
        return None
    if compress_status == 1:
        try:
            return gzip.decompress(plain)
        except OSError:
            return None
    return plain


def decrypt_image(data: bytes, encrypt_key_hex: str) -> bytes | None:
    """Manga page image: AES-256-GCM, layout IV(12) + ciphertext + tag(16)."""
    try:
        key = bytes.fromhex(encrypt_key_hex)
    except ValueError:
        return None
    if len(data) < 12 + 16:
        return None
    try:
        return AESGCM(key).decrypt(data[:12], data[12:], None)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Device identity: ttEncrypt registration + persistence
# ---------------------------------------------------------------------------

_MODELS = [
    "RMX1931", "MI8", "Honor10", "P30", "V1921A", "Redmi Note 7",
    "Redmi K20 Pro", "MI 9", "Mi 10 Pro", "SM-G9750", "Pixel 6", "HD1910",
    "M2011K2C", "LIO-AN00", "VOG-TL00", "PCLM10", "GM1900", "Pixel 7 Pro",
    "Pixel 6a", "SM-N9760", "POCO F1",
]
_BRANDS = [
    "realme", "Xiaomi", "Huawei", "OPPO", "vivo", "samsung", "OnePlus",
    "google", "Redmi", "HONOR", "motorola", "POCO",
]
_OS_VERS = [("9", 29), ("10", 30), ("11", 31), ("12", 32), ("13", 33), ("14", 34)]


def _str_field(data, key: str) -> str:
    if not isinstance(data, dict):
        return ""
    value = data.get(key)
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(int(value)) if float(value).is_integer() else str(value)
    return ""


def _identity_path() -> Path:
    return Path(FANQIE_DEVICE_FILE)


def _load_identity() -> dict | None:
    try:
        data = json.loads(_identity_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if not _str_field(data, "device_id") or not _str_field(data, "iid"):
        return None
    return {
        "device_id": _str_field(data, "device_id"),
        "iid": _str_field(data, "iid"),
        "device_type": _str_field(data, "device_type") or "P30",
        "device_brand": _str_field(data, "device_brand") or "realme",
        "chapter_key_hex": _str_field(data, "chapter_key_hex"),
        "chapter_keyver": _str_field(data, "chapter_keyver"),
    }


def _save_identity(identity: dict) -> None:
    path = _identity_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(identity, handle, ensure_ascii=False)
            handle.write("\n")
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


@contextmanager
def _identity_file_lock():
    path = Path(str(_identity_path()) + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _registration_body(identity_seed: dict, now_ms: int) -> bytes:
    """Build the ttEncrypt device_register body (extensions recipe)."""
    header = {
        "display_name": "番茄免费小说",
        "aid": 1967,
        "channel": "43536163a",
        "package": "com.dragon.read",
        "sdk_version": "3.7.0-rc.25-fanqie-xiaoshuo",
        "sdk_target_version": 29,
        "git_hash": "711d1a7",
        "density_dpi": 240,
        "display_density": "hdpi",
        "resolution": "720x1280",
        "language": "zh",
        "timezone": 8,
        "access": "wifi",
        "not_request_sender": 0,
        "carrier": "CHINA MOBILE",
        "mcc_mnc": "46000",
        "region": "CN",
        "tz_name": "Asia/Shanghai",
        "tz_offset": 28800,
        "sim_region": "cn",
        "sim_serial_number": [],
        "oaid_may_support": False,
        "device_platform": "android",
        "custom": {"host_bit": 32, "dragon_device_type": 0},
        "pre_installed_channel": "",
        "is_system_app": 0,
        "sdk_flavor": "china",
        "guest_mode": 0,
        "os": "Android",
        "os_version": identity_seed["os_version"],
        "os_api": identity_seed["os_api"],
        "device_model": identity_seed["device_type"],
        "device_brand": identity_seed["device_brand"],
        "device_manufacturer": identity_seed["device_brand"],
        "cpu_abi": "arm64-v8a",
        "release_build": secrets.token_hex(4)[:7],
        "cdid": str(uuid.uuid4()),
        "sig_hash": "a4a27c2633195374c15651ffc3c4a497",
        "openudid": secrets.token_hex(10),
        "clientudid": str(uuid.uuid4()),
        "req_id": str(uuid.uuid4()),
        "rom": secrets.token_hex(7).upper(),
        "rom_version": "coloros__{}.{:06d}.{:08d} release-keys".format(
            secrets.token_hex(2).upper(),
            random.randrange(1_000_000),
            random.randrange(100_000_000),
        ),
        "apk_first_install_time": now_ms - random.randrange(365) * 86_400_000,
        "ipv6_list": [{"type": "client_anpi", "value": "::1"}],
    }
    payload = {"magic_tag": "ss_app_log", "header": header, "_gen_time": now_ms}
    compressed = gzip.compress(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        mtime=0,
    )
    random_bytes = secrets.token_bytes(32)
    fixed = base64.b64decode(_REG_FIXED_B64)
    derived = hashlib.sha512(hashlib.sha512(random_bytes).digest() + fixed).digest()
    plain = hashlib.sha512(compressed).digest() + compressed
    cipher = _aes_cbc_encrypt(derived[:16], derived[16:32], plain)
    return bytes([116, 99, 5, 16, 0, 0]) + random_bytes + cipher


def _parse_registration_response(payload) -> tuple[str, str]:
    device_id = _str_field(payload, "device_id_str") or _str_field(payload, "device_id")
    iid = _str_field(payload, "install_id_str") or _str_field(payload, "install_id")
    if not device_id:
        raise FanqieApiError("番茄漫画设备注册失败（未返回 device_id）", "REGISTER_FAILED")
    if not iid:
        raise FanqieApiError("番茄漫画设备注册失败（未返回 install_id）", "REGISTER_FAILED")
    return device_id, iid


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

def extract_book_id(target: str) -> str:
    """Book id from a bare id or a fanqienovel/changdunovel URL.

    /page/<book_id> is the canonical work page; other paths fall back to the
    longest digit run (tolerates /reader/<id> shaped links).
    """
    text = str(target or "").strip()
    if _BOOK_ID_RE.fullmatch(text):
        return text
    parsed = urlparse(text)
    page_match = re.search(r"/page/(\d{8,24})(?:[/?#]|$)", parsed.path or "")
    if page_match:
        return page_match.group(1)
    runs = [run for run in _DIGIT_RUN_RE.findall(text) if 8 <= len(run) <= 24]
    if runs:
        return max(runs, key=len)
    raise FanqieApiError("请输入有效的番茄漫画链接或书籍 ID", "INVALID_TARGET")


class FanqieDirectClient:
    """Signed direct-upstream client (drop-in for the old relay client)."""

    def __init__(self, session: requests.Session | None = None):
        self.session = session or requests.Session()

    # -- identity ---------------------------------------------------------

    def _register_device(self) -> dict:
        os_version, os_api = random.choice(_OS_VERS)
        seed = {
            "device_type": random.choice(_MODELS),
            "device_brand": random.choice(_BRANDS),
            "os_version": os_version,
            "os_api": os_api,
        }
        body = _registration_body(seed, int(time.time() * 1000))
        try:
            response = self.session.post(
                REGISTER_URL,
                data=body,
                headers={
                    "User-Agent": "okhttp/4.10.0",
                    "Content-Type": "application/octet-stream; tt-data=a",
                },
                timeout=(15, 45),
            )
        except requests.RequestException as exc:
            raise FanqieApiError("无法连接番茄设备注册服务", "API_UNAVAILABLE") from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise FanqieApiError(
                "番茄漫画设备注册失败（响应无法解析）", "REGISTER_FAILED",
                response.status_code,
            ) from exc
        device_id, iid = _parse_registration_response(payload)
        return {
            "device_id": device_id,
            "iid": iid,
            "device_type": seed["device_type"],
            "device_brand": seed["device_brand"],
            "chapter_key_hex": "",
            "chapter_keyver": "",
        }

    def _fresh_identity(self) -> dict:
        with _IDENTITY_LOCK:
            with _identity_file_lock():
                identity = self._register_device()
                _save_identity(identity)
        # Activate the free-read privilege for the fresh identity (best
        # effort; privilege_id exceeds 2^53 so the body is hand-assembled).
        body = (
            '{"add_count_daily":0,"amount":2592000,'
            '"privilege_id":7210376203117531962,"from":8,'
            f'"unique_key":"{int(time.time() * 1000)}"}}'
        ).encode()
        try:
            self._signed_attempt(identity, HOSTS[0], "/user/privilege/add/v", (), body)
        except Exception:
            pass
        return identity

    def _identity(self) -> dict:
        identity = _load_identity()
        if identity:
            return identity
        return self._fresh_identity()

    # -- signed requests ----------------------------------------------------

    @staticmethod
    def _build_query(identity: dict, extra) -> str:
        base = [
            ("iid", identity["iid"]),
            ("device_id", identity["device_id"]),
            ("ac", "wifi"),
            ("channel", "43536163a"),
            ("aid", AID),
            ("app_name", "novelapp"),
            ("version_code", "70132"),
            ("version_name", "7.0.1.32"),
            ("device_platform", "android"),
            ("os", "android"),
            ("ssmix", "a"),
            ("os_version", "10"),
            ("device_type", identity["device_type"]),
            ("device_brand", identity["device_brand"]),
            ("update_version_code", "70132"),
            ("manifest_version_code", "70132"),
            ("pv_player", "70132"),
        ]
        return "&".join(
            f"{_quote_plus(key)}={_quote_plus(str(value))}"
            for key, value in list(base) + list(extra)
        )

    def _signed_attempt(self, identity, host, path, extra, body):
        """One signed attempt. Returns None on an empty body (throttled
        identity), which the caller treats as retryable."""
        query = self._build_query(identity, extra)
        url = f"{host}{path}?{query}"
        stub = hashlib.md5(body).hexdigest() if body else ""
        ts = int(time.time())
        headers = {
            "x-argus": argus(query, stub, ts, secrets.randbits(31) & 0x7FFFFFFE),
            "x-ladon": ladon(ts, secrets.token_bytes(4)),
            "x-khronos": str(ts),
            "x-ss-req-ticket": str(int(time.time() * 1000)),
            "User-Agent": "com.dragon.read",
        }
        if stub:
            headers["X-SS-STUB"] = stub
            headers["Content-Type"] = "application/json; charset=utf-8"
        if body is not None:
            response = self.session.post(url, data=body, headers=headers, timeout=(15, 60))
        else:
            response = self.session.get(url, headers=headers, timeout=(15, 60))
        data = response.content or b""
        if not data.strip():
            return None
        try:
            payload = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    def api_call(self, path: str, extra=(), body: bytes | None = None) -> dict:
        """Signed API call with the empty-200 strategy: alternate hosts,
        then rotate to a newly registered identity and try again."""
        identity = self._identity()
        for phase in range(2):
            for attempt in range(3):
                host = HOSTS[attempt % len(HOSTS)]
                try:
                    payload = self._signed_attempt(identity, host, path, extra, body)
                except requests.RequestException:
                    payload = None
                if payload is not None:
                    return payload
                if attempt < 2:
                    time.sleep(1)
            if phase == 0:
                identity = self._fresh_identity()
        raise FanqieApiError(
            "番茄漫画请求无响应（身份可能被限流，请稍后重试）", "API_UNAVAILABLE"
        )

    @staticmethod
    def _check_code(payload: dict) -> None:
        code = payload.get("code")
        if code in (0, None, "0"):
            return
        message = _str_field(payload, "message")
        raise FanqieApiError(
            f"番茄漫画接口错误（code {code} {message}）".strip(),
            "UPSTREAM_ERROR",
        )

    # -- catalogue ----------------------------------------------------------

    def search(self, query: str, page: int = 1, page_size: int = 20) -> dict:
        """Manga-tab search (tab_type=8). Returns {'entries': [...],
        'has_next_page': bool}; entries carry book_id/title/author/cover."""
        page = max(1, int(page))
        offset = (page - 1) * page_size
        payload = self.api_call(
            "/bookapi/search/tab/v/",
            (
                ("query", query),
                ("offset", str(offset)),
                ("passback", "" if page <= 1 else str(offset)),
                ("count", str(page_size)),
                ("tab_type", "8"),
            ),
        )
        self._check_code(payload)
        tabs = payload.get("search_tabs")
        if not isinstance(tabs, list):
            raise FanqieApiError("番茄漫画搜索响应格式已变更", "INVALID_RESPONSE")
        tab = next(
            (item for item in tabs
             if isinstance(item, dict) and item.get("tab_type") == 8),
            None,
        )
        if tab is None:
            raise FanqieApiError("番茄漫画搜索未返回漫画结果", "INVALID_RESPONSE")
        entries = []
        for item in tab.get("data") or []:
            if not isinstance(item, dict):
                continue
            book_data = item.get("book_data")
            book = book_data[0] if isinstance(book_data, list) and book_data else item
            metadata = self._metadata_from_book(book)
            if metadata:
                entries.append(metadata)
        return {
            "entries": entries,
            "has_next_page": bool(tab.get("has_more")) and bool(entries),
        }

    @staticmethod
    def _metadata_from_book(book) -> dict | None:
        if not isinstance(book, dict):
            return None
        book_id = _str_field(book, "book_id")
        title = _str_field(book, "book_name")
        if not _BOOK_ID_RE.fullmatch(book_id) or not title:
            return None
        return {
            "book_id": book_id,
            "title": title,
            "author": _str_field(book, "author"),
            "description": (
                _str_field(book, "abstract") or _str_field(book, "book_abstract_v2")
            ),
            "cover_url": _str_field(book, "thumb_url"),
            "declared_comic": _is_declared_comic(book),
        }

    def directory(self, book_id: str) -> dict:
        payload = self.api_call(
            "/bookapi/directory/all_items/v", (("book_id", book_id),)
        )
        self._check_code(payload)
        return payload

    def resolve_resource(self, target: str, kind: str = "comic") -> dict:
        """Same shape the relay returned: {'metadata': {...}, 'chapters': [...]}."""
        if kind != "comic":
            raise FanqieApiError("番茄源只支持漫画", "INVALID_TARGET")
        book_id = extract_book_id(target)
        payload = self.directory(book_id)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        book = data.get("book_info") if isinstance(data.get("book_info"), dict) else {}
        metadata = self._metadata_from_book(book)
        if metadata is None:
            raise FanqieApiError("番茄漫画未返回作品详情", "INVALID_RESPONSE")
        if not metadata["declared_comic"]:
            raise FanqieApiError("该番茄作品不是图片漫画", "INVALID_TARGET")
        if metadata["cover_url"]:
            _COVER_URL_CACHE[book_id] = metadata["cover_url"]
        chapters = []
        for index, item in enumerate(data.get("item_data_list") or [], 1):
            if not isinstance(item, dict):
                continue
            item_id = _str_field(item, "item_id")
            if not item_id:
                continue
            chapters.append({
                "id": item_id,
                "title": _str_field(item, "title") or f"第{index}话",
                "order": index,
            })
        if not chapters:
            raise FanqieApiError("番茄漫画目录为空", "INVALID_RESPONSE")
        return {"metadata": metadata, "chapters": chapters}

    def fetch_cover(self, book_id: str) -> tuple[bytes, str]:
        cover_url = _COVER_URL_CACHE.get(book_id)
        if not cover_url:
            payload = self.directory(book_id)
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            book = data.get("book_info") if isinstance(data.get("book_info"), dict) else {}
            cover_url = _str_field(book, "thumb_url")
            if cover_url:
                _COVER_URL_CACHE[book_id] = cover_url
        if not cover_url:
            raise FanqieApiError("番茄漫画未返回封面", "INVALID_COVER")
        return self._download_image_bytes(cover_url, encrypt_key="")

    # -- chapter content ------------------------------------------------------

    def _chapter_key(self, force_refresh: bool = False) -> tuple[bytes, str]:
        identity = self._identity()
        if not force_refresh and identity.get("chapter_key_hex"):
            try:
                key = bytes.fromhex(identity["chapter_key_hex"])
            except ValueError:
                key = b""
            if len(key) == 16:
                return key, identity.get("chapter_keyver", "")
        try:
            device_id = int(identity["device_id"])
        except ValueError as exc:
            raise FanqieApiError("番茄漫画设备身份无效", "INVALID_IDENTITY") from exc
        alphabet = (
            "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        )
        iv = "".join(secrets.choice(alphabet) for _ in range(16)).encode()
        body = json.dumps(
            {"content": _register_key_content(device_id, iv)}
        ).encode()
        payload = self.api_call("/crypt/registerkey", (), body)
        self._check_code(payload)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        key = _parse_register_key(_str_field(data, "key"))
        if key is None:
            raise FanqieApiError("番茄漫画章节密钥解密失败", "INVALID_RESPONSE")
        keyver = _str_field(data, "keyver")
        # The identity may have rotated inside api_call; reload before saving
        # so the key is stored against the identity that registered it.
        with _IDENTITY_LOCK:
            with _identity_file_lock():
                current = _load_identity() or identity
                current["chapter_key_hex"] = key.hex()
                current["chapter_keyver"] = keyver
                _save_identity(current)
        return key, keyver

    def fetch_chapter_content(self, book_id: str, item_id: str) -> dict:
        """Decrypted chapter JSON ({picInfos, encrypt, encrypt_key, ...})."""
        for round_index in range(2):
            key, keyver = self._chapter_key(force_refresh=round_index > 0)
            payload = self.api_call(
                "/reader/batch_full/v",
                (
                    ("item_ids", item_id),
                    ("book_id", book_id),
                    ("novel_text_type", "1"),
                    ("req_type", "1"),
                ),
            )
            self._check_code(payload)
            data = payload.get("data")
            entry = None
            if isinstance(data, list) and data:
                entry = data[0]
            elif isinstance(data, dict) and data:
                entry = data.get(item_id) or next(iter(data.values()))
            if not isinstance(entry, dict):
                raise FanqieApiError("番茄漫画未返回章节内容", "INVALID_RESPONSE")
            entry_code = entry.get("code")
            if entry_code not in (0, None, "0") and round_index == 0:
                continue
            entry_keyver = _str_field(entry, "key_version")
            if keyver and entry_keyver and keyver != entry_keyver and round_index == 0:
                continue
            content = _str_field(entry, "content")
            if not content:
                raise FanqieApiError("番茄漫画章节内容为空", "INVALID_RESPONSE")
            if content == "Invalid" and round_index == 0:
                continue
            try:
                compress_status = int(entry.get("compress_status") or 0)
            except (TypeError, ValueError):
                compress_status = 0
            plain = _decrypt_chapter(content, key, compress_status)
            if plain is None:
                if round_index == 0:
                    continue
                raise FanqieApiError("番茄漫画章节内容解密失败", "DECRYPT_FAILED")
            try:
                decoded = json.loads(plain.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise FanqieApiError(
                    "番茄漫画章节内容解析失败", "INVALID_RESPONSE"
                ) from exc
            if not isinstance(decoded, dict):
                raise FanqieApiError("番茄漫画章节内容解析失败", "INVALID_RESPONSE")
            return decoded
        raise FanqieApiError("番茄漫画章节内容获取失败", "INVALID_RESPONSE")

    def fetch_chapter_pages(self, book_id: str, item_id: str) -> tuple[str, list[str]]:
        """(encrypt_key, [page image URLs]) for one chapter."""
        content = self.fetch_chapter_content(book_id, item_id)
        encrypt = content.get("encrypt")
        encrypt_key = _str_field(content, "encrypt_key")
        if encrypt is False:
            encrypt_key = ""
        pics = content.get("picInfos")
        if not isinstance(pics, list) or not pics:
            pics = content.get("lowPicInfos")
        urls = []
        if isinstance(pics, list):
            for pic in pics:
                url = _str_field(pic, "picUrl")
                if url:
                    urls.append(url)
        if not urls:
            raise FanqieApiError("番茄漫画未返回正文图片", "INVALID_RESPONSE")
        return encrypt_key, urls

    def _download_image_bytes(self, url: str, encrypt_key: str) -> tuple[bytes, str]:
        if not url.startswith(("https://", "http://")):
            raise FanqieApiError("番茄漫画图片地址无效", "INVALID_IMAGE_URL")
        last_error = None
        for attempt in range(3):
            try:
                response = self.session.get(
                    url,
                    headers={"User-Agent": "com.dragon.read"},
                    timeout=(15, 60),
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise FanqieApiError(
                    "番茄漫画图片下载失败", "API_UNAVAILABLE"
                ) from exc
            if response.status_code != 200 or not response.content:
                last_error = FanqieApiError(
                    f"番茄漫画图片下载失败（HTTP {response.status_code}）",
                    "IMAGE_HTTP_ERROR", response.status_code,
                )
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise last_error
            data = response.content
            content_type = (
                response.headers.get("Content-Type") or "image/jpeg"
            ).split(";", 1)[0]
            break
        if encrypt_key and not _looks_like_image(data):
            decrypted = decrypt_image(data, encrypt_key)
            if decrypted is None or not _looks_like_image(decrypted):
                raise FanqieApiError("番茄漫画图片解密失败", "DECRYPT_FAILED")
            data = decrypted
            content_type = _image_content_type(data)
        return data, content_type

    def download_page_image(self, url: str, encrypt_key: str = "") -> tuple[bytes, str]:
        return self._download_image_bytes(url, encrypt_key)


def _looks_like_image(data: bytes) -> bool:
    return (
        data.startswith(b"\xff\xd8")
        or data.startswith(b"\x89PNG")
        or data.startswith(b"GIF8")
        or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
    )


def _image_content_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"GIF8"):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _is_declared_comic(book: dict) -> bool:
    """Whether book_info declares an image comic (vs a text novel).

    The directory endpoint serves both; the relay used to reject novels with
    INVALID_TARGET, so the direct client keeps that contract.
    """
    # 2026-12-24 Mac 实测对照：漫画 genre_type=110、comic_book_type=1/2、
    # img_number>0；同名小说三者皆无（genre_type=0/1）。搜索结果的 book_data
    # 只有 genre_type，目录 book_info 三者齐全，任一命中即漫画。
    if _str_field(book, "genre_type") == "110":
        return True
    if _str_field(book, "comic_book_type") not in ("", "0"):
        return True
    img_number = _str_field(book, "img_number")
    return img_number.isdigit() and int(img_number) > 0


def get_client() -> FanqieDirectClient:
    return FanqieDirectClient()


# Backwards-compatible alias (old relay client name).
FanqieApiClient = FanqieDirectClient


# --------------------------------------------------------------------------
# 上游健康自检
# --------------------------------------------------------------------------

_HEALTH_CACHE_TTL_SECONDS = 60.0
_health_lock = threading.Lock()
_health_cache: dict = {"checked_at": 0.0, "ok": None, "message": "尚未检查"}


def _probe_api_health() -> dict:
    """探测番茄上游连通性：任一主机有任何 HTTP 响应即算可达。"""
    for host in HOSTS:
        session = requests.Session()
        try:
            response = session.get(host, timeout=(3, 8))
        except requests.exceptions.SSLError:
            return {"ok": False, "message": "番茄上游 TLS 校验失败"}
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            continue
        except Exception:
            continue
        return {"ok": True, "message": f"番茄上游可达（HTTP {response.status_code}）"}
    return {"ok": False, "message": "无法连接番茄上游"}


def check_api_health(force: bool = False) -> dict:
    """返回 {'ok': bool, 'message': str}，结果缓存 60 秒；force=True 跳过缓存。"""
    now = time.time()
    with _health_lock:
        cached = (
            not force
            and _health_cache["ok"] is not None
            and now - _health_cache["checked_at"] < _HEALTH_CACHE_TTL_SECONDS
        )
        if cached:
            return dict(_health_cache)
    result = _probe_api_health()
    with _health_lock:
        _health_cache.update(result, checked_at=time.time())
        return dict(_health_cache)
