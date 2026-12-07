"""Compile the real AppKit controller with an isolated, hardware-free render harness."""
import json
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[2]
contract = json.loads((root / 'protocol/workstation-contract.json').read_text(encoding='utf-8'))
states = contract['states']
modes = contract['modes']
labels = contract['uiLabels']

assert set(states.keys()) == {'waiting', 'starting', 'ready', 'stopped', 'error', 'flashing', 'restarting'}
assert [m['id'] for m in modes] == ['esp32', 'esp32-scan', 'esp32-controlled']
assert set(labels.keys()) == {'quit', 'checkUpdates', 'showWindow', 'start', 'stop', 'restart', 'flash', 'apply'}


def swift_str(value: str) -> str:
    escaped = (
        value.replace('\\', '\\\\')
        .replace('"', '\\"')
        .replace('\n', '\\n')
        .replace('\r', '\\r')
        .replace('\t', '\\t')
    )
    return f'"{escaped}"'


swift_names = ', '.join(f'{swift_str(k)}: {swift_str(v)}' for k, v in states.items())
swift_modes = ', '.join(swift_str(m['id']) for m in modes)
swift_mode_labels = ', '.join(swift_str(m['label']) for m in modes)

source = (root / 'mac/desktop/main.swift').read_text(encoding='utf-8').split('let delegate = AppDelegate()')[0]
harness = f'''
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let d = AppDelegate()
d.makeWindow(); d.makeMenu(); d.makeMainMenu()
assert(d.statusItem.menu!.items.last!.title == {swift_str(labels['quit'])})
assert(d.statusItem.menu!.items.last!.action == #selector(AppDelegate.quitAll))
assert(NSApp.mainMenu!.items.first!.submenu!.items.last!.title == {swift_str(labels['quit'])})
assert(NSApp.mainMenu!.items.first!.submenu!.items.last!.action == #selector(AppDelegate.quitAll))
assert(d.applicationShouldTerminate(app) == .terminateNow) // Secondary instance never stops the primary service.
assert(d.updateMenuItems.count == 2)
assert(d.updateMenuItems.allSatisfy {{ $0.title == {swift_str(labels['checkUpdates'])} && $0.target === d.updaterController }})
assert(d.statusItem.menu!.items.contains {{ $0.title == {swift_str(labels['showWindow'])} && $0.action == #selector(AppDelegate.showWindow) }})
assert(d.menuStart.title == {swift_str(labels['start'])})
assert(d.menuStop.title == {swift_str(labels['stop'])})
assert(d.menuRestart.title == {swift_str(labels['restart'])})
assert(d.actionButtons.contains {{ $0.action == #selector(AppDelegate.start) && $0.title == {swift_str(labels['start'])} }})
assert(d.actionButtons.contains {{ $0.action == #selector(AppDelegate.stop) && $0.title == {swift_str(labels['stop'])} }})
assert(d.actionButtons.contains {{ $0.action == #selector(AppDelegate.restart) && $0.title == {swift_str(labels['restart'])} }})
assert(d.actionButtons.contains {{ $0.action == #selector(AppDelegate.flash) && $0.title == {swift_str(labels['flash'])} }})
assert(d.actionButtons.contains {{ $0.action == #selector(AppDelegate.configure) && $0.title == {swift_str(labels['apply'])} }})
assert(d.mode.itemTitles == [{swift_mode_labels}])
let names = [{swift_names}]
let backends = [{swift_modes}]
var count = 0
for appearance in [NSAppearance.Name.aqua, .darkAqua] {{
 d.window.appearance = NSAppearance(named: appearance)
 for (modeIndex, backend) in backends.enumerated() {{
  d.modeInitialized = false
  for (state, title) in names {{
   let busy = ["flashing", "restarting"].contains(state)
   let hasUSB = state != "waiting"
   let payload: [String: Any] = ["state":state, "busy":busy, "config":["serial":"S3-TEST", "mode":backend, "enabled":state != "stopped"], "serverVersion":"0.4.0", "firmware":"blewright-s3/0.2", "rpcAddress":"127.0.0.1:8766", "devices":hasUSB ? [["serial":"S3-TEST", "path":"/dev/cu.test"]] : [], "logs":state == "ready" ? ["服务已启动", "测试日志"] : [], "error":state == "error" ? "设备响应超时，请重新接入 USB。" : ""]
   d.render(payload)
   d.window.setContentSize(NSSize(width: 1000, height: 758))
   d.window.contentView!.layoutSubtreeIfNeeded()
   assert(d.stateLabel.stringValue == title)
   assert(d.sidebarStatus.stringValue == title)
   assert(d.menuStatus.title == title)
   assert(d.mode.indexOfSelectedItem == modeIndex)
   for b in d.actionButtons {{
    let expected = b.action == #selector(AppDelegate.start) ? (!busy && state == "stopped") : b.action == #selector(AppDelegate.stop) ? (!busy && state != "stopped") : (b.action == #selector(AppDelegate.restart) || b.action == #selector(AppDelegate.flash)) ? (!busy && hasUSB) : !busy
    assert(b.isEnabled == expected)
   }}
   assert(d.menuStart.isEnabled == (!busy && state == "stopped"))
   assert(d.menuStop.isEnabled == (!busy && state != "stopped"))
   assert(d.device.isEnabled == !busy && d.mode.isEnabled == !busy)
   assert(d.menuRestart.isEnabled == (!busy && hasUSB))
   assert(d.errorLabel.isHidden == (state != "error"))
   assert(d.logEmptyLabel.isHidden == (state == "ready"))
   assert(d.logs.string == (state == "ready" ? "服务已启动\\n测试日志" : ""))
   let root = d.window.contentView!
   for view in d.actionButtons + [d.device, d.mode] {{
    let rect = view.convert(view.bounds, to: root)
    assert(root.bounds.contains(rect), "Control clipped: \\(rect)")
   }}
   assert(d.logs.enclosingScrollView!.frame.height >= 85)
   count += 1
  }}
 }}
}}
// Polling must preserve an unsaved mode choice and USB selection.
d.mode.selectItem(at: 0)
d.render(["state":"ready", "config":["serial":"A", "mode":"esp32-controlled"], "devices":[["serial":"A", "path":"a"],["serial":"B", "path":"b"]]])
d.device.selectItem(at: 1)
d.render(["state":"ready", "config":["serial":"A", "mode":"esp32-controlled"], "devices":[["serial":"A", "path":"a2"],["serial":"B", "path":"b2"]]])
assert(d.mode.indexOfSelectedItem == 0)
assert(d.device.selectedItem?.representedObject as? String == "B")
assert(d.selectedMaintenanceRequest("flash")?["serial"] as? String == "B")
assert(d.selectedMaintenanceRequest("restart")?["serial"] as? String == "B")
assert(d.menuRestart.isEnabled)
for enabled in [true, false] {{
 for state in ["waiting", "starting", "ready", "stopped", "error"] {{
  for pending in [true, false] {{
   d.requestPending = pending
   d.render(["state":state, "config":["serial":"A", "enabled":enabled], "devices":[]])
   assert(d.menuStart.isEnabled == (!pending && !enabled))
   assert(d.menuStop.isEnabled == (!pending && enabled))
   assert(d.selectedMaintenanceRequest("flash") == nil)
  }}
 }}
}}
print("PASS: \\(count) state × mode × appearance render cases; minimum-size bounds, busy controls, logs, errors, menu status, unsaved selection retention")
'''
with tempfile.TemporaryDirectory(prefix='blewright-render-') as tmp:
    entry = Path(tmp) / 'main.swift'
    entry.write_text(source + harness, encoding='utf-8')
    binary = Path(tmp) / 'verify'
    subprocess.run(['xcrun', 'swiftc', '-swift-version', '5', str(entry), str(root / 'mac/desktop/Design.swift'), '-framework', 'AppKit', '-F', str(root / 'dist/sparkle'), '-framework', 'Sparkle', '-Xlinker', '-rpath', '-Xlinker', str(root / 'dist/sparkle'), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
