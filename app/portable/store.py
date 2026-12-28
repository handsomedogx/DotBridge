"""Portable settings. Only the current Windows user can open the profile."""

import ctypes
import hashlib
import io
import json
import os
import re
import secrets
import tempfile
from ctypes import wintypes
from dataclasses import asdict, dataclass, field
from pathlib import Path

from dotenv import dotenv_values

from app.tunnel import normalize_hostname

_ITERATIONS = 600_000
_PREFIX = f"pbkdf2_sha256${_ITERATIONS}$"
_HASH = re.compile(re.escape(_PREFIX) + r"([a-f0-9]{32})\$([a-f0-9]{64})")
_MAX_BYTES = 64 * 1024
LEASE_OPTIONS = (90, 300, 600, 1800)


def _derive(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _ITERATIONS)


def hash_password(password: str) -> str:
    if not (
        isinstance(password, str)
        and 24 <= len(password.strip()) <= len(password) <= 256
        and not any(c in password for c in "\r\n\0")
    ):
        raise ValueError("登录密码需为 24 到 256 个字符，不能包含换行。")
    salt = secrets.token_bytes(16)
    return f"{_PREFIX}{salt.hex()}${_derive(password, salt).hex()}"


def verify_password(password: str, password_hash: str) -> bool:
    if not isinstance(password, str) or not 24 <= len(password) <= 256:
        return False
    if not isinstance(password_hash, str) or not (
        match := _HASH.fullmatch(password_hash)
    ):
        return False
    try:
        candidate = _derive(password, bytes.fromhex(match[1]))
    except UnicodeError:
        return False
    return secrets.compare_digest(candidate, bytes.fromhex(match[2]))


@dataclass(frozen=True)
class Profile:
    password_hash: str = field(default="", repr=False)
    token: str = field(default="", repr=False)
    hostname: str = ""
    port: int = 8765
    autostart: bool = False
    minimized: bool = False
    recover: bool = True
    default_mode: str = "ai"
    run_service: bool = False
    run_tunnel: bool = False
    # V6.4 profiles written before this setting use the new default on load.
    lease_ttl: int = 300


def _validate(profile: Profile) -> None:
    if not isinstance(profile, Profile):
        raise TypeError("配置类型无效。")
    if type(profile.port) is not int or not 1024 <= profile.port <= 65535:
        raise ValueError("端口范围为 1024 到 65535。")
    if type(profile.lease_ttl) is not int or profile.lease_ttl not in LEASE_OPTIONS:
        raise ValueError("请选择有效的控制租约时长。")
    if profile.default_mode not in ("ai", "balanced", "smooth"):
        raise ValueError("请选择有效的画面模式。")
    flags = (
        profile.autostart,
        profile.minimized,
        profile.recover,
        profile.run_service,
        profile.run_tunnel,
    )
    if any(type(flag) is not bool for flag in flags):
        raise ValueError("运行设置无效。")
    if not isinstance(profile.password_hash, str) or (
        profile.password_hash and not _HASH.fullmatch(profile.password_hash)
    ):
        raise ValueError("登录密码记录无效。")
    if not isinstance(profile.hostname, str) or not isinstance(profile.token, str):
        raise TypeError("隧道配置无效。")
    if profile.hostname or profile.token:
        if not re.fullmatch(r"[!-~]{1,8192}", profile.token):
            raise ValueError("请输入有效的固定隧道令牌。")
        normalize_hostname(profile.hostname)


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    operation = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    operation.argtypes = (
        ctypes.POINTER(_Blob),
        ctypes.c_void_p,
        ctypes.POINTER(_Blob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_Blob),
    )
    operation.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel.LocalFree.restype = ctypes.c_void_p

    buf = ctypes.create_string_buffer(data)
    source = _Blob(len(data), ctypes.addressof(buf))
    output = _Blob()
    # CRYPTPROTECT_UI_FORBIDDEN. Never use CRYPTPROTECT_LOCAL_MACHINE.
    try:
        if not operation(
            ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)
        ):
            raise ValueError("无法使用当前 Windows 账户保护或读取配置。")
        return ctypes.string_at(output.data, output.size)
    finally:
        ctypes.memset(source.data, 0, source.size)
        if output.data:
            ctypes.memset(output.data, 0, output.size)
            kernel.LocalFree(output.data)


def _read(path: Path) -> bytes:
    with path.open("rb") as file:
        data = file.read(_MAX_BYTES + 1)
    if not data or len(data) > _MAX_BYTES:
        raise ValueError("配置文件大小无效。")
    return data


class Store:
    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "profile.dpapi"

    def load(self) -> Profile:
        try:
            data = _read(self.path)
        except FileNotFoundError:
            return Profile()
        try:
            record = json.loads(_dpapi(data, protect=False))
            if record["version"] != 1:
                raise ValueError
            profile = Profile(
                lease_ttl=record.get("lease_ttl", Profile.lease_ttl),
                **record["profile"],
            )
            _validate(profile)
            return profile
        except (ValueError, KeyError, TypeError, RecursionError):
            raise ValueError("无法读取配置，请检查文件和当前 Windows 账户。") from None

    def save(self, profile: Profile) -> None:
        _validate(profile)
        # The original V6.4 reader passes the nested profile directly to its
        # dataclass. Keep this extension outside that object so rollback works.
        fields = asdict(profile)
        record = {"version": 1, "lease_ttl": fields.pop("lease_ttl"), "profile": fields}
        data = _dpapi(json.dumps(record).encode("utf-8"), protect=True)
        # The temporary file also contains only DPAPI ciphertext.
        with tempfile.NamedTemporaryFile(
            dir=self.directory, delete_on_close=False
        ) as tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()  # Release the Windows file handle before replacing the profile.
            os.replace(tmp.name, self.path)

    def import_env(self, path: Path) -> Profile:
        """Read the selected file only. Import never starts a tunnel or modifies files."""
        try:
            text = _read(Path(path)).decode("utf-8-sig")
            values = dotenv_values(stream=io.StringIO(text), interpolate=False)
            hostname = (values.get("DOTBRIDGE_CF_HOSTNAME") or "").strip()
            # Legacy CLI allows custom TTLs. Keep unsupported imports on the
            # shortest available preset rather than silently granting a longer one.
            ttl = (values.get("DOTBRIDGE_LEASE_TTL") or "300").strip()
            lease = next((n for n in LEASE_OPTIONS if str(n) == ttl), LEASE_OPTIONS[0])
            profile = Profile(
                lease_ttl=lease,
                password_hash=hash_password(values.get("DOTBRIDGE_PASSWORD") or ""),
                hostname=normalize_hostname(hostname) if hostname else "",
                token=(values.get("DOTBRIDGE_CF_TUNNEL_TOKEN") or "").strip(),
                port=int(values.get("DOTBRIDGE_PORT") or 8765),
            )
            _validate(profile)
            return profile
        except ValueError:
            raise ValueError(
                "无法导入，请检查旧文件中的登录密码、端口和隧道设置。"
            ) from None
