#!/usr/bin/env python3
"""Compile a public-API probe into DEX; does not build/install an APK or start an emulator."""
from pathlib import Path
import os, subprocess, sys
root = Path(__file__).resolve().parent
repo_root = root.parents[1]
launcher_dir = str(repo_root / 'android/launcher')
if launcher_dir not in sys.path:
    sys.path.insert(0, launcher_dir)
from platform_support import build_tool, java_home, jdk_tool, sdk_root

sdk = sdk_root()
java = java_home()
out = repo_root / 'dist/tests/android/probe'
classes = out / 'classes'
classes.mkdir(parents=True, exist_ok=True)
# Remove stale inner classes from previous versions of the probe only.
for item in classes.rglob('*.class'):
    item.unlink()
jar = sdk / 'platforms/android-35/android.jar'
env = {**os.environ, 'JAVA_HOME': str(java)}
subprocess.run([str(jdk_tool('javac', java)), '-encoding', 'UTF-8', '-source', '8', '-target', '8', '-Xlint:-options', '-classpath', str(jar), '-d', str(classes), *map(str, (root / 'probe').rglob('*.java'))], check=True, env=env)
subprocess.run([str(build_tool(sdk, '36.0.0', 'd8')), '--lib', str(jar), '--min-api', '35', '--output', str(out), *map(str, classes.rglob('*.class'))], check=True, env=env)
print(out / 'classes.dex')
