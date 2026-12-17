param([string]$LanIP)
$ErrorActionPreference = 'Stop'
$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if (!$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host 'Run this script from PowerShell as Administrator.'
    exit 1
}
$choices = @(foreach ($cfg in Get-NetIPConfiguration) {
    $gw = $cfg.IPv4DefaultGateway | Select-Object -First 1
    if (!$gw) { continue }
    foreach ($ip in $cfg.IPv4Address) {
        if ($ip.IPAddress -match '^(192\.168\.|10\.|172\.(1[6-9]|2[0-9]|3[01])\.)' -and
            (!$LanIP -or $ip.IPAddress -eq $LanIP)) {
            [pscustomobject]@{ LAN=$ip.IPAddress; Prefix=$ip.PrefixLength; Gateway=$gw.NextHop; Adapter=$cfg.InterfaceAlias }
        }
    }
})
$choices | Format-Table | Out-Host
if ($choices.Count -ne 1) { throw 'Select one private LAN with a gateway using -LanIP <PC IPv4>.' }
$c = $choices[0]
$mask = (0..3 | ForEach-Object {
    $bits = [Math]::Min(8,[Math]::Max(0,([int]$c.Prefix - 8 * $_)))
    256 - [Math]::Pow(2,8-$bits)
}) -join '.'
Write-Host @"
Kindle Wi-Fi > Static
IP address = Kindle's own reserved LAN address (never the PC IP)
Subnet mask = $mask (prefix /$($c.Prefix))
Gateway / Router = $($c.Gateway)
DNS = $($c.LAN) (PC LAN IP)
Secondary DNS = blank or $($c.LAN)
Enable Kindle Wi-Fi only after the proxy reports ready. Disable before Ctrl+C.
"@
$root = Split-Path -Parent $PSScriptRoot
$name = 'Kindle-DNS-Shield'
if (Get-NetFirewallRule -Name $name -ErrorAction SilentlyContinue) {
    throw 'Kindle-DNS-Shield already exists. Check for an active or stale rule first.'
}
try {
    New-NetFirewallRule -Name $name -DisplayName $name -Direction Inbound -Action Allow -Protocol UDP -LocalPort 53 -LocalAddress $c.LAN -RemoteAddress LocalSubnet -InterfaceAlias $c.Adapter | Out-Null
    & (Join-Path $root '.venv\Scripts\python.exe') (Join-Path $root 'dns_shield.py') --host $c.LAN
    if ($LASTEXITCODE) { throw "DNS shield exited ($LASTEXITCODE)" }
} finally {
    Remove-NetFirewallRule -Name $name -ErrorAction Stop
}
