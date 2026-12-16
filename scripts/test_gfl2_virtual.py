import hashlib
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from gfl2_live2d import virtual
from gfl2_live2d.snapshot import changed_sources
from gfl2_live2d.raw_sync import valid
from gfl2_live2d.vfs import VFSFile, decrypt_unityfs


class VirtualTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pool = "1" * 32
        self.child = "2" * 32 + ".bundle"
        self.file = self.root / (self.pool + ".bundle")
        self.raw = bytes(range(256)) * 160
        self.file.write_bytes(b"prefix" + self.raw + b"trailer")
        (self.root / "Version.txt").write_text("", encoding="ascii")

    def mount(self, offset=6):
        item = VFSFile(self.child, self.pool, offset, len(self.raw))
        with patch("gfl2_live2d.vfs.VFSDefinition", return_value=SimpleNamespace(files=[item])):
            return virtual.build_index(self.root, "test")

    def test_random_access_does_not_read_adjacent_bundle(self):
        expected = decrypt_unityfs(self.raw)
        folder = self.mount()
        with io.BufferedReader(virtual.BundleStream(folder / self.child)) as stream:
            for position in (32765, 17, 0, 8191, len(expected) + 1):
                stream.seek(position)
                self.assertEqual(stream.read(36), expected[position:position+36])
            stream.seek(-13, 2)
            self.assertEqual(stream.read(), expected[-13:])
            stream.seek(0)
            self.assertEqual(stream.read(), expected)

    def test_repacking_does_not_invalidate_content(self):
        folder = self.mount()
        previous = self.root / "old.tsv"
        previous.write_bytes((folder / "hashes.tsv").read_bytes())
        self.file.write_bytes(b"longer prefix" + self.raw)
        self.mount(13)
        self.assertEqual(changed_sources(folder, previous), [])
        self.file.write_bytes(b"longer prefix" + self.raw[::-1])
        self.mount(13)
        self.assertEqual(changed_sources(folder, previous), [folder / self.child])

    def test_invalid_bounds(self):
        with self.assertRaises(ValueError):
            self.mount(14)

    def test_reject_same_size_wrong_data(self):
        item = SimpleNamespace(size=len(self.raw), digest=hashlib.md5(self.raw).hexdigest())
        self.file.write_bytes(self.raw[::-1])
        self.assertFalse(valid(self.file, item))
        self.file.write_bytes(self.raw)
        self.assertTrue(valid(self.file, item))

