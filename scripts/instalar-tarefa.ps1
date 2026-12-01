# Registra a tarefa "ZincRevise" no Agendador de Tarefas: sobe o servidor quando o PC liga, sem janela,
# com o MESMO usuário em que o Claude Code está logado (o login do Claude Code é por usuário).
# Depois publica a porta 8443 na internet com o Tailscale Funnel.
$ErrorActionPreference = "Stop"
$raiz = Split-Path -Parent $PSScriptRoot
$script = Join-Path $raiz "scripts\iniciar.ps1"

$acao = New-ScheduledTaskAction -Execute "powershell.exe" `
  -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`"" `
  -WorkingDirectory $raiz
# Quando o PC liga (antes de qualquer login) e, de garantia, a cada 5 minutos:
# se o servidor já estiver no ar, o script sai sem fazer nada.
$noBoot = New-ScheduledTaskTrigger -AtStartup
$aCada5min = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$gatilho = @($noBoot, $aCada5min)
$config = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
  -MultipleInstances IgnoreNew
# S4U = "executar estando o usuário conectado ou não", sem guardar senha: roda em segundo plano,
# sem janela, mas com o SEU usuário (é nele que fica o login da assinatura do Claude Code).
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Limited

Register-ScheduledTask -TaskName "ZincRevise" -Action $acao -Trigger $gatilho -Settings $config `
  -Principal $principal -Description "Servidor do ZincRevise em 127.0.0.1:3001" -Force | Out-Null
Write-Host "Tarefa 'ZincRevise' registrada: sobe o servidor quando o PC liga e confere a cada 5 minutos."

# Porta 8443 aberta na internet (Funnel). A porta 443 (outros sites) não é alterada.
# Para voltar a ser só da tailnet: tailscale funnel --https=8443 off ; tailscale serve --bg --https=8443 http://127.0.0.1:3001
tailscale funnel --bg --https=8443 http://127.0.0.1:3001
Write-Host "Acesse em https://$((tailscale status --json | ConvertFrom-Json).Self.DNSName.TrimEnd('.')):8443"
