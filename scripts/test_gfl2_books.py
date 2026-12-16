from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from gfl2_books.legacy import parse_book_dump, parse_path_mapping_dump
from gfl2_books.pipeline import (
    Plot,
    _build_manifest,
    _group_for_plot,
    _parse_2d_book,
    _parse_3d_book,
)


class BookParserTests(unittest.TestCase):
    def test_assetstudio_dump_is_converted_to_import_grid(self) -> None:
        dump = '''MonoBehaviour Base
\tstring m_Name = "M16001.book"
\tAdvImportScenarioSheet importGridList
\t\tint rowIndex = 0
\t\tvector strings
\t\t\tstring data = "Command"
\t\tint rowIndex = 1
\t\tvector strings
\t\t\tstring data = "Text"
\t\t\tstring data = ""
\t\t\tstring data = "escaped \\"quote\\""
'''
        with TemporaryDirectory() as directory:
            path = Path(directory) / "M16001.book.txt"
            path.write_text(dump, encoding="utf-8")
            book = parse_book_dump(path)
        self.assertEqual(book["Name"], "M16001.book")
        self.assertEqual(
            book["importGridList"][0]["rows"][1]["strings"],
            ["Text", "", 'escaped "quote"'],
        )

    def test_path_mapping_dump_reconstructs_addressable_asset_path(self) -> None:
        dump = '''vector Path
\tArray Array
\tint size = 1
\t\t[0]
\t\tstring data = "NewAVG_MainStory/Chapter16"
SerializableDictionary m_PlotId2PathIndexDict
\tvector keys
\t\tArray Array
\t\tint size = 1
\t\t\t[0]
\t\t\tstring data = "M16001"
\tvector values
\t\tArray Array
\t\tint size = 1
\t\t\t[0]
\t\t\tstring data = "0"
'''
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mapping.txt"
            path.write_text(dump, encoding="utf-8")
            mapping = parse_path_mapping_dump(path)
        self.assertEqual(
            mapping["m16001"],
            "Assets/Utage/BuildResources/NewAVG_MainStory/Chapter16/"
            "M16001.book.asset",
        )

    def test_current_book_uses_translated_content_and_speaker(self) -> None:
        book = {
            "pages": [
                {
                    "commands": [
                        {
                            "$type": "AVG3D.Common.AVG3DCommand_Text, Assembly-CSharp",
                            "avgContentId": 100,
                            "speakerNameId": 10,
                            "speakerName": "fallback speaker",
                            "text": "fallback text",
                        }
                    ]
                }
            ]
        }
        content = {10: ("화자", ""), 100: ("대사", "")}
        self.assertEqual(_parse_3d_book(book, content), [("화자", "대사")])

    def test_old_book_grid_is_still_supported(self) -> None:
        book = {
            "importGridList": [
                {
                    "rows": [
                        {"rowIndex": 0, "strings": ["Command"]},
                        {"rowIndex": 1, "strings": ["ChangeMessageWindow", "AVGNarrator"]},
                        {
                            "rowIndex": 2,
                            "strings": ["Text", "", "", "", "", "", "", "", "", "", "200"],
                        },
                    ]
                }
            ]
        }
        self.assertEqual(_parse_2d_book(book, {200: ("본문", "")}), [("나레이션", "본문")])

    def test_plot_grouping_handles_both_generations(self) -> None:
        old = Plot("A02024", [], 1, "2d", 21)
        current = Plot("G07599", [], 1, "3d", 3)
        affection = Plot("T06403", [], 1, "2d", 97)
        self.assertEqual(_group_for_plot(old), ("A02", 24, 3))
        self.assertEqual(_group_for_plot(current), ("G075", 99, 2))
        self.assertEqual(_group_for_plot(affection), ("T064", 3, 2))

    def test_manifest_preserves_table_derived_category(self) -> None:
        with TemporaryDirectory() as directory:
            parsed = Path(directory)
            (parsed / "M00101.book.csv").touch()
            plots = {
                "m00101": Plot(
                    "M00101",
                    [],
                    9990117,
                    "3d",
                    2,
                    category="라운지 스토리",
                )
            }
            manifest = _build_manifest(parsed, plots, None)
        self.assertEqual(manifest[0]["category"], "라운지 스토리")

    def test_teatime_and_cooking_prefixes_get_distinct_categories(self) -> None:
        with TemporaryDirectory() as directory:
            parsed = Path(directory)
            (parsed / "C07501.book.csv").touch()
            (parsed / "K07501.book.csv").touch()
            plots = {
                "c07501": Plot("C07501", [], 1, "3d", 2, category="티타임"),
                "k07501": Plot("K07501", [], 2, "3d", 2, category="요리"),
            }
            manifest = _build_manifest(parsed, plots, None)
        categories = {entry["file"]: entry["category"] for entry in manifest}
        self.assertEqual(categories, {"C075": "티타임", "K075": "요리"})

    def test_current_grouping_wins_over_stale_override(self) -> None:
        with TemporaryDirectory() as directory:
            parsed = Path(directory)
            (parsed / "M01001.book.csv").touch()
            override = parsed / "override.json"
            override.write_text(
                '[{"shortName":"제 1장","fullName":"오래된 잘못된 제목",'
                '"file":"M01","numMin":1,"numMax":1,"numDigits":3}]',
                encoding="utf-8",
            )
            plots = {
                "m01001": Plot(
                    "M01001",
                    [],
                    3140101,
                    "3d",
                    2,
                    full_name="라운지 이벤트",
                    category="라운지 스토리",
                )
            }
            manifest = _build_manifest(parsed, plots, override)
        self.assertEqual(manifest[0]["file"], "M010")
        self.assertEqual(manifest[0]["numDigits"], 2)
        self.assertEqual(manifest[0]["category"], "라운지 스토리")

    def test_manifest_does_not_merge_different_story_titles(self) -> None:
        with TemporaryDirectory() as directory:
            parsed = Path(directory)
            (parsed / "M00101.book.csv").touch()
            (parsed / "M00102.book.csv").touch()
            plots = {
                "m00101": Plot(
                    "M00101", [], 1, "3d", 2,
                    short_name="첫 이야기", full_name="첫 이야기",
                ),
                "m00102": Plot(
                    "M00102", [], 2, "3d", 2,
                    short_name="둘째 이야기", full_name="둘째 이야기",
                ),
            }
            manifest = _build_manifest(parsed, plots, None)
        self.assertEqual(len(manifest), 2)
        self.assertEqual(
            [entry["fullName"] for entry in manifest],
            ["첫 이야기", "둘째 이야기"],
        )

    def test_main_story_group_uses_first_books_chapter_title(self) -> None:
        with TemporaryDirectory() as directory:
            parsed = Path(directory)
            for code in ("M24001", "M24017", "M24018"):
                (parsed / f"{code}.book.csv").touch()
            plots = {
                "m24001": Plot(
                    "M24001", [], 1, "2d", 1,
                    short_name="제 24장", full_name="일리온 포위전·하편",
                    chapter_title="일리온 포위전·하편",
                ),
                "m24017": Plot(
                    "M24017", [], 2, "2d", 1,
                    short_name="제 24장", full_name="일리온 포위전·중편",
                    chapter_title="일리온 포위전·중편",
                ),
                "m24018": Plot(
                    "M24018", [], 2, "2d", 1,
                    short_name="제 24장", full_name="일리온 포위전·중편",
                    chapter_title="일리온 포위전·중편",
                ),
            }
            manifest = _build_manifest(parsed, plots, None)
        self.assertEqual(len(manifest), 2)
        self.assertEqual(
            [(entry["numMin"], entry["numMax"]) for entry in manifest],
            [(1, 1), (17, 18)],
        )
        self.assertTrue(
            all(entry["fullName"] == "일리온 포위전·하편" for entry in manifest)
        )

    def test_table_main_story_title_wins_over_preserved_override(self) -> None:
        with TemporaryDirectory() as directory:
            parsed = Path(directory)
            for code in ("M01001", "M01002"):
                (parsed / f"{code}.book.csv").touch()
            override = parsed / "override.json"
            override.write_text(
                '[{"shortName":"제 1장","fullName":"쌍추연역",'
                '"file":"M01","numMin":1,"numMax":1,"numDigits":3}]',
                encoding="utf-8",
            )
            plots = {
                "m01001": Plot(
                    "M01001", [], 1, "2d", 1,
                    short_name="제 1장", full_name="쌍추연역",
                    chapter_title="쌍추연역",
                ),
                "m01002": Plot(
                    "M01002", [], 2, "2d", 1,
                    short_name="제 1장", full_name="다른 스테이지 이름",
                    chapter_title="쌍추연역",
                ),
            }
            manifest = _build_manifest(parsed, plots, override)
        self.assertTrue(
            all(entry["fullName"] == "쌍추연역" for entry in manifest)
        )

    def test_event_list_names_use_titles_but_explicit_non_events_do_not(self) -> None:
        with TemporaryDirectory() as directory:
            parsed = Path(directory)
            for code in ("A02001", "A21001", "FE00101", "A00101"):
                (parsed / f"{code}.book.csv").touch()
            override = parsed / "override.json"
            override.write_text(
                '[{"shortName":"마키아토","fullName":"랩소디 콰르텟",'
                '"file":"A02","numMin":1,"numMax":1,"numDigits":3}]',
                encoding="utf-8",
            )
            plots = {
                "a02001": Plot("A02001", [], 1, "2d", 21),
                "a21001": Plot(
                    "A21001", [], 2, "2d", 21,
                    short_name="A21", full_name="두근두근 놀이공원",
                ),
                "fe00101": Plot(
                    "FE00101", [], 3, "3d", 2,
                    short_name="클루카이 - 1", full_name="미미르의 재연",
                ),
                "a00101": Plot(
                    "A00101", [], 4, "3d", 2,
                    short_name="그로자", full_name="ASMR", category="ASMR",
                ),
            }
            manifest = _build_manifest(parsed, plots, override)
        entries = {entry["file"]: entry for entry in manifest}
        self.assertEqual(entries["A02"]["shortName"], "랩소디 콰르텟")
        self.assertEqual(entries["A21"]["shortName"], "두근두근 놀이공원")
        self.assertEqual(entries["FE001"]["shortName"], "미미르의 재연")
        self.assertEqual(entries["A001"]["shortName"], "그로자")


if __name__ == "__main__":
    unittest.main()
