param([string]$Setup, [string]$Work, [string]$Manifest)
$ErrorActionPreference = 'Stop'
$inst = Join-Path $Work 'inst'
$bk = Join-Path $Work 'backup'
$data = Join-Path $env:LOCALAPPDATA 'Ratatoss'
$menu = Join-Path ([Environment]::GetFolderPath('Programs')) 'Ratatoss'
$regKey = 'HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\{65E60AFD-3F08-4FC7-9206-02E65C2ABC49}_is1'
$res = [ordered]@{}
# Record the digest of the exact file this run installs and stop before touching anything
# when it differs from the candidate manifest.
$expected = (Get-Content -Raw -Encoding utf8 $Manifest | ConvertFrom-Json).installer.sha256
$actual = (Get-FileHash -Algorithm SHA256 $Setup).Hash.ToLowerInvariant()
$res.installer = [ordered]@{ file = Split-Path -Leaf $Setup; sha256 = $actual; manifest = Split-Path -Leaf $Manifest; matches_manifest = ($actual -eq $expected) }
if ($actual -ne $expected) { $res | ConvertTo-Json -Depth 4; throw "Installer SHA-256 $actual differs from manifest $expected" }
New-Item -ItemType Directory -Force $bk | Out-Null

function Stop-TestNode {
    Get-Process | Where-Object { $_.Path -and $_.Path.StartsWith($inst, 'OrdinalIgnoreCase') } | Stop-Process -Force
    Start-Sleep -Milliseconds 800
}
function Install-Candidate([string]$name) {
    $p = Start-Process $Setup -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', "/DIR=`"$inst`"", "/LOG=`"$Work\$name.log`"" -Wait -PassThru
    return $p.ExitCode
}
function Get-NodePort {
    $deadline = (Get-Date).AddSeconds(40)
    while ((Get-Date) -lt $deadline) {
        $ids = @(Get-Process | Where-Object { $_.Path -and $_.Path.StartsWith($inst, 'OrdinalIgnoreCase') } | ForEach-Object Id)
        $l = @(Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -ErrorAction SilentlyContinue | Where-Object { $ids -contains $_.OwningProcess })
        # Since #118 the Node also listens on loopback for the pairing peer server (POST only).
        # The web UI is the listener whose health endpoint answers 200. A listener that accepts
        # but never answers must not hold the loop past its deadline.
        $ui = @($l | Where-Object { (& curl.exe --noproxy '*' --max-time 2 -s -o NUL -w '%{http_code}' "http://127.0.0.1:$($_.LocalPort)/api/health") -eq '200' })
        if ($ui.Count -gt 0) { return @{ port = $ui[0].LocalPort; listeners = $ui.Count; loopback_listeners = $l.Count } }
        Start-Sleep -Milliseconds 500
    }
    throw 'Node did not listen within 40 s'
}
function Get-Code([int]$port, [hashtable]$headers) {
    $cargs = @('--noproxy', '*', '-s', '-o', 'NUL', '-w', '%{http_code}')
    foreach ($k in $headers.Keys) { $cargs += @('-H', "${k}: $($headers[$k])") }
    return (& curl.exe @cargs "http://127.0.0.1:$port/api/health")
}
function Get-Identity([int]$port) {
    $r = Invoke-RestMethod -UseBasicParsing "http://127.0.0.1:$port/api/identity"
    return "$($r.device_id)|$($r.identity_code)"
}

# Back up the existing registration, shortcuts and data before touching anything.
if (Test-Path $data) { Move-Item $data (Join-Path $bk 'data') }
& reg.exe export $regKey (Join-Path $bk 'uninstall.reg') /y | Out-Null
if (Test-Path $menu) { Copy-Item $menu (Join-Path $bk 'startmenu') -Recurse }
$res.elevated = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

