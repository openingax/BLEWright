#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
base="$PWD"
# Compile and package the same agent used by the CLI, plus its matching server.
npm run build:android
.venv/bin/python android/explorer/build.py
if [[ -f dist/frida-server-arm64 ]]; then
  frida_server="dist/frida-server-arm64"
elif [[ -f dist/frida-server ]]; then
  frida_server="dist/frida-server"
else
  echo '缺少配套 dist/frida-server-arm64 或 dist/frida-server（需与 frida==17.5.1 匹配）'
  exit 1
fi
adb_source="${ANDROID_SDK_ROOT:-$HOME/Library/Android/sdk}/platform-tools/adb"
[[ -x "$adb_source" ]] || { echo '缺少 Android platform-tools/adb'; exit 1; }
version=$(.venv/bin/python -c 'import json; print(json.load(open("mac/packaging/release.json"))["version"])')
bash mac/packaging/prepare-sparkle.sh
arch=$(uname -m)
[[ "$arch" == arm64 ]] || { echo '当前包仅支持 Apple Silicon，请在 arm64 Mac 构建'; exit 1; }
stage="$base/dist/mac-pkg-root"
build="$base/dist/mac-build"
mkdir -p "$build"
# Download a pinned official standalone runtime; no Homebrew dependency on end-user Macs.
node_version=v26.13.0
archive="node-$node_version-darwin-arm64.tar.gz"
if [[ ! -f "$build/$archive" ]]; then
  curl -fL "https://nodejs.org/dist/$node_version/$archive" -o "$build/$archive"
fi
curl -fsSL "https://nodejs.org/dist/$node_version/SHASUMS256.txt" -o "$build/SHASUMS256.txt"
(cd "$build"; awk -v name="$archive" '$2 == name' SHASUMS256.txt > node.sha256; test -s node.sha256; shasum -a 256 -c node.sha256)
rm -rf "$stage"
app="$stage/Applications/BLEWright.app"
support="$stage/Library/Application Support/BLEWright"
mkdir -p "$app/Contents/MacOS" "$support/runtime" "$support/resources" "$stage/Library/LaunchDaemons" "$stage/Library/LaunchAgents"
xcrun swiftc -swift-version 5 -O -target arm64-apple-macosx13.0 mac/desktop/main.swift mac/desktop/Design.swift -framework AppKit -F dist/sparkle -framework Sparkle -Xlinker -rpath -Xlinker @executable_path/../Frameworks -o "$app/Contents/MacOS/BLEWright"
mkdir -p "$app/Contents/Resources" "$app/Contents/Frameworks"
ditto dist/sparkle/Sparkle.framework "$app/Contents/Frameworks/Sparkle.framework"
cp mac/desktop/Resources/AppIcon.icns "$app/Contents/Resources/"
cat > "$app/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?><!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd"><plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>dev.blewright.mac</string><key>CFBundleName</key><string>BLEWright</string>
<key>CFBundleIconFile</key><string>AppIcon</string>
<key>CFBundleExecutable</key><string>BLEWright</string><key>CFBundlePackageType</key><string>APPL</string>
<key>LSMinimumSystemVersion</key><string>13.0</string><key>LSUIElement</key><true/>
</dict></plist>
PLIST
.venv/bin/python - "$app/Contents/Info.plist" <<'PYINFO'
import json, plistlib, sys
from pathlib import Path
release = json.loads(Path('mac/packaging/release.json').read_text())
p = Path(sys.argv[1]); info = plistlib.loads(p.read_bytes())
info.update(CFBundleShortVersionString=release['version'], CFBundleVersion=release['build'],
    SUFeedURL=f"https://github.com/{release['publicRepository']}/releases/latest/download/appcast.xml",
    SUPublicEDKey=release['publicKey'], SURequireSignedFeed=True, SUVerifyUpdateBeforeExtraction=True,
    SUEnableAutomaticChecks=True, SUAutomaticallyUpdate=False, SUSendProfileInfo=False)
