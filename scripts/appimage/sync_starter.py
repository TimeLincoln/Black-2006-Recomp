#!/usr/bin/env python3
"""Install or update the BLACK starter (and build toolchain) from the read-only AppImage into the project folder.

    sync_starter.py STARTER PROJECT
    sync_starter.py --toolchain TOOLCHAIN PROJECT

STARTER is the starter inside the AppImage (its black-release.json lists every file and its SHA-256).
PROJECT is the writable project folder that the launcher runs in (--project-dir).

Rules, per starter file:
  * missing in PROJECT                       -> copied
  * identical                                -> left alone (mode fixed if needed)
  * matches the previously installed starter -> replaced with the new version
  * changed by the user                      -> backed up to .appimage-backup/<time>/, then replaced
Files that the previous starter had and this one does not are removed if unchanged, or moved to the backup.
Player data (game/, bin/, save/, local/, the Wine/Proton prefixes, build folders, ...) is never touched:
starters never contain it, and paths under those folders are refused.
black-release.json and SHA256SUMS are written last, so an interrupted update is completed on the next start.
"""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sys
import tempfile
import time

MANIFEST = 'black-release.json'
ALWAYS = (MANIFEST, 'SHA256SUMS')
# Top-level folders that hold player data or local builds (see build_release.PRIVATE_DIRS and .gitignore).
PROTECTED = {'game', 'bin', 'local', 'save', 'reports', 'releases', 'recomp', 'texture_pack_hd',
             '.work', '.venv', '.wine', '.proton', '.appimage-backup', '.appimage-toolchain'}
TOOLCHAIN = '.appimage-toolchain'


def digest(path):
    sha = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            sha.update(block)
    return sha.hexdigest().upper()


def checked(name):
    """A starter path, relative and inside the project, never in a player-data folder."""
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or '..' in path.parts or '\\' in name:
        raise ValueError(f'Unsafe path in the starter manifest: {name!r}')
    top = path.parts[0]
    if top in PROTECTED or top.startswith('build-') or top.startswith('build_'):
        raise ValueError(f'The starter manifest names a player-data path: {name!r}')
    return path


