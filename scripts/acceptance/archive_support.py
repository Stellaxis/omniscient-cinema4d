"""Validate and extract one manifest-covered release candidate."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import stat
import zipfile


def audit_archive(path):
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise RuntimeError('Duplicate archive entries')
        if sum(item.file_size for item in archive.infolist()) > 150 * 1024 * 1024:
            raise RuntimeError('Package exceeds extraction budget')
        for name in names:
            p = PurePosixPath(name)
            mode = archive.getinfo(name).external_attr >> 16
            if (p.is_absolute() or '..' in p.parts or '\\' in name or not name.startswith('Omniscient/')
                    or {'__pycache__', '.DS_Store', '.git', 'AGENTS.md', '.codex', '.agents'}.intersection(p.parts)
                    or stat.S_ISLNK(mode)):
                raise RuntimeError('Unsafe archive entry: ' + name)
        manifest = json.loads(archive.read('Omniscient/runtime/manifest.json'))
        if manifest.get('format') != 1 or manifest.get('platform') != 'macos-arm64':
            raise RuntimeError('Unsupported package manifest')
        actual = {n[len('Omniscient/'):] for n in names if n != 'Omniscient/runtime/manifest.json'}
        if actual != set(manifest['files']):
            raise RuntimeError('Manifest does not cover exactly the package contents')
        for name, expected in manifest['files'].items():
            if hashlib.sha256(archive.read('Omniscient/' + name)).hexdigest() != expected:
                raise RuntimeError('Package checksum mismatch: ' + name)
        expected_paths = {'helper': 'runtime/macos-arm64/bin/omniscient-helper',
                          'native_bridge': 'native_plugin/omniscient_c4d_bridge/omniscient_c4d_bridge.xlib',
                          'signaling': 'runtime/signaling_server.py'}
        for component, path in expected_paths.items():
            item = manifest['artifacts'][component]
            if item['path'] != path or manifest['files'].get(path) != item['sha256']:
                raise RuntimeError('Invalid artifact provenance: ' + component)
            if component != 'signaling' and not (archive.getinfo('Omniscient/' + path).external_attr >> 16) & stat.S_IXUSR:
                raise RuntimeError('Artifact is not executable: ' + component)
        if manifest['helper_source'].get('build_method') == 'shared_blender_release':
            if manifest['helper_source'].get('sha256') != manifest['artifacts']['helper']['sha256']:
                raise RuntimeError('Shared helper identity differs from the declared Blender artifact')
    return manifest


def extract_package(path, destination):
    manifest = audit_archive(path)
    destination = Path(destination)
    if destination.exists():
        raise RuntimeError('Acceptance install must use a fresh directory')
    destination.mkdir(parents=True)
    with zipfile.ZipFile(path) as archive:
        archive.extractall(destination)
        for item in archive.infolist():
            (destination / item.filename).chmod((item.external_attr >> 16) & 0o777)
    return destination / 'Omniscient', manifest
