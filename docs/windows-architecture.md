# BLEWright Windows 工作站架构与实施规范（阶段二 / 三）

本文档记录 BLEWright Windows 端定案架构与后续工程化约束，与 macOS 端保持 1:1 对偶边界，不引入新的蓝牙协议分叉。

## 1. 双平台 1:1 对偶架构

| 层级 | macOS 既定实现 | Windows 定案架构 |
|---|---|---|
| 系统管理服务 | `LaunchDaemon`（`root`，Unix socket 按需唤醒） | `Windows Service`（`LocalSystem`、`DEMAND_START`、全局命名互斥锁防止双实例占串口） |
| 控制信道与鉴权 | `/var/run/blewright/control.sock` + `getpeereid`（root / admin） | Named Pipe `\\.\pipe\blewright-control` + 安全描述符 / 客户端令牌 SID 校验（只读 `status` 允许标准用户，变更操作仅允许 `Administrators` / `LocalSystem`） |
| 进程树生命周期 | 独立 `start_new_session` 进程组 + `SIGTERM` → `SIGKILL` | Win32 Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）绑定 `Node` 与 Python 串口 worker，服务停止或异常退出时由内核回收整棵子进程树 |
| 桌面端界面与托盘 | 原生 `AppKit`（`mac/desktop/main.swift`，登录用户权限） | 原生 `.NET 8 WPF` 主窗口与系统托盘（用户态运行，关闭窗口保留托盘，退出统一关闭自动接管、服务与 UI） |
| 安卓自动连接 | 用户态 `BLEWrightRuntime --android-auto` | 用户态 `BLEWrightRuntime.exe --android-auto`（禁止在 `LocalSystem` 服务内执行 `adb` / `frida` 注入） |

管理服务在无空闲交互或正常退出时不驻留抢占串口；需要执行配置、启动、重启或刷写时按需拉起服务，并在进程环境注入前剥离外部 `NODE_OPTIONS` / `PYTHONPATH`。

## 2. 双端单源同步约定

- **协议与工作站契约单源**：RPC 常量必须读取 `protocol/constants.json`；工作站状态机、控制动作、错误码、默认端口与后端能力必须严格遵循 `protocol/workstation-contract.json`。
- **UI 层零业务逻辑**：`.NET 8 WPF` 界面仅负责绑定状态快照、触发固定控制动作、导入受控设备 JSON 与展示脱敏日志；禁止在 C# UI 中复制串口枚举、设备白名单校验、BLE 过滤或 RPC 帧解析逻辑。
- **跨平台核心复用**：`mac/service/`（Node RPC）、`mac/backends/`（ESP32 传输与会话模型）、`mac/manager/`（监督与控制边界）与 `android/launcher/` 通过平台适配层直接复用，不维护第二套协议状态机。

## 3. 双架构打包布局与 GPLv2 合规隔离

- **双目标发布包**：分别构建 `win-arm64` 与 `win-x64` 原生安装包（MSI / MSIX 或 WiX 安装器），禁止在 ARM64 上回退到 x64 模拟运行 Python / Frida / Node 原生二进制。
- **运行时目录布局**（默认 `%ProgramFiles%\BLEWright\`，持久状态位于 `%ProgramData%\BLEWright\`，用户态安卓状态位于 `%LocalAppData%\BLEWright\android\`）：
  - `runtime\BLEWrightRuntime.exe` 与 `runtime\_internal\`：冻结监督器、`pyserial`、`serial_client` 与 `frida`（`--exclude-module esptool`）。
  - `runtime\node.exe` + `runtime\NODE-LICENSE`：固定版本官方 Node 二进制与许可证。
  - `runtime\esptool-cli\esptool.exe` + `runtime\esptool-cli\_internal\` + `runtime\ESPTOOL-LICENSE.txt`：独立冻结的刷写 CLI。
  - `resources\android\tools\`：同时携带 `adb.exe`、`ADB-NOTICE.txt`，以及双 ABI 模拟器调试服务 `frida-server-arm64`（对应 `arm64-v8a`）与 `frida-server-x86_64`（对应 `x86_64`），由启动器按 `ro.product.cpu.abi` 自动匹配推送。
- **GPLv2 边界约束**：`esptool`（GPLv2）严禁与 `BLEWrightRuntime` 合并冻结或作为库进程内 `import`；必须通过独立的 `esptool` 可执行文件子进程调用，并在分发目录并置完整 `ESPTOOL-LICENSE.txt` 原文。

## 4. Parallels Desktop (Windows 11 ARM64) 本机联调说明

在 Apple Silicon Mac 上通过 Parallels Desktop 运行 Windows 11 ARM64 进行真实硬件与模拟器联调时，推荐按以下链路配置：

1. **ESP32-S3 / C6 USB 直通**：将开发板（VID `0x303A` / PID `0x1001`）通过 Parallels USB 设备直通挂载到 Windows 虚拟机，确认 Windows 设备管理器出现原生 USB Serial/JTAG COM 口及一致序列号后再启动工作站。
2. **跨宿主机桥接 macOS Android 模拟器**：
   - 在 macOS 宿主机启动 `adb` server（如 `adb -a nodaemon server start`，或在仅限本机虚拟网络前提下通过端口转发暴露 macOS 的 `emulator-5554` / `5037`）；
   - Windows 虚拟机内可通过 `ADB_SERVER_SOCKET=tcp:<Mac宿主机IP>:5037`（或受控 SSH 隧道转发 `127.0.0.1:5037`）复用宿主机 Android 15 / API 35 `arm64-v8a` 模拟器，同时确保防火墙仅对虚拟网卡开放；
   - 保持模拟器内置的 `blewright-explorer` 连接至 Windows 虚拟机或宿主机转发的 `8876` / `8766` RPC 端口，避免两端工作站同时接管同一台模拟器。
3. **验证口径**：Parallels 虚拟机联调覆盖 `win-arm64` 控制边界、COM 口枚举、`esptool.exe` 刷写与模拟器联动；`win-x64` 安装包与 `frida-server-x86_64` 需在真实 x86_64 Windows 环境补测后再对外发布。