p.write_bytes(plistlib.dumps(info))
PYINFO
.venv/bin/python -m PyInstaller --noconfirm --clean --onedir --name BLEWrightRuntime \
 --distpath "$build/frozen" --workpath "$build/pyinstaller" --specpath "$build" \
 --paths mac/manager --hidden-import serial --hidden-import serial.tools.list_ports \
 --hidden-import serial_client --paths firmware/tools --exclude-module esptool \
 --exclude-module espefuse --exclude-module espsecure --exclude-module esp_rfc2217_server \
 --collect-all frida mac/manager/entry.py > "$build/pyinstaller.log" 2>&1
if find "$build/frozen/BLEWrightRuntime" -iname '*esptool*' | grep -q .; then
  echo 'BLEWrightRuntime 冻结产物中不得包含 GPLv2 组件 esptool'
  exit 1
fi
cp -R "$build/frozen/BLEWrightRuntime/." "$support/runtime/"
# Package GPLv2 esptool as a separate executable directory so its license boundary stays isolated.
printf 'import esptool\nesptool._main()\n' > "$build/esptool_entry.py"
.venv/bin/python -m PyInstaller --noconfirm --clean --onedir --name esptool \
 --distpath "$build/frozen" --workpath "$build/pyinstaller-esptool" --specpath "$build" \
 --collect-all esptool "$build/esptool_entry.py" > "$build/pyinstaller-esptool.log" 2>&1
mkdir -p "$support/runtime/esptool-cli"
cp -R "$build/frozen/esptool/." "$support/runtime/esptool-cli/"
ln -s esptool-cli/esptool "$support/runtime/esptool"
.venv/bin/python - "$support/runtime/ESPTOOL-LICENSE.txt" <<'PYLIC'
import importlib.metadata, pathlib, sys
dist = importlib.metadata.distribution('esptool')
files = [
    f for f in (dist.files or [])
    if '.dist-info/' in f.as_posix() and any(k in f.name.lower() for k in ('license', 'copying'))
]
if not files:
    raise SystemExit('未在 esptool dist-info 中找到许可证文件')
