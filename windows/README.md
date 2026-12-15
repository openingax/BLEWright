# BLEWright Windows 工作站使用指南

BLEWright Windows 工作站与 macOS 版本保持完全一致的 **RPC v1** 协议与 **1:1 对偶架构**（`BLEWrightService` 按需系统服务 + `\\.\pipe\blewright-control` 本地命名管道 + `.NET 8 WPF` 原生工作台与系统托盘 + 安卓模拟器自动接管）。安装包已内置 `.NET 8`、Node.js、Python 串口运行时、独立 `esptool` 刷写组件、ESP32-S3 固件、`adb.exe`、双架构 `frida-server` 及 `BLEExplorer` APK，无需在目标电脑上手动配置开发环境。

---

## 1. 安装工作站

1. 根据 Windows 电脑架构选择对应安装包：
   - **主流 Intel / AMD 电脑（x86_64）**：运行 `BLEWright-<版本>-win-x64-setup.exe`
   - **骁龙 / ARM64 Windows 电脑**：运行 `BLEWright-<版本>-win-arm64-setup.exe`
2. 若弹出 Windows SmartScreen 提示（未配置商业 EV 签名证书的内部构建包），点击 **「更多信息」 -> 「仍要运行」**，并按 UAC 提示允许管理员权限完成 `BLEWrightService` 服务注册。
3. 安装完成后会自动打开 **BLEWright** 主窗口，并在右下角系统托盘常驻图标。

---

## 2. 连接 ESP32-S3 与刷写内置固件

1. 使用数据线连接 **ESP32-S3 的原生 USB Serial/JTAG 接口**（不要接纯供电口，若板卡区分 `USB` 与 `UART` 双口，请接标有 **`USB`** 的原生口，硬件 ID 为 `VID_303A&PID_1001`）。
2. Windows 10 / 11 会免驱加载系统自带的 `usbser.sys` 并在设备管理器「端口 (COM 和 LPT)」下生成 `USB 串行设备 (COMx)`，BLEWright 下拉框将在 1 秒内自动列出 `<USB序列号>  ·  COMx`。
   - **看不到开发板时的驱动排障**：如果该电脑曾安装过 ESP-IDF OpenOCD 或用 Zadig 把整个复合设备替换成了 `WinUSB` 驱动，`COMx` 串口会消失。打开「设备管理器」，找到对应 `USB JTAG/serial debug unit`，右键「卸载设备」（勾选删除此设备的驱动程序软件），拔插 USB 让 Windows 恢复系统默认的 `usbser.sys` 即可。
3. **首次使用该开发板**：在「USB 开发板 · ESP32-S3」下拉框选中目标板，点击 **「刷写内置固件…」**，确认序列号后等待内置固件自动写入并复位。
4. 在「服务模式」选择 **「通用 BLE（扫描、连接与读写）」**，点击 **「应用设置…」**。当顶部卡片变为薄荷绿 **「服务已就绪」** 时，本机 `127.0.0.1:8876`（及 `8766` 只读兼容口）已可对外提供真实蓝牙能力。

---

## 3. Android 模拟器自动连接（Android Studio）

1. 在 Windows 上打开 **Android Studio -> Virtual Device Manager**，创建并启动一台 **Android 15（API 35）`x86_64`** 模拟器：
   - **系统镜像必须选择 `Google APIs` 或 `AOSP` 调试镜像**（支持 `adb root`）；**不支持** `Google Play` 生产镜像。
2. 保持 BLEWright 工作站运行，启动该模拟器后无需任何命令行操作：
   - 工作站会自动推送对应 `x86_64` 架构的调试组件、自动安装并拉起 `BLEExplorer`，窗口底部会实时显示 `安卓模拟器：emulator-5554：蓝牙已接通`。
3. 在模拟器内的 `BLEExplorer` 点击「授权附近设备」并开始扫描，即可通过 ESP32-S3 扫描、连接附近真实 BLE 设备并进行 GATT 服务发现、读写与通知订阅。

---

## 4. 接入自定义业务 Android App

若需要将模拟器中的其他业务 App（需运行在 API 35 调试模拟器中，且 APK 支持模拟器 `x86_64` 运行）接入 BLEWright 的真实蓝牙后端，请先退出模拟器内的 `BLEExplorer`（避免单连接硬件会话返回 `BUSY`），然后在 PowerShell 运行：

```powershell
& "C:\Program Files\BLEWright\runtime\BLEWrightRuntime.exe" --android-run --serial emulator-5554 --package <你的业务App包名> --rpc-port 8876
```

- 按 `Ctrl+C` 结束本次注入会话后，在模拟器内正常重新点击打开该 App 即恢复未注入状态。

---

## 5. 托盘驻留与完全退出

- **关闭主窗口（右上角 `×`）**：仅隐藏窗口到右下角系统托盘，蓝牙服务与模拟器自动接管继续在后台运行；双击托盘图标或右键点击「显示 BLEWright」可重新唤出主窗口。
- **完全退出（主窗口 `Ctrl+Q` 或托盘右键「退出 BLEWright」）**：会依次停止安卓模拟器自动接管、释放 ESP32-S3 串口、停止 `BLEWrightService` 系统服务并退出托盘进程（刷写或重启固件期间会阻止退出以保护硬件）。下次重新打开 BLEWright 时，系统服务会无感按需唤醒并恢复之前的启用/停止偏好。
