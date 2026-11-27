#!/usr/bin/env python3
"""Assemble the self-contained Linux build toolchain that the AppImage carries.

    build_toolchain.py OUTPUT_DIR [--cache DIR]

The game build (scripts/setup-linux.sh) otherwise needs these from the distribution's packages: LLVM 18
(clang-cl, lld-link, llvm-lib, llvm-rc, llvm-mt), CMake, Ninja, Python 3 with venv/pip, and a host C/C++
compiler for Rust build scripts. Every input is pinned by URL and SHA-256:

  * LLVM 18.1.8 official Linux release (only the five tools, clang and the builtin headers are kept)
  * CMake 3.31.12 and Ninja 1.13.2 official Linux releases
  * CPython 3.12 from python-build-standalone (relocatable, with venv and pip)
  * a glibc 2.39 / GCC 13 sysroot from Ubuntu 24.04 packages, for the host compiler (cc/c++ = clang)
  * libtinfo.so.5 (Ubuntu 22.04) and zlib, which the LLVM release binaries link against; libstdc++/libgcc_s as a
    fallback that AppRun installs only when the system has none

Rust, the Rust crates and the Microsoft SDK/CRT are still downloaded by the build itself (the SDK's license does
not allow redistribution). Layout of OUTPUT_DIR:

  bin/            what goes on PATH: wrappers and links (clang-cl, lld-link, ..., cc, c++, cmake, ninja, python3)
  llvm/           LLVM binaries and lib/clang/18/include
  compat/         libtinfo.so.5, libz.so.1 (LD_LIBRARY_PATH of the LLVM and Ninja wrappers only)
  fallback/       libstdc++.so.6, libgcc_s.so.1 (copied into compat/ by AppRun if the system lacks them)
  sysroot/        glibc/libgcc/libstdc++ headers and libraries for linking host programs
  cmake/ python/ ninja/
  toolchain.json  pins and the toolchain id
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[2]
UBUNTU = 'https://snapshot.ubuntu.com/ubuntu/20261101T000000Z/'
LLVM_PREFIX = 'clang+llvm-18.1.8-x86_64-linux-gnu-ubuntu-18.04'
PINS = {
    'llvm': ('https://github.com/llvm/llvm-project/releases/download/llvmorg-18.1.8/'
             f'{LLVM_PREFIX}.tar.xz', '54ec30358afcc9fb8aa74307db3046f5187f9fb89fb37064cdde906e062ebf36'),
    'cmake': ('https://github.com/Kitware/CMake/releases/download/v3.31.12/cmake-3.31.12-linux-x86_64.tar.gz',
              '0dc2e9a6860f06bf10bd8fadc03e35d9eeb4df46e33763a7e480e987758f385c'),
    'ninja': ('https://github.com/ninja-build/ninja/releases/download/v1.13.2/ninja-linux.zip',
              '5749cbc4e668273514150a80e387a957f933c6ed3f5f11e03fb30955e2bbead6'),
    'python': ('https://github.com/astral-sh/python-build-standalone/releases/download/20261124/'
               'cpython-3.12.16%2B20261124-x86_64-unknown-linux-gnu-install_only.tar.gz',
               '6774c7f49ee21c1723f7ac91961a5bf9f3ee3ae6e4d82ff58bd358958b546461'),
}
# Ubuntu packages: (pool path, SHA-256). The sysroot ones are unpacked into sysroot/.
SYSROOT_DEBS = {
    'libc6': ('pool/main/g/glibc/libc6_2.39-0ubuntu8.9_amd64.deb',
              'ff5557d99b51f761c4b7c92368b9cc45565eda17df9bf9eb4b134d09825008be'),
    'libc6-dev': ('pool/main/g/glibc/libc6-dev_2.39-0ubuntu8.9_amd64.deb',
                  'e13d5fcc1b2a86f75bca8e0026a8e39f24fe97ca86e92be79991f8697eb1306f'),
    'linux-libc-dev': ('pool/main/l/linux/linux-libc-dev_6.8.0-147.147_amd64.deb',
                       'fec8e4a308c03cd98dace67370a8d5a8031c36741796065c9f6e3f9548ab0cd2'),
    'libgcc-13-dev': ('pool/main/g/gcc-13/libgcc-13-dev_13.3.0-6ubuntu2~24.04.1_amd64.deb',
                      'cd689db2691edaa10f37329307292796bb599e722e0505c79e14caaa1fe9a93a'),
    'libgcc-s1': ('pool/main/g/gcc-14/libgcc-s1_14.2.0-4ubuntu2~24.04.1_amd64.deb',
                  'aa7fadbe33b78bcf99885318040601c550c208929565b179891d9a3cc2aa68cd'),
    'libstdc++-13-dev': ('pool/main/g/gcc-13/libstdc++-13-dev_13.3.0-6ubuntu2~24.04.1_amd64.deb',
                         'ee5633e863e19c3381ed97842ce35ed32ede96a3d1ae4e94c051d3036fe21347'),
    'libstdc++6': ('pool/main/g/gcc-14/libstdc++6_14.2.0-4ubuntu2~24.04.1_amd64.deb',
                   'a51f8de7829211db961a31f02158058ad1a95f92ac6d0a5dff6350e2821c54c0'),
    'libcrypt1': ('pool/main/libx/libxcrypt/libcrypt1_4.4.36-4build1_amd64.deb',
                  '9474785cd6f398512bf8c305c3901dbb111569dccb6f5832002373c0a8ac5832'),
    'libcrypt-dev': ('pool/main/libx/libxcrypt/libcrypt-dev_4.4.36-4build1_amd64.deb',
                     '2edff420ef80b4a3f3751e65c33423ef30e563122a58b759e4854ea8d84ba1b1'),
}
COMPAT_DEBS = {
    'zlib1g': ('pool/main/z/zlib/zlib1g_1.3.dfsg-3.1ubuntu2.3_amd64.deb',
               '376249c8de139568221dbb242318cc8cb8f02299e3a62b7432948e1754fbddf9'),
    'libtinfo5': ('pool/universe/n/ncurses/libtinfo5_6.3-2ubuntu0.3_amd64.deb',
                  '4df4288404108f1a156d014e8764a064e977e34e6d44931ab60451694c03c90d'),
}
LLVM_TOOLS = ('clang-18', 'lld', 'llvm-ar', 'llvm-rc', 'llvm-mt')
LLVM_LINKS = {'clang': 'clang-18', 'clang++': 'clang-18', 'clang-cl': 'clang-18',
              'lld-link': 'lld', 'ld.lld': 'lld', 'llvm-lib': 'llvm-ar'}
PYTHON_DROP = ('test', 'idlelib', 'tkinter', 'turtledemo', 'ensurepip/_bundled/__pycache__')

LLVM_WRAPPER = '''#!/bin/sh
# BLACK AppImage toolchain: runs the bundled LLVM tool with its compatibility libraries.
here=$(dirname "$(readlink -f "$0")")
LD_LIBRARY_PATH="$here/../compat${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" exec "$here/../llvm/bin/%s" "$@"
'''
HOST_WRAPPER = '''#!/bin/sh
# BLACK AppImage toolchain: the host compiler (for Rust build scripts), clang against the bundled sysroot.
here=$(dirname "$(readlink -f "$0")")
LD_LIBRARY_PATH="$here/../compat${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" exec "$here/../llvm/bin/%s" \\
    --target=x86_64-linux-gnu --sysroot="$here/../sysroot" -fuse-ld=lld "$@"
'''
NINJA_WRAPPER = '''#!/bin/sh
here=$(dirname "$(readlink -f "$0")")
LD_LIBRARY_PATH="$here/../compat${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" exec "$here/../ninja/ninja" "$@"
'''


def sha256(path):
    sha = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            sha.update(block)
    return sha.hexdigest()


def fetch(url, expected, cache):
    path = cache / url.rsplit('/', 1)[1].replace('%2B', '+')
    if not path.is_file() or sha256(path) != expected:
        cache.mkdir(parents=True, exist_ok=True)
        print(f'Downloading {url}', flush=True)
        part = path.with_name(path.name + '.part')
        with urllib.request.urlopen(url, timeout=300) as response, open(part, 'wb') as out:  # noqa: S310
            shutil.copyfileobj(response, out)
        if sha256(part) != expected:
            part.unlink()
            raise SystemExit(f'Checksum mismatch for {url}')
        os.replace(part, path)
    return path


def safe_members(archive, prefix=None):
    for member in archive.getmembers():
        path = PurePosixPath(member.name)
        if path.is_absolute() or '..' in path.parts:
            raise SystemExit(f'Unsafe archive path: {member.name}')
        if prefix is None or path.parts[:1] == (prefix,):
            yield member


def unpack_deb(deb, destination):
    """A .deb is an ar archive; data.tar.* holds the files. Absolute symlinks become relative to `destination`."""
    data = deb.read_bytes()
    if not data.startswith(b'!<arch>\n'):
        raise SystemExit(f'Not a Debian package: {deb}')
    offset = 8
    payload = name = None
    while offset < len(data):
        header = data[offset:offset + 60]
        name = header[:16].decode().strip().rstrip('/')
        size = int(header[48:58].decode().strip())
        if name.startswith('data.tar'):
            payload = data[offset + 60:offset + 60 + size]
            break
        offset += 60 + size + (size & 1)
    if payload is None:
        raise SystemExit(f'No data archive in {deb}')
    if name.endswith('.zst'):
        payload = subprocess.run(['zstd', '-dc'], input=payload, check=True, capture_output=True).stdout
        mode = 'r:'
    else:
        mode = 'r:*'
    with tarfile.open(fileobj=io.BytesIO(payload), mode=mode) as archive:
        for member in safe_members(archive):
            target = destination / member.name
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.issym():
                link = member.linkname
                if link.startswith('/'):
                    link = os.path.relpath(destination / link.lstrip('/'), target.parent)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_symlink() or target.exists():
                    target.unlink()
                target.symlink_to(link)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_symlink():
                    target.unlink()
                with archive.extractfile(member) as source, open(target, 'wb') as out:
                    shutil.copyfileobj(source, out)
                target.chmod(member.mode & 0o755 | 0o644)
            # hard links and devices are not needed from these packages


def write_script(path, text):
    path.write_text(text, encoding='utf-8')
    path.chmod(0o755)


def build(output, cache):
    if output.exists():
        raise SystemExit(f'{output} exists; use a new folder')
    work = Path(tempfile.mkdtemp(prefix='black-toolchain-', dir=output.parent))
    try:
        for folder in ('bin', 'llvm/bin', 'compat', 'fallback', 'sysroot', 'ninja'):
            (work / folder).mkdir(parents=True)

        # LLVM: the five tools, clang for cc/c++, the builtin headers
        llvm = fetch(*PINS['llvm'], cache)
        wanted = {f'{LLVM_PREFIX}/bin/{name}' for name in LLVM_TOOLS}
        headers = f'{LLVM_PREFIX}/lib/clang/18/include/'
        print('Extracting LLVM tools', flush=True)
        with tarfile.open(llvm, 'r:xz') as archive:
            for member in safe_members(archive, LLVM_PREFIX):
                if member.name in wanted or (member.name.startswith(headers) and member.isfile()):
                    relative = PurePosixPath(member.name).relative_to(LLVM_PREFIX)
                    target = work / 'llvm' / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(member) as source, open(target, 'wb') as out:
                        shutil.copyfileobj(source, out)
                    target.chmod(0o755 if member.mode & 0o111 else 0o644)
        for name in LLVM_TOOLS:
            if not (work / 'llvm/bin' / name).is_file():
                raise SystemExit(f'LLVM archive has no bin/{name}')
        for link, target in LLVM_LINKS.items():
            (work / 'llvm/bin' / link).symlink_to(target)
        for name in ('clang-cl', 'lld-link', 'llvm-lib', 'llvm-rc', 'llvm-mt', 'clang', 'clang++', 'ld.lld'):
            write_script(work / 'bin' / name, LLVM_WRAPPER % name)
        write_script(work / 'bin' / 'cc', HOST_WRAPPER % 'clang')
        write_script(work / 'bin' / 'c++', HOST_WRAPPER % 'clang++')

        # CMake: the program and its modules
        with tarfile.open(fetch(*PINS['cmake'], cache), 'r:gz') as archive:
            prefix = 'cmake-3.31.12-linux-x86_64'
            for member in safe_members(archive, prefix):
                relative = PurePosixPath(member.name).relative_to(prefix)
                if member.isfile() and (str(relative) == 'bin/cmake' or relative.parts[:2] == ('share', 'cmake-3.31')):
                    target = work / 'cmake' / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(member) as source, open(target, 'wb') as out:
                        shutil.copyfileobj(source, out)
                    target.chmod(0o755 if member.mode & 0o111 else 0o644)
        (work / 'bin/cmake').symlink_to('../cmake/bin/cmake')

        with zipfile.ZipFile(fetch(*PINS['ninja'], cache)) as archive:
            (work / 'ninja/ninja').write_bytes(archive.read('ninja'))
        (work / 'ninja/ninja').chmod(0o755)
        write_script(work / 'bin/ninja', NINJA_WRAPPER)

        # Python: relocatable CPython with venv and pip, without its test suite and GUI modules
        with tarfile.open(fetch(*PINS['python'], cache), 'r:gz') as archive:
            for member in safe_members(archive, 'python'):
                parts = PurePosixPath(member.name).parts
                if len(parts) > 3 and parts[1] == 'lib' and parts[2] == 'python3.12' and \
                        any('/'.join(parts[3:]).startswith(drop) for drop in PYTHON_DROP):
                    continue
                if member.isfile() or member.isdir() or member.issym():
                    archive.extract(member, work, filter='data')  # refuses links leaving the destination
        for name in ('python3', 'python'):
            (work / 'bin' / name).symlink_to('../python/bin/python3.12')
        # The interpreter is linked statically: the shared libpython (for embedding) and Tcl/Tk are not needed
        python_lib = work / 'python/lib'
        for path in list(python_lib.glob('libpython3*.so*')) + list(python_lib.glob('libt*9*.so')) + \
                list(python_lib.glob('python3.12/lib-dynload/_tkinter*.so')):
            path.unlink()
        for path in list(python_lib.glob('tcl*')) + list(python_lib.glob('tk*')) + list(python_lib.glob('itcl*')) + \
                list(python_lib.glob('thread*')):
            if path.is_dir():
                shutil.rmtree(path)
        # Release binaries carry debug information and symbol tables; the build only runs them
        strip = shutil.which('strip')
        if strip:
            for path in [work / 'python/bin/python3.12'] + [work / 'llvm/bin' / name for name in LLVM_TOOLS]:
                subprocess.run([strip, '--strip-all', str(path)], check=True)
        else:
            print('warning: strip (binutils) not found; the toolchain keeps its debug information', flush=True)

        # Host sysroot and LLVM compatibility libraries from Ubuntu
        for name, (pool, expected) in SYSROOT_DEBS.items():
            unpack_deb(fetch(UBUNTU + pool, expected, cache / 'debs'), work / 'sysroot')
        for link in ('lib', 'lib64', 'bin', 'sbin'):
            if not (work / 'sysroot' / link).exists() and (work / 'sysroot/usr' / link).is_dir():
                (work / 'sysroot' / link).symlink_to(f'usr/{link}')
        extra = work / 'compat-debs'
        for name, (pool, expected) in COMPAT_DEBS.items():
            unpack_deb(fetch(UBUNTU + pool, expected, cache / 'debs'), extra)
        def library(root, name):  # Ubuntu 22.04 packages are not usr-merged
            for folder in ('usr/lib/x86_64-linux-gnu', 'lib/x86_64-linux-gnu'):
                if (root / folder / name).exists():
                    return (root / folder / name).resolve()
            raise SystemExit(f'{name} is missing from the unpacked packages')
        for root, name, folder in ((extra, 'libtinfo.so.5', 'compat'), (extra, 'libz.so.1', 'compat'),
                                   (work / 'sysroot', 'libstdc++.so.6', 'fallback'),
                                   (work / 'sysroot', 'libgcc_s.so.1', 'fallback')):
            shutil.copyfile(library(root, name), work / folder / name)
            (work / folder / name).chmod(0o644)
        shutil.rmtree(extra)

        pins = {'tools': {k: {'url': u, 'sha256': s} for k, (u, s) in PINS.items()},
                'ubuntu': {k: {'url': UBUNTU + p, 'sha256': s} for k, (p, s) in {**SYSROOT_DEBS, **COMPAT_DEBS}.items()},
                'layout': 1}
        identity = hashlib.sha256(json.dumps(pins, sort_keys=True).encode()).hexdigest()[:16]
        manifest = {'id': identity, 'python': '3.12', 'llvm': '18.1.8', 'cmake': '3.31.12', 'ninja': '1.13.2',
                    'glibc_sysroot': '2.39', **pins}
        (work / 'toolchain.json').write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        os.replace(work, output)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    print(f'Toolchain {identity}: {output}')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('output', type=Path)
    parser.add_argument('--cache', type=Path, default=ROOT / '.work' / 'appimage-tools')
    args = parser.parse_args()
    build(args.output.absolute(), args.cache.absolute())


if __name__ == '__main__':
    main()
