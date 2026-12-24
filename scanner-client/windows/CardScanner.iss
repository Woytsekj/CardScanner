#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

#ifndef BuildDir
  #define BuildDir "dist\windows\CardScanner"
#endif

#ifndef OutputDir
  #define OutputDir "dist\windows"
#endif

#ifndef ConfigExample
  #define ConfigExample "scanner-client\scanner.env.example"
#endif

[Setup]
AppId={{1C3C2A1B-7D5C-4C7A-A9C8-08D61D9B4A21}
AppName=CardScanner Desktop
AppVersion={#AppVersion}
AppPublisher=CardScanner
DefaultDirName={localappdata}\Programs\CardScanner
DefaultGroupName=CardScanner
PrivilegesRequired=lowest
ArchitecturesInstallIn64BitMode=x64
OutputDir={#OutputDir}
OutputBaseFilename=CardScanner-Setup-x64
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\CardScanner.exe
CloseApplications=yes
RestartApplications=no
DisableProgramGroupPage=yes
SetupLogging=yes

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: unchecked

[Files]
Source: "{#BuildDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#ConfigExample}"; DestDir: "{userappdata}\CardScanner"; DestName: "scanner.env"; Flags: onlyifdoesntexist uninsneveruninstall

[Icons]
Name: "{autoprograms}\CardScanner Desktop"; Filename: "{app}\CardScanner.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\CardScanner Desktop"; Filename: "{app}\CardScanner.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\CardScanner.exe"; Description: "Launch CardScanner Desktop"; WorkingDir: "{app}"; Flags: postinstall nowait skipifsilent

[UninstallDelete]
; User configuration, model cache, catalog, queue and session files are in
; AppData and intentionally survive uninstall/reinstall.
