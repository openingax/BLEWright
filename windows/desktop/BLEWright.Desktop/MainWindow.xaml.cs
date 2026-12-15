using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Threading;
using Microsoft.Win32;
using Forms = System.Windows.Forms;

namespace BLEWright.Desktop
{
    public partial class MainWindow : Window
    {
        private readonly WorkstationContract _contract;
        private readonly WorkstationViewModel _viewModel;
        private readonly ControlClient _client;
        private readonly AndroidHelperSupervisor _androidSupervisor;
        private readonly DispatcherTimer _pollTimer;

        private readonly SolidColorBrush _mintTitleBrush = new SolidColorBrush(System.Windows.Media.Color.FromRgb(0x5C, 0xE8, 0xC2));
        private readonly SolidColorBrush _whiteTitleBrush = System.Windows.Media.Brushes.White;

        private Forms.NotifyIcon? _trayIcon;
        private Forms.ToolStripMenuItem? _trayStatusItem;
        private Forms.ToolStripMenuItem? _trayUsbItem;
        private Forms.ToolStripMenuItem? _trayVersionItem;
        private Forms.ToolStripMenuItem? _trayStartItem;
        private Forms.ToolStripMenuItem? _trayStopItem;
        private Forms.ToolStripMenuItem? _trayRestartItem;

        private bool _updatingControls;
        private bool _polling;
        private bool _quitting;
        private bool _quittingConfirmed;

        public MainWindow(WorkstationContract contract)
        {
            InitializeComponent();

            _contract = contract;
            _viewModel = new WorkstationViewModel(contract);
            _client = new ControlClient(contract);
            _androidSupervisor = new AndroidHelperSupervisor();

            ApplyButton.Content = _contract.Label("apply", "应用设置…");
            StartButton.Content = _contract.Label("start", "启动服务");
            StopButton.Content = _contract.Label("stop", "停止服务");
            RestartButton.Content = _contract.Label("restart", "重启 S3…");
            FlashButton.Content = _contract.Label("flash", "刷写内置固件…");

            _updatingControls = true;
            ModeComboBox.ItemsSource = _viewModel.ModeTitles;
            ModeComboBox.SelectedIndex = 0;
            _updatingControls = false;

            InitializeSystemTray();

            _pollTimer = new DispatcherTimer(TimeSpan.FromSeconds(1), DispatcherPriority.Background, OnPollTick, Dispatcher);
            _pollTimer.Start();

            RefreshStatusAsync();
            UpdateAndroidHelperStatus();
        }

        public void ShowAndActivate()
        {
            if (!IsVisible)
            {
                Show();
            }
            if (WindowState == WindowState.Minimized)
            {
                WindowState = WindowState.Normal;
            }
            Activate();
            Topmost = true;
            Topmost = false;
            Focus();
        }

        private void InitializeSystemTray()
        {
            var menu = new Forms.ContextMenuStrip();
            _trayStatusItem = new Forms.ToolStripMenuItem("正在连接…") { Enabled = false };
            _trayUsbItem = new Forms.ToolStripMenuItem("USB：未知") { Enabled = false };
            _trayVersionItem = new Forms.ToolStripMenuItem("RPC v1") { Enabled = false };

            var openItem = new Forms.ToolStripMenuItem(_contract.Label("showWindow", "显示 BLEWright"));
            openItem.Click += (_, _) => Dispatcher.BeginInvoke(new Action(ShowAndActivate));

            _trayStartItem = new Forms.ToolStripMenuItem(_contract.Label("start", "启动服务")) { Enabled = false };
            _trayStartItem.Click += (_, _) => Dispatcher.BeginInvoke(new Action(() => SendAction("start")));

            _trayStopItem = new Forms.ToolStripMenuItem(_contract.Label("stop", "停止服务")) { Enabled = false };
            _trayStopItem.Click += (_, _) => Dispatcher.BeginInvoke(new Action(() => SendAction("stop")));

            _trayRestartItem = new Forms.ToolStripMenuItem(_contract.Label("restart", "重启 S3…")) { Enabled = false };
            _trayRestartItem.Click += (_, _) => Dispatcher.BeginInvoke(new Action(() =>
            {
                ShowAndActivate();
                PromptAndRestart();
            }));

            var quitItem = new Forms.ToolStripMenuItem(_contract.Label("quit", "退出 BLEWright"));
            quitItem.Click += (_, _) => Dispatcher.BeginInvoke(new Action(RequestFullQuit));

            menu.Items.Add(_trayStatusItem);
            menu.Items.Add(_trayUsbItem);
            menu.Items.Add(_trayVersionItem);
            menu.Items.Add(new Forms.ToolStripSeparator());
            menu.Items.Add(openItem);
            menu.Items.Add(_trayStartItem);
            menu.Items.Add(_trayStopItem);
            menu.Items.Add(_trayRestartItem);
            menu.Items.Add(new Forms.ToolStripSeparator());
            menu.Items.Add(quitItem);

            _trayIcon = new Forms.NotifyIcon
            {
                Text = "BLEWright",
                Icon = LoadTrayIcon(),
                ContextMenuStrip = menu,
                Visible = true
            };
            _trayIcon.DoubleClick += (_, _) => Dispatcher.BeginInvoke(new Action(ShowAndActivate));
        }

