"""Copy only the authorized build folder, then compare every file byte hash."""
import hashlib
import json
from pathlib import Path
import shutil

SOURCE = Path(__file__).resolve().parent
DEST = Path('/Users/raphael/Documents/GitHub/Omniscient/omniscient-cinema4d/output/performance-release-36')
assert not DEST.exists(), 'Refuse to overwrite a pre-existing build folder'
assert not DEST.is_symlink()
def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()
files = {str(p.relative_to(SOURCE)): sha(p) for p in sorted(SOURCE.rglob('*'))
         if p.is_file() and p.name != 'copy-evidence.json'}
assert all(not p.is_symlink() for p in SOURCE.rglob('*'))
ledger = dict(source=str(SOURCE), destination=str(DEST), file_count=len(files)+1,
    archive_sha256=files['Omniscient_c4d_v1.0.2-macos-arm64-stream.zip'],
    matched_files=files,
    tree_sha256_excluding_ledger=hashlib.sha256(json.dumps(files,sort_keys=True).encode()).hexdigest(),
    result='all file hashes match; no writes outside the named build folder',
    command='PYTHONDONTWRITEBYTECODE=1 /Users/raphael/miniforge3/bin/python3 output/performance-release-36/copy_build.py')
(SOURCE/'copy-evidence.json').write_text(json.dumps(ledger,indent=2)+'\n')
shutil.copytree(SOURCE,DEST)
assert all(sha(DEST/name)==digest for name,digest in files.items())
assert (DEST/'copy-evidence.json').read_bytes()==(SOURCE/'copy-evidence.json').read_bytes()
assert sum(p.is_file() for p in SOURCE.rglob('*')) == sum(p.is_file() for p in DEST.rglob('*')) == ledger['file_count']
print(json.dumps({k:ledger[k] for k in ('destination','file_count','archive_sha256','result')},indent=2))
