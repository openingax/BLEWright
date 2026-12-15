using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;

namespace BLEWright.Desktop
{
    public sealed record DeviceOption(string Serial, string Path)
    {
        public string DisplayTitle => $"{Serial}  ·  {Path}";
    }

    public sealed class WorkstationViewModel
    {
        private readonly WorkstationContract _contract;
        private List<DeviceOption> _devices = new List<DeviceOption>();

        public WorkstationViewModel(WorkstationContract contract)
        {
            _contract = contract ?? throw new ArgumentNullException(nameof(contract));
            ModeTitles = _contract.Modes.Select(m => m.Label).ToList();
        }

        public WorkstationContract Contract => _contract;
        public IReadOnlyList<string> ModeTitles { get; }
        public IReadOnlyList<DeviceOption> Devices => _devices;

        public string RawState { get; private set; } = "waiting";
        public string StateTitle { get; private set; } = "正在连接后台服务…";
        public string SidebarStatus { get; private set; } = "正在连接";
        public bool IsReady { get; private set; }
        public string DetailText { get; private set; } = string.Empty;
        public string ErrorText { get; private set; } = string.Empty;
        public bool HasError => !string.IsNullOrEmpty(ErrorText);

        public string LogsText { get; private set; } = string.Empty;
        public bool IsLogPlaceholderVisible => string.IsNullOrEmpty(LogsText);

        public string MenuStatusTitle { get; private set; } = "正在连接…";
        public string MenuUsbTitle { get; private set; } = "USB：未知";
        public string MenuVersionTitle { get; private set; } = "RPC v1";

        public int SelectedDeviceIndex { get; set; } = -1;
        public int SelectedModeIndex { get; set; }
        public bool ModeInitialized { get; set; }
        public bool RequestPending { get; set; }
        public bool LastBusy { get; private set; }
        public bool IsConnectedToSupervisor { get; private set; }

        public bool CanStart { get; private set; }
        public bool CanStop { get; private set; }
        public bool CanMaintain { get; private set; }
        public bool CanApply { get; private set; }
        public bool CanSelectInputs { get; private set; }

        public string? SelectedDeviceSerial =>
            SelectedDeviceIndex >= 0 && SelectedDeviceIndex < _devices.Count
                ? _devices[SelectedDeviceIndex].Serial
                : null;

        public WorkstationModeSpec SelectedMode =>
            SelectedModeIndex >= 0 && SelectedModeIndex < _contract.Modes.Count
                ? _contract.Modes[SelectedModeIndex]
                : _contract.Modes[0];

        public void Render(JsonElement snapshot)
        {
            IsConnectedToSupervisor = true;
            string state = GetString(snapshot, "state") ?? "error";
            RawState = state;
            StateTitle = _contract.States.TryGetValue(state, out string? mapped) ? mapped : state;
            SidebarStatus = StateTitle;
            IsReady = string.Equals(state, "ready", StringComparison.Ordinal);

            JsonElement config = snapshot.TryGetProperty("config", out JsonElement cfg) && cfg.ValueKind == JsonValueKind.Object
                ? cfg
                : default;

            string boundSerial = config.ValueKind == JsonValueKind.Object ? (GetString(config, "serial") ?? string.Empty) : string.Empty;
            string backend = config.ValueKind == JsonValueKind.Object ? (GetString(config, "mode") ?? "esp32") : "esp32";
            string version = GetString(snapshot, "serverVersion") ?? "?";
            string firmware = GetString(snapshot, "firmware") ?? "尚未握手";
            string rpcAddress = GetString(snapshot, "rpcAddress") ?? string.Empty;

            string boundDisplay = string.IsNullOrEmpty(boundSerial) ? "请先选择开发板并应用设置" : boundSerial;
            DetailText = $"服务 {version}  ·  RPC v1  ·  {rpcAddress}\n固件：{firmware}  ·  当前模式：{backend}\n绑定 USB：{boundDisplay}";

            ErrorText = GetString(snapshot, "error") ?? string.Empty;

            var found = new List<DeviceOption>();
            if (snapshot.TryGetProperty("devices", out JsonElement devs) && devs.ValueKind == JsonValueKind.Array)
            {
                foreach (JsonElement item in devs.EnumerateArray())
                {
                    if (item.ValueKind == JsonValueKind.Object)
                    {
                        found.Add(new DeviceOption(
                            GetString(item, "serial") ?? string.Empty,
                            GetString(item, "path") ?? string.Empty));
                    }
                }
            }

            string preferredChoice = SelectedDeviceSerial ?? boundSerial;
            if (!DevicesEqual(_devices, found))
            {
                _devices = found;
                int matchedIndex = -1;
                if (!string.IsNullOrEmpty(preferredChoice))
                {
                    matchedIndex = _devices.FindIndex(d =>
                        string.Equals(d.Serial, preferredChoice, StringComparison.OrdinalIgnoreCase));
                }
                SelectedDeviceIndex = matchedIndex;
            }
            else if (SelectedDeviceIndex < 0 && !string.IsNullOrEmpty(preferredChoice))
            {
                SelectedDeviceIndex = _devices.FindIndex(d =>
                    string.Equals(d.Serial, preferredChoice, StringComparison.OrdinalIgnoreCase));
            }

            if (!ModeInitialized)
            {
                int modeIdx = _contract.Modes.FindIndex(m => string.Equals(m.Id, backend, StringComparison.Ordinal));
                SelectedModeIndex = modeIdx >= 0 ? modeIdx : 0;
                ModeInitialized = true;
            }

            bool snapshotBusy = GetBool(snapshot, "busy") ?? false;
            LastBusy = snapshotBusy;
            bool effectiveBusy = snapshotBusy || RequestPending;
            bool enabled = (config.ValueKind == JsonValueKind.Object ? GetBool(config, "enabled") : null)
                ?? !string.Equals(state, "stopped", StringComparison.Ordinal);

            CanMaintain = !effectiveBusy && BuildMaintenanceRequest("restart") != null;
            CanStart = !effectiveBusy && !enabled;
            CanStop = !effectiveBusy && enabled;
            CanApply = !effectiveBusy;
            CanSelectInputs = !effectiveBusy;

            bool usbConnected = !string.IsNullOrEmpty(boundSerial) &&
                _devices.Any(d => string.Equals(d.Serial, boundSerial, StringComparison.OrdinalIgnoreCase));

            MenuStatusTitle = StateTitle;
            MenuUsbTitle = "USB：" + (usbConnected ? "已连接" : "未连接");
            MenuVersionTitle = $"BLEWright {version} · RPC v1";

            if (snapshot.TryGetProperty("logs", out JsonElement logsEl) && logsEl.ValueKind == JsonValueKind.Array)
            {
                var lines = new List<string>();
                foreach (JsonElement line in logsEl.EnumerateArray())
                {
                    if (line.ValueKind == JsonValueKind.String && line.GetString() is string text)
                    {
                        lines.Add(text);
                    }
                }
                LogsText = string.Join("\n", lines);
            }
            else
            {
                LogsText = string.Empty;
            }
        }

