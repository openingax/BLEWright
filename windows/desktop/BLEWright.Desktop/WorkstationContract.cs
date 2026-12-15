using System;
using System.Collections.Generic;
using System.IO;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace BLEWright.Desktop
{
    public sealed class WorkstationModeSpec
    {
        [JsonPropertyName("id")]
        public string Id { get; set; } = string.Empty;

        [JsonPropertyName("label")]
        public string Label { get; set; } = string.Empty;

        [JsonPropertyName("defaultPort")]
        public int DefaultPort { get; set; }

        [JsonPropertyName("sharedScanPort")]
        public int? SharedScanPort { get; set; }

        [JsonPropertyName("requiresIdentity")]
        public bool RequiresIdentity { get; set; }
    }

    public sealed class WorkstationUsbIdentifier
    {
        [JsonPropertyName("vid")]
        public int Vid { get; set; }

        [JsonPropertyName("pid")]
        public int Pid { get; set; }
    }

    public sealed class WorkstationActionsSpec
    {
        [JsonPropertyName("readOnly")]
        public List<string> ReadOnly { get; set; } = new List<string>();

        [JsonPropertyName("adminRequired")]
        public List<string> AdminRequired { get; set; } = new List<string>();
    }

    public sealed class WorkstationContract
    {
        [JsonPropertyName("apiVersion")]
        public int ApiVersion { get; set; } = 1;

        [JsonPropertyName("usbIdentifier")]
        public WorkstationUsbIdentifier UsbIdentifier { get; set; } = new WorkstationUsbIdentifier();

        [JsonPropertyName("controlEndpoints")]
        public Dictionary<string, string> ControlEndpoints { get; set; } = new Dictionary<string, string>();

        [JsonPropertyName("actions")]
        public WorkstationActionsSpec Actions { get; set; } = new WorkstationActionsSpec();

        [JsonPropertyName("modes")]
        public List<WorkstationModeSpec> Modes { get; set; } = new List<WorkstationModeSpec>();

        [JsonPropertyName("states")]
        public Dictionary<string, string> States { get; set; } = new Dictionary<string, string>();

        [JsonPropertyName("uiLabels")]
        public Dictionary<string, string> UiLabels { get; set; } = new Dictionary<string, string>();

        public string Win32ControlPipe =>
            ControlEndpoints.TryGetValue("win32", out string? ep) && !string.IsNullOrWhiteSpace(ep)
                ? ep
                : @"\\.\pipe\blewright-control";

        public string Label(string key, string fallback) =>
            UiLabels.TryGetValue(key, out string? val) && !string.IsNullOrEmpty(val) ? val : fallback;

        public static string ResolveInstallRoot(string? baseDir = null)
        {
            string start = string.IsNullOrWhiteSpace(baseDir) ? AppContext.BaseDirectory : baseDir;
            DirectoryInfo? dir = new DirectoryInfo(start);
            if (dir.Parent != null)
            {
                string installedResources = Path.Combine(dir.Parent.FullName, "resources", "protocol", "workstation-contract.json");
                if (File.Exists(installedResources))
                {
                    return dir.Parent.FullName;
                }
            }

            DirectoryInfo? cursor = dir;
            while (cursor != null)
            {
                string repoContract = Path.Combine(cursor.FullName, "protocol", "workstation-contract.json");
                if (File.Exists(repoContract))
                {
                    return cursor.FullName;
                }
                cursor = cursor.Parent;
            }
            return dir.Parent?.FullName ?? start;
        }

        public static string ResolveContractPath(string? baseDir = null)
        {
            string start = string.IsNullOrWhiteSpace(baseDir) ? AppContext.BaseDirectory : baseDir;
            string root = ResolveInstallRoot(start);

            string installedPath = Path.Combine(root, "resources", "protocol", "workstation-contract.json");
            if (File.Exists(installedPath))
            {
                return installedPath;
            }

            string repoPath = Path.Combine(root, "protocol", "workstation-contract.json");
            if (File.Exists(repoPath))
            {
                return repoPath;
            }

            string localCopy = Path.Combine(start, "workstation-contract.json");
            if (File.Exists(localCopy))
            {
                return localCopy;
            }

            throw new FileNotFoundException("未找到 protocol/workstation-contract.json 契约文件。");
        }

        public static WorkstationContract Load(string? explicitPath = null)
        {
            string path = string.IsNullOrWhiteSpace(explicitPath) ? ResolveContractPath() : explicitPath!;
            string json = File.ReadAllText(path);
            WorkstationContract? contract = JsonSerializer.Deserialize<WorkstationContract>(json);
            if (contract == null || contract.Modes.Count == 0 || contract.States.Count == 0)
            {
                throw new InvalidDataException($"工作站契约文件内容无效: {path}");
            }
            return contract;
        }
    }
}