def load_manifest(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    files = data.get('files')
    if not isinstance(files, dict):
        raise ValueError(f'{path} has no file list')
    return data


def install(source, target):
    """Atomic replace, so a running launcher or script is never half-written (and ETXTBSY cannot occur)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix='.appimage-', dir=target.parent)
    os.close(handle)
    try:
        shutil.copyfile(source, temp)
        os.chmod(temp, 0o755 if os.access(source, os.X_OK) else 0o644)
        os.replace(temp, target)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def sync(starter, project, now=None):
    starter, project = Path(starter), Path(project)
    new = load_manifest(starter / MANIFEST)
    if new is None:
        raise ValueError(f'No {MANIFEST} in {starter}')
    new_files = {str(checked(name)): value.upper() for name, value in new['files'].items()}
    old = load_manifest(project / MANIFEST)
    old_files = {name: value.upper() for name, value in old['files'].items()} if old else {}
    report = {'added': [], 'updated': [], 'backed_up': [], 'removed': [], 'fixed_mode': [],
              'from': old.get('version') if old else None, 'to': new.get('version')}

    # Fast path: same starter already installed and every file present.
    if old == new and all((project / name).is_file() for name in new_files):
        return report

    stamp = time.strftime('%Y%m%d-%H%M%S', time.localtime(now))
    backup = project / '.appimage-backup' / stamp

    def back_up(name):
        destination = backup / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(project / name), destination)
        report['backed_up'].append(name)

    project.mkdir(parents=True, exist_ok=True)
    for name, expected in sorted(new_files.items()):
        source, target = starter / name, project / name
        if digest(source) != expected:
            raise ValueError(f'The AppImage starter is damaged: {name} does not match {MANIFEST}')
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f'{target} is not a regular file; move it away and start again')
        if not target.exists():
            install(source, target)
            report['added'].append(name)
            continue
        current = digest(target)
        if current == expected:
            want_exec = os.access(source, os.X_OK)
            if os.access(target, os.X_OK) != want_exec:
                os.chmod(target, 0o755 if want_exec else 0o644)
                report['fixed_mode'].append(name)
            continue
        if old_files.get(name) != current:
            back_up(name)
        install(source, target)
        report['updated'].append(name)

    for name in sorted(set(old_files) - set(new_files) - set(ALWAYS)):
        checked(name)
        target = project / name
        if not target.is_file() or target.is_symlink():
            continue
        if digest(target) == old_files[name]:
            target.unlink()
            report['removed'].append(name)
        else:
            back_up(name)

    for name in ALWAYS:
        if (starter / name).is_file():
            install(starter / name, project / name)
    return report


def system_has(library):
    import ctypes.util
    return ctypes.util.find_library(library) is not None


def install_toolchain(source, project, has_library=system_has):
    """Copy the AppImage's build toolchain to PROJECT/.appimage-toolchain/<id> and point `current` at it.

    The AppImage is mounted at a different path on every start, while the build records tool paths (CMake cache,
    the Python venv), so the build uses this stable copy. Older toolchains are removed, and with them a .venv
    created from their Python. Returns the id, and whether it was installed now.
    """
    source, project = Path(source), Path(project)
    identity = json.loads((source / 'toolchain.json').read_text(encoding='utf-8'))['id']
    if not identity.isalnum():
        raise ValueError(f'Unexpected toolchain id {identity!r}')
    root = project / TOOLCHAIN
    target = root / identity
    current = root / 'current'
    installed = False
    if not (target / 'toolchain.json').is_file():
        root.mkdir(parents=True, exist_ok=True)
        partial = root / f'{identity}.partial'
        if partial.exists():
            shutil.rmtree(partial)
        shutil.copytree(source, partial, symlinks=True)
        compat = partial / 'compat'
        # libstdc++/libgcc_s come from the system unless it has none (then the bundled ones are used)
        for library, name in (('stdc++', 'libstdc++.so.6'), ('gcc_s', 'libgcc_s.so.1')):
            if not has_library(library):
                shutil.copyfile(partial / 'fallback' / name, compat / name)
        os.replace(partial, target)
        installed = True
    if not current.is_symlink() or os.readlink(current) != identity:
        link = root / f'.current-{os.getpid()}'
        link.unlink(missing_ok=True)
        link.symlink_to(identity)
        os.replace(link, current)
    for entry in root.iterdir():
        if entry.name not in (identity, 'current') and entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
    venv = project / '.venv' / 'pyvenv.cfg'
    if venv.is_file():
        home = next((line.split('=', 1)[1].strip() for line in venv.read_text(encoding='utf-8').splitlines()
                     if line.split('=', 1)[0].strip() == 'home'), '')
        if TOOLCHAIN in home and (installed or not Path(home).is_dir()):
            shutil.rmtree(project / '.venv')  # the build recreates it with the current Python
    return identity, installed


def main(argv):
    if len(argv) == 4 and argv[1] == '--toolchain':
        try:
            identity = json.loads((Path(argv[2]) / 'toolchain.json').read_text(encoding='utf-8'))['id']
            if not (Path(argv[3]) / TOOLCHAIN / str(identity) / 'toolchain.json').is_file():
                print(f'BLACK: installing the build tools into {Path(argv[3]) / TOOLCHAIN} '
                      '(first start of this version; this takes a moment)...', file=sys.stderr)
            install_toolchain(argv[2], argv[3])
        except (OSError, ValueError, KeyError) as error:
            print(f'BLACK: could not install the build tools into {argv[3]}: {error}', file=sys.stderr)
            return 1
        return 0
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        report = sync(argv[1], argv[2])
    except (OSError, ValueError) as error:
        print(f'BLACK: could not install the starter into {argv[2]}: {error}', file=sys.stderr)
        return 1
    changes = {key: len(report[key]) for key in ('added', 'updated', 'removed', 'backed_up') if report[key]}
    if changes:
        label = (f'{report["from"]} -> {report["to"]}' if report['from'] and report['from'] != report['to']
                 else report['to'])
        summary = ', '.join(f'{count} {key.replace("_", " ")}' for key, count in changes.items())
        print(f'BLACK: starter {label} in {argv[2]}: {summary}', file=sys.stderr)
        if report['backed_up']:
            print(f'BLACK: your changed files were kept in {Path(argv[2]) / ".appimage-backup"}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