try {
    # 1. Install and shortcuts
    $res.install_exit = Install-Candidate 'setup-1'
    $res.files = @('Ratatoss.exe', 'Ratatoss-Terminal.exe', 'croc.exe', 'croc-direct.exe', 'ratatoss-link.exe') | Where-Object { Test-Path (Join-Path $inst $_) }
    $shell = New-Object -ComObject WScript.Shell
    $res.shortcuts = @('Ratatoss.lnk', 'Ratatoss Terminal.lnk') | ForEach-Object {
        $lnk = Join-Path $menu $_
        if (Test-Path $lnk) { "$_ -> $(Split-Path -Leaf $shell.CreateShortcut($lnk).TargetPath) (in install dir: $($shell.CreateShortcut($lnk).TargetPath.StartsWith($inst, 'OrdinalIgnoreCase')))" } else { "$_ missing" }
    }

    # 2. Busy default port, open the shortcut twice
    $busy = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 8765)
    $busy.Server.ExclusiveAddressUse = $true
    $busy.Start()
    try {
        Start-Process (Join-Path $menu 'Ratatoss.lnk')
        $n = Get-NodePort
        Start-Process (Join-Path $menu 'Ratatoss.lnk')
        Start-Sleep -Seconds 4
        $n2 = Get-NodePort
        $res.busy_port = [ordered]@{
            node_port = $n.port; port_is_not_8765 = ($n.port -ne 8765)
            second_open_same_port = ($n2.port -eq $n.port); listeners = $n2.listeners
            health = Get-Code $n.port @{ Origin = "http://127.0.0.1:$($n.port)" }
            host_8765 = Get-Code $n.port @{ Host = '127.0.0.1:8765' }
            origin_8765 = Get-Code $n.port @{ Origin = 'http://127.0.0.1:8765' }
        }
        $id1 = Get-Identity $n.port
    } finally { $busy.Stop() }

    # 2b. Terminal turns Ratatoss on and off: 1 = start and open web, 2 + y = stop completely, 3 = close
    Stop-TestNode
    $keys = Join-Path $Work 'terminal-keys.txt'
    $out = Join-Path $Work 'terminal-out.txt'
    [IO.File]::WriteAllText($keys, "1`r`n2`r`ny`r`n3`r`n")
    # Wait on the Terminal process only: -Wait would also wait for the Node it starts.
    $t = Start-Process (Join-Path $inst 'Ratatoss-Terminal.exe') -WorkingDirectory $env:LOCALAPPDATA -RedirectStandardInput $keys -RedirectStandardOutput $out -NoNewWindow -PassThru
    $null = $t.Handle  # keep the handle so ExitCode is readable after exit
    if (-not $t.WaitForExit(60000)) { $t.Kill(); throw 'Terminal menu did not close within 60 s' }
    $text = [IO.File]::ReadAllText($out, [Text.Encoding]::UTF8)
    $started = [regex]::Match($text, 'Ratatoss đang chạy · http://127\.0\.0\.1:(\d+)/')
    $port = if ($started.Success) { [int]$started.Groups[1].Value } else { 0 }
    $res.terminal_menu = [ordered]@{
        exit = $t.ExitCode
        started_node_and_showed_url = $started.Success
        reported_stopped = $text.Contains('Đã tắt Ratatoss.')
        node_processes_after_stop = @(Get-Process | Where-Object { $_.Path -and $_.Path.StartsWith($inst, 'OrdinalIgnoreCase') }).Count
        port_closed_after_stop = (@(Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue).Count -eq 0)
    }
    # Starting again after a full stop keeps the same identity.
    Start-Process (Join-Path $menu 'Ratatoss.lnk')
    $n = Get-NodePort
    $res.terminal_menu.restart_keeps_identity = ((Get-Identity $n.port) -eq $id1)

    # 3. Install over the running copy's data (stop Node first, as the installer requires)
    Stop-TestNode
    $res.upgrade_exit = Install-Candidate 'setup-2'
    Start-Process (Join-Path $menu 'Ratatoss.lnk')
    $n = Get-NodePort
    $res.upgrade_keeps_identity = ((Get-Identity $n.port) -eq $id1)

    # 4. Uninstall keeps data, reinstall keeps identity
    Stop-TestNode
    Start-Process (Join-Path $inst 'unins000.exe') -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART' -Wait
    $deadline = (Get-Date).AddSeconds(60)
    while ((Test-Path (Join-Path $inst 'Ratatoss.exe')) -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 500 }
    $res.uninstall = [ordered]@{
        binaries_removed = -not (Test-Path (Join-Path $inst 'Ratatoss.exe'))
        shortcuts_removed = -not (Test-Path (Join-Path $menu 'Ratatoss.lnk'))
        identity_file_kept = Test-Path (Join-Path $data 'device-identity.json')
        data_dir_kept = Test-Path $data
    }
    $res.reinstall_exit = Install-Candidate 'setup-3'
    Start-Process (Join-Path $menu 'Ratatoss.lnk')
    $n = Get-NodePort
    $res.reinstall_keeps_identity = ((Get-Identity $n.port) -eq $id1)
    $res.offline = 'skipped by owner decision 2026-12-01'
} catch {
    $res.error = $_.Exception.Message
} finally {
    Stop-TestNode
    if (Test-Path (Join-Path $inst 'unins000.exe')) {
        Start-Process (Join-Path $inst 'unins000.exe') -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART' -Wait
        $deadline = (Get-Date).AddSeconds(60)
        while ((Test-Path (Join-Path $inst 'Ratatoss.exe')) -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 500 }
    }
    if (Test-Path $data) { Remove-Item $data -Recurse -Force }
    if (Test-Path (Join-Path $bk 'data')) { Move-Item (Join-Path $bk 'data') $data }
    $res | ConvertTo-Json -Depth 4 | Set-Content -Encoding utf8 (Join-Path $Work 'host-cases.json')
    $ErrorActionPreference = 'Continue'
    cmd.exe /c "reg import `"$(Join-Path $bk 'uninstall.reg')`" >nul 2>&1"
    if (Test-Path (Join-Path $bk 'startmenu')) {
        New-Item -ItemType Directory -Force $menu | Out-Null
        Copy-Item (Join-Path $bk 'startmenu\*') $menu -Force
    }
    $res.restored = [ordered]@{
        data = Test-Path (Join-Path $data 'node.sqlite3')
        registration = [bool](Get-ItemProperty "Registry::$regKey" -ErrorAction SilentlyContinue)
        shortcuts = (Test-Path (Join-Path $menu 'Ratatoss.lnk')) -and (Test-Path (Join-Path $menu 'Ratatoss Terminal.lnk'))
    }
}
$res | ConvertTo-Json -Depth 4
