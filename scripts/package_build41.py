"""Seal build 41; overlay Python, change only build-35 native default, sign helper."""
import copy
import argparse
import io
import os
import shutil
import subprocess
import tarfile
import hashlib
import json
from pathlib import Path
import sys
import stat
import struct
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import package

BASE = Path('/Users/raphael/Documents/GitHub/Omniscient/omniscient-cinema4d/output/performance-release-35')
OUTPUT = BASE.parent / 'performance-release-41'
NAME = 'Omniscient_c4d_v1.0.2-macos-arm64-stream.zip'
SIGNER = Path('/Users/raphael/Documents/GitHub/Omniscient/omniscient-maya/scripts/acceptance/sign_helper.py')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def helper_payload(data):
    """Normalize only Mach-O signature metadata; retain all compiled bytes."""
    assert struct.unpack_from('<I', data)[0] == 0xFEEDFACF
    normalized = bytearray(data)
    offset = 32
    signature_offset = None
    for _ in range(struct.unpack_from('<I', data, 16)[0]):
        command, size = struct.unpack_from('<II', data, offset)
        if command == 0x1D:  # LC_CODE_SIGNATURE
            signature_offset = struct.unpack_from('<I', data, offset + 8)[0]
            normalized[offset + 8:offset + 16] = bytes(8)
        elif command == 0x19 and data[offset + 8:offset + 24].rstrip(b'\0') == b'__LINKEDIT':
            normalized[offset + 32:offset + 40] = bytes(8)  # vmsize
            normalized[offset + 48:offset + 56] = bytes(8)  # filesize
        offset += size
    assert signature_offset is not None
    return bytes(normalized[:signature_offset])


def sign_helper(original):
    scratch = Path(tempfile.mkdtemp(prefix='ws33-build41-', dir=ROOT / 'output'))
    try:
        helper = scratch / 'omniscient-helper'
        helper.write_bytes(original)
        helper.chmod(0o755)
        log = package.run([sys.executable, '-I', SIGNER, helper])
        signed = helper.read_bytes()
        assert helper_payload(signed) == helper_payload(original)
        return signed, log
    finally:
        trash = Path.home() / '.Trash'
        trash.mkdir(exist_ok=True)
        package.run(['/bin/mv', scratch, trash / scratch.name])


NATIVE_BASE_COMMIT = '27683b8fb3884d52f3ebe82712f0385e32a8d21d'
NATIVE_DEFAULT_OLD = 'g_postDrawEnabled.store(postDrawFlag && std::strcmp(postDrawFlag, "1") == 0);'
NATIVE_DEFAULT_NEW = 'g_postDrawEnabled.store(!postDrawFlag || std::strcmp(postDrawFlag, "1") == 0);'


def expected_native_digest():
    paths = package.run(['git', '-C', ROOT, 'ls-tree', '-r', '--name-only',
                         NATIVE_BASE_COMMIT, 'native/c4d_bridge']).splitlines()
    native_hash = hashlib.sha256()
    for relative in sorted(paths):
        if Path(relative).suffix in ('.cpp', '.h', '.sh'):
            data = subprocess.check_output(['git', '-C', str(ROOT), 'show',
                                            NATIVE_BASE_COMMIT + ':' + relative])
            if relative.endswith('/src/omniscient_c4d_bridge.cpp'):
                assert data.count(NATIVE_DEFAULT_OLD.encode()) == 1
                data = data.replace(NATIVE_DEFAULT_OLD.encode(), NATIVE_DEFAULT_NEW.encode())
            native_hash.update(relative.encode() + b'\0' + data)
    return native_hash.hexdigest()


