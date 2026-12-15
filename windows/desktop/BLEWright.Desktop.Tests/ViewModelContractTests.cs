using System;
using System.Collections.Generic;
using System.Text;
using System.Text.Json;
using Xunit;

namespace BLEWright.Desktop.Tests
{
    public sealed class ViewModelContractTests
    {
        private static JsonElement ParseJson(object value)
        {
            string raw = JsonSerializer.Serialize(value);
            using JsonDocument doc = JsonDocument.Parse(raw);
            return doc.RootElement.Clone();
        }

        [Fact]
        public void ContractLoadsAndMatchesExpectedModesAndStates()
        {
            WorkstationContract contract = WorkstationContract.Load();
            Assert.Equal(1, contract.ApiVersion);
            Assert.Equal(@"\\.\pipe\blewright-control", contract.Win32ControlPipe);
            Assert.Equal(3, contract.Modes.Count);
            Assert.Equal("esp32", contract.Modes[0].Id);
            Assert.Equal("esp32-scan", contract.Modes[1].Id);
            Assert.Equal("esp32-controlled", contract.Modes[2].Id);
            Assert.Equal(7, contract.States.Count);
            Assert.Equal("退出 BLEWright", contract.Label("quit", ""));
        }

        [Fact]
        public void FullStateAndModeMatrixMatchesMacDesktopRenderInvariants()
        {
            WorkstationContract contract = WorkstationContract.Load();
            var vm = new WorkstationViewModel(contract);

            int cases = 0;
            foreach (WorkstationModeSpec mode in contract.Modes)
            {
                vm.ModeInitialized = false;
                int expectedModeIndex = contract.Modes.IndexOf(mode);

                foreach (KeyValuePair<string, string> entry in contract.States)
                {
                    string state = entry.Key;
                    string expectedTitle = entry.Value;
                    bool busy = state == "flashing" || state == "restarting";
                    bool hasUsb = state != "waiting";
                    bool enabled = state != "stopped";

                    JsonElement payload = ParseJson(new
                    {
                        state,
                        busy,
                        config = new { serial = "S3-TEST", mode = mode.Id, enabled },
                        serverVersion = "0.4.3",
                        firmware = "blewright-s3/0.2",
                        rpcAddress = "127.0.0.1:8876",
                        devices = hasUsb ? new[] { new { serial = "S3-TEST", path = "COM5" } } : Array.Empty<object>(),
                        logs = state == "ready" ? new[] { "服务已启动", "测试日志" } : Array.Empty<string>(),
                        error = state == "error" ? "设备响应超时，请重新接入 USB。" : ""
                    });

                    vm.Render(payload);

                    Assert.Equal(expectedTitle, vm.StateTitle);
                    Assert.Equal(expectedTitle, vm.SidebarStatus);
                    Assert.Equal(state == "ready", vm.IsReady);
                    Assert.Equal(expectedModeIndex, vm.SelectedModeIndex);

                    Assert.Equal(!busy && !enabled, vm.CanStart);
                    Assert.Equal(!busy && enabled, vm.CanStop);
                    Assert.Equal(!busy && hasUsb, vm.CanMaintain);
                    Assert.Equal(!busy, vm.CanApply);
                    Assert.Equal(!busy, vm.CanSelectInputs);

                    Assert.Equal(state == "error", vm.HasError);
                    Assert.Equal(state != "ready", vm.IsLogPlaceholderVisible);
                    Assert.Equal(state == "ready" ? "服务已启动\n测试日志" : "", vm.LogsText);
                    Assert.Equal(hasUsb ? "USB：已连接" : "USB：未连接", vm.MenuUsbTitle);

                    cases++;
                }
            }

            Assert.Equal(21, cases);
        }

