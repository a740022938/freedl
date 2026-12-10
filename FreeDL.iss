; FreeDL 安装包配置（Inno Setup 6）
;
; 编译： "C:\Users\卷王\AppData\Local\Programs\Inno Setup 6\ISCC.exe" FreeDL.iss
; 产物： installer_out\FreeDL-Setup-1.0.10.exe
;
; 三个设计决定（改之前先读）：
;   1. 装到 {localappdata}\Programs\FreeDL，不用管理员权限。
;      装到 Program Files 会导致写不进 app\config.json（程序直接存设置到安装目录）。
;   2. 不打包 app\config.json 和 app\freedl.db：让程序按默认值首次生成，
;      升级时也不会覆盖用户已有设置和历史。
;   3. 只带 ffmpeg.exe / ffprobe.exe，不带 tools\python（4.7 GB，exe 版用不上）。

#define AppName "FreeDL"
#define AppVersion "1.0.10"

[Setup]
AppId={{9F2C1A54-7B3E-4C8D-9A61-2E4B7C5D8013}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=FreeDL
AppComments=本地免费下载器（yt-dlp + ffmpeg 内核）
AppPublisherURL=https://github.com/a740022938/freedl
AppSupportURL=https://github.com/a740022938/freedl/issues
AppUpdatesURL=https://github.com/a740022938/freedl/releases
AppCopyright=Copyright (C) 2026 FreeDL · MIT License
LicenseFile=LICENSE
DefaultDirName={localappdata}\Programs\FreeDL
DefaultGroupName=FreeDL
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=installer_out
OutputBaseFilename=FreeDL-Setup-{#AppVersion}
SetupIconFile=app\freedl.ico
UninstallDisplayIcon={app}\FreeDL.exe
UninstallDisplayName={#AppName} 下载器
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
ArchitecturesAllowed=x64compatible
MinVersion=10.0
; force：FreeDL 是无窗口的后台服务，普通请求关不掉，会占着 exe 导致替换失败
CloseApplications=force
RestartApplications=no
AllowNoIcons=yes
VersionInfoVersion={#AppVersion}.0
VersionInfoCompany=FreeDL
VersionInfoDescription=FreeDL Setup
VersionInfoProductName=FreeDL
VersionInfoProductVersion={#AppVersion}

[Languages]
Name: "chs"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
chs.CreateDesktopIcon=创建桌面快捷方式
en.CreateDesktopIcon=Create a desktop shortcut
chs.AdditionalTasks=附加任务：
en.AdditionalTasks=Additional tasks:
chs.LaunchApp=立即启动 FreeDL
en.LaunchApp=Launch FreeDL now

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalTasks}"; Flags: checkedonce

[InstallDelete]
; 升级时清掉运行时残留与开发遗留，避免旧文件堆着
Type: filesandordirs; Name: "{app}\app\__pycache__"
Type: files; Name: "{app}\app\*.bak"
Type: files; Name: "{app}\app\*.bak-*"
Type: files; Name: "{app}\app\screenshot.png"

[Files]
; 程序本体（Python 运行时 + yt-dlp 已编进 exe）
Source: "FreeDL.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs

; 界面与业务代码（运行时从 app\ 读取，改代码不用重打包）
Source: "app\api.py"; DestDir: "{app}\app"; Flags: ignoreversion
Source: "app\db.py"; DestDir: "{app}\app"; Flags: ignoreversion
Source: "app\download.py"; DestDir: "{app}\app"; Flags: ignoreversion
Source: "app\dlfile.py"; DestDir: "{app}\app"; Flags: ignoreversion
Source: "app\hf.py"; DestDir: "{app}\app"; Flags: ignoreversion
Source: "app\job.py"; DestDir: "{app}\app"; Flags: ignoreversion
Source: "app\server.py"; DestDir: "{app}\app"; Flags: ignoreversion
Source: "app\index.html"; DestDir: "{app}\app"; Flags: ignoreversion
Source: "app\notify.ps1"; DestDir: "{app}\app"; Flags: ignoreversion
Source: "app\freedl.ico"; DestDir: "{app}\app"; Flags: ignoreversion
Source: "app\freedl.png"; DestDir: "{app}\app"; Flags: ignoreversion
Source: "app\extension\*"; DestDir: "{app}\app\extension"; Flags: ignoreversion recursesubdirs createallsubdirs

; 合并/转码内核
Source: "tools\ffmpeg\bin\ffmpeg.exe"; DestDir: "{app}\tools\ffmpeg\bin"; Flags: ignoreversion
Source: "tools\ffmpeg\bin\ffprobe.exe"; DestDir: "{app}\tools\ffmpeg\bin"; Flags: ignoreversion

; yt-dlp 内核：必须随包带。PyInstaller 只把它内嵌在 exe 里当兜底，
; 而 find_ytdlp() 的顺序是 PATH → tools\yt-dlp.exe → 内嵌，
; 包不带它，新机器就一路退到内嵌的旧版，站点适配一过期就 403。
Source: "tools\yt-dlp.exe"; DestDir: "{app}\tools"; Flags: ignoreversion

; 文档与声明
Source: "README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "ATTRIBUTION.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "第三方组件说明.txt"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\FreeDL"; Filename: "{app}\FreeDL.exe"
Name: "{autodesktop}\FreeDL"; Filename: "{app}\FreeDL.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\FreeDL.exe"; Description: "{cm:LaunchApp}"; Flags: nowait postinstall skipifsilent

; 安装时写到 {app} 下的只有上面列出的文件；运行时生成的东西在这里清掉
[UninstallDelete]
Type: filesandordirs; Name: "{app}\app"
Type: filesandordirs; Name: "{app}\_internal"
Type: filesandordirs; Name: "{app}\tools"

[Code]
{ 卸载时问一句：历史与设置要不要留。静默卸载不问，直接删。 }
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Ret: Integer;
  SrcDb, SrcCfg, Dst: String;
begin
  if CurUninstallStep = usUninstall then
  begin
    SrcDb := ExpandConstant('{app}\app\freedl.db');
    SrcCfg := ExpandConstant('{app}\app\config.json');
    if not FileExists(SrcDb) then
      Exit;

    if UninstallSilent then
    begin
      { 静默/脚本化卸载：不弹窗，但必须留备份。
        落到带时间戳的子目录，免得覆盖上一次的备份。 }
      Dst := ExpandConstant('{userdocs}\FreeDL-数据备份\静默卸载-' +
             GetDateTimeString('yyyymmdd-hhnnss', '-', ':'));
      ForceDirectories(Dst);
    end
    else
    begin
      Ret := MsgBox('卸载前是否保留下载历史与设置？' + #13#10 + #13#10 +
                    '「是」：备份到「文档\FreeDL-数据备份」后卸载' + #13#10 +
                    '「否」：一并删除（下载的视频文件不受影响）',
                    mbConfirmation, MB_YESNO);
      if Ret <> IDYES then
        Exit;
      Dst := ExpandConstant('{userdocs}\FreeDL-数据备份');
      ForceDirectories(Dst);
    end;

    CopyFile(SrcDb, Dst + '\freedl.db', False);
    if FileExists(SrcCfg) then
      CopyFile(SrcCfg, Dst + '\config.json', False);
    if FileExists(SrcDb + '-wal') then
      CopyFile(SrcDb + '-wal', Dst + '\freedl.db-wal', False);
  end;
end;