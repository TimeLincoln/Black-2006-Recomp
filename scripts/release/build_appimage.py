#!/usr/bin/env python3
"""Build BLACK-<version>-x86_64.AppImage from a Linux starter archive.

The AppImage holds the public starter (no game code or retail assets, exactly the files of the starter
archive), the complete Linux build toolchain (scripts/appimage/build_toolchain.py: LLVM, CMake, Ninja, Python
and a host compiler, so players install no build packages) and scripts/appimage/AppRun, which installs both into
a writable project folder next to the AppImage (or $BLACK_HOME) and runs the native launcher there.

Build the starter with a portable launcher first (its C++ runtime linked in):

    (cd launcher && cmake --preset linux-portable && cmake --build --preset linux-portable --target black_launcher)
    mkdir -p build-appimage-launcher && cp "build-launcher-linux-portable/bin/BLACK Launcher" build-appimage-launcher/
    python3 scripts/release/build_release.py --launchers build-appimage-launcher --output releases/appimage
    python3 scripts/appimage/build_toolchain.py build-appimage-toolchain
    python3 scripts/release/build_appimage.py --starter releases/appimage/BLACK-<version>-starter.tar.gz \\
        --toolchain build-appimage-toolchain

appimagetool and the AppImage runtime are pinned below and downloaded into .work/appimage-tools/ when not
given with --appimagetool / --runtime.
"""
import argparse
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import struct
import subprocess
import tarfile
import tempfile
import urllib.request
import zlib

ROOT = Path(__file__).resolve().parents[2]
APPIMAGE_DIR = ROOT / 'scripts' / 'appimage'
APP_ID = 'black-2006-recomp'
TOOLS = {
    'appimagetool': ('https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-x86_64.AppImage',
                     'ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0'),
    'runtime': ('https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-x86_64',
                '2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d'),
}
VERSION = re.compile(r'BLACK-(\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?)-starter\.tar\.gz')


def sha256(path):
    sha = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            sha.update(block)
    return sha.hexdigest()


def tool(name, given, cache):
    url, expected = TOOLS[name]
    path = Path(given) if given else cache / url.rsplit('/', 1)[1]
    if not path.is_file():
        if given:
            raise SystemExit(f'{name} not found: {path}')
        cache.mkdir(parents=True, exist_ok=True)
        print(f'Downloading {url}')
        with urllib.request.urlopen(url, timeout=120) as response, open(f'{path}.part', 'wb') as out:  # noqa: S310
            shutil.copyfileobj(response, out)
        os.replace(f'{path}.part', path)
    if not given and sha256(path) != expected:
        path.unlink()
        raise SystemExit(f'{name} checksum mismatch; deleted {path}. Expected {expected}.')
    path.chmod(0o755)
    return path


def extract_starter(archive, destination):
    """Extract BLACK-<version>/... regular files only, refusing links and paths outside the prefix."""
    match = VERSION.fullmatch(Path(archive).name)
    if not match:
        raise SystemExit(f'Expected a starter named BLACK-<version>-starter.tar.gz, not {Path(archive).name}')
    version = match.group(1)
    prefix = f'BLACK-{version}'
    with tarfile.open(archive, 'r:gz') as tar:
        for member in tar.getmembers():
            path = PurePosixPath(member.name)
            if path.parts[:1] != (prefix,) or '..' in path.parts or path.is_absolute():
                raise SystemExit(f'Unexpected path in the starter: {member.name}')
            if member.isdir():
                continue
            if not member.isfile():
                raise SystemExit(f'Only regular files are allowed in the starter: {member.name}')
            target = destination.joinpath(*path.parts[1:])
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(member) as source, open(target, 'wb') as out:
                shutil.copyfileobj(source, out)
            target.chmod(0o755 if member.mode & 0o111 else 0o644)
    sums = destination / 'SHA256SUMS'
    if not sums.is_file():
        raise SystemExit('The starter has no SHA256SUMS')
    for line in sums.read_text(encoding='utf-8').splitlines():
        expected, name = line.split('  ', 1)
        if sha256(destination / name).upper() != expected.upper():
            raise SystemExit(f'Starter checksum mismatch: {name}')
    return version


def check_launcher(launcher, allow_shared_libstdcxx):
    data = launcher.read_bytes()
    if not data.startswith(b'\x7fELF'):
        raise SystemExit('The starter has no Linux launcher (BLACK Launcher); build it on Linux first.')
    dynamic = subprocess.run(['readelf', '-d', '-W', str(launcher)], check=True, capture_output=True, text=True).stdout
    if 'libstdc++' in dynamic and not allow_shared_libstdcxx:
        raise SystemExit('The launcher links libstdc++ dynamically, so the AppImage would only start on distributions '
                         'as new as the build host. Build it with the linux-portable preset.')
    versions = subprocess.run(['readelf', '-V', '-W', str(launcher)], check=True, capture_output=True, text=True).stdout
    found = {tuple(int(part) for part in v.split('.')) for v in re.findall(r'GLIBC_(\d+(?:\.\d+)+)', versions)}
    if not found:
        raise SystemExit('Could not read the launcher\'s glibc requirement.')
    return '.'.join(map(str, max(found)))


