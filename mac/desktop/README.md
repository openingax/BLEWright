# BLEWright macOS 工作站

## 结构与运行

- `desktop/main.swift`：原生 AppKit 主窗口和状态栏。用户权限运行；关闭窗口保留状态栏；“退出 BLEWright”与 Cmd-Q 统一清理安卓接管、蓝牙服务和界面。
- `manager/manager.py`：系统 LaunchDaemon（root），固定管理命令、USB 枚举、串口所有权与 Node 子进程生命周期。
- `service/`：原有 TCP RPC；业务实现仍在既有 backend 中。GUI 不实现另一套蓝牙业务。
- pkg 将 App 安装到 `/Applications/BLEWright.app`，运行资源安装到 `/Library/Application Support/BLEWright`，daemon/agent 分别安装到 `/Library/LaunchDaemons` 和 `/Library/LaunchAgents`。系统管理服务通过 launchd Unix socket 按需启动，各用户登录启动状态栏。正常退出后管理进程不会无条件重启；再次打开 App 会重新激活服务。
- Python、pyserial、esptool、Node、固件均随 pkg 提供。使用者不需要 Homebrew、Python 环境、ESP-IDF 或命令行。
- 当前构建目标：Apple Silicon、macOS 13+。Intel 包需要独立构建及验证。

## 初次使用

1. 将 ESP32-S3 的原生 USB Serial/JTAG 口连接 Mac，打开 BLEWright，按 USB 序列号选择 S3 并应用设置。S3/C6 的 VID/PID 可能相同，不能仅靠 USB 型号选择。
2. 新配置默认「通用 BLE」，主 RPC 为 `127.0.0.1:8876`，无需目标身份文件；客户端可以选择任意有效 BLE 设备。同时提供 `8766` 只读兼容入口。升级保留原配置，旧安装需在界面切换为通用 BLE 并应用设置。
3. 如设备尚未运行 BLEWright 固件，在下拉框选择目标板后点击“刷写内置固件”，无需先应用设置；确认弹窗会显示目标 USB 序列号。刷写只使用本次选择，设备断开或身份不唯一时拒绝操作，不回退到已绑定的板。刷写不更改服务绑定，之后使用新板运行服务仍需应用设置。仅写 bootloader、partition table、app，校验随包 SHA-256，由 esptool 再校验芯片型号和写入结果；不擦全片，不改 eFuse。定制分区/已有数据的板卡应先备份。当前只提供随包固件，不接受任意路径交给 root 刷写。
4. 可选「受控测试」模式要求导入从 C6 USB 读取的精确身份 JSON（address/addressType/nonce）。保持 `127.0.0.1:8876` 受控入口，同时提供 `8766` 只读入口，两者共享一个串口 worker。该测试模式保留白名单；通用模式不受此限制。
5. 停止服务会持久化，重新插入也不会自行启动。USB 断开后关闭旧会话；接回同一序列号自动重新握手，仅恢复服务，不重放扫描、连接或写入。C6 重启后 nonce 变化，需要重新导入身份。

## 安卓模拟器自动连接（0.4.2）

保持 BLEWright 工作站运行，打开 Android 15 / API 35 ARM64 调试模拟器即可。工作站会自动准备配套调试服务，在未安装时安装 BLEExplorer，并在硬件服务就绪后打开 App、接入真实蓝牙；窗口底部显示连接状态。不再要求用户运行终端命令。

- 当前支持可 root 的 AOSP / Google APIs 调试镜像，不支持 Google Play 生产镜像。只检查 `emulator-*` 且确认 `ro.kernel.qemu=1`；USB 真机不参与。
- 自动管理器以登录用户身份运行，ADB、Frida 和 BLEExplorer 随安装包提供；系统 root 蓝牙服务不执行安卓注入。
- App 退出后等待用户重新打开；重新打开后自动恢复。工作站暂时不可用或模拟器重启后，重新建立会话。重建会话会重新打开 BLEExplorer，页面中的临时状态不会保留；不重放扫描、连接或写入。
- 关闭工作站窗口仍在状态栏运行；退出工作站会关闭自动接管会话和蓝牙服务；关闭窗口则继续运行。多模拟器分别管理，仍受现有硬件后端的并发限制。
- 手动 CLI 仍可用于开发和 mock 测试；请勿同时用手动 CLI 与自动模式接管同一个 BLEExplorer 进程。

