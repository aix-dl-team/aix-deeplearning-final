#!/usr/bin/env python3
"""Install project-local Redis 8.4.8 using Python 3.11+ and the host C toolchain.

Source: https://download.redis.io/releases/redis-8.4.8.tar.gz
Official SHA256 reference: https://github.com/redis/redis-hashes/blob/master/README
The release checksum is pinned below; no system package or global setting is changed.
Only redis-server and redis-cli are built. All downloads, sources, logs, and binaries
stay under this project's .runtime directory. A matching installation is reused.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import urlparse
from urllib.request import Request, urlopen

VERSION = "8.4.8"
SOURCE_NAME = f"redis-{VERSION}"
ARCHIVE_NAME = f"{SOURCE_NAME}.tar.gz"
SOURCE_URL = f"https://download.redis.io/releases/{ARCHIVE_NAME}"
SOURCE_SHA256 = "c0cb381cefb09c4bf330d5c39b90edcbda04f892a56f77d05acd056e89e70403"
PROJECT = Path(__file__).resolve().parents[1]
RUNTIME = PROJECT / ".runtime"
BIN = RUNTIME / "redis" / "bin"
BUILD_LOG = RUNTIME / "redis-install.log"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def matching_version(binary: Path, name: str) -> bool:
    if not binary.is_file():
        return False
    try:
        result = subprocess.run(
            [str(binary), "--version"], capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    prefix = r"Redis server v=" if name == "redis-server" else r"redis-cli "
    return result.returncode == 0 and re.search(
        prefix + re.escape(VERSION) + r"(?:\s|$)", result.stdout,
    ) is not None


def require_official_https(url: str) -> None:
    parsed = urlparse(url)
    if (parsed.scheme != "https" or parsed.hostname != "download.redis.io"
            or parsed.port not in (None, 443) or parsed.username or parsed.password):
        raise RuntimeError("The Redis source must come from https://download.redis.io")


def download_source() -> Path:
    downloads = RUNTIME / "downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    archive = downloads / ARCHIVE_NAME
    if archive.is_file() and sha256(archive) == SOURCE_SHA256:
        print(f"Reusing verified source archive: {archive}")
        return archive

    require_official_https(SOURCE_URL)
    print(f"Downloading {SOURCE_URL}")
    request = Request(SOURCE_URL, headers={"User-Agent": "aix-project-local-redis-installer/1.0"})
    temporary: Path | None = None
    try:
        # urllib's default HTTPS context verifies certificates. Redirects must remain official HTTPS.
        with urlopen(request, timeout=60) as response:
            require_official_https(response.geturl())
            with tempfile.NamedTemporaryFile(
                dir=downloads, prefix=ARCHIVE_NAME + ".", suffix=".part", delete=False,
            ) as target:
                temporary = Path(target.name)
                shutil.copyfileobj(response, target, length=1024 * 1024)
        actual = sha256(temporary)
        if actual != SOURCE_SHA256:
            raise RuntimeError(f"Redis archive checksum mismatch: expected {SOURCE_SHA256}, got {actual}")
        temporary.replace(archive)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return archive


def checked_members(archive: tarfile.TarFile, destination: Path) -> list[tarfile.TarInfo]:
    members = archive.getmembers()
    root = destination.resolve()
    for member in members:
        name = PurePosixPath(member.name)
        if (name.is_absolute() or ".." in name.parts or "\\" in member.name
                or not name.parts or name.parts[0] != SOURCE_NAME):
            raise RuntimeError(f"Unsafe archive path: {member.name!r}")
        if not (member.isfile() or member.isdir()):
            # The pinned Redis archive has only regular files/directories, so links/devices are unnecessary.
            raise RuntimeError(f"Unsupported archive entry: {member.name!r}")
        if not (destination / member.name).resolve().is_relative_to(root):
            raise RuntimeError(f"Archive entry escapes its destination: {member.name!r}")
    return members


def extract_source(archive_path: Path) -> Path:
    # A fresh directory prevents an old source tree's symlinks from influencing extraction.
    with tempfile.TemporaryDirectory(prefix="redis-extract-", dir=RUNTIME) as temporary:
        staging = Path(temporary)
        with tarfile.open(archive_path, "r:gz") as archive:
            members = checked_members(archive, staging)
            if hasattr(tarfile, "data_filter"):
                archive.extractall(staging, members=members, filter="data")
            else:
                # Older Python 3.11 builds lack extraction filters. No tar links or ownership are restored.
                for member in members:
                    target = staging / member.name
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise RuntimeError(f"Cannot read archive entry: {member.name!r}")
                    with stream, target.open("wb") as output:
                        shutil.copyfileobj(stream, output)
                    target.chmod(member.mode & 0o755)
        extracted = staging / SOURCE_NAME
        if not (extracted / "src" / "Makefile").is_file():
            raise RuntimeError("The Redis source archive is missing src/Makefile")
        source = RUNTIME / SOURCE_NAME
        if source.is_symlink():
            source.unlink()
        elif source.exists():
            shutil.rmtree(source)
        extracted.rename(source)
    return source


def build_source(source: Path, system: str) -> None:
    make = shutil.which("make")
    if make is None:
        raise RuntimeError("A C/C++ build toolchain and make are required to build Redis")
    environment = os.environ.copy()
    environment["GIT_CEILING_DIRECTORIES"] = str(RUNTIME)
    flags = ["MALLOC=libc", "OPTIMIZATION=-O2"]
    sdk = Path("/Library/Developer/CommandLineTools/SDKs/MacOSX15.4.sdk")
    if system == "Darwin" and sdk.is_dir():
        # The installed linker may not understand SDK27's arm64e.x1 TAPI entries.
        # Pin this build process to the older installed SDK rather than changing xcode-select.
        toolchain = Path("/Library/Developer/CommandLineTools/usr/bin")
        clang = str(toolchain / "clang") if (toolchain / "clang").is_file() else shutil.which("clang")
        clangxx = str(toolchain / "clang++") if (toolchain / "clang++").is_file() else shutil.which("clang++")
        if not clang or not clangxx:
            raise RuntimeError("The macOS Command Line Tools C/C++ compiler is required")
        environment.update(SDKROOT=str(sdk), MACOSX_DEPLOYMENT_TARGET="15.4")
        sdk_flags = f"-isysroot {sdk} -mmacosx-version-min=15.4"
        flags += [f"CC={clang}", f"CXX={clangxx}", f"CFLAGS={sdk_flags}", f"LDFLAGS={sdk_flags}"]
    command = [
        make, "-C", str(source / "src"), f"-j{min(4, os.cpu_count() or 1)}",
        "redis-server", "redis-cli", *flags,
    ]
    print(f"Building Redis; log: {BUILD_LOG}")
    with BUILD_LOG.open("a", encoding="utf-8") as log:
        log.write(f"\n[{datetime.now(timezone.utc).isoformat()}] Redis {VERSION}\n")
        log.write(f"source={SOURCE_URL}\nsha256={SOURCE_SHA256}\n")
        log.write(f"SDKROOT={environment.get('SDKROOT', '(toolchain default)')}\n")
        log.write("command=" + repr(command) + "\n")
        log.flush()
        result = subprocess.run(command, env=environment, stdout=log, stderr=subprocess.STDOUT, check=False)
    if result.returncode:
        raise RuntimeError(f"Redis build failed with exit {result.returncode}; see {BUILD_LOG}")
    for name in ("redis-server", "redis-cli"):
        if not matching_version(source / "src" / name, name):
            raise RuntimeError(f"Built {name} cannot run as Redis {VERSION}; see {BUILD_LOG}")


def install() -> None:
    names = ("redis-server", "redis-cli")
    if all(matching_version(BIN / name, name) for name in names):
        print(f"Redis {VERSION} is already installed at {BIN}; download/build skipped.")
        return
    system = platform.system()
    if system not in {"Darwin", "Linux"}:
        raise RuntimeError("This local source installer supports macOS and Linux")
    RUNTIME.mkdir(parents=True, exist_ok=True)
    archive = download_source()
    source = extract_source(archive)
    build_source(source, system)
    BIN.mkdir(parents=True, exist_ok=True)
    for name in names:
        temporary = BIN / ("." + name + ".installing")
        shutil.copy2(source / "src" / name, temporary)
        temporary.chmod(0o755)
        temporary.replace(BIN / name)
    print(f"Installed Redis {VERSION} at {BIN}")


def main() -> int:
    argparse.ArgumentParser(description=__doc__).parse_args()
    if sys.version_info < (3, 11):
        print("Python 3.11 or newer is required", file=sys.stderr)
        return 1
    try:
        install()
        return 0
    except (OSError, RuntimeError, subprocess.SubprocessError, tarfile.TarError) as exc:
        print(f"Redis installation failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
