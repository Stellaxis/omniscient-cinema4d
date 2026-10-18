"""Build b45 by byte-checked overlay on validated b44-R021; never sign/install.

Follows b44's manifest/layout conventions and Maya candidate45's sealed overlay
method. Inputs and source revision are pinned; output must be a fresh directory.
"""
import argparse
import copy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[2]
BASE = Path('/Users/raphael/Documents/GitHub/Omniscient')
sys.path.insert(0, str(ROOT))
import package
sys.path.insert(0, str(ROOT / 'scripts/acceptance'))
from archive_support import audit_archive

SOURCE = 'e3afa8d477c4197bf38ebaf836ccd844ae18c2c7'
INPUT = BASE / 'omniscient-cinema4d/output/performance-release-44-R021/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip'
INPUT_SHA = 'd0bfafdd14d740898f2abed684d51537e5ca0ebef8127fcbbe7447f54c804c62'
HELPER = BASE / 'omniscient-maya/output/helper-rc-08/omniscient-helper'
HELPER_SHA = '3ba7d572ebde4873a4c524ec5ae2bcbfd3b607926a3580b96996e5a9888cbf4d'
MANIFEST = 'Omniscient/runtime/manifest.json'
HELPER_MEMBER = 'Omniscient/runtime/macos-arm64/bin/omniscient-helper'
PYTHON = {'Omniscient/lib/stream/pairing.py'}
LABEL = 'helper RC 08 fix/sigterm-graceful 0042a16f; signed binary copied as-is; phone validation pending'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def run(*args):
    return subprocess.check_output([str(a) for a in args], cwd=ROOT, stderr=subprocess.STDOUT)


def check_pins(contents, manifest):
    for name, sha in manifest['files'].items():
        assert digest(contents['Omniscient/' + name]) == sha, name
    for entry in manifest['artifacts'].values():
        assert digest(contents['Omniscient/' + entry['path']]) == entry['sha256']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, default=BASE / 'omniscient-cinema4d/output/performance-release-45')
    out = parser.parse_args().output_dir.resolve()
    assert not out.exists(), 'Output must be new'
    assert digest(INPUT.read_bytes()) == INPUT_SHA
    # The branch diff includes tests; overlay only packaged runtime Python files.
    changed_source = run('git', 'diff', '--name-only', 'c4d-latency-parity', SOURCE).decode().splitlines()
    assert {p for p in changed_source if p.startswith('Omniscient/') and p.endswith('.py')} == PYTHON
    helper = HELPER.read_bytes()
    assert digest(helper) == HELPER_SHA
    run('codesign', '--verify', '--strict', HELPER)
    assert run('lipo', '-archs', HELPER).decode().strip() == 'arm64'
    details = run('codesign', '-dv', '--verbose=4', HELPER).decode()
    assert 'Identifier=com.omniscient.helper' in details and 'Authority=Apple Development:' in details
    deps = run('otool', '-L', HELPER).decode().splitlines()[1:]
    package.audit_archive(INPUT)
    audit_archive(INPUT)
    with zipfile.ZipFile(INPUT) as old:
        infos = old.infolist()
        contents = {i.filename: old.read(i) for i in infos}
        manifest = json.loads(contents[MANIFEST])
        check_pins(contents, manifest)
        for member in PYTHON:
            contents[member] = run('git', 'show', SOURCE + ':' + member)
        contents[HELPER_MEMBER] = helper
        manifest['candidate_build'] = 45
        manifest['helper_source_label'] = LABEL
        manifest['helper_source'] = dict(version='0.2.1', source_label=LABEL,
            build_method='signed_rc08_copied_as_is', input_sha256=HELPER_SHA,
            sha256=HELPER_SHA, signature='Apple Development; com.omniscient.helper')
        manifest['artifacts']['helper'].update(sha256=HELPER_SHA, architectures=['arm64'],
            dependencies=[d.strip() for d in deps])
        for name in manifest['files']:
            manifest['files'][name] = digest(contents['Omniscient/' + name])
        contents[MANIFEST] = (json.dumps(manifest, indent=2) + '\n').encode()
        check_pins(contents, manifest)
        out.mkdir(parents=True)
        final = out / INPUT.name
        with zipfile.ZipFile(final, 'w') as new:
            new.comment = old.comment
            for info in infos:
                new.writestr(copy.copy(info), contents[info.filename])
    differences = []
    with zipfile.ZipFile(INPUT) as old, zipfile.ZipFile(final) as new:
        assert old.namelist() == new.namelist() and new.testzip() is None
        for name in old.namelist():
            a, b = old.read(name), new.read(name)
            assert all(getattr(old.getinfo(name), key) == getattr(new.getinfo(name), key)
                       for key in ('date_time', 'compress_type', 'external_attr', 'internal_attr',
                                   'create_system', 'create_version', 'extract_version', 'extra', 'comment'))
            if a != b:
                differences.append(dict(member=name, b44_sha256=digest(a), b45_sha256=digest(b)))
        assert {d['member'] for d in differences} == PYTHON | {HELPER_MEMBER, MANIFEST}
        # Verify the actual archived helper, retaining the verification artifact.
        staged = out / 'verified-helper' / 'omniscient-helper'
        staged.parent.mkdir()
        staged.write_bytes(new.read(HELPER_MEMBER))
        staged.chmod(0o755)
        assert digest(staged.read_bytes()) == HELPER_SHA
        run('codesign', '--verify', '--strict', staged)
    package.audit_archive(final)
    audit_archive(final)
    assert digest(INPUT.read_bytes()) == INPUT_SHA and digest(HELPER.read_bytes()) == HELPER_SHA
    record = dict(candidate=45, package=str(final), sha256=digest(final.read_bytes()),
        builder=str(Path(__file__).resolve()), builder_invocation=sys.argv,
        base_package=str(INPUT), base_sha256=INPUT_SHA, source_commit=SOURCE,
        changed_source=changed_source, changed_members=[d['member'] for d in differences],
        member_diff_vs_b44=differences, unchanged_members=len(infos)-len(differences),
        helper_source_label=LABEL, helper_sha256=HELPER_SHA, helper_resigned=False,
        helper_signature_details=details, archived_helper_codesign_strict='passed',
        package_audit='passed', acceptance_archive_audit='passed',
        release_manifest_hashes='passed', input_unchanged='passed',
        installed=False, physical_validation='not run')
    for name in ('package-build.json', 'delivery-report.json'):
        (out / name).write_text(json.dumps(record, indent=2) + '\n')
    (out / 'SHA256SUMS').write_text(record['sha256'] + '  ' + final.name + '\n' + HELPER_SHA + '  ' + HELPER_MEMBER + '\n')
    shutil.copy2(__file__, out / Path(__file__).name)
    print(json.dumps(record, indent=2))


if __name__ == '__main__':
    main()
