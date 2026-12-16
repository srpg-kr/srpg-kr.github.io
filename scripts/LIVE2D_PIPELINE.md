# GFL2 Live2D extraction pipeline

This replaces the manual downloader, VFS extraction, model organization,
expression search, motion extraction, case repair, and texture-identification
sequence with one fail-safe command.

## Setup

1. Install the only Python dependency:

   ```powershell
   python -m pip install -r scripts/requirements-live2d.txt
   ```

2. Copy `scripts/live2d_pipeline.example.toml` to
   `scripts/live2d_pipeline.local.toml` and adjust paths. The local file is
   gitignored. A working local configuration has already been created for the
   paths on this machine. With `raw_vfs = true`, the pipeline selects the
   active catalog, bundle store and asset map from `raw/current.json`.
   The static paths and baseline import are for legacy mode.

3. Build the VFS-enabled CLI from the local parallel-map Studio fork.
   Keep the original binaries in their existing folder.

   ```powershell
   $studio = 'C:/Assets/GFL2/Studio-main'
   python scripts/assetstudio_vfs/install.py $studio
   dotnet build "$studio/AssetStudio.CLI" -c Release -f net8.0-windows -o "$studio/vfs-cli"
   ```

## Normal update

Run `update_live2d.bat` or `python scripts/live2d_pipeline.py run`. To synchronize
the raw store and build maps without installing any models, use
`python scripts/live2d_pipeline.py sync-map`. Only one writer should update the
store at a time.

The active files live directly in `vfs/raw`. The version is recorded in
`raw/current.json`. `Version.txt` identifies each file by size and MD5. A normal
run reuses previously verified files when their size, digest and last-write
time still match. Use `sync-map` to recheck all bytes. Missing or changed files
are verified in `raw/.pending` before replacement. Interrupted downloads resume
on the next run. A failed map build restores the previous files, and the next
sync recovers an interrupted transaction. A successful update retires only
obsolete manifest bundles and catalog files. Pre-migration downloads are left
alone and can seed missing files. Run only one update at a time, and wait for
sync to finish before starting a Books or viewer asset export.

The `virtual` directory holds two small indexes. Each logical name resolves
to a backing file, offset and length. Both readers decrypt only the requested
portion of the first 32 KiB. A map source such as `virtual/<id>.bundle` must be
opened through the VFS reader. For CLI exports pass the virtual directory as
input. An optional `GFL2_BUNDLE_LIST` file selects logical names, one per line.

The first build scans all logical bundles. Later builds reuse per-bundle CAB
and asset records from `raw/bundle-index.jsonl` when the logical content hash
matches, including after pool repacking. The CLI merges results in current VFS
order. The `build-map` command rebuilds the active maps using this cache.
The published snapshot and the last fully extracted Live2D version are
independent. If extraction fails, the new map is still available for probes,
Books and retrying isolated models. Only a complete extraction updates
`live2d-runs/last-success-hashes.tsv`, the logical hash baseline for the next run.
Without a baseline, the first extraction checks every logical bundle.

## CustomLive2d models

When the only unresolved model3 reference is a Moc, the extractor checks
reverse CAB dependencies of the catalog texture. It requires an exact prefab
root name, texture bundle and PathID match. The current reader supports
single-atlas prefabs with baked mesh, expression, eye, lip and motion tracks.
A successful custom export contains `<name>.custom.json` and `texture.png`.
Its report lists `renderer` as `custom`. Unresolved models still fail validation.
The viewer uses WebGL2 for these entries and Cubism for standard models.
Refresh both `ModelDir_GFL2` and `customModels` from the asset repository's
`generate_model_lists.py` when adding entries.

## Useful focused commands

Resolve original paths without writing assets:

```powershell
python scripts/live2d_pipeline.py probe --models CHA_Groza_R_01
```

Extract one model from the existing map and catalog to a test directory:

```powershell
python scripts/live2d_pipeline.py extract `
  --models CHA_Groza_R_01 `
  --output C:/Assets/live2d-test
```

## How resolution works

The beta Mono assembly's
`ResourceManager.AddressableResourceLoader.GetMappedAssetPath` hashes the full
asset path as MD5 over UTF-16LE and formats it as uppercase hyphenated bytes.
For example:

```text
Assets/ArtsResource/2DRes/0ob/L2d/CHA_Groza_R_01/cha_groza_r_01.model3.json
  -> F7-F3-7D-29-8C-4F-CA-CB-98-E3-40-2D-75-1F-0B-C1
```

Cubism `.fade` MonoBehaviours retain their unhashed `MotionName`, which exposes
the model's original root and exact path casing. The pipeline validates the
model root against the Addressables catalog, then hashes every expression and
texture path from `model3.json`. The catalog maps each hash to the container
GUID emitted by AssetStudio. This selects the correct asset even when many
TextAssets are named `EMO_*_Idle_01.exp3` or many textures are named
`texture_00`.

