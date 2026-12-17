import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from prepared_image_cache import (identity,seal_cache,install_cache,validate_cache,
                                  validate_installed,backing_residency,IDENTITY)


class CacheTests(unittest.TestCase):
    def test_pre_run_residency_separates_native_base_from_conversion_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            paths=[]
            for name in ('overlaybd.commit','base.data','base.index','root.nodes','upper.data'):
                path=root/name
                path.write_bytes(b'x')
                paths.append(dict(path=str(path), shared=True, **identity(path)))
            result=backing_residency(dict(files=paths + [paths[1]]))
            groups=result['by_kind']
            self.assertEqual({k:r['files'] for k,r in groups.items()},
                             dict(overlaybd=1,native_base=3,other=1))
            self.assertEqual(result['resident_bytes'],sum(r['resident_bytes'] for r in groups.values()))
            self.assertEqual(groups['native_base']['page_bytes'],3*groups['overlaybd']['page_bytes'])
            self.assertTrue(all(row['resident_bytes']<=row['page_bytes'] for row in groups.values()))

    def test_private_metadata_and_same_inode_bases_survive_runtime_gc(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)/'prep';run=Path(temp)/'run';run.mkdir()
            commit=root/'service/image-cache/commits/sha256-test/overlaybd.commit'
            commit.parent.mkdir(parents=True);commit.write_bytes(b'x'*4096)
            config=root/'service/image-cache/configs/test-image.json';config.parent.mkdir()
            config.write_text(json.dumps(dict(lowers=[dict(file=str(commit))])))
            base=root/'native-cache/base-test';base.mkdir(parents=True)
            (base/'base.data').write_bytes(b'y'*4096);(base/'root.nodes').write_bytes(b'z'*4096)
            (base/'root.json').write_text(json.dumps(dict(sources=[dict(path=str(base/'base.data'))],nodes=[dict(path=str(base/'root.nodes'))])))
            catalog=root/'native-cache/catalog.json'
            catalog.write_text(json.dumps([dict(root=str(base/'root.json'),key=dict(size=4096,
                files=[dict(path=str(p),identity=[identity(p)[k] for k in IDENTITY]) for p in (config,commit)]))]))
            prepared=dict(root=str(root),files=seal_cache(root,'idax'))
            installed=install_cache(prepared,run);validate_installed(installed,run)
            for original in (commit,base/'base.data',base/'root.nodes'):
                self.assertEqual(identity(original),identity(run/original.relative_to(root)))
            new_config=run/config.relative_to(root)
            self.assertNotEqual(identity(config)['inode'],identity(new_config)['inode'])
            self.assertEqual(json.loads(new_config.read_text())['lowers'][0]['file'],str(run/commit.relative_to(root)))
            entry=json.loads((run/'native-cache/catalog.json').read_text())[0]
            self.assertEqual(entry['key']['files'][0]['identity'],[identity(new_config)[k] for k in IDENTITY])
            self.assertEqual(entry['root'],str(run/'native-cache/base-test/root.json'))
            self.assertGreater(backing_residency(installed)['resident_bytes'],0)
            (run/'native-cache/base-extra').mkdir()
            with self.assertRaisesRegex(ValueError,'reconverted'):validate_installed(installed,run)
            (run/'native-cache/base-test/base.data').unlink()
            validate_cache(root,prepared['files'])
            self.assertTrue((base/'base.data').is_file())
            self.assertEqual(json.loads(config.read_text())['lowers'][0]['file'],str(commit))

    def test_rejects_symlink_and_changed_shared_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);commit=root/'service/image-cache/commits/sha256-test/overlaybd.commit'
            commit.parent.mkdir(parents=True);commit.write_bytes(b'x'*4096)
            rows=seal_cache(root,'overlaybd');commit.chmod(0o644);commit.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError,'identity changed'):validate_cache(root,rows)
            commit.unlink();commit.symlink_to('/etc/hosts')
            with self.assertRaisesRegex(ValueError,'symlinks'):seal_cache(root,'overlaybd')