        private static System.Drawing.Icon LoadTrayIcon()
        {
            try
            {
                string icoFile = Path.Combine(AppContext.BaseDirectory, "AppIcon.ico");
                if (File.Exists(icoFile))
                {
                    return new System.Drawing.Icon(icoFile);
                }
                string? exePath = Environment.ProcessPath;
                if (!string.IsNullOrWhiteSpace(exePath) && File.Exists(exePath))
                {
                    System.Drawing.Icon? extracted = System.Drawing.Icon.ExtractAssociatedIcon(exePath);
                    if (extracted != null)
                    {
                        return extracted;
                    }
                }
            }
            catch
            {
            }
            return System.Drawing.SystemIcons.Application;
        }

        private void OnPollTick(object? sender, EventArgs e)
        {
            RefreshStatusAsync();
            UpdateAndroidHelperStatus();
        }

        private void UpdateAndroidHelperStatus()
        {
            if (_quitting) return;
            AndroidStatusText.Text = _androidSupervisor.MaintainAndReadStatus(_quitting);
        }

        private async void RefreshStatusAsync()
        {
            if (_quitting || _polling) return;
            _polling = true;
            try
            {
                JsonElement snapshot = await Task.Run(() =>
                    _client.Request(new Dictionary<string, object?> { ["action"] = "status" }, timeoutSeconds: 3, allowWakeService: true));

                if (!_viewModel.RequestPending && !_quitting)
                {
                    _viewModel.Render(snapshot);
                    SyncViewFromViewModel();
                }
            }
            catch (Exception ex)
            {
                if (!_viewModel.RequestPending && !_quitting)
                {
                    _viewModel.RenderDisconnected(ex.Message);
                    SyncViewFromViewModel();
                }
            }
            finally
            {
                _polling = false;
            }
        }

        private void SyncViewFromViewModel()
        {
            _updatingControls = true;
            try
            {
                StateTitleText.Text = _viewModel.StateTitle;
                StateTitleText.Foreground = _viewModel.IsReady ? _mintTitleBrush : _whiteTitleBrush;
                SidebarStatusText.Text = _viewModel.SidebarStatus;
                DetailText.Text = _viewModel.DetailText;

                ErrorText.Text = _viewModel.ErrorText;
                ErrorText.Visibility = _viewModel.HasError ? Visibility.Visible : Visibility.Collapsed;

                var expectedTitles = _viewModel.Devices.Select(d => d.DisplayTitle).ToList();
                bool listChanged = DeviceComboBox.Items.Count != expectedTitles.Count;
                if (!listChanged)
                {
                    for (int i = 0; i < expectedTitles.Count; i++)
                    {
                        if (!string.Equals(DeviceComboBox.Items[i] as string, expectedTitles[i], StringComparison.Ordinal))
                        {
                            listChanged = true;
                            break;
                        }
                    }
                }
                if (listChanged)
                {
                    DeviceComboBox.Items.Clear();
                    foreach (string title in expectedTitles)
                    {
                        DeviceComboBox.Items.Add(title);
                    }
                }
                DeviceComboBox.SelectedIndex = _viewModel.SelectedDeviceIndex;

                if (ModeComboBox.SelectedIndex != _viewModel.SelectedModeIndex)
                {
                    ModeComboBox.SelectedIndex = _viewModel.SelectedModeIndex;
                }

                DeviceComboBox.IsEnabled = _viewModel.CanSelectInputs;
                ModeComboBox.IsEnabled = _viewModel.CanSelectInputs;
                ApplyButton.IsEnabled = _viewModel.CanApply;
                StartButton.IsEnabled = _viewModel.CanStart;
                StopButton.IsEnabled = _viewModel.CanStop;
                RestartButton.IsEnabled = _viewModel.CanMaintain;
                FlashButton.IsEnabled = _viewModel.CanMaintain;

                LogEmptyLabel.Visibility = _viewModel.IsLogPlaceholderVisible ? Visibility.Visible : Visibility.Collapsed;
                if (!string.Equals(LogsTextBox.Text, _viewModel.LogsText, StringComparison.Ordinal))
                {
                    LogsTextBox.Text = _viewModel.LogsText;
                    LogsTextBox.ScrollToEnd();
                }

                if (_trayStatusItem != null) _trayStatusItem.Text = _viewModel.MenuStatusTitle;
                if (_trayUsbItem != null) _trayUsbItem.Text = _viewModel.MenuUsbTitle;
                if (_trayVersionItem != null) _trayVersionItem.Text = _viewModel.MenuVersionTitle;
                if (_trayStartItem != null) _trayStartItem.Enabled = _viewModel.CanStart;
                if (_trayStopItem != null) _trayStopItem.Enabled = _viewModel.CanStop;
                if (_trayRestartItem != null) _trayRestartItem.Enabled = _viewModel.CanMaintain;
                if (_trayIcon != null)
                {
                    string tip = $"BLEWright — {_viewModel.StateTitle}";
                    _trayIcon.Text = tip.Length > 63 ? tip.Substring(0, 63) : tip;
                }
            }
            finally
            {
                _updatingControls = false;
            }
        }

