#define AppName "OneTalk"
#define AppVersion "1.0.0"
#define AppPublisher "OneTalk"
#define AppExeName "OneTalk.exe"

[Setup]
AppId={{72A573D0-12AE-4E92-A7B6-9E49498A0BE7}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={localappdata}\Programs\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist\installer
OutputBaseFilename=OneTalk-Windows-Setup-{#AppVersion}
SetupIconFile=..\src\onetalk\web\static\icon.ico
UninstallDisplayIcon={app}\{#AppExeName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
CloseApplicationsFilter={#AppExeName}
RestartApplications=no
UsePreviousAppDir=yes
UsePreviousTasks=yes
VersionInfoVersion={#AppVersion}.0
VersionInfoCompany={#AppPublisher}
VersionInfoDescription=OneTalk Windows 语音输入桌面应用
VersionInfoProductName={#AppName}
VersionInfoProductVersion={#AppVersion}

[Languages]
Name: "chinesesimp"; MessagesFile: "ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "快捷方式："

[Files]
Source: "..\dist\OneTalk\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "MicrosoftEdgeWebView2RuntimeInstallerX64.exe"; DestDir: "{tmp}"; Flags: deleteafterinstall

[Icons]
Name: "{group}\OneTalk"; Filename: "{app}\{#AppExeName}"
Name: "{autodesktop}\OneTalk"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
Filename: "{tmp}\MicrosoftEdgeWebView2RuntimeInstallerX64.exe"; Parameters: "/silent /install"; StatusMsg: "正在安装 Microsoft WebView2 运行环境..."; Check: not IsWebView2Installed; AfterInstall: VerifyWebView2Install; Flags: waituntilterminated
Filename: "{app}\{#AppExeName}"; Description: "启动 OneTalk"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}"

[Code]
function IsWebView2Installed: Boolean;
var
  Version: String;
  ClientKey: String;
begin
  ClientKey := 'Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';
  Result :=
    (RegQueryStringValue(HKCU, ClientKey, 'pv', Version) and (Version <> '')) or
    (RegQueryStringValue(HKLM32, ClientKey, 'pv', Version) and (Version <> ''));
end;

procedure VerifyWebView2Install;
begin
  if not IsWebView2Installed then
    RaiseException('Microsoft WebView2 Runtime 安装失败，OneTalk 无法启动。');
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
  Attempts: Integer;
begin
  Result := '';
  if not FileExists(ExpandConstant('{app}\{#AppExeName}')) then
    Exit;

  Exec(
    ExpandConstant('{app}\{#AppExeName}'),
    '--shutdown-for-update',
    '',
    SW_HIDE,
    ewWaitUntilTerminated,
    ResultCode
  );
  Attempts := 0;
  while CheckForMutexes('Local\OneTalk.Windows.Desktop') and (Attempts < 100) do
  begin
    Sleep(100);
    Attempts := Attempts + 1;
  end;
  if CheckForMutexes('Local\OneTalk.Windows.Desktop') then
    Result := 'OneTalk 正在运行且未能安全退出，请从托盘退出后重试安装。';
end;
