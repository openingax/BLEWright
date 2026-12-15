using System;
using System.Diagnostics;
using System.IO;

namespace BLEWright.Desktop
{
    public sealed class AndroidHelperSupervisor : IDisposable
    {
        private readonly string _runtimeExePath;
        private readonly string _statusFilePath;
        private Process? _helperProcess;
        private DateTime _retryAfterUtc = DateTime.MinValue;
        private bool _disposed;

        public AndroidHelperSupervisor(string? installRoot = null)
        {
            string root = string.IsNullOrWhiteSpace(installRoot)
                ? WorkstationContract.ResolveInstallRoot()
                : installRoot!;

            _runtimeExePath = Path.Combine(root, "runtime", "BLEWrightRuntime.exe");
            string localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            _statusFilePath = Path.Combine(localAppData, "BLEWright", "android", "status.json");
        }

        public string MaintainAndReadStatus(bool quitting)
        {
            if (quitting || _disposed)
            {
                return "安卓模拟器：正在退出…";
            }

            bool isRunning = false;
            if (_helperProcess != null)
            {
                try
                {
                    isRunning = !_helperProcess.HasExited;
                }
                catch
                {
                    isRunning = false;
                }
            }

            if (!isRunning && DateTime.UtcNow >= _retryAfterUtc)
            {
                _retryAfterUtc = DateTime.UtcNow.AddSeconds(15);
                DisposeProcessHandle();

                if (File.Exists(_runtimeExePath))
                {
                    try
                    {
                        var psi = new ProcessStartInfo
                        {
                            FileName = _runtimeExePath,
                            Arguments = $"--android-auto --parent-pid {Environment.ProcessId}",
                            UseShellExecute = false,
                            CreateNoWindow = true,
                            WindowStyle = ProcessWindowStyle.Hidden,
                            RedirectStandardInput = false,
                            RedirectStandardOutput = false,
                            RedirectStandardError = false
                        };
                        _helperProcess = Process.Start(psi);
                    }
                    catch
                    {
                        return "安卓自动连接不可用，请重新安装工作站";
                    }
                }
            }

            try
            {
                if (File.Exists(_statusFilePath))
                {
                    string json = File.ReadAllText(_statusFilePath);
                    double nowEpoch = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0;
                    return WorkstationViewModel.FormatAndroidStatus(json, nowEpoch);
                }
            }
            catch
            {
            }

            return "安卓模拟器：正在准备自动连接";
        }

        public void StopAndWait(int timeoutMs = 5000)
        {
            Process? proc = _helperProcess;
            _helperProcess = null;
            if (proc == null)
            {
                return;
            }

            try
            {
                if (!proc.HasExited)
                {
                    proc.Kill(entireProcessTree: true);
                    proc.WaitForExit(timeoutMs);
                }
            }
            catch
            {
            }
            finally
            {
                try { proc.Dispose(); } catch { }
            }
        }

        private void DisposeProcessHandle()
        {
            if (_helperProcess != null)
            {
                try { _helperProcess.Dispose(); } catch { }
                _helperProcess = null;
            }
        }

        public void Dispose()
        {
            if (_disposed) return;
            _disposed = true;
            StopAndWait(3000);
        }
    }
}