## 状态与权限

USB 枚举每秒检查；固件由既有 worker 每 5 秒保活，超时/退出会让服务不可用并触发重新握手。USB 插入不等于服务就绪：主窗口区分等待、握手、就绪、停止、重启、刷写和异常。固件日志展示刷写输出及脱敏服务生命周期，不额外打开被业务独占的串口。

启动/停止按钮与菜单栏共用服务启用状态：已启用（包括握手中、等待 USB、自动重试）时只能停止，未启用时只能启动；维护和请求处理中均禁用。刷写和重启管理请求均必须携带下拉框所选目标 `serial`，后台在释放业务串口后重新枚举确认目标；缺失、断开或身份不唯一均拒绝。维护不改变服务绑定或启用状态，完成提示区分需要应用设置、启动服务与自动恢复握手。

ESP32-S3 原生 USB Serial/JTAG 在手动进入下载模式后，普通 RTS 复位可能仍保留下载启动状态。刷写和重启统一使用 esptool 的 `watchdog_reset` 完整复位，重新采样 BOOT 引脚。操作时应松开 BOOT 按钮。

管理 API 是 `/var/run/blewright/control.sock` 的本地 JSON Lines，`apiVersion:1`，不开放管理 TCP 端口。所有用户可读取状态；变更操作通过 `getpeereid` 校验实际连接用户为 root 或 admin 组。没有执行 shell、透传 USB、任意固件路径或任意文件写入入口。程序、配置和运行目录由 root 持有；子进程清除外部 NODE_OPTIONS/PYTHONPATH 等注入环境。

升级安装前检查是否正在维护固件，忙碌时拒绝升级；持久配置不打入安装包，升级保留绑定信息。单实例锁防止两个 supervisor 占用串口。关闭服务先让 Node/worker 执行清理，超时才终止残留进程组。

## API 兼容承诺

既有 RPC envelope、请求/响应、错误和 `session.end` 行为保持协议 **v1**。hello 增加可忽略字段：`serverVersion`、`protocolVersion`、`minimumProtocolVersion`、`backend`、`capabilities`（受控后端另有 `targetPolicy`）。新增无硬件副作用的 `server.info` 方法，返回同样的软件/协议/能力信息。

客户端应检查 hello.version，只在兼容主版本继续，并忽略未知可选字段。新增可选字段和方法不增加协议主版本；改变已有语义或移除字段才升级协议主版本并提供迁移期。管理 API 与公共 RPC 独立版本化，BLE Explorer 不需要调用管理 API。

mock CLI 的 8765 入口和 iOS/Android 默认配置不变。桌面工作站只管理真实硬件；mock 测试服务可继续独立运行。`--port` 仅用于隔离测试，覆盖后不额外开共享扫描入口。

## 构建与签名

```sh
.venv/bin/pip install -r mac/manager/requirements.txt
# firmware/build 中先具备 ESP-IDF 构建的固件及 flasher_args.json
APPLICATION_IDENTITY='Developer ID Application: Suzhou Jiuxuanyouwei Software Technology Co.,Ltd (Y2HJ57MP3V)' \
INSTALLER_IDENTITY='Developer ID Installer: Suzhou Jiuxuanyouwei Software Technology Co.,Ltd (Y2HJ57MP3V)' \
mac/packaging/build.sh
```

输出 `dist/BLEWright-0.4.3-arm64-signed.pkg`。不设置签名身份则生成本地 ad-hoc 包。Node 使用固定版本官方归档并校验官方 SHA-256；Python 和 esptool 通过 PyInstaller 打包。证书和私钥不在仓库。

