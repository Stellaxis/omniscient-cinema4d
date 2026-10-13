"""Seal Python-only build 38 using the exact build-35 archive binaries."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import stat
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import package

BASE = Path('/Users/raphael/Documents/GitHub/Omniscient/omniscient-cinema4d/output/performance-release-35')
OUTPUT = BASE.parent / 'performance-release-38'
NAME = 'Omniscient_c4d_v1.0.2-macos-arm64-stream.zip'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def main():
    identity = package.git_identity(ROOT, require_clean=True)
    assert not identity['dirty']
    base_evidence = json.loads((BASE / 'build-evidence.json').read_text())
    assert package.sha256(BASE / NAME) == base_evidence['archive_sha256']
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(BASE / NAME) as source:
        contents = {name: source.read(name) for name in source.namelist()}
        manifest = json.loads(contents['Omniscient/runtime/manifest.json'])
        python_names = [name for name in contents if name.startswith('Omniscient/lib/') and name.endswith('.py')]
        local_python = {p.relative_to(ROOT).as_posix() for p in (ROOT / 'Omniscient/lib').rglob('*.py')}
        assert set(python_names) <= local_python
        added_python = sorted(local_python - set(python_names))
        python_names = sorted(local_python)
        for name in python_names:
            contents[name] = (ROOT / name).read_bytes()
        native_sources = [p for p in (ROOT / 'native/c4d_bridge').rglob('*')
                          if p.is_file() and p.suffix in ('.cpp', '.h', '.sh')
                          and not any(part.startswith('_sdk_build') for part in p.parts)]
        worktree_native_digest = package.source_digest(native_sources)
        # The binary's source pin remains build 35, even if this branch contains
        # later native experiments. This package deliberately does not build them.
        manifest['candidate_build'] = 38
        manifest['c4d_source'] = identity
        for name in added_python:
            manifest['files'][name.removeprefix('Omniscient/')] = digest(contents[name])
        for name in manifest['files']:
            manifest['files'][name] = digest(contents['Omniscient/' + name])
        for artifact in manifest['artifacts'].values():
            assert digest(contents['Omniscient/' + artifact['path']]) == artifact['sha256']
        contents['Omniscient/runtime/manifest.json'] = (json.dumps(manifest, indent=2) + '\n').encode()
        archive = OUTPUT / NAME
        with zipfile.ZipFile(archive, 'w') as destination:
            for info in source.infolist():
                destination.writestr(copy.copy(info), contents[info.filename])
            for name in added_python:
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (stat.S_IFREG | 0o644) << 16
                destination.writestr(info, contents[name])
    package.audit_archive(archive)
    with zipfile.ZipFile(BASE / NAME) as source, zipfile.ZipFile(archive) as sealed:
        assert sealed.namelist() == source.namelist() + added_python
        for name in source.namelist():
            if name not in python_names and name != 'Omniscient/runtime/manifest.json':
                assert source.read(name) == sealed.read(name), name
        for name in python_names:
            assert sealed.read(name) == (ROOT / name).read_bytes(), name
    evidence = dict(base_evidence, candidate_build=38, archive_sha256=package.sha256(archive),
                    c4d_source=identity, manifest_file_count=len(manifest['files']),
                    packaged_python_file_count=len(python_names), packaging_method='Python-only overlay of sealed build 35',
                    base_archive_sha256=base_evidence['archive_sha256'],
                    native_and_helper_byte_identity='passed', native_build_run=False,
                    native_source_and_python_coverage='Python coverage passed; native source pin inherited from build 35',
                    worktree_native_source_sha256=worktree_native_digest,
                    native_source_pin='retained from build 35; native experiments in this branch are not built',
                    physical_validation='pending; no C4D launched or plugin installed')
    (OUTPUT / 'build-evidence.json').write_text(json.dumps(evidence, indent=2) + '\n')
    (archive.with_suffix('.json')).write_text(json.dumps(dict(archive=NAME, sha256=evidence['archive_sha256'],
                                                          manifest=manifest), indent=2) + '\n')
    (OUTPUT / 'SHA256SUMS').write_text(evidence['archive_sha256'] + '  ' + NAME + '\n' +
        ''.join(item['sha256'] + '  ' + item['path'] + '\n'
                for key, item in manifest['artifacts'].items() if key in ('native_bridge', 'helper')))
    print(json.dumps(evidence, indent=2))


if __name__ == '__main__':
    main()
