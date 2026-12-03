; Cleave installer (Inno Setup 6). Built by the GitHub workflow:
;   iscc /DAppVersion=1.6.0 installer\Cleave.iss   ->  dist\Cleave-setup.exe
; Installs for the current user by default (no admin rights), or for everyone
; if the user picks that. Settings and the download list live in %APPDATA%\Cleave.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{36AA1A7D-84CB-4BDA-8EB1-85DB8ED4DF18}
AppName=Cleave
AppVersion={#AppVersion}
AppVerName=Cleave {#AppVersion}
AppPublisher=drewtrobinson
AppPublisherURL=https://github.com/drewtrobinson/cleave
AppSupportURL=https://github.com/drewtrobinson/cleave/issues
AppUpdatesURL=https://github.com/drewtrobinson/cleave/releases
DefaultDirName={autopf}\Cleave
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=commandline dialog
OutputDir=..\dist
OutputBaseFilename=Cleave-setup
SetupIconFile=..\cleave\cleave.ico
UninstallDisplayIcon={app}\Cleave.exe
UninstallDisplayName=Cleave
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=force
RestartApplications=no
VersionInfoVersion={#AppVersion}
VersionInfoProductName=Cleave
VersionInfoProductVersion={#AppVersion}
VersionInfoDescription=Cleave download manager setup
; shown before installing: what Cleave connects to (SignPath Foundation asks for this)
InfoBeforeFile=..\PRIVACY.txt

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "startup"; Description: "Start Cleave in the background when I sign in"; GroupDescription: "When Windows starts:"; Flags: unchecked

[InstallDelete]
; old copies of the extension, so removed files don't linger
Type: filesandordirs; Name: "{app}\Browser Extension"

[Files]
Source: "..\dist\Cleave.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "cleave-installed"; DestDir: "{app}"; Flags: ignoreversion
Source: "README.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"; Flags: ignoreversion
Source: "..\PRIVACY.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\extension\*"; DestDir: "{app}\Browser Extension"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Cleave"; Filename: "{app}\Cleave.exe"; Comment: "Download manager"
Name: "{autodesktop}\Cleave"; Filename: "{app}\Cleave.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "Cleave"; ValueData: """{app}\Cleave.exe"" --background"; Tasks: startup; Flags: uninsdeletevalue

[Run]
Filename: "{app}\Cleave.exe"; Description: "Start Cleave"; Flags: nowait postinstall skipifsilent
Filename: "{app}\Browser Extension"; Description: "Open the browser extension folder (to add Cleave to Chrome or Edge)"; Flags: postinstall shellexec skipifsilent unchecked
; an update installed in the background starts Cleave again
Filename: "{app}\Cleave.exe"; Parameters: "--after-update"; Flags: nowait; Check: WizardSilent

[UninstallDelete]
Type: files; Name: "{app}\Cleave.exe.old"
Type: files; Name: "{app}\Cleave.exe.old2"
Type: files; Name: "{app}\Cleave.exe.new"
Type: dirifempty; Name: "{app}"

[Code]
const
  RunKey = 'Software\Microsoft\Windows\CurrentVersion\Run';

{ Ask a running Cleave to save its download list and close. }
procedure QuitCleave(const Exe: String);
var
  Code: Integer;
begin
  if FileExists(Exe) then
    Exec(Exe, '--quit', '', SW_HIDE, ewWaitUntilTerminated, Code);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  QuitCleave(ExpandConstant('{app}\Cleave.exe'));
  Result := '';
end;

function InitializeUninstall(): Boolean;
begin
  QuitCleave(ExpandConstant('{app}\Cleave.exe'));
  Result := True;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Cmd: String;
begin
  if CurUninstallStep = usUninstall then
  begin
    { Cleave's own "start when I sign in" setting points at this copy: remove it too }
    if RegQueryStringValue(HKCU, RunKey, 'Cleave', Cmd) then
      if Pos(Lowercase(ExpandConstant('{app}')), Lowercase(Cmd)) > 0 then
        RegDeleteValue(HKCU, RunKey, 'Cleave');
  end;
  if (CurUninstallStep = usPostUninstall) and not UninstallSilent then
    if DirExists(ExpandConstant('{userappdata}\Cleave')) then
      if MsgBox('Also delete your Cleave settings and download list?' + #13#10 +
                'Files you downloaded are not touched either way.',
                mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(ExpandConstant('{userappdata}\Cleave'), True, True, True);
end;