Some models ship without motions, so there is no `MotionName` from which to
recover a root. For these, the extractor follows the model bundle's
`CubismExpressionObjects` references to the expression bundle and the matching
Animator prefab's object references to its Texture2D. These links are checked
against the current catalog; output paths still come directly from the model3
definition, including its original spelling and case. A missing or ambiguous
link remains an extraction error.

AssetStudio is deliberately run in `Both` mode. This builds a CAB dependency
map before the asset map, so externally referenced Texture2D objects receive
their correct container GUID. Motions are also selected by hashing their full
`MotionName`; the few non-addressable NPC motions are paired only with the
unique TextAsset in the same bundle as that metadata. Output names come from
the model's own Moc reference, so the old backend case-fix pass is unnecessary.

Every motion referenced by model3 is also resolved from its definition path.
This covers relocated models whose `.fade` metadata retains an older root.
Repeated `motions/motions` segments are normalized for the exported model.
References absent from both the current catalog and the model's motion
metadata are removed with a warning, rather than leaving a broken request.

## Safety and reports

- Only verified CDN files enter the raw store. The VFS definition ZIP is
  read in memory. Bundle bounds are checked before indexing.
- Each model is assembled in a temporary directory and installed atomically
  only after validation.
- Before installation, all model3 file references (including motions, sounds,
  Physics, Pose, and UserData) must exist, be nonempty, and match exact path
  casing. A failed check marks the model incomplete and prevents a normal
  run from installing it or advancing the update state. Reports include
  `checked_references`, `invalid_references`, and the exact validation errors.
- When an existing model is affected, its staged copy retains referenced files
  whose bundles were unchanged and therefore absent from the incremental CDN
  download. Newly available model, expression, motion, and texture files
  overwrite those retained copies.
- Same-named expressions are never selected by filename alone.
- `extraction-report.json` records roots, extracted counts, reused-file counts,
  warnings for repaired upstream metadata, and exact unresolved paths.
- `--allow-incomplete` is available for investigation, but normal updates
  should leave it off.

If neither motion metadata nor object references resolve a required asset,
the report marks it unresolved rather than guessing. A recovered root can be
added under `[model_roots]` in the local TOML; it is accepted only when its
hash validates against the current catalog.

## GFL2 model picker

With the current Live2D model list and published Book index in place, generate
`src/live2d/gfl2-model-catalog.json` from the saved table archive, Korean
language patch, catalog, asset map and Book caches:

```powershell
$vfs = 'C:/Assets/GFL2/GF2Decrypter-main/vfs'
$books = "$vfs/book-runs"
$version = (Get-Content "$vfs/raw/current.json" -Raw | ConvertFrom-Json).version
$raw = "$vfs/raw"
python scripts/generate_gfl2_model_catalog.py `
  --tables "$books/1232522-30501/bk_stc_pb.zip" `
  --translation-tables "$books/1214807-29758/bk_stc_pb.zip" `
  --translation "$books/1214807-29758/LangPackageTableCnData.bytes" `
  --book-cache "$books/1158365-27315" `
  --legacy-dumps "$books/_legacy-book-dumps/dumps" `
  --asset-map "$raw/assets_map.json" `
  --catalog "$raw/catalog_main_$version.bin.dumped.json"
```

Use the archive and catalog for the release being indexed. If the Korean
patch targets an earlier build, pass its matching table archive via
`--translation-tables` and keep `--tables` on the current build. For example,
30501 can use the 29758 patch with its 29758 archive. Language IDs move
between builds, so this mode reuses only unambiguous Chinese-to-Korean
name matches. Keep a versioned copy of the patch before refreshing the cache.

The generator
uses the same language-table parser as the Books pipeline. Its links record
the first observed main chapter or the first observed episode within each
event, in Books with a published viewer entry. The output records the number
of original Books read from current and cached sources. In
`gfl2_character_overrides.json`, `assetAliases` joins verified asset spellings,
`named` links story role aliases to the Korean patch, and `shared` groups
generic model families. `enemyNames` joins reviewed Live2D stems to an exact
Chinese name in the current `EnemyData`/`EnemyParentData` and resolves its
display name through the Korean patch.
Models without a match remain searchable by asset ID under Unclassified.

Some shipped definitions contain stale metadata. Folder spellings are matched
against Animator names (including repeated-underscore variants), expression
references absent from the authoritative catalog are removed from the emitted
model3 file, and a missing Moc can be inherited only when exactly one sibling
Moc has byte-identical CDI metadata and a near-identical texture alpha layout.
Each such repair is recorded as a warning.