        public void RenderDisconnected(string errorMessage)
        {
            IsConnectedToSupervisor = false;
            IsReady = false;
            LastBusy = false;
            StateTitle = "后台服务未连接";
            SidebarStatus = "后台服务未连接";
            ErrorText = errorMessage ?? "后台服务未连接";
            MenuStatusTitle = "后台服务未连接";
            MenuUsbTitle = "USB：状态不可用";
            CanStart = false;
            CanStop = false;
            CanMaintain = false;
            CanApply = false;
            CanSelectInputs = false;
        }

        public void SetRequestPending(bool pending)
        {
            RequestPending = pending;
            if (pending)
            {
                CanStart = false;
                CanStop = false;
                CanMaintain = false;
                CanApply = false;
                CanSelectInputs = false;
            }
        }

        public Dictionary<string, object?>? BuildMaintenanceRequest(string action)
        {
            string? serial = SelectedDeviceSerial;
            if (string.IsNullOrEmpty(serial))
            {
                return null;
            }
            return new Dictionary<string, object?>
            {
                ["action"] = action,
                ["serial"] = serial
            };
        }

        public Dictionary<string, object?>? BuildConfigureRequest(JsonElement? allowObject = null)
        {
            string? serial = SelectedDeviceSerial;
            if (string.IsNullOrEmpty(serial))
            {
                return null;
            }
            WorkstationModeSpec mode = SelectedMode;
            var request = new Dictionary<string, object?>
            {
                ["action"] = "configure",
                ["serial"] = serial,
                ["mode"] = mode.Id
            };
            if (mode.RequiresIdentity)
            {
                if (allowObject == null || allowObject.Value.ValueKind != JsonValueKind.Object)
                {
                    return null;
                }
                request["allow"] = allowObject.Value.Clone();
            }
            return request;
        }

        public static string FormatAndroidStatus(string? rawJson, double nowEpochSeconds)
        {
            const string fallback = "安卓模拟器：正在准备自动连接";
            if (string.IsNullOrWhiteSpace(rawJson))
            {
                return fallback;
            }
            try
            {
                using JsonDocument doc = JsonDocument.Parse(rawJson);
                JsonElement root = doc.RootElement;
                if (root.ValueKind != JsonValueKind.Object)
                {
                    return fallback;
                }
                if (!root.TryGetProperty("updated", out JsonElement updatedEl) ||
                    (updatedEl.ValueKind != JsonValueKind.Number))
                {
                    return fallback;
                }
                double updated = updatedEl.GetDouble();
                if (nowEpochSeconds - updated >= 30.0)
                {
                    return fallback;
                }
                if (root.TryGetProperty("message", out JsonElement msgEl) &&
                    msgEl.ValueKind == JsonValueKind.String &&
                    !string.IsNullOrWhiteSpace(msgEl.GetString()))
                {
                    return "安卓模拟器：" + msgEl.GetString();
                }
                return fallback;
            }
            catch
            {
                return fallback;
            }
        }

        private static bool DevicesEqual(IReadOnlyList<DeviceOption> a, IReadOnlyList<DeviceOption> b)
        {
            if (a.Count != b.Count)
            {
                return false;
            }
            for (int i = 0; i < a.Count; i++)
            {
                if (!string.Equals(a[i].Serial, b[i].Serial, StringComparison.Ordinal) ||
                    !string.Equals(a[i].Path, b[i].Path, StringComparison.Ordinal))
                {
                    return false;
                }
            }
            return true;
        }

        private static string? GetString(JsonElement obj, string key)
        {
            if (obj.ValueKind == JsonValueKind.Object &&
                obj.TryGetProperty(key, out JsonElement val) &&
                val.ValueKind == JsonValueKind.String)
            {
                return val.GetString();
            }
            return null;
        }

        private static bool? GetBool(JsonElement obj, string key)
        {
            if (obj.ValueKind == JsonValueKind.Object &&
                obj.TryGetProperty(key, out JsonElement val))
            {
                if (val.ValueKind == JsonValueKind.True) return true;
                if (val.ValueKind == JsonValueKind.False) return false;
            }
            return null;
        }
    }
}
