using System;
using System.IO;
using System.Linq;
using System.Collections.Generic;
using Newtonsoft.Json;
using CabList = System.Collections.Generic.List<System.Collections.Generic.KeyValuePair<string, AssetStudio.AssetsHelper.Entry>>;

namespace AssetStudio
{
    public static partial class AssetsHelper
    {
        private sealed record CachedBundle(string Name, string Digest, CabList Cabs, List<AssetEntry> Assets);

        // Re-merge in current VFS order so deleted files and old collision winners disappear.
        private static (CabList Cabs, List<AssetEntry> Assets)[] MapBundles(string[] files,
            ClassIDType[] types, System.Text.RegularExpressions.Regex[] names,
            System.Text.RegularExpressions.Regex[] containers)
        {
            (CabList Cabs, List<AssetEntry> Assets) Scan(AssetsManager manager, string file) =>
                (CollectCABEntries(manager, file), BuildAssetMap(manager, file, types, names, containers));

            string cache = Environment.GetEnvironmentVariable("GFL2_MAP_CACHE");
            if (!Gfl2Vfs.Active || string.IsNullOrEmpty(cache))
                return ProcessFiles(files, Scan);

            var hashes = File.ReadLines(Path.Combine(BaseFolder, "hashes.tsv"))
                .Select(row => row.Split('\t')).ToDictionary(x => x[0], x => x[1]);
            var known = new Dictionary<string, CachedBundle>();
            string schema = typeof(AssetsHelper).Module.ModuleVersionId.ToString() + ":" + string.Join(",", types);
            if (File.Exists(cache))
            {
                using var reader = File.OpenText(cache);
                if (reader.ReadLine() == schema)
                {
                    while (reader.ReadLine() is string line)
                    {
                        var item = JsonConvert.DeserializeObject<CachedBundle>(line);
                        if (item.Cabs != null && hashes.TryGetValue(item.Name, out string digest) && digest == item.Digest)
                            known.Add(item.Name, item);
                    }
                }
            }
            var todo = files.Where(f => !known.ContainsKey(Path.GetFileName(f))).ToArray();
            Logger.Info($"VFS: reusing {files.Length - todo.Length}, scanning {todo.Length} bundles");
            if (todo.Length > 0)
            {
                var scanned = ProcessFiles(todo, Scan) ?? throw new OperationCanceledException();
                for (int i = 0; i < todo.Length; i++)
                {
                    string name = Path.GetFileName(todo[i]);
                    known[name] = new CachedBundle(name, hashes[name], scanned[i].Cabs, scanned[i].Assets);
                }
            }
            var results = new (CabList, List<AssetEntry>)[files.Length];
            using (var writer = File.CreateText(cache + ".tmp"))
            {
                writer.WriteLine(schema);
                for (int i = 0; i < files.Length; i++)
                {
                    var item = known[Path.GetFileName(files[i])];
                    if (item.Assets != null)
                        foreach (var asset in item.Assets) asset.Source = files[i];
                    results[i] = (item.Cabs, item.Assets);
                    writer.WriteLine(JsonConvert.SerializeObject(item));
                }
            }
            File.Move(cache + ".tmp", cache, true);
            return results;
        }
    }
}
