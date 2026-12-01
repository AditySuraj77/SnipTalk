#define AppVersion "1.0.0"

[Setup]
AppId={{8F4C7B2E-3A91-4D8E-9C12-5B7A2D4F6E10}
AppName=SnipTalk
AppVersion={#AppVersion}
AppVerName=SnipTalk {#AppVersion}
AppPublisher=SnipTalk
DefaultDirName={localappdata}\Programs\SnipTalk
DefaultGroupName=SnipTalk
PrivilegesRequired=lowest
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
DisableProgramGroupPage=yes
OutputDir=..\Output
OutputBaseFilename=SnipTalk-Setup-{#AppVersion}
SetupIconFile=..\assets\sniptalk.ico
UninstallDisplayIcon={app}\SnipTalk.exe
UninstallDisplayName=SnipTalk
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
CloseApplicationsFilter=*.exe,*.dll,*.pyd
RestartApplications=no
VersionInfoVersion={#AppVersion}.0
VersionInfoProductName=SnipTalk
VersionInfoDescription=SnipTalk Installer

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\dist\SnipTalk\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\SnipTalk"; Filename: "{app}\SnipTalk.exe"; IconFilename: "{app}\SnipTalk.exe"
Name: "{userdesktop}\SnipTalk"; Filename: "{app}\SnipTalk.exe"; IconFilename: "{app}\SnipTalk.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\SnipTalk.exe"; Description: "{cm:LaunchProgram,SnipTalk}"; Flags: nowait postinstall skipifsilent runasoriginaluser