files.sort(key=lambda f: (len(f.parts), f.as_posix()))
pathlib.Path(sys.argv[1]).write_text(dist.locate_file(files[0]).read_text(encoding='utf-8'), encoding='utf-8')
PYLIC
tar -xzf "$build/$archive" -C "$build"
cp "$build/node-$node_version-darwin-arm64/bin/node" "$support/runtime/node"
cp "$build/node-$node_version-darwin-arm64/LICENSE" "$support/runtime/NODE-LICENSE"
mkdir -p "$support/resources/mac"
mkdir -p "$support/resources/mac/packaging"
cp mac/packaging/release.json "$support/resources/mac/packaging/"
cp -R mac/service mac/backends "$support/resources/mac/"
find "$support/resources/mac" -name '*.md' -delete
cp -R protocol "$support/resources/"
mkdir -p "$support/resources/android/launcher" "$support/resources/android/explorer" "$support/resources/android/tools" "$support/resources/dist/android/explorer"
cp android/launcher/*.py "$support/resources/android/launcher/"
cp android/explorer/run_workstation.py "$support/resources/android/explorer/"
cp dist/android/agent.js "$support/resources/dist/android/"
cp dist/android/explorer/blewright-explorer.apk "$support/resources/dist/android/explorer/"
cp "$frida_server" "$support/resources/android/tools/frida-server-arm64"
ln -s frida-server-arm64 "$support/resources/android/tools/frida-server"
cp "$adb_source" "$support/resources/android/tools/adb"
cp "$(dirname "$adb_source")/NOTICE.txt" "$support/resources/android/tools/ADB-NOTICE.txt"
chmod 755 "$support/resources/android/tools/adb" "$support/resources/android/tools/frida-server-arm64"
codesign --force --options runtime --sign "${APPLICATION_IDENTITY:--}" "$support/resources/android/tools/adb"

mkdir -p "$support/resources/firmware/tools" "$support/resources/firmware/release"
cp firmware/tools/serial_client.py "$support/resources/firmware/tools/"
.venv/bin/python - "$support/resources/firmware/release" <<'PY'
import hashlib,json,pathlib,shutil,sys
out=pathlib.Path(sys.argv[1]); source=pathlib.Path('firmware/build')
files=[]
for offset,name in json.loads((source/'flasher_args.json').read_text())['flash_files'].items():
    src=source/name; dest=out/src.name; shutil.copy2(src,dest)
    files.append(dict(offset=offset,file=dest.name,sha256=hashlib.sha256(dest.read_bytes()).hexdigest()))
(out/'manifest.json').write_text(json.dumps(dict(chip='esp32s3',files=files),indent=2))
PY
find "$support/resources" -name __pycache__ -type d -exec rm -rf {} +
cp mac/packaging/dev.blewright.daemon.plist "$stage/Library/LaunchDaemons/"
cp mac/packaging/dev.blewright.agent.plist "$stage/Library/LaunchAgents/"
# Developer ID identities can be supplied for distribution; otherwise make a local ad-hoc build.
identity="${APPLICATION_IDENTITY:--}"
sparkle="$app/Contents/Frameworks/Sparkle.framework/Versions/B"
for helper in "$sparkle/XPCServices/Downloader.xpc" "$sparkle/XPCServices/Installer.xpc" "$sparkle/Autoupdate" "$sparkle/Updater.app"; do
  codesign --force --options runtime --timestamp --sign "$identity" "$helper"
done
codesign --force --options runtime --timestamp --sign "$identity" "$app/Contents/Frameworks/Sparkle.framework"
codesign --force --options runtime --timestamp --sign "$identity" "$app"
codesign --verify --deep --strict "$app"
codesign --force --options runtime --entitlements mac/packaging/node.entitlements --sign "$identity" "$support/runtime/node"
# PyInstaller signs nested runtime libraries; signing with a Developer ID requires rebuilding with that identity.
if [[ "$identity" != - ]]; then
  find "$support/runtime" -type f \( -name '*.dylib' -o -name '*.so' -o -name 'Python' -o -name 'BLEWrightRuntime' -o -name 'esptool' \) -exec codesign --force --options runtime --timestamp --sign "$identity" {} \;
  find "$support/runtime" -type d -name '*.framework' -exec codesign --force --options runtime --timestamp --sign "$identity" {} \;
fi
chmod -R go-w "$stage"
pkgbuild --analyze --root "$stage" "$build/components.plist"
/usr/libexec/PlistBuddy -c 'Set :0:BundleIsRelocatable false' "$build/components.plist"
pkgbuild --root "$stage" --component-plist "$build/components.plist" --scripts mac/packaging/scripts --identifier dev.blewright.pkg --version "$version" --install-location / --ownership recommended "$build/component.pkg"
cat > "$build/distribution.xml" <<XML
<installer-gui-script minSpecVersion="2"><title>BLEWright</title><options customize="never" require-scripts="false" hostArchitectures="arm64"/><domains enable_localSystem="true" enable_currentUserHome="false" enable_anywhere="false"/><allowed-os-versions><os-version min="13.0"/></allowed-os-versions><choices-outline><line choice="default"/></choices-outline><choice id="default" visible="false"><pkg-ref id="dev.blewright.pkg"/></choice><pkg-ref id="dev.blewright.pkg" version="$version">component.pkg</pkg-ref></installer-gui-script>
XML
productbuild --distribution "$build/distribution.xml" --package-path "$build" "$base/dist/BLEWright-$version-arm64.pkg"
if [[ -n "${INSTALLER_IDENTITY:-}" ]]; then
  productsign --sign "$INSTALLER_IDENTITY" "$base/dist/BLEWright-$version-arm64.pkg" "$base/dist/BLEWright-$version-arm64-signed.pkg"
fi
printf '输出：%s\n' "$base/dist/BLEWright-$version-arm64.pkg"
