"""Exercise real launchd socket activation without changing the installed system service."""
import json,os,plistlib,socket,subprocess,tempfile,time
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
label='dev.blewright.quit-test';target=f'gui/{os.getuid()}/{label}'
def request(path,action):
 with socket.socket(socket.AF_UNIX) as s:
  s.settimeout(25);s.connect(str(path));s.sendall((json.dumps({'apiVersion':1,'action':action})+'\n').encode());return json.loads(s.makefile('rb').readline())
def wait(check):
 for _ in range(100):
  if check():return
  time.sleep(.1)
 raise AssertionError('Timed out')
def running():
 r=subprocess.run(['launchctl','print',target],capture_output=True,text=True)
 return '\n\tpid = ' in r.stdout
with tempfile.TemporaryDirectory(prefix='bw-full-quit-') as tmp:
 d=Path(tmp);path=d/'control.sock';state=d/'state';state.mkdir()
 (state/'config.json').write_text(json.dumps({'serial':'TEST','enabled':False,'mode':'esp32'}))
 plist=d/'job.plist'
 plist.write_bytes(plistlib.dumps({'Label':label,'ProgramArguments':[str(ROOT/'.venv/bin/python'),str(ROOT/'mac/manager/manager.py'),'--state',str(state),'--socket',str(path),'--launchd'],'Sockets':{'Control':{'SockPathName':str(path),'SockPathMode':438}},'StandardErrorPath':str(d/'error.log')}))
 subprocess.run(['launchctl','bootstrap',f'gui/{os.getuid()}',str(plist)],check=True)
 try:
  wait(path.exists);assert not running();print('PASS: no manager process before demand',flush=True)
  for mode in ('esp32','esp32-scan','esp32-controlled'):
   for enabled in (False,True):
    (state/'config.json').write_text(json.dumps({'serial':'ABSENT-TEST','enabled':enabled,'mode':mode}))
    response=request(path,'status');assert response['ok'],response
    assert response['result']['config']['enabled']==enabled
    assert running()
    response=request(path,'shutdown');assert response=={'ok':True,'result':{'stopped':True}},response
    wait(lambda:not running());time.sleep(.7);assert not running()
    assert path.exists(),'launchd socket must survive process exit'
    assert json.loads((state/'config.json').read_text())['enabled']==enabled
    print('PASS:',mode,enabled,'full exit, no auto-restart, demand reopen, enabled preference preserved',flush=True)
 finally:subprocess.run(['launchctl','bootout',target],capture_output=True)
