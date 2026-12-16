"""Install the VFS extension into the local, parallel-map AssetStudio fork."""
import sys
from pathlib import Path
import shutil

root = Path(sys.argv[1])
core = root / "AssetStudio"
shutil.copyfile(Path(__file__).with_name("Gfl2Vfs.cs"), core / "Gfl2Vfs.cs")


def replace(path, before, after):
    data = path.read_bytes()
    if after.encode() in data:
        return
    if data.count(before.encode()) != 1:
        raise RuntimeError(f"Unexpected Studio revision in {path}: {before}")
    path.write_bytes(data.replace(before.encode(), after.encode()))


cli = root / "AssetStudio.CLI/Program.cs"
replace(cli, 'var files = o.Input.Attributes.HasFlag',
        'var files = Gfl2Vfs.Mount(o.Input.FullName) ?? (o.Input.Attributes.HasFlag')
replace(cli, 'new string[] { o.Input.FullName };', 'new string[] { o.Input.FullName });')
replace(cli, 'Console.WriteLine(e);', 'Console.WriteLine(e); Environment.ExitCode = 1;')
replace(core / 'FileReader.cs', 'this(path, File.Open(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))',
        'this(path, Gfl2Vfs.Open(path))')
replace(core / 'AssetsManager.cs', 'reader = reader.PreProcessing(Game);',
        'if (!Gfl2Vfs.Active) reader = reader.PreProcessing(Game);')
replace(core / 'AssetsHelper.cs', 'case ClassIDType.Font when ClassIDType.Font.CanExport():',
        """case ClassIDType.MonoBehaviour when Gfl2Vfs.Active && ClassIDType.MonoBehaviour.CanExport():
                                // CubismMoc serializes a length-prefixed byte array after m_Name.
                                var mono = new MonoBehaviour(objectReader);
                                var remaining = objectReader.byteStart + objectReader.byteSize - objectReader.Position;
                                if (remaining >= 12)
                                {
                                    int length = objectReader.ReadInt32();
                                    if (length >= 8 && length <= remaining - 4 && objectReader.ReadUInt32() == 0x33434f4d)
                                    {
                                        asset.Name = mono.m_Name + ".moc3";
                                        obj = mono;
                                        exportable = true;
                                    }
                                }
                                break;
                            case ClassIDType.Font when ClassIDType.Font.CanExport():""")
shutil.copyfile(Path(__file__).with_name("Gfl2Map.cs"), core / "Gfl2Map.cs")
replace(core / 'AssetsHelper.cs', 'public static class AssetsHelper', 'public static partial class AssetsHelper')
replace(core / 'AssetsHelper.cs', 'File.OpenWrite(outputFile)', 'File.Create(outputFile)')
helper = core / 'AssetsHelper.cs'
code = helper.read_bytes()
if b'var results = MapBundles(' not in code:
    start = code.index(b'var results = ProcessFiles(files, (manager, file) =>', code.index(b'public static async Task BuildBoth('))
    end = code.index(b';', start) + 1
    helper.write_bytes(code[:start] + b'var results = MapBundles(files, typeFilters, nameFilters, containerFilters);' + code[end:])
