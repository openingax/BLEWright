"""Lifecycle regression against a running auto helper and user's API 35 emulator.
Only app/process lifecycle and workstation stop/start; no peripheral connection/write.
"""
import argparse,json,subprocess,time,socket
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument('--serial',required=True);p.add_argument('--reboot',action='store_true');args=p.parse_args()
ADB=[str(Path.home()/'Library/Android/sdk/platform-tools/adb'),'-s',args.serial]
PACKAGE='space.nomoloop.blewright.explorer'
STATUS=Path.home()/'Library/Application Support/BLEWright/android/status.json'
def adb(*items):return subprocess.run([*ADB,*items],capture_output=True,text=True,timeout=15).stdout.strip()
def pid():return adb('shell','pidof',PACKAGE)
def request(action):
 with socket.socket(socket.AF_UNIX) as s:
  s.settimeout(5);s.connect('/var/run/blewright/control.sock');s.sendall((json.dumps({'apiVersion':1,'action':action})+'\n').encode());r=json.loads(s.makefile('rb').readline());assert r['ok'],r;return r['result']
def wait(check,description,timeout=45):
 end=time.monotonic()+timeout
 while time.monotonic()<end:
  try:
   if check(): print('PASS:',description,flush=True);return
  except (OSError,ValueError):pass
  time.sleep(.5)
 raise AssertionError(description)
def connected():
 s=json.loads(STATUS.read_text());return time.time()-s['updated']<5 and args.serial+'：蓝牙已接通' in s['message'] and bool(pid())
assert adb('shell','getprop','ro.kernel.qemu')=='1'
wait(lambda: request('status')['state']=='ready','workstation ready before test',timeout=60)
wait(connected,'automatically launched and injected')
first=pid();time.sleep(3);assert first==pid();print('PASS: healthy app not repeatedly relaunched',flush=True)
adb('shell','am','force-stop',PACKAGE)
wait(lambda:not pid() and '等待重新打开' in json.loads(STATUS.read_text())['message'],'app close waits for user reopen')
adb('shell','am','start','-n',PACKAGE+'/.MainActivity')
wait(lambda:connected() and pid()!=first,'reopened app automatically reconnected')
try:
 request('stop');wait(lambda: not pid() and not request('status')['busy'],'service stop closes old injected app')
 request('start');wait(connected,'service recovery automatically reconnects',timeout=60)
finally:
 wait(lambda:not request('status')['busy'],'workstation maintenance finished')
 if not request('status')['config']['enabled']:request('start')
if args.reboot:
 old=adb('shell','cat','/proc/sys/kernel/random/boot_id');adb('reboot')
 wait(lambda:adb('shell','getprop','sys.boot_completed')=='1' and adb('shell','cat','/proc/sys/kernel/random/boot_id')!=old,'emulator reboot completed',timeout=90)
 wait(connected,'emulator reboot prepares debug server and reconnects',timeout=90)
print('PASS: all requested auto-connect lifecycle cases',flush=True)
