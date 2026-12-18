#!/usr/bin/env python3
"""Sync the unified NVIDIA beta PKGBUILD with the three upstream AUR packages."""

import hashlib
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

AUR_BASE = 'https://aur.archlinux.org'
NVIDIA_BASE = 'https://us.download.nvidia.com/XFree86/Linux-x86_64'

DKMS_FILES = (
    '110-nvidia-change-dkms-conf.patch',
    '120-nvidia-linux-rt-gift.patch',
)
UTILS_SOURCE_FILES = (
    'nvidia-drm-outputclass.conf',
    'nvidia-utils.conf',
    'nvidia-utils.sysusers',
    'nvidia.rules',
    'systemd-homed-override.conf',
    'systemd-suspend-override.conf',
    '10-gsk.conf',
    'gsk-renderer.sh',
    '120-nvidia-settings-change-desktop-paths.patch',
)
UTILS_INSTALL_FILES = (
    'nvidia-utils.install',
)
SOURCE_AUX_ORDER = DKMS_FILES + UTILS_SOURCE_FILES

PACKAGE_DIRS = {
    'nvidia-beta-dkms': tuple(DKMS_FILES),
    'nvidia-utils-beta': UTILS_SOURCE_FILES + UTILS_INSTALL_FILES,
    'lib32-nvidia-utils-beta': (),
}


def clone_aur(package, destination):
    command = [
        'git', 'clone', '--depth', '1', '--quiet',
        f'{AUR_BASE}/{package}.git', str(destination),
    ]
    subprocess.run(command, check=True, env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})


def read_assignment(text, name):
    match = re.search(rf'^{re.escape(name)}=([^\n]+)$', text, re.MULTILINE)
    if not match:
        raise RuntimeError(f'missing {name} in PKGBUILD')
    value = match.group(1).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return value


def parse_sha256sums(text, context):
    match = re.search(r'^sha256sums=\((.*?)\)', text, re.MULTILINE | re.DOTALL)
    if not match:
        raise RuntimeError(f'missing sha256sums in {context}')
    hashes = re.findall(r"'([0-9a-f]{64})'", match.group(1))
    if not hashes:
        raise RuntimeError(f'empty sha256sums in {context}')
    return hashes


def validate_version(pkgver, pkgrel):
    if not re.fullmatch(r'[A-Za-z0-9._+]+', pkgver):
        raise RuntimeError(f'unsupported pkgver: {pkgver!r}')
    if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', pkgrel):
        raise RuntimeError(f'unsupported pkgrel: {pkgrel!r}')


def collect_upstream(work):
    sources = {}
    for package, expected_files in PACKAGE_DIRS.items():
        directory = work / package
        clone_aur(package, directory)
        pkgbuild_path = directory / 'PKGBUILD'
        text = pkgbuild_path.read_text()
        pkgver = read_assignment(text, 'pkgver')
        pkgrel = read_assignment(text, 'pkgrel')
        validate_version(pkgver, pkgrel)

        expected = set(expected_files)
        actual = {
            path.name for path in directory.iterdir()
            if path.is_file() and path.name not in {'PKGBUILD', '.SRCINFO', '.gitignore'}
        }
        if actual != expected:
            raise RuntimeError(
                f'{package} files changed: expected {sorted(expected)}, got {sorted(actual)}'
            )
        sources[package] = {
            'dir': directory,
            'pkgver': pkgver,
            'pkgrel': pkgrel,
            'hashes': parse_sha256sums(text, package),
        }

    versions = {
        (info['pkgver'], info['pkgrel'])
        for info in sources.values()
    }
    if len(versions) != 1:
        raise RuntimeError(
            'upstream AUR package versions are not in sync: '
            + ', '.join(
                f"{name}={info['pkgver']}-{info['pkgrel']}"
                for name, info in sorted(sources.items())
            )
        )

    utils = sources['nvidia-utils-beta']
    pkgver = utils['pkgver']
    pkgrel = utils['pkgrel']
    return {
        'pkgver': pkgver,
        'pkgrel': pkgrel,
        'run_checksum': utils['hashes'][0],
        'sources': sources,
    }


def copy_changed(source, destination):
    data = source.read_bytes()
    if destination.exists() and destination.read_bytes() == data:
        return False
    destination.write_bytes(data)
    return True


