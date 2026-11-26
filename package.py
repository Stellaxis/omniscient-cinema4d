"""Build and audit a self-contained C4D stream package (standard library only)."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zipfile

from scripts.acceptance.archive_support import audit_archive

ROOT = Path(__file__).resolve().parent
PLATFORM = 'macos-arm64'
SUPPORTED_PLATFORMS = ('macos-arm64', 'windows-x86_64')
NATIVE_PATH = 'native_plugin/omniscient_c4d_bridge/omniscient_c4d_bridge.xlib'
FORBIDDEN = {'__pycache__', '.DS_Store', '.git', 'AGENTS.md', '.codex', '.agents'}


def native_relpath_for_platform(target_platform: str) -> str:
    ext = '.xdl64' if target_platform.startswith('windows') else '.xlib'
    return f'native_plugin/omniscient_c4d_bridge/omniscient_c4d_bridge{ext}'


def helper_relpath_for_platform(target_platform: str) -> str:
    name = 'omniscient-helper.exe' if target_platform.startswith('windows') else 'omniscient-helper'
    return f'runtime/{target_platform}/bin/{name}'


def run(args, *, cwd=None, env=None, log=None):
    result = subprocess.run([str(a) for a in args], cwd=cwd, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
    if log:
        Path(log).write_bytes(result.stdout)
    if result.returncode:
        raise RuntimeError(f'{Path(str(args[0])).name} failed ({result.returncode}); see {log or "command output"}')
    return result.stdout.decode('utf-8', 'replace').strip()


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def version():
    source = ast.parse((ROOT / 'Omniscient/lib/plugin_version.py').read_text())
    for node in source.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'PLUGIN_INFO' for t in node.targets):
            return ast.literal_eval(node.value)['version']
    raise RuntimeError('Missing plugin version')


def git_identity(root, *, require_clean=False):
    commit = run(['git', '-C', root, 'rev-parse', 'HEAD'])
    dirty = run(['git', '-C', root, 'status', '--porcelain', '--untracked-files=no'])
    if require_clean and dirty:
        raise RuntimeError('Helper tracked sources must be clean before building a pinned package')
    return {'commit': commit, 'dirty': bool(dirty)}


def source_digest(paths):
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(str(path.relative_to(ROOT)).encode() + b'\0' + path.read_bytes())
    return digest.hexdigest()


def audit_macho(path, *, native=False):
    architectures = run(['/usr/bin/lipo', '-archs', path]).split()
    if architectures != ['arm64']:
        raise RuntimeError(f'Expected arm64-only executable: {path.name}: {architectures}')
    dependencies = run(['/usr/bin/otool', '-L', path]).splitlines()[1:]
    own_id = run(['/usr/bin/otool', '-D', path]).splitlines()[1:]
    for item in dependencies:
        dependency = item.strip().split(' (', 1)[0]
        if dependency in own_id:
            if not dependency.startswith('@rpath/'):
                raise RuntimeError('Native install name contains a build-machine path')
            continue
        if 'libswiftCoreMedia' in dependency:
            raise RuntimeError('Helper depends on unavailable Swift CoreMedia overlay; rebuild with stable Xcode')
        if not dependency.startswith(('/usr/lib/', '/System/Library/')):
            raise RuntimeError(f'Unbundled dependency: {dependency}')
    run(['/usr/bin/codesign', '--verify', '--strict', path])
    if native:
        symbols = run(['/usr/bin/nm', '-gU', path])
        for name in ('GetAbiVersion', 'GetApiVersion', 'IsReady', 'CaptureViewportRGBA', 'SetCaptureEnabled'):
            if 'OmniscientNative_' + name not in symbols:
                raise RuntimeError(f'Native bridge missing {name}')
    return {'architectures': architectures, 'dependencies': [s.strip() for s in dependencies]}


def thin_and_sign(source, destination, *, sign_identity='-'):
    destination.parent.mkdir(parents=True, exist_ok=True)
    archs = run(['/usr/bin/lipo', '-archs', source]).split()
    if 'arm64' not in archs:
        raise RuntimeError('Artifact does not contain arm64')
    if len(archs) > 1:
        run(['/usr/bin/lipo', source, '-thin', 'arm64', '-output', destination])
    else:
        shutil.copy2(source, destination)
    destination.chmod(0o755)
    if destination.suffix == '.xlib':
        run(['/usr/bin/install_name_tool', '-id', '@rpath/' + destination.name, destination])
    sign_cmd = ['/usr/bin/codesign', '--force', '--sign', sign_identity]
    if sign_identity != '-':
        sign_cmd.extend(['--options', 'runtime', '--timestamp'])
    sign_cmd.append(destination)
    run(sign_cmd)


def shared_helper_artifact(blender_root, archive_path, helper_commit):
    """Reuse Blender's final signed helper bytes, verifying its release metadata.

    The release notes declare the source ref; the component metadata proves the
    selected bytes match that release. Neither is a binary source attestation.
    """
    release = (blender_root / 'OmniscientImporter/blender_manifest.toml').read_text()
    match = re.search(r'^version\s*=\s*"([^"]+)"', release, re.M)
    if not match:
        raise RuntimeError('Missing Blender release version')
    peer_version = match[1]
    notes = (blender_root / 'CHANGELOG.md').read_text().split('\n# ', 1)[0]
    ref = re.search(r'helper commit\s+`([0-9a-f]{7,40})`', notes)
    if not notes.startswith('# ' + peer_version + ' ') or not ref or not helper_commit.startswith(ref[1]):
        raise RuntimeError('Latest Blender release must declare the current helper commit; refresh the shared release first')
    if archive_path is None:
        archive_path = blender_root / f'output/extension_repository/add-on-omniscient-v{peer_version}.zip'
    archive_path = Path(archive_path)
    binary_path = f'bin/{PLATFORM}/omniscient'
    with zipfile.ZipFile(archive_path) as archive:
        if len(archive.namelist()) != len(set(archive.namelist())):
            raise RuntimeError('Duplicate shared release entries')
        for member in ('OmniscientImporter/_build_metadata.py', 'OmniscientImporter/blender_manifest.toml',
                       'OmniscientImporter/' + binary_path):
            if archive.getinfo(member).file_size > 32 * 1024 * 1024:
                raise RuntimeError('Shared release component exceeds size budget')
        packaged_version = re.search(r'^version\s*=\s*"([^"]+)"',
            archive.read('OmniscientImporter/blender_manifest.toml').decode(), re.M)
        if not packaged_version or packaged_version[1] != peer_version:
            raise RuntimeError('Shared archive is not the current Blender release')
        metadata = {}
        for node in ast.parse(archive.read('OmniscientImporter/_build_metadata.py').decode()).body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in ('APP_BUILD', 'COMPONENT_BUILDS'):
                        metadata[target.id] = ast.literal_eval(node.value)
        artifacts = metadata['COMPONENT_BUILDS'][PLATFORM]
        records = [item for item in artifacts if item.get('role') == 'helper' and item.get('path') == binary_path]
        if len(records) != 1:
            raise RuntimeError('Shared release must identify exactly one helper')
        data = archive.read('OmniscientImporter/' + binary_path)
        digest = hashlib.sha256(data).hexdigest()
        if digest != records[0]['sha256'] or len(data) != records[0]['size_bytes']:
            raise RuntimeError('Shared helper does not match Blender component metadata')
    return data, {'build_method': 'shared_blender_release', 'peer_version': peer_version,
                  'peer_app_build': str(metadata['APP_BUILD']), 'archive': archive_path.name,
                  'archive_sha256': sha256(archive_path), 'sha256': digest,
                  'declared_source_ref': ref[1], 'source_ref_evidence': 'Blender release notes'}


def helper_build(helper_root, work, developer_dir, *, offline=False,
                 blender_root=None, shared_package=None, rebuild=False, verify_head=False,
                 helper_bin=None):
    identity = git_identity(helper_root, require_clean=True)
    if verify_head:
        remote_head = run(['git', '-C', helper_root, 'ls-remote', 'origin', 'HEAD']).split()[0]
        if remote_head != identity['commit']:
            raise RuntimeError('Helper checkout is behind its remote default HEAD; update the shared release first')
        identity['remote_head_verified'] = remote_head
    archive = work / 'helper-source.tar'
    with archive.open('wb') as out:
        subprocess.run(['git', '-C', str(helper_root), 'archive', identity['commit']], stdout=out, check=True)
    source = work / 'helper-source'
    source.mkdir()
    with tarfile.open(archive) as bundle:
        # git archive is local trusted source; still reject traversal and links.
        for member in bundle.getmembers():
            p = PurePosixPath(member.name)
            if p.is_absolute() or '..' in p.parts or member.issym() or member.islnk():
                raise RuntimeError('Unsafe helper source archive')
        bundle.extractall(source)
    cargo_source = (source / 'Cargo.toml').read_text()
    helper_version = re.search(r'^version\s*=\s*"([^"]+)"', cargo_source, re.M)
    identity.update({'version': helper_version[1], 'cargo_lock_sha256': sha256(source / 'Cargo.lock')})
    if helper_bin is not None:
        helper_bin = Path(helper_bin).resolve()
        if not helper_bin.is_file():
            raise RuntimeError(f'Explicit helper binary not found: {helper_bin}')
        identity.update({'build_method': 'explicit_helper_binary', 'sha256': sha256(helper_bin)})
        return helper_bin, source / 'scripts/signaling_server.py', identity
    if not rebuild:
        data, shared = shared_helper_artifact(blender_root or ROOT.parent / 'omniscient-blender-private',
                                            shared_package, identity['commit'])
        binary = work / 'omniscient-helper'
        binary.write_bytes(data)
        binary.chmod(0o755)
        identity.update(shared)
        return binary, source / 'scripts/signaling_server.py', identity
    sdk = run(['/usr/bin/xcrun', '--sdk', 'macosx', '--show-sdk-path'], env={**os.environ, 'DEVELOPER_DIR': developer_dir})
    sdk_version = run(['/usr/bin/xcrun', '--sdk', 'macosx', '--show-sdk-version'], env={**os.environ, 'DEVELOPER_DIR': developer_dir})
    if int(sdk_version.split('.')[0]) >= 27:
        raise RuntimeError('Use a stable pre-27 SDK for distributable helper builds')
    build_env = {**os.environ, 'DEVELOPER_DIR': developer_dir, 'SDKROOT': sdk,
                 'MACOSX_DEPLOYMENT_TARGET': '13.0', 'CARGO_TARGET_DIR': str(ROOT / 'output/helper-target'),
                 'PATH': str(Path.home() / '.cargo/bin') + os.pathsep + os.environ['PATH']}
    cargo = shutil.which('cargo', path=build_env['PATH'])
    if not cargo:
        raise RuntimeError('cargo is required to build the helper')
    run([cargo, 'build', '--release', '--locked'] + (['--offline'] if offline else []), cwd=source, env=build_env,
        log=ROOT / 'output/helper-build.log')
    identity.update({'sdk_version': sdk_version, 'build_method': 'independent_development_build'})
    return Path(build_env['CARGO_TARGET_DIR']) / 'release/omniscient-helper', source / 'scripts/signaling_server.py', identity


def package(*, helper_root, output_dir, helper_developer_dir, native_developer_dir,
            native_build_dir=None, offline=False, blender_root=None, shared_helper_package=None,
            rebuild_helper=False, verify_helper_head=False, candidate_build=None,
            target_platform=PLATFORM, prebuilt_native=False, helper_bin=None,
            sign_identity='-', notary_profile=None):
    is_macos = target_platform == 'macos-arm64'
    if is_macos and (platform.system() != 'Darwin' or platform.machine() != 'arm64'):
        raise RuntimeError('macos-arm64 packages must be built on Apple Silicon')
    if target_platform.startswith('windows') and not prebuilt_native and platform.system() != 'Windows':
        raise RuntimeError('windows-x86_64 native builds require Windows (or pass --prebuilt-native)')
    output_dir.mkdir(parents=True, exist_ok=True)
    (ROOT / 'output').mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='c4d-package-', dir=output_dir) as temporary:
        work = Path(temporary)
        stage = work / 'Omniscient'
        stage.mkdir()
        for path in sorted((ROOT / 'Omniscient').rglob('*')):
            rel = path.relative_to(ROOT / 'Omniscient')
            if path.is_symlink():
                raise RuntimeError(f'Plugin source contains symlink: {rel}')
            if not path.is_file() or FORBIDDEN.intersection(rel.parts):
                continue
            if rel.parts[0] in ('native', 'native_plugin', 'runtime', 'acceptance'):
                continue
            if path.suffix in ('.pyc', '.log'):
                continue
            dest = stage / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
        helper, broker, helper_identity = helper_build(helper_root, work, helper_developer_dir, offline=offline,
            blender_root=blender_root, shared_package=shared_helper_package, rebuild=rebuild_helper,
            verify_head=verify_helper_head, helper_bin=helper_bin)
        helper_dest = stage / helper_relpath_for_platform(target_platform)
        if is_macos and (rebuild_helper or sign_identity != '-'):
            thin_and_sign(helper, helper_dest, sign_identity=sign_identity)
        else:
            # Re-signing an already signed arm64 artifact changes its identity.
            helper_dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(helper, helper_dest)
            if is_macos:
                helper_dest.chmod(0o755)
            if not rebuild_helper and 'sha256' in helper_identity and sha256(helper_dest) != helper_identity['sha256']:
                raise RuntimeError('Shared helper identity changed during packaging')
        shutil.copyfile(broker, stage / 'runtime/signaling_server.py')
        if not prebuilt_native:
            if is_macos:
                native_env = {**os.environ, 'DEVELOPER_DIR': native_developer_dir,
                              'MACOSX_DEPLOYMENT_TARGET': '13.0', 'C4D_BUILD_ARCH': 'arm64'}
                if native_build_dir:
                    native_env['C4D_BUILD_DIR'] = str(native_build_dir)
                run([ROOT / 'native/c4d_bridge/build_with_sdk.sh'], env=native_env, log=output_dir / 'native-build.log')
            else:
                run(['powershell', '-ExecutionPolicy', 'Bypass', '-File',
                     str(ROOT / 'native/c4d_bridge/build_with_sdk_windows.ps1')],
                    log=output_dir / 'native-build.log')
        native_root = ROOT / 'Omniscient/native_plugin/omniscient_c4d_bridge'
        native_dest = stage / native_relpath_for_platform(target_platform)
        if is_macos:
            thin_and_sign(native_root / native_dest.name, native_dest, sign_identity=sign_identity)
        else:
            native_dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(native_root / native_dest.name, native_dest)
        shutil.copytree(native_root / 'res', native_dest.parent / 'res')
        shutil.copyfile(ROOT / 'LICENSE', stage / 'LICENSE')
        acceptance = stage / 'acceptance'
        acceptance.mkdir()
        for path in (ROOT / 'scripts/acceptance').iterdir():
            if path.is_file() and path.suffix != '.pyc':
                shutil.copyfile(path, acceptance / path.name)
        performance = stage / 'performance'
        performance.mkdir()
        for name in ('run_phone_performance.py', 'README.md'):
            shutil.copyfile(ROOT / 'scripts/performance' / name, performance / name)
        # Host runner is optional at install time and never registered as a plugin.
        manifest = {
            'format': 1, 'platform': target_platform, 'protocol_version': 1, 'plugin_version': version(),
            'c4d_source': git_identity(ROOT), 'helper_source': helper_identity,
            'native_abi': 1, 'native_host_api_family': '2026', 'native_depth': False,
            'native_source_sha256': source_digest([p for p in (ROOT / 'native/c4d_bridge').rglob('*')
                if p.is_file() and p.suffix in ('.cpp', '.h', '.sh', '.ps1') and not any(s.startswith('_sdk_build') for s in p.parts)]),
            'artifacts': {}, 'files': {},
        }
        if candidate_build is not None:
            manifest['candidate_build'] = candidate_build
        for component, path in (('helper', helper_dest), ('native_bridge', native_dest)):
            extra = audit_macho(path, native=component == 'native_bridge') if is_macos else {}
            manifest['artifacts'][component] = {'path': path.relative_to(stage).as_posix(),
                'sha256': sha256(path), **extra}
        manifest['artifacts']['signaling'] = {'path': 'runtime/signaling_server.py', 'sha256': sha256(stage / 'runtime/signaling_server.py')}
        for path in sorted(stage.rglob('*')):
            if path.is_file():
                manifest['files'][path.relative_to(stage).as_posix()] = sha256(path)
        (stage / 'runtime/manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        archive_path = output_dir / f'Omniscient_c4d_v{version()}-{target_platform}-stream.zip'
        with zipfile.ZipFile(archive_path, 'w', zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(stage.rglob('*')):
                if path.is_file():
                    info = zipfile.ZipInfo('Omniscient/' + path.relative_to(stage).as_posix(), date_time=(1980, 1, 1, 0, 0, 0))
                    info.compress_type = zipfile.ZIP_DEFLATED
                    mode = 0o755 if os.access(path, os.X_OK) else 0o644
                    info.external_attr = (stat.S_IFREG | mode) << 16
                    archive.writestr(info, path.read_bytes())
        if is_macos:
            audit_archive(archive_path)
            if notary_profile:
                run(['/usr/bin/xcrun', 'notarytool', 'submit', archive_path,
                     '--keychain-profile', notary_profile, '--wait'],
                    log=output_dir / 'notary-submit.log')
        metadata = {'archive': archive_path.name, 'sha256': sha256(archive_path), 'manifest': manifest}
        (archive_path.with_suffix('.json')).write_text(json.dumps(metadata, indent=2) + '\n')
        print(f'Package: {archive_path}\nSHA-256: {metadata["sha256"]}')
        return archive_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--platform', choices=SUPPORTED_PLATFORMS, default=PLATFORM)
    parser.add_argument('--helper-root', type=Path, default=ROOT.parent / 'omniscient-helper')
    parser.add_argument('--blender-root', type=Path, default=ROOT.parent / 'omniscient-blender-private')
    parser.add_argument('--shared-helper-package', type=Path, help='Current Blender release ZIP supplying the shared helper')
    parser.add_argument('--helper-bin', type=Path, help='Explicit prebuilt helper binary (e.g. local helper 0.2.3 release)')
    parser.add_argument('--prebuilt-native', action='store_true', help='Reuse already-staged native bridge instead of invoking SDK build')
    parser.add_argument('--verify-helper-head', action='store_true', help='Require helper HEAD to match its remote default HEAD')
    parser.add_argument('--rebuild-helper', action='store_true', help='Independent development build; forfeits shared artifact identity')
    parser.add_argument('--output-dir', type=Path, default=ROOT / 'output')
    parser.add_argument('--helper-developer-dir', default='/Applications/Xcode.app/Contents/Developer')
    parser.add_argument('--native-developer-dir', default='/Applications/Xcode.app/Contents/Developer')
    parser.add_argument('--native-build-dir', type=Path, default=ROOT / 'native/c4d_bridge/_sdk_build_dev2026')
    parser.add_argument('--candidate-build', type=int)
    parser.add_argument('--sign-identity', default='-', help='macOS codesign identity (default ad-hoc "-")')
    parser.add_argument('--notary-profile', help='Optional xcrun notarytool keychain profile for release notarization')
    parser.add_argument('--audit', type=Path)
    parser.add_argument('--offline', action='store_true', help='Require every locked Cargo dependency to be cached')
    args = parser.parse_args()
    try:
        if args.audit:
            manifest = audit_archive(args.audit)
            print(f'Audit passed: {manifest["platform"]}; helper {manifest["helper_source"]["commit"]}')
        else:
            package(helper_root=args.helper_root.resolve(), output_dir=args.output_dir.resolve(),
                    helper_developer_dir=args.helper_developer_dir, native_developer_dir=args.native_developer_dir,
                    native_build_dir=args.native_build_dir, offline=args.offline,
                    blender_root=args.blender_root.resolve(), shared_helper_package=args.shared_helper_package,
                    rebuild_helper=args.rebuild_helper, verify_helper_head=args.verify_helper_head or not args.offline,
                    candidate_build=args.candidate_build, target_platform=args.platform,
                    prebuilt_native=args.prebuilt_native, helper_bin=args.helper_bin,
                    sign_identity=args.sign_identity, notary_profile=args.notary_profile)
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
        parser.exit(1, f'Package failed: {error}\n')


if __name__ == '__main__':
    main()