        private void DeviceComboBox_SelectionChanged(object sender, SelectionChangedEventArgs e)
        {
            if (_updatingControls) return;
            _viewModel.SelectedDeviceIndex = DeviceComboBox.SelectedIndex;
            bool canMaintain = _viewModel.CanApply && _viewModel.BuildMaintenanceRequest("restart") != null;
            RestartButton.IsEnabled = canMaintain;
            FlashButton.IsEnabled = canMaintain;
            if (_trayRestartItem != null) _trayRestartItem.Enabled = canMaintain;
        }

        private void ModeComboBox_SelectionChanged(object sender, SelectionChangedEventArgs e)
        {
            if (_updatingControls) return;
            if (ModeComboBox.SelectedIndex >= 0)
            {
                _viewModel.SelectedModeIndex = ModeComboBox.SelectedIndex;
                _viewModel.ModeInitialized = true;
            }
        }

        private void SendAction(string action)
        {
            SendRequestAsync(new Dictionary<string, object?> { ["action"] = action });
        }

        private async void SendRequestAsync(Dictionary<string, object?> request)
        {
            if (_viewModel.RequestPending || _quitting) return;

            _viewModel.SetRequestPending(true);
            SyncViewFromViewModel();

            try
            {
                await Task.Run(() => _client.Request(request, timeoutSeconds: 5, allowWakeService: true));
            }
            catch (Exception ex)
            {
                ShowAlert(ex.Message);
            }
            finally
            {
                _viewModel.SetRequestPending(false);
                RefreshStatusAsync();
            }
        }

        private void ApplyButton_Click(object sender, RoutedEventArgs e)
        {
            if (string.IsNullOrEmpty(_viewModel.SelectedDeviceSerial))
            {
                ShowAlert("请先连接并选择 ESP32-S3");
                return;
            }

            JsonElement? allowElement = null;
            if (_viewModel.SelectedMode.RequiresIdentity)
            {
                var dialog = new OpenFileDialog
                {
                    Title = "选择从受控 C6 USB 读取的身份 JSON",
                    Filter = "JSON 文件 (*.json)|*.json",
                    CheckFileExists = true,
                    Multiselect = false
                };
                if (dialog.ShowDialog(this) != true)
                {
                    return;
                }
                try
                {
                    using JsonDocument doc = JsonDocument.Parse(File.ReadAllText(dialog.FileName));
                    if (doc.RootElement.ValueKind != JsonValueKind.Object)
                    {
                        ShowAlert("无法读取身份文件");
                        return;
                    }
                    allowElement = doc.RootElement.Clone();
                }
                catch
                {
                    ShowAlert("无法读取身份文件");
                    return;
                }
            }

            Dictionary<string, object?>? req = _viewModel.BuildConfigureRequest(allowElement);
            if (req == null)
            {
                ShowAlert("请先连接并选择 ESP32-S3");
                return;
            }

            if (Confirm("应用开发板和服务模式？", "将关闭当前 RPC 会话，并在所选开发板上启动服务。"))
            {
                SendRequestAsync(req);
            }
        }

        private void StartButton_Click(object sender, RoutedEventArgs e) => SendAction("start");

        private void StopButton_Click(object sender, RoutedEventArgs e) => SendAction("stop");

        private void RestartButton_Click(object sender, RoutedEventArgs e) => PromptAndRestart();

