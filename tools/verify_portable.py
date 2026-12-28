"""Inspect a trusted local PyInstaller build, without launching it or logging secrets."""

import argparse
import base64
import hashlib
import re
import subprocess
from pathlib import Path, PureWindowsPath

import pefile
from dotenv import dotenv_values
from PyInstaller.archive.readers import CArchiveReader

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = re.compile(
    r"(^|/)(?:\.env(?:\..*)?|\.runtime|\.cloudflared|\.git|\.worktrees|screenshots?|"
    r"recordings?|credentials\.json|profile\.dpapi|[^/]+\.(?:dpapi|pfx|key|pem|log|har|"
    r"mov|mkv|mp4|webm|jpe?g|bmp|avif|webp|png))($|/)",
    re.IGNORECASE,
)


def require(condition, label):
    if not condition:
        raise ValueError(label)


def sensitive_values(paths):
    values = set()
    for path in paths:
        require(path.is_file(), "Missing comparison input")
        for name, value in dotenv_values(path, interpolate=False).items():
            if value and re.search(
                "PASSWORD|TOKEN|TURN_(USER|CREDENTIAL|KEY_ID)|CF_HOSTNAME|ALLOWED_MAIL",
                name,
            ):
                raw = value.encode()
                values.update(
                    (raw, value.encode("utf-16le"), base64.b64encode(raw).rstrip(b"="))
                )
    return values


def check(paths):
    binary = ROOT / "dist/DotBridge.exe"
    private = sensitive_values(paths)

    def inspect(data):
        require(not any(secret in data for secret in private), "Private value detected")

    with pefile.PE(str(binary), fast_load=True) as pe:
        require(
            pe.FILE_HEADER.Machine == 0x8664 and pe.OPTIONAL_HEADER.Subsystem == 2,
            "Expected x64 GUI",
        )

    raw = binary.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    require(
        binary.with_suffix(".exe.sha256").read_text().split()[0] == digest,
        "Checksum mismatch",
    )
    inspect(raw)
    archive = CArchiveReader(str(binary))
    files = {PureWindowsPath(k).as_posix(): k for k in archive.toc}
    require("cloudflared.exe" in files and "python313.dll" in files, "Missing runtime")
    static = (
        subprocess.check_output(["git", "ls-files", "--", "app/static"], cwd=ROOT)
        .decode()
        .splitlines()
    )
    require(
        {p for p in files if p.startswith("app/")} == set(static), "Unexpected app data"
    )
    for name, original in files.items():
        require(not FORBIDDEN.search(name), "Private file type in distribution")
        data = archive.extract(original)
        inspect(data)
        if name in static:
            require(data == (ROOT / name).read_bytes(), "Static resource mismatch")
        if name == "cloudflared.exe":
            require(
                hashlib.sha256(data).hexdigest().upper()
                in (ROOT / "Build-Portable.ps1").read_text(),
                "Connector mismatch",
            )
    modules = archive.open_embedded_archive("PYZ.pyz")
    for name in modules.toc:
        inspect(modules.extract(name, raw=True) or b"")
    for name in (
        "app.portable.ui",
        "app.portable.service",
        "app.adapters.dxgi",
        "pystray._win32",
    ):
        require(name in modules.toc, "Missing module")
    print(
        f"Verified x64 GUI, {len(files)} archive entries, {len(modules.toc)} modules, {len(static)} static files."
    )
    print("SHA256", digest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare-env", type=Path, action="append", default=[])
    check(parser.parse_args().compare_env)
