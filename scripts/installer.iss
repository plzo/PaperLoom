; Build only through build-installer.cmd so /D paths are always absolute.
#ifndef AppVersion
  #define AppVersion "0.1.3"
#endif
#ifndef ProjectDir
  #define ProjectDir SourcePath + ".."
#endif
#ifndef BundleDir
  #define BundleDir ProjectDir + "\local-only\build\dist\PaperLoom"
#endif
#ifndef ReleaseDir
  #define ReleaseDir ProjectDir + "\local-only\releases"
#endif

[Setup]
AppId={{A85693C1-2F03-43A1-9C26-182E8C951B48}
AppName=PaperLoom · 译览
AppVersion={#AppVersion}
AppVerName=PaperLoom · 译览 {#AppVersion}
AppPublisher=PaperLoom
DefaultDirName=D:\software\PaperLoom
DefaultGroupName=PaperLoom
DisableDirPage=no
DisableProgramGroupPage=no
AllowNoIcons=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
OutputDir={#ReleaseDir}
OutputBaseFilename=PaperLoom-{#AppVersion}-setup
SetupIconFile={#ProjectDir}\assets\icon.ico
UninstallDisplayIcon={app}\PaperLoom.exe
WizardStyle=modern
Compression=lzma2/fast
SolidCompression=yes
LZMANumBlockThreads=2
CloseApplications=yes
RestartApplications=no
DisableWelcomePage=no
DisableReadyPage=no
DisableFinishedPage=no
UsePreviousAppDir=yes
ChangesAssociations=no
Uninstallable=yes
VersionInfoVersion={#AppVersion}.0
VersionInfoProductName=PaperLoom · 译览
VersionInfoDescription=PaperLoom · 译览 安装程序

[Languages]
Name: "chinesesimplified"; MessagesFile: "{#ProjectDir}\scripts\languages\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Messages]
WelcomeLabel1=欢迎使用 PaperLoom · 译览
WelcomeLabel2=本向导将安装 PaperLoom · 译览，提供 PDF 阅读、OCR 与双栏翻译功能。%n%n仅为当前用户安装，无需管理员权限。默认位置为 D:\software\PaperLoom；如无 D: 盘或没有写入权限，请选择其他可写目录。
SelectDirDesc=您希望将 PaperLoom · 译览安装到哪里？
SelectDirLabel3=请保留默认位置，或选择当前用户可写的文件夹。
SelectTasksDesc=您希望创建哪些快捷方式？
SelectTasksLabel2=请选择附加快捷方式，然后单击“下一步”。
FinishedHeadingLabel=PaperLoom · 译览 安装完成
FinishedLabelNoIcons=您可通过安装目录中的 PaperLoom.exe 启动应用。
FinishedLabel=您可通过开始菜单或桌面快捷方式启动 PaperLoom · 译览。

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "快捷方式："

[InstallDelete]
Type: files; Name: "{app}\portable.flag"

[Files]
Source: "{#BundleDir}\*"; DestDir: "{app}"; Excludes: "portable.flag,data\*,log\*"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\PaperLoom · 译览"; Filename: "{app}\PaperLoom.exe"; WorkingDir: "{app}"; AppUserModelID: "PaperLoom.Desktop"
Name: "{userdesktop}\PaperLoom · 译览"; Filename: "{app}\PaperLoom.exe"; WorkingDir: "{app}"; Tasks: desktopicon; AppUserModelID: "PaperLoom.Desktop"
Name: "{group}\卸载 PaperLoom · 译览"; Filename: "{uninstallexe}"

; Deliberately no [Run] entry: installing never launches the application.
; No user settings/data are removed by the uninstaller.
