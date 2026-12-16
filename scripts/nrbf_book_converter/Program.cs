using System.Collections;
using System.Formats.Nrbf;
using System.Text.Json;

if (args.Length != 2)
{
    Console.Error.WriteLine("Usage: nrbf_book_converter <input> <output.json>");
    return 2;
}

using FileStream input = File.OpenRead(args[0]);
if (NrbfDecoder.Decode(input) is not ClassRecord scenario)
{
    throw new InvalidDataException("NRBF root is not a class record.");
}

var pages = new List<object>();
foreach (ClassRecord page in ReadList(scenario, "pages"))
{
    var commands = new List<object>();
    foreach (ClassRecord command in ReadList(page, "commands"))
    {
        string typeName = command.TypeName.FullName;
        if (!typeName.Contains("AVG3DCommand_Text", StringComparison.Ordinal))
        {
            continue;
        }
        commands.Add(new Dictionary<string, object?>
        {
            ["$type"] = typeName,
            ["avgContentId"] = Raw(command, "avgContentId"),
            ["speakerNameId"] = Raw(command, "speakerNameId"),
            ["speakerName"] = Raw(command, "speakerName"),
            ["text"] = Raw(command, "text"),
        });
    }
    pages.Add(new Dictionary<string, object?> { ["commands"] = commands });
}

var result = new Dictionary<string, object?>
{
    ["Name"] = Raw(scenario, "id"),
    ["pages"] = pages,
};
await File.WriteAllTextAsync(
    args[1],
    JsonSerializer.Serialize(result, new JsonSerializerOptions { WriteIndented = true }) + "\n"
);
return 0;

static IEnumerable<ClassRecord> ReadList(ClassRecord owner, string memberName)
{
    if (Raw(owner, memberName) is not ClassRecord list)
    {
        yield break;
    }
    int size = Convert.ToInt32(Raw(list, "_size") ?? 0);
    object? items = Raw(list, "_items");
    int index = 0;
    foreach (object? value in ReadArray(items))
    {
        if (index++ >= size)
        {
            yield break;
        }
        if (value is ClassRecord record)
        {
            yield return record;
        }
    }
}

static IEnumerable<object?> ReadArray(object? value)
{
    if (value is not ArrayRecord record)
    {
        yield break;
    }
    var method = record.GetType().GetMethod("GetArray", [typeof(bool)]);
    if (method?.Invoke(record, [true]) is not Array array)
    {
        yield break;
    }
    foreach (object? item in array)
    {
        yield return item;
    }
}

static object? Raw(ClassRecord record, string memberName)
{
    return record.HasMember(memberName) ? record.GetRawValue(memberName) : null;
}