        private void PromptAndRestart()
        {
            Dictionary<string, object?>? req = _viewModel.BuildMaintenanceRequest("restart");
            string? serial = _viewModel.SelectedDeviceSerial;
            if (req == null || string.IsNullOrEmpty(serial))
            {
                ShowAlert("请先连接并选择要重启的 ESP32-S3");
                return;
            }

            string detail = $"目标开发板：{serial}\n当前蓝牙会话将关闭。已绑定且启用的服务将在设备重新接入后恢复，不自动重放操作。使用新板运行服务需点击“应用设置”。";
            if (Confirm("重启所选 ESP32-S3？", detail))
            {
                SendRequestAsync(req);
            }
        }

        private void FlashButton_Click(object sender, RoutedEventArgs e)
        {
            Dictionary<string, object?>? req = _viewModel.BuildMaintenanceRequest("flash");
            string? serial = _viewModel.SelectedDeviceSerial;
            if (req == null || string.IsNullOrEmpty(serial))
            {
                ShowAlert("请先连接并选择要刷写的 ESP32-S3");
                return;
            }

            string detail = $"目标开发板：{serial}\n仅适用于 ESP32-S3。将覆盖引导程序、分区表和应用，停止现有会话。刷写不更改服务绑定，使用新板运行服务仍需应用设置。请勿拔掉 USB；不擦除整片 Flash 或修改 eFuse。";
            if (Confirm("刷写内置 BLEWright 固件？", detail))
            {
                SendRequestAsync(req);
            }
        }

        private void Window_PreviewKeyDown(object sender, KeyEventArgs e)
        {
            if (e.Key == Key.Q && (Keyboard.Modifiers & ModifierKeys.Control) == ModifierKeys.Control)
            {
                e.Handled = true;
                RequestFullQuit();
            }
        }

        protected override void OnClosing(CancelEventArgs e)
        {
            if (!_quittingConfirmed)
            {
                e.Cancel = true;
                Hide();
                return;
            }
            base.OnClosing(e);
        }

        public async void RequestFullQuit()
        {
            if (_quitting) return;
            if (_viewModel.RequestPending || _viewModel.LastBusy)
            {
                ShowAlert("操作正在进行，请完成后再退出 BLEWright。");
                return;
            }

            _quitting = true;
            StateTitleText.Text = "正在退出 BLEWright…";
            SidebarStatusText.Text = "正在退出 BLEWright…";

            try
            {
                await Task.Run(() =>
                {
                    bool serviceReachable = true;
                    try
                    {
                        JsonElement status = _client.Request(
                            new Dictionary<string, object?> { ["action"] = "status" },
                            timeoutSeconds: 3,
                            allowWakeService: false);
                        if (status.TryGetProperty("busy", out JsonElement busyEl) && busyEl.ValueKind == JsonValueKind.True)
                        {
                            throw new InvalidOperationException("操作正在进行，请完成后再退出 BLEWright。");
                        }
                    }
                    catch (ControlServiceNotRunningException)
                    {
                        serviceReachable = false;
                    }

                    _androidSupervisor.StopAndWait(5000);

                    if (serviceReachable)
                    {
                        try
                        {
                            JsonElement stopped = _client.Request(
                                new Dictionary<string, object?> { ["action"] = "shutdown" },
                                timeoutSeconds: 25,
                                allowWakeService: false);
                            bool confirmed = stopped.TryGetProperty("stopped", out JsonElement stEl) && stEl.ValueKind == JsonValueKind.True;
                            if (!confirmed)
                            {
                                throw new InvalidOperationException("后台尚未确认停止，请重试退出。");
                            }
                        }
                        catch (ControlServiceNotRunningException)
                        {
                            // Already stopped cleanly.
                        }
                    }
                });

                _pollTimer.Stop();
                _androidSupervisor.Dispose();
                if (_trayIcon != null)
                {
                    _trayIcon.Visible = false;
                    _trayIcon.Dispose();
                    _trayIcon = null;
                }
                _quittingConfirmed = true;
                Close();
                Application.Current.Shutdown(0);
            }
            catch (Exception ex)
            {
                _quitting = false;
                ShowAndActivate();
                ShowAlert(ex.Message);
                RefreshStatusAsync();
            }
        }

        private void ShowAlert(string text)
        {
            MessageBox.Show(this, text, "BLEWright", MessageBoxButton.OK, MessageBoxImage.Information);
        }

        private bool Confirm(string title, string detail)
        {
            MessageBoxResult res = MessageBox.Show(
                this,
                $"{title}\n\n{detail}",
                "BLEWright",
                MessageBoxButton.OKCancel,
                MessageBoxImage.Question);
            return res == MessageBoxResult.OK;
        }
    }
}
