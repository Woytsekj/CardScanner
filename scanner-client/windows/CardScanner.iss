#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

#ifndef BuildDir
  #define BuildDir "dist\windows\full\CardScanner"
#endif

#ifndef OutputDir
  #define OutputDir "dist\windows"
#endif

#ifndef ConfigExample
  #define ConfigExample "scanner-client\scanner.env.example"
#endif

#ifndef AppGuid
  #define AppGuid "{{1C3C2A1B-7D5C-4C7A-A9C8-08D61D9B4A21}"
#endif

#ifndef AppLite
  #define AppLite "0"
#endif

#if AppLite == "1"
  #define AppDisplayName "CardScanner Lite"
  #define AppDirName "CardScanner Lite"
#else
  #define AppDisplayName "CardScanner Desktop"
  #define AppDirName "CardScanner"
#endif

#ifndef OutputName
  #define OutputName "CardScanner-Setup-x64"
#endif

#ifndef CompressionMode
  #define CompressionMode "lzma2/ultra64"
#endif

[Setup]
AppId={#AppGuid}
AppName={#AppDisplayName}
AppVersion={#AppVersion}
AppPublisher=CardScanner
DefaultDirName={localappdata}\Programs\{#AppDirName}
DefaultGroupName={#AppDisplayName}
PrivilegesRequired=lowest
ArchitecturesInstallIn64BitMode=x64
OutputDir={#OutputDir}
OutputBaseFilename={#OutputName}
Compression={#CompressionMode}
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
Name: "{autoprograms}\{#AppDisplayName}"; Filename: "{app}\CardScanner.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\{#AppDisplayName}"; Filename: "{app}\CardScanner.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\CardScanner.exe"; Description: "Launch {#AppDisplayName}"; WorkingDir: "{app}"; Flags: postinstall nowait skipifsilent

[UninstallDelete]
; User configuration, model cache, catalog, queue and session files are in
; AppData and intentionally survive uninstall/reinstall.
