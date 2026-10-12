"""Check sealed build 34 against this worktree and the frozen helper."""
import hashlib
import json
from pathlib import Path
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import package

output = Path(__file__).resolve().parent
archive = output / 'Omniscient_c4d_v1.0.2-macos-arm64-stream.zip'
with zipfile.ZipFile(archive) as zipped:
    manifest = json.loads(zipped.read('Omniscient/runtime/manifest.json'))
    sources = [p for p in (ROOT / 'native/c4d_bridge').rglob('*')
               if p.is_file() and p.suffix in ('.cpp', '.h', '.sh')
               and not any(part.startswith('_sdk_build') for part in p.parts)]
    assert package.source_digest(sources) == manifest['native_source_sha256']
    python_files = [name for name in zipped.namelist()
                    if name.startswith('Omniscient/lib/') and name.endswith('.py')]
    for name in python_files:
        assert hashlib.sha256(zipped.read(name)).hexdigest() == package.sha256(ROOT / name), name
    for artifact in manifest['artifacts'].values():
        assert hashlib.sha256(zipped.read('Omniscient/' + artifact['path'])).hexdigest() == artifact['sha256']
    assert manifest['artifacts']['helper']['sha256'] == '46b70a92a6d63d588f1a445542734c4715600d2b1f40ce2e681a1032ae3e6dd3'
    evidence = dict(candidate_build=manifest['candidate_build'], archive=archive.name,
                    archive_sha256=package.sha256(archive),
                    native_bridge_sha256=manifest['artifacts']['native_bridge']['sha256'],
                    native_source_sha256=manifest['native_source_sha256'],
                    helper_sha256=manifest['artifacts']['helper']['sha256'],
                    c4d_source=manifest['c4d_source'], manifest_file_count=len(manifest['files']),
                    packaged_python_file_count=len(python_files),
                    native_source_and_python_coverage='passed',
                    helper_identity='exact frozen Blender 3.0.28', flag_default=0)
    assert evidence['candidate_build'] == 34 and not evidence['c4d_source']['dirty']
(output / 'build-evidence.json').write_text(json.dumps(evidence, indent=2) + '\n')
(output / 'SHA256SUMS').write_text(evidence['archive_sha256'] + '  ' + evidence['archive'] + '\n' +
    '\n'.join(item['sha256'] + '  ' + item['path'] for key, item in manifest['artifacts'].items()
              if key in ('native_bridge', 'helper')) + '\n')
print(json.dumps(evidence, indent=2))
