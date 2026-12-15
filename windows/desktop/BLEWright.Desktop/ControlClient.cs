using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace BLEWright.Desktop
{
    public sealed class ControlServiceNotRunningException : IOException
    {
        public ControlServiceNotRunningException(string message, Exception? inner = null)
            : base(message, inner)
        {
        }
    }

    public sealed class ControlClient
    {
        public const string DefaultServiceName = "BLEWrightService";
        private const string PipePrefix = @"\\.\pipe\";
        private const int MaxResponseBytes = 200_000;
        private static readonly UTF8Encoding Utf8NoBom = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false);

        private readonly string _pipeFullPath;
        private readonly string _pipeShortName;
        private readonly bool _isCustomPipe;
        private readonly int _apiVersion;
        private readonly object _wakeLock = new object();
        private DateTime _nextWakeAllowedUtc = DateTime.MinValue;

        public ControlClient(WorkstationContract contract, string? pipeOverride = null)
        {
            _apiVersion = contract.ApiVersion;
            string? envOverride = Environment.GetEnvironmentVariable("BLEWRIGHT_CONTROL_PIPE");
            string chosen = !string.IsNullOrWhiteSpace(pipeOverride)
                ? pipeOverride!
                : (!string.IsNullOrWhiteSpace(envOverride) ? envOverride! : contract.Win32ControlPipe);

            _isCustomPipe = !string.Equals(chosen, contract.Win32ControlPipe, StringComparison.OrdinalIgnoreCase);
            _pipeFullPath = chosen;
            _pipeShortName = NormalizePipeName(chosen);
        }

        public string PipePath => _pipeFullPath;

        public static string NormalizePipeName(string rawPipePath)
        {
            if (string.IsNullOrWhiteSpace(rawPipePath))
            {
                throw new ArgumentException("管道名称不能为空", nameof(rawPipePath));
            }
            string trimmed = rawPipePath.Trim();
            if (trimmed.StartsWith(PipePrefix, StringComparison.OrdinalIgnoreCase))
            {
                return trimmed.Substring(PipePrefix.Length);
            }
            return trimmed;
        }

        public static byte[] EncodeRequestLine(IDictionary<string, object?> payload, int apiVersion = 1)
        {
            var merged = new Dictionary<string, object?>(payload, StringComparer.Ordinal)
            {
                ["apiVersion"] = apiVersion
            };
            byte[] jsonBytes = JsonSerializer.SerializeToUtf8Bytes(merged);
            byte[] line = new byte[jsonBytes.Length + 1];
            Buffer.BlockCopy(jsonBytes, 0, line, 0, jsonBytes.Length);
            line[jsonBytes.Length] = (byte)'\n';
            return line;
        }

        public JsonElement Request(
            IDictionary<string, object?> values,
            int timeoutSeconds = 3,
            bool allowWakeService = true)
        {
            byte[] requestBytes = EncodeRequestLine(values, _apiVersion);
            int connectTimeoutMs = Math.Max(400, Math.Min(timeoutSeconds * 1000, 1500));

            using var pipe = new NamedPipeClientStream(
                ".",
                _pipeShortName,
                PipeDirection.InOut,
                PipeOptions.Asynchronous);

            try
            {
                pipe.Connect(connectTimeoutMs);
            }
            catch (Exception firstError) when (firstError is TimeoutException || firstError is IOException)
            {
                if (allowWakeService && !_isCustomPipe && TryWakeServiceOnDemand())
                {
                    try
                    {
                        pipe.Connect(2500);
                    }
                    catch (Exception secondError) when (secondError is TimeoutException || secondError is IOException)
                    {
                        throw new ControlServiceNotRunningException("后台服务未连接，请确认已安装 BLEWright 工作站", secondError);
                    }
                }
                else
                {
                    throw new ControlServiceNotRunningException("后台服务未连接，请确认已安装 BLEWright 工作站", firstError);
                }
            }

            using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(Math.Max(1, timeoutSeconds)));
            try
            {
                pipe.WriteAsync(requestBytes, 0, requestBytes.Length, cts.Token).GetAwaiter().GetResult();
                pipe.FlushAsync(cts.Token).GetAwaiter().GetResult();

                byte[] responseBytes = ReadLineAsync(pipe, cts.Token).GetAwaiter().GetResult();
                if (responseBytes.Length == 0)
                {
                    throw new IOException("后台服务未返回有效响应");
                }

                using JsonDocument doc = JsonDocument.Parse(responseBytes);
                JsonElement root = doc.RootElement;
                bool ok = root.TryGetProperty("ok", out JsonElement okEl) && okEl.ValueKind == JsonValueKind.True;
                if (!ok)
                {
                    string err = root.TryGetProperty("error", out JsonElement errEl) && errEl.ValueKind == JsonValueKind.String
                        ? (errEl.GetString() ?? "操作失败")
                        : "操作失败";
                    throw new InvalidOperationException(err);
                }

                if (root.TryGetProperty("result", out JsonElement resultEl))
                {
                    return resultEl.Clone();
                }
                using JsonDocument emptyDoc = JsonDocument.Parse("{}");
                return emptyDoc.RootElement.Clone();
            }
            catch (OperationCanceledException)
            {
                throw new TimeoutException("后台服务响应超时");
            }
        }

        private static async Task<byte[]> ReadLineAsync(Stream stream, CancellationToken token)
        {
            using var ms = new MemoryStream();
            byte[] one = new byte[1];
            while (ms.Length < MaxResponseBytes)
            {
                int read = await stream.ReadAsync(one, 0, 1, token).ConfigureAwait(false);
                if (read <= 0)
                {
                    break;
                }
                if (one[0] == (byte)'\n')
                {
                    break;
                }
                ms.WriteByte(one[0]);
            }
            return ms.ToArray();
        }

        private bool TryWakeServiceOnDemand()
        {
            lock (_wakeLock)
            {
                if (DateTime.UtcNow < _nextWakeAllowedUtc)
                {
                    return false;
                }
                _nextWakeAllowedUtc = DateTime.UtcNow.AddSeconds(10);
            }

            IntPtr scm = IntPtr.Zero;
            IntPtr svc = IntPtr.Zero;
            try
            {
                scm = OpenSCManagerW(null, null, ScManagerConnect);
                if (scm == IntPtr.Zero)
                {
                    return false;
                }
                svc = OpenServiceW(scm, DefaultServiceName, ServiceQueryStatus | ServiceStart);
                if (svc == IntPtr.Zero)
                {
                    return false;
                }
                if (QueryServiceStatus(svc, out ServiceStatus status))
                {
                    if (status.dwCurrentState == ServiceRunning || status.dwCurrentState == ServiceStartPending)
                    {
                        return true;
                    }
                    if (status.dwCurrentState == ServiceStopped)
                    {
                        return StartServiceW(svc, 0, IntPtr.Zero);
                    }
                }
                return false;
            }
            catch
            {
                return false;
            }
            finally
            {
                if (svc != IntPtr.Zero)
                {
                    CloseServiceHandle(svc);
                }
                if (scm != IntPtr.Zero)
                {
                    CloseServiceHandle(scm);
                }
            }
        }

        private const uint ScManagerConnect = 0x0001;
        private const uint ServiceQueryStatus = 0x0004;
        private const uint ServiceStart = 0x0010;
        private const uint ServiceStopped = 0x00000001;
        private const uint ServiceStartPending = 0x00000002;
        private const uint ServiceRunning = 0x00000004;

        [StructLayout(LayoutKind.Sequential)]
        private struct ServiceStatus
        {
            public uint dwServiceType;
            public uint dwCurrentState;
            public uint dwControlsAccepted;
            public uint dwWin32ExitCode;
            public uint dwServiceSpecificExitCode;
            public uint dwCheckPoint;
            public uint dwWaitHint;
        }

        [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern IntPtr OpenSCManagerW(string? machineName, string? databaseName, uint desiredAccess);

        [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern IntPtr OpenServiceW(IntPtr hSCManager, string lpServiceName, uint dwDesiredAccess);

        [DllImport("advapi32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool StartServiceW(IntPtr hService, uint dwNumServiceArgs, IntPtr lpServiceArgVectors);

        [DllImport("advapi32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool QueryServiceStatus(IntPtr hService, out ServiceStatus lpServiceStatus);

        [DllImport("advapi32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool CloseServiceHandle(IntPtr hSCObject);
    }
}
