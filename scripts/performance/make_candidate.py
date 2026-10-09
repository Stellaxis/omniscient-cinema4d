"""Overlay current C4D Python on audited binaries for a controlled development run."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from package import git_identity, source_digest
from scripts.acceptance.archive_support import audit_archive


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a fresh candidate filename; preserve previous candidates')
    manifest = audit_archive(args.baseline)
    native_digest = source_digest([p for p in (ROOT / 'native/c4d_bridge').rglob('*')
        if p.is_file() and p.suffix in ('.cpp', '.h', '.sh')
        and not any(s.startswith('_sdk_build') for s in p.parts)])
    if native_digest != manifest['native_source_sha256']:
        parser.error('Native sources changed; build a fresh package instead of reusing the bridge')
    with zipfile.ZipFile(args.baseline) as archive:
        contents = {name: archive.read(name) for name in archive.namelist()}
        modes = {info.filename: info.external_attr for info in archive.infolist()}
    overlays = []
    for path in (ROOT / 'Omniscient').rglob('*'):
        rel = path.relative_to(ROOT / 'Omniscient')
        if not path.is_file() or path.suffix not in ('.py', '.pyp'):
            continue
        if any(part in ('native', 'native_plugin', 'runtime', 'acceptance', '__pycache__') for part in rel.parts):
            continue
        name = 'Omniscient/' + rel.as_posix()
        if contents.get(name) != path.read_bytes():
            contents[name] = path.read_bytes()
            overlays.append(rel.as_posix())
    manifest['c4d_source'] = git_identity(ROOT)
    manifest['development_candidate'] = {
        'baseline_archive_sha256':hashlib.sha256(args.baseline.read_bytes()).hexdigest(),
        'python_overlay_files':sorted(overlays),
        'note':'Audited helper/native/broker bytes reused unchanged; final release requires full package build.'}
    manifest['files'] = {name.removeprefix('Omniscient/'):hashlib.sha256(data).hexdigest()
                         for name,data in contents.items() if name != 'Omniscient/runtime/manifest.json'}
    contents['Omniscient/runtime/manifest.json'] = (json.dumps(manifest, indent=2)+'\n').encode()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(args.output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name,data in sorted(contents.items()):
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = modes.get(name, 0o100644 << 16)
            archive.writestr(info,data)
    audit_archive(args.output)
    print(json.dumps({'candidate':str(args.output.resolve()),'sha256':hashlib.sha256(args.output.read_bytes()).hexdigest(),
                      'overlays':sorted(overlays)},indent=2))


if __name__ == '__main__':
    main()