class RawSyncTests(unittest.TestCase):
    def setUp(self):
        from gfl2_live2d.config import load_config
        from dataclasses import replace
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        config = load_config(Path(__file__).with_name("live2d_pipeline.example.toml"))
        self.cfg = replace(config, paths=replace(config.paths, vfs_root=base, work_root=base / "runs",
                                                assetstudio_cli=base / "cli.exe"))
        self.root = base / "raw"
        self.a, self.b, self.c = (ch*32+".bundle" for ch in "abc")
        self.files = {self.a: b"same", self.b: b"old", self.c: b"retire",
                      config.cdn.vfs_name + ".gf": b"vfs", "catalog_main_1.bin": b"catalog"}
        self.version = "1"
        self.requested = []
        for name, func in (
            ("fetch_json", lambda url: {"data": {"ResVersion": self.version, "ResUrlCdn": "https://test"}}),
            ("fetch_bytes", lambda url: "".join(
                f"{{0}}/{n}#{hashlib.md5(d).hexdigest()}#{len(d)}#{self.version}\n"
                for n, d in self.files.items()).encode()),
            ("download_file", self.fetch),
            ("snapshot.prepare", self.prepare),
        ):
            mock = patch("gfl2_live2d.raw_sync." + name, side_effect=func)
            mock.start()
            self.addCleanup(mock.stop)
        self.sync()
        self.requested.clear()
        self.version = "2"
        del self.files[self.c], self.files["catalog_main_1.bin"]
        self.files.update({self.b: b"new", "catalog_main_2.bin": b"catalog"})

    def sync(self, **kwargs):
        from gfl2_live2d.raw_sync import sync
        return sync(self.cfg, **kwargs)

    def fetch(self, url, target, size, **kwargs):
        self.requested.append(target.name)
        target.write_bytes(self.files[target.name])

    def prepare(self, config, root, version, **kwargs):
        from gfl2_live2d.snapshot import activate, cab_path
        active = activate(config, root, version)
        active.paths.catalog.write_text("catalog")
        for path in (root / "assets_map.json", root / "virtual/hashes.tsv", root / "virtual/gfl2-vfs.tsv",
                     root / "bundle-index.jsonl", cab_path(config, version)):
            path.parent.mkdir(exist_ok=True)
            path.write_text(version)
        return active

    def test_incremental_merge_and_repeat(self):
        stamp = (self.root / self.a).stat().st_mtime_ns
        active = self.sync()
        self.assertCountEqual(self.requested, [self.b, "catalog_main_2.bin"])
        self.assertEqual(active.paths.bundle_store, self.root / "virtual")
        self.assertFalse((self.root / "2").exists())
        self.assertFalse((self.root / self.c).exists())
        self.assertEqual((self.root / self.b).read_bytes(), b"new")
        self.assertEqual((self.root / self.a).stat().st_mtime_ns, stamp)
        self.requested.clear()
        with patch("gfl2_live2d.raw_sync.valid", side_effect=AssertionError):
            self.sync(reuse=True)
        self.assertFalse(self.requested)

    def test_map_failure_restores_store_and_resumes(self):
        def fail(*args, **kwargs):
            self.prepare(*args, **kwargs)
            raise RuntimeError("map failed")
        with patch("gfl2_live2d.snapshot.prepare", side_effect=fail), self.assertRaises(RuntimeError):
            self.sync()
        self.assertEqual((self.root / self.b).read_bytes(), b"old")
        self.assertTrue((self.root / self.c).is_file())
        self.assertEqual((self.root / "assets_map.json").read_text(), "1")
        self.assertEqual((self.root / "bundle-index.jsonl").read_text(), "1")
        self.assertIn('"1"', (self.root / "current.json").read_text())
        self.requested.clear()
        self.sync()
        self.assertFalse(self.requested)

    def test_bad_download_does_not_publish(self):
        with patch("gfl2_live2d.raw_sync.download_file"), self.assertRaises(ValueError):
            self.sync()
        self.assertEqual((self.root / self.b).read_bytes(), b"old")
        self.assertTrue((self.root / self.c).is_file())
        self.assertIn('"1"', (self.root / "current.json").read_text())

class ParameterRecoveryTests(unittest.TestCase):
    def test_isolated_layer_and_conflicts(self):
        import json
        from gfl2_live2d.custom import recover_parameters
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "model.cdi3.json").write_text(json.dumps({
                "Parameters": [{"Id": "Param", "Name": "Tears"}]}))
            expressions = []
            for i in range(4):
                value = 0.8 if i == 2 else 0
                path = folder / f"pose{i}.exp3.json"
                path.write_text(json.dumps({"Parameters": [
                    {"Id": "Param", "Blend": "Add", "Value": value}]}))
                track = dict(mesh=0, frames=[-1, -1], opacity=[0, value], order=[1, 1])
                expressions.append(dict(name=f"pose{i}", eyes=[], mouth=[], pose=[track]))
            data = dict(expressions=expressions, meshes=[dict(base="rest")])
            self.assertEqual(recover_parameters(data, folder), [dict(
                id="Param", name="Tears", expression="pose2", maximum=0.8, meshes=[0])])
            expressions[0]["eyes"] = [dict(mesh=0)]
            self.assertEqual(recover_parameters(data, folder), [])
            expressions[0]["eyes"] = []
            path = folder / "pose2.exp3.json"
            obj = json.loads(path.read_bytes())
            obj["Parameters"].append({"Id": "Other", "Blend": "Add", "Value": 1})
            path.write_text(json.dumps(obj))
            self.assertEqual(recover_parameters(data, folder), [])
