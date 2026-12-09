param([string]$Title = "FreeDL", [string]$Message = "")

# Windows 10/11 原生通知，不依赖第三方模块
Add-Type -AssemblyName System.Runtime.WindowsRuntime -ErrorAction SilentlyContinue
$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$texts = $template.GetElementsByTagName("text")
$null = $texts.Item(0).AppendChild($template.CreateTextNode($Title))
$null = $texts.Item(1).AppendChild($template.CreateTextNode($Message))
$toast = [Windows.UI.Notifications.ToastNotification]::new($template)
$appid = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appid).Show($toast)
