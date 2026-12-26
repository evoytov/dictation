; Inno Setup: установщик «Диктовки» (без моделей, периользовательская установка без админа)

#define MyAppName "Диктовка"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "Локальная диктовка"
#define MyAppExeName "Dictation.exe"

[Setup]
AppId={{7C1D9F0A-4B2E-4E63-9F77-2A6D5B8C1E34}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\Dictation
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=dist_installer
OutputBaseFilename=DictationSetup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
SetupIconFile=dictation.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
CloseApplications=yes
RestartApplications=no
AllowNoIcons=yes

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "Создать ярлык на рабочем столе"; GroupDescription: "Ярлыки:"
Name: "autostart"; Description: "Запускать вместе с Windows"; GroupDescription: "Автозапуск:"

[Files]
Source: "dist\Dictation\*"; DestDir: "{app}"; Excludes: "config.json,dictation.log,requests\*,*.log,__pycache__"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon
Name: "{userstartup}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: autostart

[Run]
Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Description: "Запустить {#MyAppName}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}\requests"
Type: files; Name: "{app}\config.json"
Type: files; Name: "{app}\dictation.log*"

[Code]
{ Перед установкой и удалением закрываем работающую «Диктовку»: она живёт в трее без окна,
  поэтому Restart Manager её не видит, а файлы держит. }
procedure KillRunning();
var
  ResultCode: Integer;
begin
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM Dictation.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(400);
end;

{ Пункт «Расшифровать в текст» в правом клике проводника — ставим сразу при установке,
  чтобы у получателя работал из коробки (и указывал на установленный exe). }
const
  ExtCount = 14;

{ В Inno Script нет константных массивов строк — список расширений через case. }
function ExtAt(i: Integer): String;
begin
  case i of
    0: Result := '.mp3';
    1: Result := '.wav';
    2: Result := '.m4a';
    3: Result := '.aac';
    4: Result := '.ogg';
    5: Result := '.opus';
    6: Result := '.flac';
    7: Result := '.wma';
    8: Result := '.mp4';
    9: Result := '.mkv';
    10: Result := '.mov';
    11: Result := '.avi';
    12: Result := '.webm';
  else
    Result := '.m4v';
  end;
end;

procedure WriteContextMenu();
var
  i: Integer;
  Base, Cmd: String;
begin
  for i := 0 to ExtCount - 1 do
  begin
    Base := 'Software\Classes\SystemFileAssociations\' + ExtAt(i) + '\shell\HermesDictation';
    Cmd := '"' + ExpandConstant('{app}\Dictation.exe') + '" --transcribe "%1"';
    RegWriteStringValue(HKEY_CURRENT_USER, Base, '', 'Расшифровать в текст (Диктовка)');
    RegWriteStringValue(HKEY_CURRENT_USER, Base, 'Icon', ExpandConstant('{app}\Dictation.exe'));
    RegWriteStringValue(HKEY_CURRENT_USER, Base + '\command', '', Cmd);
  end;
end;

procedure RemoveContextMenu();
var
  i: Integer;
  Base: String;
begin
  for i := 0 to ExtCount - 1 do
  begin
    Base := 'Software\Classes\SystemFileAssociations\' + ExtAt(i) + '\shell\HermesDictation';
    RegDeleteKeyIncludingSubkeys(HKEY_CURRENT_USER, Base);
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
    WriteContextMenu();
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  KillRunning();
  Result := '';
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
  begin
    KillRunning();
    RemoveContextMenu();
  end;
end;
