; BLEWright Windows Workstation Installer (Inno Setup 6+)

#ifndef MyAppVersion
  #define MyAppVersion "0.4.3"
#endif

#ifndef MyArch
  #define MyArch "x64"
#endif

#ifndef StageDir
  #define StageDir "..\..\dist\windows-stage\" + MyArch
#endif

#ifndef OutputDir
  #define OutputDir "..\..\dist\windows"
#endif

#ifndef OutputBaseFilename
  #define OutputBaseFilename "BLEWright-" + MyAppVersion + "-win-" + MyArch + "-setup"
#endif

[Setup]
AppId={{7E8C3B64-2B4A-4A59-9D55-8E7A21D9A1B0}
AppName=BLEWright
AppVersion={#MyAppVersion}
AppVerName=BLEWright {#MyAppVersion} ({#MyArch})
AppPublisher=BLEWright
DefaultDirName={autopf}\BLEWright
DefaultGroupName=BLEWright
DisableProgramGroupPage=yes
PrivilegesRequired=admin
OutputDir={#OutputDir}
OutputBaseFilename={#OutputBaseFilename}
SetupIconFile={#StageDir}\app\AppIcon.ico
UninstallDisplayIcon={app}\app\BLEWright.exe
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
CloseApplications=no
RestartApplications=no

#if MyArch == "arm64"
ArchitecturesAllowed=arm64
ArchitecturesInstallIn64BitMode=arm64
#else
  #if VER >= EncodeVer(6,3,0)
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
  #else
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
  #endif
#endif

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式 (Create a desktop shortcut)"; GroupDescription: "附加选项:"
Name: "autostart"; Description: "登录 Windows 时在系统托盘启动 BLEWright"; GroupDescription: "附加选项:"; Flags: checkedonce

[Dirs]
Name: "{commonappdata}\BLEWright"

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\BLEWright"; Filename: "{app}\app\BLEWright.exe"; IconFilename: "{app}\app\AppIcon.ico"
Name: "{autodesktop}\BLEWright"; Filename: "{app}\app\BLEWright.exe"; IconFilename: "{app}\app\AppIcon.ico"; Tasks: desktopicon

[Registry]
Root: HKLM; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "BLEWright"; ValueData: """{app}\app\BLEWright.exe"" --background"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\app\BLEWright.exe"; Description: "启动 BLEWright 工作站"; Flags: nowait postinstall skipifsilent runasoriginaluser

[UninstallDelete]
Type: files; Name: "{commonappdata}\BLEWright\maintenance.log"
Type: files; Name: "{commonappdata}\BLEWright\manager.lock"
Type: files; Name: "{commonappdata}\BLEWright\allow.json"

[Code]
const
  ServiceName = 'BLEWrightService';
  ServiceDisplayName = 'BLEWright Bluetooth Workstation Service';
  // Allow SYSTEM (SY) and Administrators (BA) full service control; grant Interactive Users (IU) SERVICE_START (RP) + query status for UAC-free on-demand wakeup.
  ServiceSddl = 'D:(A;;CCLCSWRPWPDTLOCRRC;;;SY)(A;;CCDCLCSWRPWPDTLOCRSDRCWDWO;;;BA)(A;;CCLCSWRPLORC;;;IU)(A;;CCLCSWLOCRRC;;;SU)';

function ExecHidden(const FileName, Params: String; var ResultCode: Integer): Boolean;
begin
  Result := Exec(FileName, Params, '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

procedure StopExistingProcessesAndService();
var
  ScPath, TaskkillPath: String;
  Code: Integer;
begin
  ScPath := ExpandConstant('{sys}\sc.exe');
  TaskkillPath := ExpandConstant('{sys}\taskkill.exe');

  ExecHidden(TaskkillPath, '/F /IM BLEWright.exe /T', Code);
  if ExecHidden(ScPath, 'query ' + ServiceName, Code) and (Code = 0) then
  begin
    if ExecHidden(ScPath, 'stop ' + ServiceName, Code) and (Code = 0) then
    begin
      Sleep(2000);
    end;
  end;

  ExecHidden(TaskkillPath, '/F /IM BLEWrightRuntime.exe /T', Code);
  ExecHidden(TaskkillPath, '/F /IM esptool.exe /T', Code);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ExistingRuntime: String;
  ResultCode: Integer;
begin
  Result := '';
  ExistingRuntime := ExpandConstant('{app}\runtime\BLEWrightRuntime.exe');
  if FileExists(ExistingRuntime) then
  begin
    if ExecHidden(ExistingRuntime, '--check-idle', ResultCode) then
    begin
      if ResultCode <> 0 then
      begin
        Result := 'BLEWright 正在执行固件刷写或设备维护，请等待当前操作完成后再安装或升级。';
        Exit;
      end;
    end;
  end;

  StopExistingProcessesAndService();
end;

procedure RegisterOrUpdateWindowsService();
var
  ScPath, RuntimeExe, BinPathArg, CreateOrConfigParams: String;
  ResultCode: Integer;
begin
  ScPath := ExpandConstant('{sys}\sc.exe');
  RuntimeExe := ExpandConstant('{app}\runtime\BLEWrightRuntime.exe');
  BinPathArg := '\"' + RuntimeExe + '\" --windows-service';

  CreateOrConfigParams :=
    ' binPath= "' + BinPathArg + '"' +
    ' start= demand' +
    ' obj= LocalSystem' +
    ' DisplayName= "' + ServiceDisplayName + '"';

  if ExecHidden(ScPath, 'query ' + ServiceName, ResultCode) and (ResultCode = 0) then
  begin
    if not ExecHidden(ScPath, 'config ' + ServiceName + CreateOrConfigParams, ResultCode) or (ResultCode <> 0) then
    begin
      RaiseException('更新 BLEWrightService 系统服务配置失败，退出码: ' + IntToStr(ResultCode));
    end;
  end
  else
  begin
    if not ExecHidden(ScPath, 'create ' + ServiceName + CreateOrConfigParams, ResultCode) or (ResultCode <> 0) then
    begin
      RaiseException('创建 BLEWrightService 系统服务失败，退出码: ' + IntToStr(ResultCode));
    end;
  end;

  ExecHidden(ScPath, 'description ' + ServiceName + ' "Manages exclusive ESP32-S3 USB BLE sessions and local RPC for BLEWright."', ResultCode);

  if not ExecHidden(ScPath, 'sdset ' + ServiceName + ' "' + ServiceSddl + '"', ResultCode) or (ResultCode <> 0) then
  begin
    RaiseException('设置 BLEWrightService 按需唤醒权限失败，退出码: ' + IntToStr(ResultCode));
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    RegisterOrUpdateWindowsService();
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  ScPath: String;
  Code: Integer;
begin
  if CurUninstallStep = usUninstall then
  begin
    StopExistingProcessesAndService();
    ScPath := ExpandConstant('{sys}\sc.exe');
    ExecHidden(ScPath, 'delete ' + ServiceName, Code);
    Sleep(500);
  end;
end;
