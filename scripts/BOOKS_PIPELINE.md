# GFL2 Books automation

Run `update_books.bat` from the repository root. It performs an incremental
story-viewer update:

1. Reads the current CN Bilibili-channel zone information.
2. Downloads and caches `data/{StcVersion}/bk_stc_pb.zip`.
3. Downloads the current Korean `LangPackageTableCnData.bytes` patch.
4. Reads `AvgPlotData` and `Avg3DPlotData` to obtain exact Book resource names.
5. Uses the existing AssetStudio asset map for current JSON `TextAsset` Books.
6. Downloads and dumps the matching Addressables catalog. For resources absent
   from the main map, it resolves the catalog container through
   `AdvBookAssetPathMappingSO`, then uses a separately cached typed Dump export
   of the hidden VFS bundles below 512 KiB. This covers legacy Books such as
   M16-M23 without rebuilding the 39 GiB full asset map.
7. Extracts and parses both the legacy typed `importGridList` MonoBehaviour
   dumps and the current `pages/commands` JSON format. The few transitional
   TextAssets serialized with .NET BinaryFormatter are decoded without object
   instantiation by the bundled `System.Formats.Nrbf` helper, then pass through
   the same 3D Book parser.
8. Resolves display metadata from the owning feature tables. Main/event
   chapters use `AvgData -> StoryData -> ChapterData`; dorm features use their
   `Lobby*`/activity tables instead of filename or numeric-ID guesses.
9. Updates `public/Books/Parsed/*.book.csv` and generates
   `public/Books/parsed_books.json`.

The build is intentionally incremental. Historical CSVs that are no longer in
the current VFS remain in `public/Books/Parsed`; current resources overwrite the
matching CSV only. On the first run, the old parsed directory configured by
`baseline_parsed_dir` is copied as the baseline.

The current asset map is required for modern TextAsset Books, but the Books
pipeline does not rebuild that 39 GiB map. Legacy MonoBehaviour Books have their
own focused typed-Dump cache. Its first build scans roughly 50,000 small hidden bundles;
later runs fingerprint and reuse the result until that bundle set changes.
Catalogs, tables, mapping dumps, translations, and extracted Books are likewise
cached by version or source fingerprint.

The old manual `<128 KiB` rule is deliberately not used. Hidden bundles are
considered up to `<512 KiB`; several M20-M23 chapter bundles are 133-193 KiB.
The decoded assemblies configured as `dummy_dlls` are required because
AssetStudio's JSON export omits `importGridList`, while its typed Dump export
retains the complete scenario sheet.

The catalog dumper and safe NRBF helper require the .NET 9 runtime/SDK already
used by the extraction toolchain. The NRBF helper builds automatically on first
use and is only invoked when a non-JSON TextAsset has a valid NRBF payload
header.

For machine-specific changes, copy `books_pipeline.example.toml` to
`books_pipeline.local.toml`; the local file is ignored by Git.
