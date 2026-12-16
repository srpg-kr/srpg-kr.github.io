from __future__ import annotations

import base64
import http.client
import json
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from gfl2_live2d.catalog import Catalog, runtime_key
from gfl2_live2d.cli import parser
from gfl2_live2d.download import VersionFile, download_file, parse_version_text
from gfl2_live2d.extract import ExtractionReport, Extractor, ModelResult
from gfl2_live2d.references import _pointers
from gfl2_live2d.repair import missing_pool_files
from gfl2_live2d.vfs import _materialize, decrypt_unityfs


class CatalogTests(unittest.TestCase):
    def test_runtime_key_matches_gfl2_beta_resource_manager(self):
        path = (
            "Assets/ArtsResource/2DRes/0ob/L2d/CHA_Groza_R_01/"
            "cha_groza_r_01.model3.json"
        )
        self.assertEqual(
            runtime_key(path),
            "F7-F3-7D-29-8C-4F-CA-CB-98-E3-40-2D-75-1F-0B-C1",
        )

    def test_catalog_maps_runtime_key_to_container(self):
        key = "F7-F3-7D-29-8C-4F-CA-CB-98-E3-40-2D-75-1F-0B-C1"
        encoded_key = b"\x00" + struct.pack("<i", len(key)) + key.encode("ascii")
        bucket = struct.pack("<i", 1) + struct.pack("<2i", 0, 1) + struct.pack("<i", 0)
        entry = struct.pack("<i", 1) + struct.pack("<7i", 0, 0, -1, 0, -1, 0, 0)
        payload = {
            "m_InternalIds": ["0123456789abcdef0123456789abcdef"],
            "m_KeyDataString": base64.b64encode(encoded_key).decode(),
            "m_BucketDataString": base64.b64encode(bucket).decode(),
            "m_EntryDataString": base64.b64encode(entry).decode(),
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "catalog.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            catalog = Catalog(path)
        self.assertEqual(
            catalog.key_to_container[key], "0123456789abcdef0123456789abcdef"
        )


class VersionManifestTests(unittest.TestCase):
    def test_parse_version_text(self):
        parsed = parse_version_text("{0}/abc.bundle#deadbeef#123#18558\ninvalid")
        self.assertEqual(parsed["abc.bundle"].size, 123)
        self.assertEqual(parsed["abc.bundle"].version, "18558")

    def test_download_file_streams_to_verified_destination(self):
        payload = bytes(range(256)) * 8192
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.bundle"
            destination = root / "downloaded.bundle"
            source.write_bytes(payload)
            download_file(source.as_uri(), destination, len(payload))
            self.assertEqual(destination.read_bytes(), payload)
            self.assertFalse(destination.with_name(destination.name + ".part").exists())

    def test_download_file_creates_zero_byte_destination_without_request(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "empty.cfg"
            with patch("gfl2_live2d.download.urllib.request.urlopen") as opened:
                download_file("https://cdn.invalid/empty.cfg", destination, 0)
            self.assertEqual(destination.read_bytes(), b"")
            opened.assert_not_called()

    def test_download_file_retries_and_resumes_partial_content(self):
        class Response:
            def __init__(self, values, status):
                self.values = iter(values)
                self.status = status

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _size):
                value = next(self.values, b"")
                if isinstance(value, Exception):
                    raise value
                return value

        first = Response([b"abc", http.client.RemoteDisconnected("disconnected")], 200)
        resumed = Response([b"defgh", b""], 206)
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "downloaded.bundle"
            with (
                patch(
                    "gfl2_live2d.download.urllib.request.urlopen",
                    side_effect=[first, resumed],
                ) as opened,
                patch("gfl2_live2d.download.time.sleep"),
            ):
                download_file("https://cdn.invalid/file", destination, 8, retries=1)
            second_request = opened.call_args_list[1].args[0]
            self.assertEqual(second_request.get_header("Range"), "bytes=3-")
            self.assertEqual(destination.read_bytes(), b"abcdefgh")

    def test_missing_pool_files_selects_absent_or_damaged_direct_pools(self):
        definition = SimpleNamespace(
            files=[
                SimpleNamespace(name="absent.bundle", pool_hash="absent"),
                SimpleNamespace(name="damaged.bundle", pool_hash="damaged"),
                SimpleNamespace(name="present.bundle", pool_hash="present"),
                SimpleNamespace(name="hidden.bundle", pool_hash="present"),
                SimpleNamespace(name="unavailable.bundle", pool_hash="unavailable"),
            ]
        )
        manifest = {
            name: VersionFile(name, "", size, "1")
            for name, size in (
                ("absent.bundle", 3),
                ("damaged.bundle", 4),
                ("present.bundle", 5),
            )
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "damaged.bundle").write_bytes(b"bad")
            (root / "present.bundle").write_bytes(b"valid")
            missing, unavailable = missing_pool_files(definition, manifest, root)
        self.assertEqual(
            {item.name for item in missing},
            {"absent.bundle", "damaged.bundle"},
        )
        self.assertEqual(unavailable, ("unavailable.bundle",))


class VFSBundleTests(unittest.TestCase):
    def test_raw_bundle_with_false_zip_footer_is_not_unpacked(self):
        data = b"UnityFS\0" + struct.pack(
            "<4s4H2LH", b"PK\x05\x06", 0, 0, 1, 1, 4096, 8192, 0
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "raw.bundle"
            source.write_bytes(data)
            self.assertTrue(zipfile.is_zipfile(source))
            with self.assertRaises(zipfile.BadZipFile):
                zipfile.ZipFile(source)
            self.assertEqual(_materialize(source, root), source)
            self.assertEqual(source.read_bytes(), data)

    def test_zip_payload_replaces_incomplete_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "pool.gf"
            payload = b"UnityFS\0" + bytes(range(256))
            with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("payload.bundle", payload)
            target = root / "pool.payload"
            target.write_bytes(b"partial")
            self.assertEqual(_materialize(source, root), target)
            self.assertEqual(target.read_bytes(), payload)
            self.assertFalse((root / "pool.payload.part").exists())

    def test_zip_crc_failure_does_not_publish_partial_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "pool.gf"
            payload = b"UnityFS\0" + bytes(range(256))
            with zipfile.ZipFile(source, "w", zipfile.ZIP_STORED) as archive:
                archive.writestr("payload.bundle", payload)
            data = bytearray(source.read_bytes())
            data[data.index(payload) + 10] ^= 1
            source.write_bytes(data)
            with self.assertRaises(zipfile.BadZipFile):
                _materialize(source, root)
            self.assertFalse((root / "pool.payload").exists())
            self.assertFalse((root / "pool.payload.part").exists())

    def test_decrypt_unityfs_header_scheme(self):
        clear = b"UnityFS\0" + bytes(range(8, 128))
        first_half = bytes.fromhex("1020304050607080")
        mask = bytearray(first_half + first_half)
        mask[8] ^= 0x02
        encrypted = bytes(
            value ^ mask[index % len(mask)] for index, value in enumerate(clear)
        )
        self.assertEqual(decrypt_unityfs(encrypted), clear)


class ExtractorTests(unittest.TestCase):
    def test_definition_motion_is_extracted_without_matching_fade_root(self):
        extractor = Extractor.__new__(Extractor)
        asset = SimpleNamespace(source=Path("bundle"), path_id=12)
        extractor.catalog = SimpleNamespace(container_for_path=lambda path: "guid")
        extractor.asset_map = SimpleNamespace(contained=lambda *_args: [asset])
        extractor.path_index = SimpleNamespace(motion_bundles=lambda _root: [])
        extractor.unity = SimpleNamespace(text_bytes=lambda *_args: b'{"Version":3}')
        extractor._prefer = lambda candidates: candidates[0]
        refs = {"Motions": {"Idle": [{"File": "motions/Idle.motion3.json"}]}}
        with tempfile.TemporaryDirectory() as directory:
            stage = Path(directory)
            result = ModelResult(model="CHA_Test")
            changed = extractor._extract_referenced_motions(
                asset, "Assets/NewRoot", refs, refs, stage, result
            )
            self.assertFalse(changed)
            self.assertEqual((stage / "motions/Idle.motion3.json").read_bytes(), b'{"Version":3}')
            self.assertEqual(result.motions, 1)

    def test_reference_validation_detects_missing_case_and_empty_files(self):
        with tempfile.TemporaryDirectory() as directory:
            stage = Path(directory)
            (stage / "Model.moc3").write_bytes(b"MOC3")
            (stage / "Empty.png").write_bytes(b"")
            refs = {
                "Moc": "model.moc3", "Textures": ["Empty.png"],
                "Motions": {"Idle": [{"File": "motions/Missing.motion3.json"}]},
            }
            result = ModelResult(model="CHA_Test")
            Extractor._validate_references(stage, refs, result)
            self.assertEqual(result.checked_references, 3)
            self.assertEqual(len(result.invalid_references), 3)
            self.assertFalse(ExtractionReport([result]).to_dict()["complete"])
            self.assertTrue(any("case mismatch" in error for error in result.errors))

    def test_missing_motion_prevents_atomic_install(self):
        extractor = Extractor.__new__(Extractor)
        refs = {"Moc": "CHA_Test.moc3", "DisplayInfo": "CHA_Test.cdi3.json",
                "Motions": {"Idle": [{"File": "missing.motion3.json"}]}}
        extractor.unity = SimpleNamespace(text_bytes=lambda *_args: json.dumps(
            {"FileReferences": refs}).encode())
        extractor.canonical_name = lambda _asset: "CHA_Test"
        extractor.model_root = lambda _asset: None
        extractor._extract_cdi = lambda _asset, _root, _ref, path, _result: path.write_bytes(b"{}")
        extractor._extract_moc = lambda _asset, _name, stage, _refs, _result: (
            stage / "CHA_Test.moc3").write_bytes(b"MOC3")
        extractor._extract_by_references = lambda *_args: None
        extractor._extract_referenced_motions = lambda *_args: False
        asset = SimpleNamespace(source=Path("bundle"), path_id=1)
        with tempfile.TemporaryDirectory() as directory:
            resources = Path(directory)
            final = resources / "CHA_Test"
            final.mkdir()
            (final / "original.txt").write_bytes(b"original")
            result = extractor._extract_one(resources, asset, False, True)
            self.assertFalse(result.complete)
            self.assertIsNone(result.output)
            self.assertEqual(result.invalid_references, ["Motion: missing.motion3.json"])
            self.assertEqual((final / "original.txt").read_bytes(), b"original")
            self.assertFalse((final / "CHA_Test.model3.json").exists())

    def test_animator_folder_alias_collapses_repeated_underscores(self):
        self.assertEqual(
            Extractor._folder_alias_key("CHA_ELID__01"),
            Extractor._folder_alias_key("CHA_ELID_01"),
        )

    def test_bare_expression_is_organized_under_expressions(self):
        self.assertEqual(
            Extractor._expression_output_path("EMO_Test.exp3.json"),
            "expressions/EMO_Test.exp3.json",
        )

    def test_definition_expression_directory_is_preserved(self):
        self.assertEqual(
            Extractor._expression_output_path("expresstions/EMO_Test.exp3.json"),
            "expresstions/EMO_Test.exp3.json",
        )

    def test_nested_unity_object_references_are_collected(self):
        tree = {"Renderer": [{"Texture": {"m_FileID": 3, "m_PathID": -17}}]}
        self.assertEqual(list(_pointers(tree)), [(3, -17)])

    def test_warnings_do_not_make_an_extraction_incomplete(self):
        result = ModelResult(model="CHA_Test", warnings=["upstream metadata was repaired"])
        self.assertTrue(result.complete)


class CliTests(unittest.TestCase):
    def test_run_can_reuse_existing_asset_map(self):
        args = parser().parse_args(["run", "--reuse-asset-map"])
        self.assertTrue(args.reuse_asset_map)


if __name__ == "__main__":
    unittest.main()