        [Fact]
        public void PollingPreservesUnsavedModeAndUsbSelectionAndCaseInsensitiveSerial()
        {
            WorkstationContract contract = WorkstationContract.Load();
            var vm = new WorkstationViewModel(contract)
            {
                ModeInitialized = true,
                SelectedModeIndex = 0
            };

            vm.Render(ParseJson(new
            {
                state = "ready",
                config = new { serial = "aa:bb:cc", mode = "esp32-controlled", enabled = true },
                devices = new[]
                {
                    new { serial = "AA:BB:CC", path = "COM3" },
                    new { serial = "DD:EE:FF", path = "COM4" }
                }
            }));

            Assert.Equal(0, vm.SelectedModeIndex);
            Assert.Equal(0, vm.SelectedDeviceIndex);
            Assert.Equal("USB：已连接", vm.MenuUsbTitle);

            // User selects second board in dropdown without clicking Apply yet
            vm.SelectedDeviceIndex = 1;

            // Next poll re-enumerates COM paths
            vm.Render(ParseJson(new
            {
                state = "ready",
                config = new { serial = "aa:bb:cc", mode = "esp32-controlled", enabled = true },
                devices = new[]
                {
                    new { serial = "AA:BB:CC", path = "COM7" },
                    new { serial = "dd:ee:ff", path = "COM8" }
                }
            }));

            Assert.Equal(0, vm.SelectedModeIndex);
            Assert.Equal(1, vm.SelectedDeviceIndex);
            Assert.Equal("dd:ee:ff", vm.SelectedDeviceSerial);
            Assert.Equal("dd:ee:ff", vm.BuildMaintenanceRequest("flash")?["serial"]);
            Assert.Equal("dd:ee:ff", vm.BuildMaintenanceRequest("restart")?["serial"]);
            Assert.True(vm.CanMaintain);
        }

        [Fact]
        public void EnabledPendingAndDisconnectedTruthTableHolds()
        {
            WorkstationContract contract = WorkstationContract.Load();
            var vm = new WorkstationViewModel(contract);

            foreach (bool enabled in new[] { true, false })
            {
                foreach (string state in new[] { "waiting", "starting", "ready", "stopped", "error" })
                {
                    foreach (bool pending in new[] { true, false })
                    {
                        vm.RequestPending = pending;
                        vm.Render(ParseJson(new
                        {
                            state,
                            config = new { serial = "A", enabled },
                            devices = Array.Empty<object>()
                        }));

                        Assert.Equal(!pending && !enabled, vm.CanStart);
                        Assert.Equal(!pending && enabled, vm.CanStop);
                        Assert.False(vm.CanMaintain);
                        Assert.Null(vm.BuildMaintenanceRequest("flash"));
                    }
                }
            }

            vm.RequestPending = false;
            vm.RenderDisconnected("连接失败");
            Assert.Equal("后台服务未连接", vm.StateTitle);
            Assert.Equal("USB：状态不可用", vm.MenuUsbTitle);
            Assert.False(vm.CanStart);
            Assert.False(vm.CanStop);
            Assert.False(vm.CanMaintain);
            Assert.False(vm.CanApply);
            Assert.False(vm.CanSelectInputs);
        }

        [Fact]
        public void RequestLineEncodingEmitsNoUtf8BomAndAppendsNewline()
        {
            byte[] encoded = ControlClient.EncodeRequestLine(
                new Dictionary<string, object?> { ["action"] = "status" },
                apiVersion: 1);

            Assert.NotEmpty(encoded);
            Assert.Equal((byte)'{', encoded[0]);
            Assert.Equal((byte)'\n', encoded[^1]);

            string text = Encoding.UTF8.GetString(encoded, 0, encoded.Length - 1);
            using JsonDocument doc = JsonDocument.Parse(text);
            Assert.Equal(1, doc.RootElement.GetProperty("apiVersion").GetInt32());
            Assert.Equal("status", doc.RootElement.GetProperty("action").GetString());
            Assert.Equal("blewright-control", ControlClient.NormalizePipeName(@"\\.\pipe\blewright-control"));
        }

        [Fact]
        public void AndroidStatusFormattingEnforcesFreshnessWindow()
        {
            string fresh = "{\"updated\": 1000.0, \"message\": \"emulator-5554：蓝牙已接通\"}";
            Assert.Equal("安卓模拟器：emulator-5554：蓝牙已接通", WorkstationViewModel.FormatAndroidStatus(fresh, 1015.0));
            Assert.Equal("安卓模拟器：正在准备自动连接", WorkstationViewModel.FormatAndroidStatus(fresh, 1031.0));
            Assert.Equal("安卓模拟器：正在准备自动连接", WorkstationViewModel.FormatAndroidStatus("invalid", 1000.0));
        }
    }
}