def sync_aux_files(root, upstream):
    changed = False
    for package, expected_files in PACKAGE_DIRS.items():
        directory = upstream['sources'][package]['dir']
        for filename in expected_files:
            if copy_changed(directory / filename, root / filename):
                changed = True
    return changed


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def update_pkgbuild(text, pkgver, pkgrel, sums):
    def replace_line(pattern, replacement, field):
        updated, count = re.subn(
            pattern, lambda _: replacement, text, count=1, flags=re.MULTILINE
        )
        if count != 1:
            raise RuntimeError(f'cannot update {field} in PKGBUILD')
        return updated

    text = replace_line(r'^pkgver=.*$', f'pkgver={pkgver}', 'pkgver')
    text = replace_line(r'^pkgrel=.*$', f'pkgrel={pkgrel}', 'pkgrel')
    block = 'sha256sums=(\n' + ''.join(f"    '{value}'\n" for value in sums) + ')'
    text, count = re.subn(
        r'^sha256sums=\(\n(?:[ \t]+\'[0-9a-f]{64}\'\n)+\)$',
        lambda _: block, text, count=1, flags=re.MULTILINE,
    )
    if count != 1:
        raise RuntimeError('cannot update sha256sums in PKGBUILD')
    return text


def update_srcinfo(text, pkgver, pkgrel, run_url, sums):
    lines = text.splitlines()
    trailing_newline = text.endswith('\n')

    def replace_single(prefix, replacement, field):
        matches = [index for index, line in enumerate(lines) if line.startswith(prefix)]
        if len(matches) != 1:
            raise RuntimeError(f'cannot find unique {field} in .SRCINFO')
        lines[matches[0]] = replacement

    old_pkgver = lines[
        next(index for index, line in enumerate(lines) if line.startswith('\tpkgver = '))
    ].split('=', 1)[1].strip()
    replace_single('\tpkgver = ', f'\tpkgver = {pkgver}', 'pkgver')
    replace_single('\tpkgrel = ', f'\tpkgrel = {pkgrel}', 'pkgrel')
    replace_single(
        '\tsource = https://us.download.nvidia.com/',
        f'\tsource = {run_url}',
        'NVIDIA .run source',
    )
    for index, line in enumerate(lines):
        if line.startswith('\tprovides = ') and line.endswith(f'={old_pkgver}'):
            lines[index] = line[:-len(old_pkgver)] + pkgver

    checksum_lines = [
        index for index, line in enumerate(lines)
        if line.startswith('\tsha256sums = ')
    ]
    if len(checksum_lines) != len(sums):
        raise RuntimeError(
            f'.SRCINFO has {len(checksum_lines)} sha256sums entries, expected {len(sums)}'
        )
    for index, value in zip(checksum_lines, sums):
        lines[index] = f'\tsha256sums = {value}'

    result = '\n'.join(lines)
    return result + ('\n' if trailing_newline else '')


def main():
    root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
    pkgbuild_path = root / 'PKGBUILD'
    srcinfo_path = root / '.SRCINFO'

    with tempfile.TemporaryDirectory(prefix='nvidia-aur-') as tmp:
        upstream = collect_upstream(Path(tmp))

        changed = sync_aux_files(root, upstream)
        pkgver = upstream['pkgver']
        pkgrel = upstream['pkgrel']
        sums = [upstream['run_checksum']]
        sums.extend(sha256(root / filename) for filename in SOURCE_AUX_ORDER)
        run_url = f"{NVIDIA_BASE}/{pkgver}/NVIDIA-Linux-x86_64-{pkgver}.run"

        old_pkgbuild = pkgbuild_path.read_text()
        old_srcinfo = srcinfo_path.read_text()
        new_pkgbuild = update_pkgbuild(old_pkgbuild, pkgver, pkgrel, sums)
        new_srcinfo = update_srcinfo(old_srcinfo, pkgver, pkgrel, run_url, sums)

        if new_pkgbuild != old_pkgbuild:
            pkgbuild_path.write_text(new_pkgbuild)
            changed = True
        if new_srcinfo != old_srcinfo:
            srcinfo_path.write_text(new_srcinfo)
            changed = True

        state = 'updated' if changed else 'up to date'
        print(f'nvidia-beta-unified-dkms {pkgver}-{pkgrel}: {state}')


if __name__ == '__main__':
    main()
