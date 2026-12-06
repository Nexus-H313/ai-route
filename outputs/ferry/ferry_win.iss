#ifndef MyAppVersion
  #define MyAppVersion "0.4.0"
#endif
#ifndef MySourceDir
  #define MySourceDir "..\..\dist\Ferry"
#endif
#ifndef MyOutputDir
  #define MyOutputDir "..\..\dist"
#endif
#ifndef MyOutputBaseFilename
  #define MyOutputBaseFilename "ferry-windows-x86_64-setup"
#endif

[Setup]
AppId={{B8C2F49A-7D4E-4B18-9F83-2A6E1C04F3E1}
AppName=Ferry
AppVersion={#MyAppVersion}
AppVerName=Ferry {#MyAppVersion}
AppPublisher=Ferry
AppPublisherURL=https://github.com/Nexus-H313/ai-route
AppSupportURL=https://github.com/Nexus-H313/ai-route/issues
DefaultDirName={localappdata}\Programs\Ferry
DefaultGroupName=Ferry
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
SetupIconFile=ferry.ico
UninstallDisplayIcon={app}\Ferry.exe
UninstallDisplayName=Ferry
CloseApplications=yes
RestartApplications=no
OutputDir={#MyOutputDir}
OutputBaseFilename={#MyOutputBaseFilename}

[Languages]
#ifdef UseChinese
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
#else
Name: "english"; MessagesFile: "compiler:Default.isl"
#endif

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式 (Create a desktop shortcut)"; GroupDescription: "快捷方式 (Shortcuts):"

[Files]
Source: "{#MySourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Ferry"; Filename: "{app}\Ferry.exe"; IconFilename: "{app}\Ferry.exe"
Name: "{autodesktop}\Ferry"; Filename: "{app}\Ferry.exe"; IconFilename: "{app}\Ferry.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Ferry.exe"; Description: "立即启动 Ferry (Launch Ferry)"; Flags: nowait postinstall skipifsilent
Filename: "{app}\Ferry.exe"; Flags: nowait skipifnotsilent; Check: ShouldRelaunchAfterSilent

[UninstallRun]
Filename: "{app}\Ferry.exe"; Parameters: "--uninstall-cleanup"; RunOnceId: "FerryUninstallCleanup"; Flags: runhidden waituntilterminated skipifdoesntexist

[Code]
procedure StopFerryProcesses(const TargetDir: string);
var
  ResultCode: Integer;
  EscDir, Cmd: string;
begin
  EscDir := TargetDir;
  StringChangeEx(EscDir, '''', '''''', True);
  Cmd :=
    '-NoProfile -NonInteractive -WindowStyle Hidden -Command "' +
    '$dir = ''' + EscDir + '''; ' +
    'Get-Process Ferry -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue; ' +
    'Get-Process mihomo, sing-box -ErrorAction SilentlyContinue | ' +
    'Where-Object { $_.Path -and ($_.Path.StartsWith($dir, [System.StringComparison]::OrdinalIgnoreCase) -or $_.Path -like ''*\_internal\runtime\mihomo.exe'' -or $_.Path -like ''*\_internal\runtime\sing-box.exe'') } | ' +
    'Stop-Process -Force -ErrorAction SilentlyContinue; ' +
    'Start-Sleep -Milliseconds 500"';
  Exec('powershell.exe', Cmd, '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

function ShouldRelaunchAfterSilent(): Boolean;
begin
  Result := ExpandConstant('{param:RELAUNCH|0}') = '1';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ExePath: string;
  ResultCode: Integer;
begin
  if not ShouldRelaunchAfterSilent() then
  begin
    ExePath := ExpandConstant('{app}\Ferry.exe');
    if FileExists(ExePath) then
    begin
      Exec(ExePath, '--release-proxy', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
    end;
  end;
  StopFerryProcesses(ExpandConstant('{app}'));
  Result := '';
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
  begin
    StopFerryProcesses(ExpandConstant('{app}'));
  end;
end;
