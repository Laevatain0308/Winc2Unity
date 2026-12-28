using System.Reflection;
using System.Runtime.Loader;
using System.Text;
using System.Text.Json;

// Cancel immediately after a successful header write, then send a second frame.
static class FrameProbe
{
    sealed class Interrupt(CancellationTokenSource cancel) : MemoryStream
    {
        public override ValueTask WriteAsync(ReadOnlyMemory<byte> buffer, CancellationToken token = default)
        {
            var write = base.WriteAsync(buffer, token);
            cancel.Cancel();
            return write;
        }
    }

    public static void Test(string path)
    {
        var context = new AssemblyLoadContext("frame", true);
        var method = context.LoadFromAssemblyPath(Path.GetFullPath(path))
            .GetType("ShaderLab.LanguageServer.Protocol.MessageFraming")!.GetMethod("WriteAsync")!;
        var send = method.CreateDelegate<Func<Stream, byte[], CancellationToken, Task>>();
        using var cts = new CancellationTokenSource();
        using var stream = new Interrupt(cts);
        bool canceled = false;
        try { send(stream, "{}"u8.ToArray(), cts.Token).GetAwaiter().GetResult(); }
        catch (OperationCanceledException) { canceled = true; }
        send(stream, "[]"u8.ToArray(), CancellationToken.None).GetAwaiter().GetResult();
        var wire = Encoding.ASCII.GetString(stream.ToArray());
        const string header = "Content-Length: 2\r\n\r\n";
        Console.WriteLine(JsonSerializer.Serialize(new { canceled, wire, complete = wire == header + "{}" + header + "[]" }));
        context.Unload();
    }
}