签名与公证不同。公证需额外的 Apple 公证凭据：

```sh
xcrun notarytool submit dist/BLEWright-0.4.3-arm64-signed.pkg --keychain-profile YOUR_PROFILE --wait
xcrun stapler staple dist/BLEWright-0.4.3-arm64-signed.pkg
xcrun stapler validate dist/BLEWright-0.4.3-arm64-signed.pkg
```

仅有 codesign / pkgutil 签名验证成功，不能写成“已公证”或“已在所有用户登录实测”。

## GitHub 在线更新与发布

- 私有源码与分发备份：`openingax/BLEWright`。
- 公开下载：`openingax/BLEWright-Releases`。这里只提交下载说明，不推送源码或源码历史。
- 版本、递增构建号、仓库和更新公钥由 `mac/packaging/release.json` 管理。每次发布必须同时递增版本与构建号；服务版本独立于桌面安装包版本。
- Sparkle 固定为 2.10.1，构建前验证官方归档 SHA-256。菜单提供“检查更新…”，默认启用定期检查，安装由用户确认并授权；不自动烧写固件。
- PKG 和 appcast 都使用 Ed25519 签名；私钥只保存在当前用户钥匙串的 `dev.blewright.mac` 账号中，不提交仓库。应自行安全备份钥匙串：PKG 更新不能依靠 Developer ID 替代丢失的更新签名密钥。
- 构建只带运行所需的服务、后端和协议资源，不附带 Swift UI 源码、manager 开发源码和打包脚本。运行所需 JS/Python 仍可提取；私有源码仓库不等于二进制防逆向。

发布流程：

1. 修改 `release.json` 和对应的 `mac/packaging/release-notes/<版本>.txt`，运行构建与测试。
2. 提交本次改动并推送私有仓库 `main`。公开仓库保持独立历史。
3. 使用本机钥匙串公证配置提交签名 PKG：

```sh
xcrun notarytool submit dist/BLEWright-0.4.1-arm64-signed.pkg --keychain-profile BLEWright-notary --wait
xcrun stapler staple dist/BLEWright-0.4.1-arm64-signed.pkg
xcrun stapler validate dist/BLEWright-0.4.1-arm64-signed.pkg
```

4. 生成更新信息并把同一份 PKG、签名 appcast、SHA256SUMS 上传到两边的 Release 草稿：

```sh
.venv/bin/python mac/packaging/release.py --notes mac/packaging/release-notes/0.4.1.txt
```

5. 安装及更新验证后，加入 `--publish` 正式发布。脚本要求公证票据有效，先发布私有备份，最后公开版本；公开仓库的 `releases/latest/download/appcast.xml` 是 App 的更新源。草稿不对普通用户可见。已发布版本不可由本脚本覆盖；失败时应检查两边状态后恢复，不能重写已发布安装包。

公证会改变安装包的票据，因此应在装订票据后重新生成更新签名和校验值。凭据不要写进脚本、仓库或聊天。首次从 0.4.0 升级需手动安装一次 PKG，此后才具备在线更新入口。

应用包、管理服务和 RPC 的软件版本统一读取 mac/packaging/release.json；RPC 协议主版本仍为 1。

## 完全退出（0.4.3）

状态栏菜单最下方、应用菜单和 Cmd-Q 共用“退出 BLEWright”：先确认没有刷写/重启等操作，关闭自动接管及其 App 会话，再等待后台释放串口、关闭 RPC 与 worker，收到完成确认后退出界面及管理进程。失败会保留界面显示错误，不把仅退出界面当成完全退出。

关闭窗口仅隐藏主窗口。完全退出保留之前的启用/停止偏好；再次打开 App 时，先前启用的服务按需恢复，手动停止的服务仍保持停止。系统保留管理 socket 作为下次启动入口，不保留 BLEWright 常驻管理进程。已有其它管理客户端访问此入口也会触发按需启动。多用户系统中停止的是共享蓝牙服务，其它活跃用户再次访问仍可唤醒管理服务。
