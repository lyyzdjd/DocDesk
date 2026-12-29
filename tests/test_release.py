from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile
import os
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/"app"))
sys.path.insert(0, str(ROOT/"tools"))
import manage
import package


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_hardlinks(self):
        cache = self.root/"engines/uv-cache"
        cache.mkdir(parents=True)
        (cache/"shared").write_bytes(b"123456")
        (cache/"private").write_bytes(b"123")
        try:
            os.link(cache/"shared", cache.parent/"linked")
        except OSError as exc:
            self.skipTest(str(exc))
        stats = manage.storage(cache.parent)
        self.assertEqual((stats["logical"],stats["unique"],stats["cache_only"],stats["errors"]), (15,9,3,0))

    def test_prune_only_tagged_local_cache(self):
        base = self.root/"engines"
        cache = base/"uv-cache"
        cache.mkdir(parents=True)
        with patch.object(manage,"ROOT",self.root), patch.object(manage,"BASE",base), \
                patch.object(manage,"find_uv",return_value="uv"), patch.object(manage.subprocess,"run") as run:
            with self.assertRaises(ValueError):
                manage.prune()
            run.assert_not_called()
            (cache/"CACHEDIR.TAG").touch()
            run.return_value.returncode = 0
            manage.prune()
            self.assertEqual(run.call_args.args[0],["uv","cache","prune","--offline","--cache-dir",str(cache)])

    def test_update_no_network(self):
        with patch.object(manage,"urlopen") as get:
            for offline, repo in [("1","example/desk"), ("0","bad/repo?x=1")]:
                with patch.dict(os.environ,DOCDESK_OFFLINE=offline,DOCDESK_REPO=repo):
                    with self.assertRaises(ValueError):
                        manage.update()
            get.assert_not_called()

    def test_release_version(self):
        with patch.dict(os.environ, DOCDESK_OFFLINE="0",DOCDESK_REPO="sample/desk"), \
                patch.object(manage,"urlopen",return_value=BytesIO(b'{"tag_name":"v2.10.0"}')) as get, \
                patch.object(manage,"VERSION","2.9.0"):
            self.assertTrue(manage.update()["newer"])
            self.assertEqual(get.call_args.args[0].full_url,"https://api.github.com/repos/sample/desk/releases/latest")

    def test_archive(self):
        with self.assertRaises(ValueError):
            package.build(self.root,tag="v0.0.0")
        with ZipFile(package.build(self.root, "example/DocDesk", "v"+manage.VERSION)) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(z.read("DocDesk/REPOSITORY"),b"example/DocDesk\n")
            self.assertEqual(set(z.namelist()), {"DocDesk/"+s for s in package.FILES+["REPOSITORY"]})
            self.assertFalse(any(set(Path(p).parts) & {"engines","结果",".jobs",".venv",".git","dist"} for p in z.namelist()))
        with ZipFile(package.build(self.root)) as z:
            self.assertNotIn("DocDesk/REPOSITORY",z.namelist())
