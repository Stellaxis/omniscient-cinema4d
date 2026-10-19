"""Build C4D b47: helper 0.2.2 overlay; preserve every other member and ZIP metadata."""
import argparse, copy, hashlib, json, shutil, subprocess, sys, zipfile
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
BASE = Path('/Users/raphael/Documents/GitHub/Omniscient')
HELPERS = BASE/'omniscient-maya/output/helper-0.2.2-candidate'
INPUT = BASE/'omniscient-cinema4d/output/performance-release-45/Omniscient_c4d_v1.0.2-macos-arm64-stream.zip'
INPUT_SHA = '716bda304a864a2ed7bff76fd13dddaaf097ec4928298648d6d013fd28d189fb'
OUTPUT = BASE/'omniscient-cinema4d/output/performance-release-47'
MANIFEST = 'Omniscient/runtime/manifest.json'
MEMBERS = {'Omniscient/runtime/macos-arm64/bin/omniscient-helper': 'aarch64-apple-darwin'}
LABEL = 'helper 0.2.2 cc8a732fc4743419e9909496bee490316169aa8f; firewall-anchor dev-signed, copied as-is; phone validation pending'
def digest(data): return hashlib.sha256(data).hexdigest()
def run(*args): return subprocess.check_output([str(a) for a in args], stderr=subprocess.STDOUT, text=True)
def check(contents, manifest):
    for name, sha in manifest['files'].items():
        assert digest(contents['Omniscient/'+name]) == sha, name
    for e in manifest['artifacts'].values():
        assert digest(contents['Omniscient/'+e['path']]) == e['sha256']
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, default=OUTPUT)
    out = parser.parse_args().output_dir.resolve()
    assert not out.exists(), 'Output must be new'
    assert digest(INPUT.read_bytes()) == INPUT_SHA
    # Verify the supplied checksum list before reading binaries for packaging.
    subprocess.check_call(['shasum', '-a', '256', '-c', 'SHA256SUMS'], cwd=HELPERS)
    build = json.loads((HELPERS/'BUILD.json').read_text())
    replacements, evidence = {}, {}
    for member, arch in MEMBERS.items():
        info = build['binaries'][arch]['dev-signed']; path = HELPERS/info['path']
        data = path.read_bytes(); assert digest(data) == info['sha256']
        run('codesign', '--verify', '--strict', path)
        details = run('codesign', '-dv', '--verbose=4', path)
        assert 'Authority=Apple Development:' in details and 'Identifier=com.omniscient.helper' in details
        requirement = run('codesign', '-d', '-r-', path).split('designated => ', 1)[1].strip()
        assert requirement == build['firewall_designated_requirement']
        replacements[member] = data; evidence[member] = info
    with zipfile.ZipFile(INPUT) as old:
        infos = old.infolist(); contents = {i.filename: old.read(i) for i in infos}
        manifest = json.loads(contents[MANIFEST]); check(contents, manifest)
        contents.update(replacements)
        manifest['candidate_build'] = 47; manifest['helper_source_label'] = LABEL
        member = next(iter(MEMBERS)); info = evidence[member]
        manifest['helper_source'] = dict(version='0.2.2', commit=build['commit'], source_commit=build['commit'], source_label=LABEL, build_method='dev_signed_copied_as_is', input_sha256=info['sha256'], sha256=info['sha256'], signature='Apple Development; com.omniscient.helper')
        manifest['artifacts']['helper'].update(sha256=info['sha256'], architectures=['arm64'], dependencies=[s.strip() for s in run('otool', '-L', HELPERS/info['path']).splitlines()[1:]])
        for name in manifest['files']: manifest['files'][name] = digest(contents['Omniscient/'+name])
        contents[MANIFEST] = (json.dumps(manifest, indent=2)+'\n').encode()
        check(contents, manifest)
        out.mkdir(parents=True); final = out/'Omniscient_c4d_v1.0.2-macos-arm64-stream.zip'
        with zipfile.ZipFile(final, 'w') as new:
            new.comment = old.comment
            for info in infos: new.writestr(copy.copy(info), contents[info.filename])
    with zipfile.ZipFile(INPUT) as old, zipfile.ZipFile(final) as new:
        assert old.namelist() == new.namelist() and new.testzip() is None
        changed = [n for n in old.namelist() if old.read(n) != new.read(n)]
        assert set(changed) == set(MEMBERS) | {MANIFEST}, changed
        check({n:new.read(n) for n in new.namelist()}, json.loads(new.read(MANIFEST)))
    sys.path.insert(0, str(ROOT/'scripts/acceptance'))
    from archive_support import audit_archive
    audit_archive(final)
    assert digest(INPUT.read_bytes()) == INPUT_SHA
    record = dict(candidate=47, package=str(final), sha256=digest(final.read_bytes()),
        base_package=str(INPUT), base_sha256=INPUT_SHA, changed_members=changed,
        helpers=evidence, helper_source_label=LABEL, helper_resigned=False,
        archive_audit='passed', manifest_pins='passed', physical_validation='not run')
    for name in ('package-build.json', 'delivery-report.json'):
        (out/name).write_text(json.dumps(record, indent=2)+'\n')
    (out/'SHA256SUMS').write_text(record['sha256']+'  '+final.name+'\n')
    shutil.copy2(__file__, out/Path(__file__).name)
    print(json.dumps(record, indent=2))
if __name__ == '__main__': main()
