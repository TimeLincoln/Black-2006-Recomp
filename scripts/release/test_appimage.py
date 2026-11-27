#!/usr/bin/env python3
"""AppImage packaging: starter install/update rules, AppRun folder selection and paths with spaces."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sync = load('sync_starter', ROOT / 'scripts' / 'appimage' / 'sync_starter.py')
appimage = load('build_appimage', HERE / 'build_appimage.py')


def digest(data):
    return hashlib.sha256(data).hexdigest().upper()


def write_starter(folder, files, version='0.1.0-test'):
    """files: name -> bytes, or (bytes, executable)."""
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    listing = {}
    for name, value in files.items():
        data, executable = value if isinstance(value, tuple) else (value, False)
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o755 if executable else 0o644)
        listing[name] = digest(data)
    marker = {'version': version, 'kind': 'public-starter', 'files': listing}
    (folder / 'black-release.json').write_text(json.dumps(marker, indent=2, sort_keys=True) + '\n')
    (folder / 'SHA256SUMS').write_text(''.join(f'{v}  {n}\n' for n, v in sorted(listing.items())))
    return folder


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix='black appimage test '))  # a space on purpose
        self.starter = self.temp / 'mount point' / 'starter'
        self.project = self.temp / 'My Games' / 'BLACK-2006-Recomp'

    def tearDown(self):
        shutil.rmtree(self.temp)

    def test_first_install_copies_files_and_modes(self):
        write_starter(self.starter, {'BLACK Launcher': (b'\x7fELF', True), 'Play BLACK.sh': (b'#!/bin/sh\n', True),
                                     'docs/linux notes.md': b'doc'})
        report = sync.sync(self.starter, self.project)
        self.assertEqual(sorted(report['added']), ['BLACK Launcher', 'Play BLACK.sh', 'docs/linux notes.md'])
        self.assertTrue(os.access(self.project / 'BLACK Launcher', os.X_OK))
        self.assertTrue(os.access(self.project / 'Play BLACK.sh', os.X_OK))
        self.assertFalse(os.access(self.project / 'docs/linux notes.md', os.X_OK))
        self.assertTrue((self.project / 'black-release.json').is_file())

    def test_second_run_changes_nothing(self):
        write_starter(self.starter, {'a.txt': b'a'})
        sync.sync(self.starter, self.project)
        report = sync.sync(self.starter, self.project)
        self.assertEqual(report['added'] + report['updated'] + report['removed'] + report['backed_up'], [])

    def test_update_replaces_unchanged_and_backs_up_user_changes(self):
        write_starter(self.starter, {'same.txt': b'1', 'old.txt': b'1', 'edited.txt': b'1', 'gone.txt': b'1',
                                     'gone edited.txt': b'1'}, version='1')
        sync.sync(self.starter, self.project)
        (self.project / 'edited.txt').write_bytes(b'my change')
        (self.project / 'gone edited.txt').write_bytes(b'my change')
        write_starter(self.starter, {'same.txt': b'1', 'old.txt': b'2', 'edited.txt': b'2', 'new.txt': b'3'},
                      version='2')
        report = sync.sync(self.starter, self.project, now=0)
        self.assertEqual(sorted(report['updated']), ['edited.txt', 'old.txt'])
        self.assertEqual(report['added'], ['new.txt'])
        self.assertEqual(report['removed'], ['gone.txt'])
        self.assertEqual(sorted(report['backed_up']), ['edited.txt', 'gone edited.txt'])
        self.assertEqual((self.project / 'edited.txt').read_bytes(), b'2')
        self.assertFalse((self.project / 'gone.txt').exists())
        backups = list((self.project / '.appimage-backup').iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / 'edited.txt').read_bytes(), b'my change')
        self.assertEqual((backups[0] / 'gone edited.txt').read_bytes(), b'my change')
        self.assertEqual(json.loads((self.project / 'black-release.json').read_text())['version'], '2')

    def test_player_data_is_never_touched(self):
        write_starter(self.starter, {'a.txt': b'a'})
        for name in ('game/default.xbe', 'bin/black_xbox_recomp.exe', 'save/slot 1.sav', '.wine/system.reg',
                     'local/settings.json', 'build-linux-wine/x.obj'):
            path = self.project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'player data')
        sync.sync(self.starter, self.project)
        for name in ('game/default.xbe', 'bin/black_xbox_recomp.exe', 'save/slot 1.sav', '.wine/system.reg',
                     'local/settings.json', 'build-linux-wine/x.obj'):
            self.assertEqual((self.project / name).read_bytes(), b'player data')

    def test_manifest_cannot_name_player_data_or_escape(self):
        for name in ('game/x', 'save/x', '.wine/x', 'build-x/y', '../outside', '/etc/passwd'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                sync.checked(name)

    def test_damaged_starter_is_refused(self):
        write_starter(self.starter, {'a.txt': b'a'})
        (self.starter / 'a.txt').write_bytes(b'tampered')
        with self.assertRaises(ValueError):
            sync.sync(self.starter, self.project)


class IconAndArchiveTests(unittest.TestCase):
    def test_project_icon_converts_to_png(self):
        png = appimage.ico_to_png((ROOT / 'src' / 'black.ico').read_bytes())
        self.assertTrue(png.startswith(b'\x89PNG\r\n\x1a\n'))
        width, height = int.from_bytes(png[16:20], 'big'), int.from_bytes(png[20:24], 'big')
        self.assertEqual((width, height), (64, 64))

    def test_starter_links_and_escapes_are_refused(self):
        with tempfile.TemporaryDirectory(prefix='black archive ') as temp:
            for member in (tarfile.TarInfo('BLACK-1.0.0/link'), tarfile.TarInfo('BLACK-1.0.0/../x'),
                           tarfile.TarInfo('other/x')):
                if member.name.endswith('link'):
                    member.type, member.linkname = tarfile.SYMTYPE, '/etc/passwd'
                archive = Path(temp) / 'BLACK-1.0.0-starter.tar.gz'
                with tarfile.open(archive, 'w:gz') as tar:
                    tar.addfile(member, io.BytesIO(b'') if member.isfile() else None)
                with self.subTest(name=member.name), self.assertRaises(SystemExit):
                    appimage.extract_starter(archive, Path(temp) / 'out')


class AppRunTests(unittest.TestCase):
    """AppRun from an AppDir with a stand-in launcher that records its arguments and working directory."""

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix='black apprun test '))
        self.appdir = self.temp / 'Mounted AppImage' / 'black.AppDir'
        share = self.appdir / 'usr/share/black-2006-recomp'
        record = self.temp / 'launcher record.json'
        fake = ('#!/usr/bin/env python3\nimport json, os, sys\n'
                f'json.dump({{"args": sys.argv[1:], "cwd": os.getcwd()}}, open({str(record)!r}, "w"))\n')
        write_starter(share / 'starter', {'BLACK Launcher': (fake.encode(), True), 'Play BLACK.sh': (b'#!/bin/sh\n', True)})
        shutil.copyfile(ROOT / 'scripts/appimage/sync_starter.py', share / 'sync_starter.py')
        shutil.copyfile(ROOT / 'scripts/appimage/AppRun', self.appdir / 'AppRun')
        (self.appdir / 'AppRun').chmod(0o755)
        (share / 'glibc-required').write_text('2.17\n')
        self.share, self.record = share, record

    def tearDown(self):
        for path in self.temp.rglob('*'):
            if path.is_dir():
                path.chmod(stat.S_IRWXU)
        shutil.rmtree(self.temp)

    def run_apprun(self, *args, cwd=None, **env):
        environment = {k: v for k, v in os.environ.items() if k not in ('APPIMAGE', 'BLACK_HOME')}
        environment.update(env)
        return subprocess.run([str(self.appdir / 'AppRun'), *args], cwd=cwd or self.temp, env=environment,
                              capture_output=True, text=True)

    def launched(self):
        return json.loads(self.record.read_text())

    def test_project_next_to_the_appimage_with_spaces(self):
        image = self.temp / 'Game Images' / 'BLACK 0.1.0.AppImage'
        image.parent.mkdir()
        result = self.run_apprun('--play', '--no-dialogs', APPIMAGE=str(image))
        self.assertEqual(result.returncode, 0, result.stderr)
        project = image.parent / 'BLACK-2006-Recomp'
        self.assertEqual(self.launched()['args'], ['--project-dir', str(project), '--play', '--no-dialogs'])
        self.assertTrue((project / 'Play BLACK.sh').is_file())

    def test_black_home_and_arguments_with_spaces_are_kept_intact(self):
        home = self.temp / 'my data' / 'black home'
        result = self.run_apprun('/media/disc images/BLACK (USA).iso', BLACK_HOME=str(home))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.launched()['args'],
                         ['--project-dir', str(home), '/media/disc images/BLACK (USA).iso'])

    def test_relative_black_home_is_resolved_from_the_caller(self):
        caller = self.temp / 'some dir'
        caller.mkdir()
        result = self.run_apprun('--help', cwd=caller, BLACK_HOME='rel home')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.launched()['args'][:2], ['--project-dir', str(caller / 'rel home')])

    def test_no_arguments_starts_inside_the_project(self):
        home = self.temp / 'home with space'
        result = self.run_apprun(BLACK_HOME=str(home))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(self.launched()['cwd']).resolve(), home.resolve())

    def test_symlinked_apprun(self):
        link = self.temp / 'link to AppRun'
        link.symlink_to(self.appdir / 'AppRun')
        home = self.temp / 'linked home'
        result = subprocess.run([str(link), '--help'], env=dict(os.environ, BLACK_HOME=str(home)),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((home / 'BLACK Launcher').is_file())

    def test_read_only_location_is_reported(self):
        place = self.temp / 'read only'
        place.mkdir()
        place.chmod(0o555)
        if os.access(place, os.W_OK):
            self.skipTest('running as root')
        result = self.run_apprun('--help', '--no-dialogs', APPIMAGE=str(place / 'BLACK.AppImage'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('BLACK_HOME', result.stderr)
        self.assertFalse(self.record.exists())

    def test_too_old_glibc_is_reported(self):
        (self.share / 'glibc-required').write_text('99.0\n')
        result = self.run_apprun('--help', '--no-dialogs', BLACK_HOME=str(self.temp / 'h'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('glibc 99.0', result.stderr)
        self.assertFalse(self.record.exists())


def write_toolchain(folder, identity):
    """A stand-in toolchain: the layout AppRun and install_toolchain rely on, with the system Python."""
    (folder / 'bin').mkdir(parents=True)
    (folder / 'compat').mkdir()
    (folder / 'fallback').mkdir()
    (folder / 'fallback/libstdc++.so.6').write_bytes(b'fallback libstdc++')
    (folder / 'fallback/libgcc_s.so.1').write_bytes(b'fallback libgcc_s')
    (folder / 'bin/python3').symlink_to(sys.executable)
    (folder / 'bin/clang-cl').write_text('#!/bin/sh\n')
    (folder / 'toolchain.json').write_text(json.dumps({'id': identity}))
    return folder


class ToolchainTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix='black toolchain test '))
        self.project = self.temp / 'My Games' / 'BLACK-2006-Recomp'
        self.project.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.temp)

    def test_install_points_current_at_the_toolchain_and_keeps_links(self):
        source = write_toolchain(self.temp / 'mount a' / 'toolchain', 'aaaa1111')
        identity, installed = sync.install_toolchain(source, self.project, has_library=lambda _: True)
        root = self.project / '.appimage-toolchain'
        self.assertEqual((identity, installed), ('aaaa1111', True))
        self.assertEqual(os.readlink(root / 'current'), 'aaaa1111')
        self.assertTrue((root / 'current/bin/python3').is_symlink())
        self.assertFalse((root / 'current/compat/libstdc++.so.6').exists())  # the system has its own
        self.assertEqual(sync.install_toolchain(source, self.project, has_library=lambda _: True)[1], False)

    def test_fallback_libraries_when_the_system_has_none(self):
        source = write_toolchain(self.temp / 'mount' / 'toolchain', 'bbbb2222')
        sync.install_toolchain(source, self.project, has_library=lambda _: False)
        compat = self.project / '.appimage-toolchain/current/compat'
        self.assertEqual((compat / 'libstdc++.so.6').read_bytes(), b'fallback libstdc++')
        self.assertEqual((compat / 'libgcc_s.so.1').read_bytes(), b'fallback libgcc_s')

    def test_update_removes_the_old_toolchain_and_its_venv_only(self):
        old = write_toolchain(self.temp / 'old mount' / 'toolchain', 'old11111')
        sync.install_toolchain(old, self.project, has_library=lambda _: True)
        venv = self.project / '.venv'
        venv.mkdir()
        (venv / 'pyvenv.cfg').write_text(f'home = {self.project / ".appimage-toolchain/current/bin"}\n')
        new = write_toolchain(self.temp / 'new mount' / 'toolchain', 'new22222')
        sync.install_toolchain(new, self.project, has_library=lambda _: True)
        root = self.project / '.appimage-toolchain'
        self.assertEqual(sorted(p.name for p in root.iterdir()), ['current', 'new22222'])
        self.assertFalse(venv.exists())  # recreated by the build with the new Python

        venv.mkdir()
        (venv / 'pyvenv.cfg').write_text('home = /usr/bin\n')  # a venv from the system Python stays
        newer = write_toolchain(self.temp / 'newer mount' / 'toolchain', 'newer333')
        sync.install_toolchain(newer, self.project, has_library=lambda _: True)
        self.assertTrue(venv.exists())

    def test_apprun_installs_the_toolchain_and_uses_its_python(self):
        appdir = self.temp / 'Mounted AppImage' / 'black.AppDir'
        share = appdir / 'usr/share/black-2006-recomp'
        record = self.temp / 'record.json'
        fake = ('#!/usr/bin/env python3\nimport json, sys\n'
                f'json.dump(sys.argv[1:], open({str(record)!r}, "w"))\n')
        write_starter(share / 'starter', {'BLACK Launcher': (fake.encode(), True)})
        write_toolchain(share / 'toolchain', 'cccc3333')
        shutil.copyfile(ROOT / 'scripts/appimage/sync_starter.py', share / 'sync_starter.py')
        shutil.copyfile(ROOT / 'scripts/appimage/AppRun', appdir / 'AppRun')
        (appdir / 'AppRun').chmod(0o755)
        (share / 'glibc-required').write_text('2.17\n')
        home = self.temp / 'black home with spaces'
        environment = {k: v for k, v in os.environ.items() if k != 'APPIMAGE'}
        environment.update(BLACK_HOME=str(home), PATH='/usr/bin:/bin')
        result = subprocess.run([str(appdir / 'AppRun'), '--help'], env=environment, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('installing the build tools', result.stderr)
        self.assertTrue((home / '.appimage-toolchain/current/toolchain.json').is_file())
        self.assertEqual(json.loads(record.read_text()), ['--project-dir', str(home), '--help'])
        again = subprocess.run([str(appdir / 'AppRun'), '--help'], env=environment, capture_output=True, text=True)
        self.assertNotIn('installing the build tools', again.stderr)


if __name__ == '__main__':
    unittest.main()