def ico_to_png(ico):
    """The largest image of a Windows icon as PNG (PNG entries as-is, 32-bit BMP entries converted)."""
    count = struct.unpack_from('<H', ico, 4)[0]
    entries = []
    for index in range(count):
        width, height, _, _, _, bpp, size, offset = struct.unpack_from('<BBBBHHII', ico, 6 + 16 * index)
        entries.append((width or 256, height or 256, bpp, ico[offset:offset + size]))
    width, height, bpp, data = max(entries, key=lambda entry: (entry[0] * entry[1], entry[2]))
    if data.startswith(b'\x89PNG'):
        return data
    header_size, dib_width, dib_height, _, bits = struct.unpack_from('<IiiHH', data, 0)
    if bits != 32 or dib_width != width or abs(dib_height) not in (height, 2 * height):
        raise SystemExit('The icon needs a 32-bit image')
    stride = width * 4
    pixels = data[header_size:header_size + stride * height]
    rows = [pixels[row * stride:(row + 1) * stride] for row in range(height)]
    if dib_height > 0:
        rows.reverse()  # bottom-up DIB
    raw = b''.join(b'\0' + bytes(value for i in range(0, stride, 4)
                                 for value in (row[i + 2], row[i + 1], row[i], row[i + 3])) for row in rows)

    def chunk(kind, body):
        return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body) & 0xFFFFFFFF)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw, 9)) + chunk(b'IEND', b''))


def make_appdir(appdir, starter_archive, allow_shared_libstdcxx=False, toolchain=None):
    share = appdir / 'usr' / 'share' / APP_ID
    starter = share / 'starter'
    starter.mkdir(parents=True)
    version = extract_starter(starter_archive, starter)
    if toolchain is not None:
        if not (toolchain / 'toolchain.json').is_file():
            raise SystemExit(f'{toolchain} is not a toolchain from scripts/appimage/build_toolchain.py')
        shutil.copytree(toolchain, share / 'toolchain', symlinks=True)
    glibc = check_launcher(starter / 'BLACK Launcher', allow_shared_libstdcxx)
    (share / 'glibc-required').write_text(glibc + '\n', encoding='utf-8')
    shutil.copyfile(APPIMAGE_DIR / 'sync_starter.py', share / 'sync_starter.py')
    shutil.copyfile(APPIMAGE_DIR / 'AppRun', appdir / 'AppRun')
    (appdir / 'AppRun').chmod(0o755)
    shutil.copyfile(APPIMAGE_DIR / f'{APP_ID}.desktop', appdir / f'{APP_ID}.desktop')
    icon = ico_to_png((ROOT / 'src' / 'black.ico').read_bytes())
    (appdir / f'{APP_ID}.png').write_bytes(icon)
    (appdir / '.DirIcon').write_bytes(icon)
    return version, glibc


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    version = (ROOT / 'VERSION').read_text(encoding='utf-8').strip()
    parser.add_argument('--starter', type=Path, default=ROOT / 'releases' / f'BLACK-{version}-starter.tar.gz')
    parser.add_argument('--output', type=Path, default=None, help='Default: the starter\'s folder')
    parser.add_argument('--appimagetool', help='Use this appimagetool instead of the pinned download')
    parser.add_argument('--runtime', help='Use this AppImage runtime instead of the pinned download')
    parser.add_argument('--toolchain', type=Path, metavar='DIR',
                        help='Build toolchain from scripts/appimage/build_toolchain.py to include (release builds)')
    parser.add_argument('--appdir-only', type=Path, metavar='DIR', help='Only assemble the AppDir in DIR (tests)')
    parser.add_argument('--allow-shared-libstdcxx', action='store_true', help='Local testing only')
    args = parser.parse_args()

    starter = args.starter.absolute()
    toolchain = args.toolchain.absolute() if args.toolchain else None
    if args.appdir_only:
        if args.appdir_only.exists():
            raise SystemExit(f'{args.appdir_only} exists; use a new folder')
        built, glibc = make_appdir(args.appdir_only.absolute(), starter, args.allow_shared_libstdcxx, toolchain)
        print(f'AppDir for BLACK {built} (glibc {glibc}+): {args.appdir_only}')
        return
    output = (args.output or starter.parent).absolute()
    cache = ROOT / '.work' / 'appimage-tools'
    appimagetool = tool('appimagetool', args.appimagetool, cache)
    runtime = tool('runtime', args.runtime, cache)
    with tempfile.TemporaryDirectory(prefix='black-appimage-') as temp:
        appdir = Path(temp) / f'{APP_ID}.AppDir'
        built, glibc = make_appdir(appdir, starter, args.allow_shared_libstdcxx, toolchain)
        output.mkdir(parents=True, exist_ok=True)
        target = output / f'BLACK-{built}-x86_64.AppImage'
        if target.exists():
            raise SystemExit(f'Release output already exists; preserve it and use another directory: {target}')
        environment = dict(os.environ, ARCH='x86_64', APPIMAGE_EXTRACT_AND_RUN='1', VERSION=built)
        subprocess.run([str(appimagetool), '--no-appstream', '--runtime-file', str(runtime), str(appdir), str(target)],
                       check=True, env=environment)
    checksum = target.with_name(target.name + '.sha256')
    checksum.write_text(f'{sha256(target)}  {target.name}\n', encoding='utf-8', newline='\n')
    print(f'AppImage for BLACK {built} (needs glibc {glibc}+): {target}')
    print(checksum)


if __name__ == '__main__':
    main()
