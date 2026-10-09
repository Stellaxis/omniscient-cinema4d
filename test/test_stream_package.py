import hashlib
import importlib.util
from pathlib import Path
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('c4d_package', ROOT / 'package.py')
packager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(packager)


class SharedHelperTests(unittest.TestCase):
    def fixture(self, root, *, packaged_version='3.0.28', metadata_hash=None):
        (root / 'OmniscientImporter').mkdir()
        (root / 'OmniscientImporter/blender_manifest.toml').write_text('version = "3.0.28"\n')
        (root / 'CHANGELOG.md').write_text('# 3.0.28 - (2026.10.07)\nBuild using helper commit `0dff3d6`\n')
        archive = root / 'output/extension_repository/add-on-omniscient-v3.0.28.zip'
        archive.parent.mkdir(parents=True)
        binary = b'exact signed artifact bytes'
        record = {'role':'helper', 'path':'bin/macos-arm64/omniscient', 'size_bytes':len(binary),
                  'sha256':metadata_hash or hashlib.sha256(binary).hexdigest()}
        with zipfile.ZipFile(archive, 'w') as bundle:
            bundle.writestr('OmniscientImporter/blender_manifest.toml', f'version = "{packaged_version}"\n')
            bundle.writestr('OmniscientImporter/_build_metadata.py',
                "APP_BUILD = '804'\nCOMPONENT_BUILDS = " + repr({'macos-arm64':[record]}) + '\n')
            bundle.writestr('OmniscientImporter/bin/macos-arm64/omniscient', binary)
        return archive, binary

    def test_shared_release_preserves_bytes_and_records_provenance(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archive, expected = self.fixture(root)
            data, identity = packager.shared_helper_artifact(root, None, '0dff3d6e9f8fa0265cc189db2905a759550cf965')
            self.assertEqual(data, expected)
            self.assertEqual(identity['archive_sha256'], packager.sha256(archive))
            self.assertEqual(identity['build_method'], 'shared_blender_release')

    def test_stale_helper_source_cannot_silently_fall_back_to_a_local_build(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.fixture(root)
            with self.assertRaisesRegex(RuntimeError, 'current helper commit'):
                packager.shared_helper_artifact(root, None, '1111111111111111111111111111111111111111')

    def test_corrupt_component_and_old_peer_release_are_rejected(self):
        for kwargs, error in (({'metadata_hash':'0'*64}, 'component metadata'),
                              ({'packaged_version':'3.0.27'}, 'current Blender release')):
            with self.subTest(kwargs=kwargs), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                self.fixture(root, **kwargs)
                with self.assertRaisesRegex(RuntimeError, error):
                    packager.shared_helper_artifact(root, None, '0dff3d6e9f8fa0265cc189db2905a759550cf965')


if __name__ == '__main__':
    unittest.main()
