using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Microsoft.Win32.SafeHandles;

namespace AssetStudio
{
    // The CLI opens one read-only snapshot per invocation. Paths are logical bundle IDs.
    public static class Gfl2Vfs
    {
        private static readonly Dictionary<string, (string Pool, long Offset, long Length)> Entries =
            new(StringComparer.OrdinalIgnoreCase);
        private static readonly Dictionary<string, SafeFileHandle> Pools = new();
        public static bool Active => Entries.Count > 0;

        public static string[] Mount(string folder)
        {
            string index = Path.Combine(folder, "gfl2-vfs.tsv");
            if (!File.Exists(index)) return null;
            foreach (var row in File.ReadLines(index))
            {
                var fields = row.Split('\t');
                if (fields.Length != 4 || fields.Take(2).Any(s => !System.Text.RegularExpressions.Regex.IsMatch(s, @"^[0-9a-f]{32}\.bundle$")))
                    throw new InvalidDataException("Invalid VFS row: " + row);
                string pool = Path.GetFullPath(Path.Combine(folder, "..", fields[1]));
                Entries.Add(Path.Combine(folder, fields[0]), (pool, long.Parse(fields[2]), long.Parse(fields[3])));
            }
            string list = Environment.GetEnvironmentVariable("GFL2_BUNDLE_LIST");
            if (string.IsNullOrEmpty(list)) return Entries.Keys.ToArray();
            var files = File.ReadAllLines(list).Select(x => Path.Combine(folder, x)).ToArray();
            if (!files.All(Entries.ContainsKey)) throw new InvalidDataException("Unknown virtual bundle");
            return files;
        }

        public static Stream Open(string path)
        {
            if (!Entries.TryGetValue(path, out var entry))
                return File.Open(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite);
            bool shared = Path.GetFileName(path) != Path.GetFileName(entry.Pool);
            SafeFileHandle handle;
            if (shared)
            {
                lock (Pools)
                {
                    if (!Pools.TryGetValue(entry.Pool, out handle))
                        Pools.Add(entry.Pool, handle = File.OpenHandle(entry.Pool));
                }
            }
            else handle = File.OpenHandle(entry.Pool);
            try { return new BufferedStream(new Slice(handle, !shared, entry.Offset, entry.Length), 32768); }
            catch { if (!shared) handle.Dispose(); throw; }
        }

        private sealed class Slice : Stream
        {
            private readonly SafeFileHandle handle;
            private readonly bool owns;
            private readonly long start;
            private readonly byte[] mask = new byte[16];
            public override bool CanRead => true;
            public override bool CanSeek => true;
            public override bool CanWrite => false;
            public override long Length { get; }
            private long pos;
            public override long Position
            {
                get => pos;
                set => pos = value >= 0 ? value : throw new IOException("Negative seek");
            }
            internal Slice(SafeFileHandle handle, bool owns, long start, long length)
            {
                this.handle = handle;
                this.owns = owns;
                this.start = start;
                Length = length;
                if (start < 0 || length < 16 || length > RandomAccess.GetLength(handle) - start)
                    throw new InvalidDataException("Invalid GFL2 bundle bounds");
                Span<byte> header = stackalloc byte[8];
                if (RandomAccess.Read(handle, header, start) != 8) throw new EndOfStreamException();
                var magic = "UnityFS\0"u8;
                if (!header.SequenceEqual(magic))
                {
                    for (int i = 0; i < 8; i++) mask[i + 8] = mask[i] = (byte)(header[i] ^ magic[i]);
                    mask[8] ^= 2;
                }
            }
            public override int Read(byte[] buffer, int offset, int count) => Read(buffer.AsSpan(offset, count));
            public override int Read(Span<byte> buffer)
            {
                if (pos >= Length) return 0;
                int n = RandomAccess.Read(handle, buffer[..(int)Math.Min(buffer.Length, Length - pos)], start + pos);
                int end = (int)Math.Min(n, 0x8000L - Math.Min(pos, 0x8000L));
                for (int i = 0; i < end; i++) buffer[i] ^= mask[(pos + i) & 15];
                pos += n;
                return n;
            }
            public override long Seek(long offset, SeekOrigin origin)
            {
                Position = checked(offset + (origin switch
                {
                    SeekOrigin.Begin => 0L, SeekOrigin.Current => Position, SeekOrigin.End => Length,
                    _ => throw new ArgumentOutOfRangeException(nameof(origin))
                }));
                return Position;
            }
            protected override void Dispose(bool disposing)
            {
                if (disposing && owns) handle.Dispose();
                base.Dispose(disposing);
            }
            public override void Flush() { }
            public override void SetLength(long value) => throw new NotSupportedException();
            public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
        }
    }
}