def build_native():
    """Build sealed build-35 sources with only the approved startup-default delta.

    SDK generation runs against a private copy, never the user's SDK. Every
    generated source, intermediate and unsigned artifact stays in this worktree
    until moved to Trash. Do not build this branch's later native experiments.
    """
    scratch = Path(tempfile.mkdtemp(prefix='ws33b-native-', dir=ROOT / 'output'))
    try:
        exported = subprocess.check_output(['git', '-C', str(ROOT), 'archive',
                                            NATIVE_BASE_COMMIT, 'native/c4d_bridge'])
        with tarfile.open(fileobj=io.BytesIO(exported)) as archive:
            archive.extractall(scratch, filter='data')
        source_root = scratch / 'native/c4d_bridge'
        source = source_root / 'src/omniscient_c4d_bridge.cpp'
        old, new = NATIVE_DEFAULT_OLD, NATIVE_DEFAULT_NEW
        text = source.read_text()
        assert text.count(old) == 1
        source.write_text(text.replace(old, new))
        # Prove no other source delta, and pin the actual compiled sources.
        native_hash = hashlib.sha256()
        for path in sorted(source_root.rglob('*')):
            if path.is_file() and path.suffix in ('.cpp', '.h', '.sh'):
                relative = path.relative_to(scratch).as_posix()
                original = subprocess.check_output(['git', '-C', str(ROOT), 'show',
                                                     NATIVE_BASE_COMMIT + ':' + relative])
                expected = original.replace(old.encode(), new.encode()) if path == source else original
                assert path.read_bytes() == expected, relative
                native_hash.update(relative.encode() + b'\0' + path.read_bytes())
        assert native_hash.hexdigest() == expected_native_digest()
        sdk = scratch / 'sdk'
        shutil.copytree(Path.home() / 'SDKs/Maxon/Cinema4D/current', sdk, symlinks=True)
        # Maxon's setup clears CMAKE_CXX_FLAGS; apply this compiler-only
        # compatibility switch through its private warning configuration.
        warnings = sdk / 'cmake/base_settings/warnings.clang.cmake'
        warnings.write_text(warnings.read_text().replace('set(MUTED_WARNINGS_CLANG_BASE\n',
            'set(MUTED_WARNINGS_CLANG_BASE\n-Wno-invalid-specialization\n'))
        build = scratch / 'build'
        build.mkdir()
        paths = build / 'custom_paths.txt'
        paths.write_text('MODULE ' + str(source_root / 'omniscient_c4d_bridge') + '\n')
        env = {**os.environ, 'DEVELOPER_DIR': '/Applications/Xcode.app/Contents/Developer'}
        commands = [
            ['cmake', '-S', sdk, '-B', build, '-G', 'Xcode',
             '-DCMAKE_OSX_DEPLOYMENT_TARGET=13.0', '-DCMAKE_OSX_ARCHITECTURES=arm64',
             '-DMAXON_SDK_CUSTOM_PATHS_FILE=' + str(paths)],
            ['cmake', '--build', build, '--config', 'Release', '--target',
             'omniscient_c4d_bridge', '--parallel', '2', '--', 'ARCHS=arm64', 'ONLY_ACTIVE_ARCH=NO'],
        ]
        with (OUTPUT / 'native-build.log').open('w') as log:
            for command in commands:
                log.write('COMMAND: ' + ' '.join(map(str, command)) + '\n')
                log.flush()
                subprocess.run(list(map(str, command)), env=env, stdout=log,
                               stderr=subprocess.STDOUT, check=True)
        raw = build / 'bin/Release/plugins/omniscient_c4d_bridge/omniscient_c4d_bridge.xlib'
        signed = scratch / 'omniscient_c4d_bridge.xlib'
        package.thin_and_sign(raw, signed)
        metadata = package.audit_macho(signed, native=True)
        return signed.read_bytes(), native_hash.hexdigest(), metadata
    finally:
        trash = Path.home() / '.Trash'
        trash.mkdir(exist_ok=True)
        package.run(['/bin/mv', scratch, trash / scratch.name])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--native-cache', type=Path, help='Reuse this builder\'s audited native JSON/xlib pair')
    args = parser.parse_args()
    identity = package.git_identity(ROOT, require_clean=True)
    assert not identity['dirty']
    base_evidence = json.loads((BASE / 'build-evidence.json').read_text())
    assert package.sha256(BASE / NAME) == base_evidence['archive_sha256']
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(BASE / NAME) as source:
        contents = {name: source.read(name) for name in source.namelist()}
        manifest = json.loads(contents['Omniscient/runtime/manifest.json'])
        bridge_name = 'Omniscient/' + manifest['artifacts']['native_bridge']['path']
        if args.native_cache:
            cache = json.loads(args.native_cache.read_text())
            native_path = args.native_cache.with_suffix('.xlib')
            assert package.sha256(native_path) == cache['binary_sha256']
            assert cache['source_sha256'] == expected_native_digest()
            contents[bridge_name] = native_path.read_bytes()
            native_digest = cache['source_sha256']
            native_metadata = package.audit_macho(native_path, native=True)
        else:
            contents[bridge_name], native_digest, native_metadata = build_native()
        manifest['native_source_sha256'] = native_digest
        manifest['native_source_base_commit'] = NATIVE_BASE_COMMIT
        manifest['native_source_delta'] = 'post-draw publication unset -> ON; explicit 0 OFF'
        manifest['post_draw_publish_default'] = 1
        manifest['artifacts']['native_bridge'].update(sha256=digest(contents[bridge_name]), **native_metadata)
        helper_name = 'Omniscient/' + manifest['artifacts']['helper']['path']
        base_helper_sha256 = digest(contents[helper_name])
        contents[helper_name], signing_log = sign_helper(contents[helper_name])
        manifest['artifacts']['helper']['sha256'] = digest(contents[helper_name])
        manifest['helper_source'].update(
            build_method='shared_blender_release_development_signed',
            base_sha256=base_helper_sha256,
            sha256=manifest['artifacts']['helper']['sha256'],
            signature='Apple Development; com.omniscient.helper',
        )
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
        # Pin the compiled build35-plus-default sources separately from the
        # branch's later native experiments, which are deliberately not built.
        manifest['candidate_build'] = 41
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
            if name not in python_names and name not in ('Omniscient/runtime/manifest.json', helper_name, bridge_name):
                assert source.read(name) == sealed.read(name), name
        assert helper_payload(source.read(helper_name)) == helper_payload(sealed.read(helper_name))
        for name in python_names:
            assert sealed.read(name) == (ROOT / name).read_bytes(), name
    evidence = dict(base_evidence, candidate_build=41, archive_sha256=package.sha256(archive),
                    c4d_source=identity, manifest_file_count=len(manifest['files']),
                    packaged_python_file_count=len(python_names), packaging_method='Python overlay; sealed build35 native sources plus startup-default delta',
                    base_archive_sha256=base_evidence['archive_sha256'],
                    native_bridge_byte_identity='changed: approved native startup default',
                    native_bridge_sha256=manifest['artifacts']['native_bridge']['sha256'],
                    native_source_sha256=native_digest, flag_default=1,
                    native_source_base_commit=NATIVE_BASE_COMMIT,
                    native_source_delta=manifest['native_source_delta'], helper_compiled_payload_identity='passed',
                    helper_sha256=manifest['artifacts']['helper']['sha256'],
                    helper_payload_sha256=digest(helper_payload(contents[helper_name])),
                    base_helper_sha256=base_helper_sha256,
                    helper_identity='frozen Blender 3.0.28 payload; Apple Development signature',
                    helper_signing_command=f'{sys.executable} -I {SIGNER} <staged helper>',
                    helper_signing_result=signing_log, native_build_run=True,
                    native_source_and_python_coverage='passed; compiled sources verified against build35 plus one-line default delta',
                    worktree_native_source_sha256=worktree_native_digest,
                    native_source_pin='build35 plus startup-default delta; later native experiments not built',
                    native_toolchain='Xcode 27.0; private Maxon SDK 2026.1; arm64; macOS deployment 13.0',
                    native_compiler_compatibility='-Wno-invalid-specialization; compiler-only private SDK warning config',
                    physical_validation='pending; no C4D launched or plugin installed')
    (OUTPUT / 'build-evidence.json').write_text(json.dumps(evidence, indent=2) + '\n')
    (OUTPUT / 'helper-signing.log').write_text(signing_log + '\n')
    (archive.with_suffix('.json')).write_text(json.dumps(dict(archive=NAME, sha256=evidence['archive_sha256'],
                                                          manifest=manifest), indent=2) + '\n')
    (OUTPUT / 'SHA256SUMS').write_text(evidence['archive_sha256'] + '  ' + NAME + '\n' +
        ''.join(item['sha256'] + '  ' + item['path'] + '\n'
                for key, item in manifest['artifacts'].items() if key in ('native_bridge', 'helper')))
    print(json.dumps(evidence, indent=2))


if __name__ == '__main__':
    main()
