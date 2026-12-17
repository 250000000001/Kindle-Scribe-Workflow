param([switch]$StageOnly)
$ErrorActionPreference = 'Stop'
$stage = Join-Path (Split-Path -Parent $PSScriptRoot) 'staging'
[void][IO.Directory]::CreateDirectory($stage)
[IO.File]::WriteAllBytes((Join-Path $stage 'WIFI_NO_NET_PROBE'), [byte[]]@())
@"
USB-C uses MTP (Portable Device, no drive letter). Check manually.
1. Open This PC -> Kindle Scribe -> Internal Storage.
2. Check the root for update*.bin*. Delete any update*.bin or update.bin.tmp.partial file there if present.
3. Copy WIFI_NO_NET_PROBE into the root of Internal Storage. Verify 0 bytes and no extension.
4. Later, after local SSH package setup, put dropbear-ssh.sh from https://github.com/akshaylahudkar/dropbear-ssh into Internal Storage\documents\.
"@ | Set-Content -LiteralPath (Join-Path $stage 'README_DEVICE_STEPS.txt') -Encoding ASCII
if ($StageOnly) { return }
try {
    $pc = (New-Object -ComObject Shell.Application).NameSpace(17)
    $device = $pc.Items() | Where-Object { $_.Name -like '*Kindle Scribe*' }
    if ($device) { Write-Host 'Kindle Scribe detected via MTP.' }
    else { Write-Host 'Kindle Scribe not detected by name. Check This PC manually.' }
} catch { Write-Host 'MTP detection unavailable. Check This PC manually.' }
Start-Process explorer.exe -ArgumentList ('"{0}"' -f $stage)
