# Windows 10/11 x64 Ethernet voice client installer. No Vivado or compiler.
[CmdletBinding()]
param(
    [string]$InterfaceAlias = '',
    [string]$Python = '',
    [string]$HostAddress = '172.16.142.168',
    [string]$BoardAddress = '172.16.142.169',
    [ValidateRange(1,30)][int]$PrefixLength = 24,
    [switch]$SkipNetwork,
    [switch]$DryRun,
    [switch]$NoShortcut
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$VoiceRoot = $PSScriptRoot

function Invoke-Checked {
    param([string]$Executable, [string[]]$Arguments)
    if ($DryRun) {
        Write-Host ('Would run: ' + $Executable + ' ' + ($Arguments -join ' '))
        return
    }
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Executable exited with code $LASTEXITCODE" }
}

function Test-VoicePython {
    param([string]$Executable)
    if (-not $Executable -or -not (Test-Path -LiteralPath $Executable -PathType Leaf)) { return $null }
    try {
        $result = & $Executable -c "import sys,sysconfig; assert (3,10)<=sys.version_info[:2]<(3,14) and sysconfig.get_platform()=='win-amd64' and not sysconfig.get_config_var('Py_GIL_DISABLED'); print(sys.executable)" 2>$null
    } catch { return $null }
    if ($LASTEXITCODE -eq 0 -and $result) { return @($result)[-1].Trim() }
    return $null
}

function Find-VoicePython {
    if ($Python) {
        $found = Test-VoicePython $Python
        if (-not $found) { throw '-Python must name a standard x64 Python 3.10 through 3.13 executable.' }
        return $found
    }
    # Prefer an active 3.13 interpreter, including a working Store alias, over
    # an older version registered with the Python launcher.
    $available = Get-Command python.exe -ErrorAction SilentlyContinue
    $activePython = $null
    if ($available) {
        $activePython = Test-VoicePython $available.Source
        if ($activePython -and (Get-VoicePythonVersion $activePython) -eq '3.13') { return $activePython }
    }
    $launcher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($launcher) {
        foreach ($version in @('3.13','3.12','3.11','3.10')) {
            try { $path = & $launcher.Source "-$version" -c 'import sys; print(sys.executable)' 2>$null }
            catch { continue }
            if ($LASTEXITCODE -eq 0 -and $path) {
                $found = Test-VoicePython (@($path)[-1].Trim())
                if ($found) { return $found }
            }
        }
    }
    foreach ($suffix in @('313','312','311','310')) {
        foreach ($base in @("$env:LOCALAPPDATA\Programs\Python\Python$suffix", "$env:ProgramFiles\Python$suffix")) {
            $found = Test-VoicePython (Join-Path $base 'python.exe')
            if ($found) { return $found }
        }
    }
    if ($activePython) { return $activePython }
    return $null
}

function Get-VoicePythonVersion {
    param([string]$Executable)
    $version = & $Executable -c "import sys; print('%d.%d' % sys.version_info[:2])"
    if ($LASTEXITCODE -ne 0) { throw 'Could not read the selected Python version.' }
    return @($version)[-1].Trim()
}

function Install-SignedDownload {
    param([string]$Url,[string]$Publisher,[string[]]$Arguments,[int[]]$AcceptedExitCodes=@(0,3010))
    if ($DryRun) { Write-Host "Would download and verify $Url"; return }
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $file = Join-Path ([IO.Path]::GetTempPath()) ('opentpu-' + [guid]::NewGuid().ToString('N') + '.exe')
    try {
        $ProgressPreference = 'SilentlyContinue'
        Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $file
        $signature = Get-AuthenticodeSignature -LiteralPath $file
        if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch $Publisher) {
            throw "The installer signature is not valid for $Publisher"
        }
        $process = Start-Process -FilePath $file -ArgumentList $Arguments -Wait -PassThru
        if ($process.ExitCode -notin $AcceptedExitCodes) { throw "Downloaded installer exited with code $($process.ExitCode)" }
        if ($process.ExitCode -eq 3010) { Write-Host 'Windows requests a restart to complete the runtime update.' }
    } finally {
        Remove-Item -LiteralPath $file -Force -ErrorAction SilentlyContinue
    }
}

function Select-VoiceAdapter {
    $defaults = @(Get-NetRoute -ErrorAction SilentlyContinue | Where-Object {
        $_.DestinationPrefix -in @('0.0.0.0/0','::/0')
    } | Select-Object -ExpandProperty InterfaceIndex -Unique)
    $wired = @(Get-NetAdapter -Physical | Where-Object { $_.InterfaceType -eq 6 })
    if ($InterfaceAlias) {
        $adapter = @($wired | Where-Object { $_.Name -eq $InterfaceAlias })
        if ($adapter.Count -ne 1) { throw "No physical Ethernet adapter named $InterfaceAlias" }
        if ($adapter[0].ifIndex -in $defaults) { throw 'That adapter carries a default route. Use a dedicated Ethernet/USB-Ethernet port for the FPGA.' }
        return $adapter[0]
    }
    $eligible = @($wired | Where-Object { $_.ifIndex -notin $defaults })
    $active = @($eligible | Where-Object { $_.Status -eq 'Up' })
    $choices = $eligible
    if ($active.Count) { $choices = $active }
    if ($choices.Count -eq 1) { return $choices[0] }
    if (-not $choices.Count) { throw 'Connect a dedicated Ethernet/USB-Ethernet adapter for the FPGA.' }
    for ($i=0; $i -lt $choices.Count; $i++) {
        Write-Host ("{0}. {1} ({2})" -f ($i+1),$choices[$i].Name,$choices[$i].Status)
    }
    $answer = Read-Host 'FPGA Ethernet port number'
    $number = 0
    if (-not [int]::TryParse($answer,[ref]$number) -or $number -lt 1 -or $number -gt $choices.Count) {
        throw 'Invalid Ethernet port number. Rerun with -InterfaceAlias NAME.'
    }
    return $choices[$number-1]
}

function Set-VoiceEthernet {
    param($Adapter)
    $index = [int]$Adapter.ifIndex
    Write-Host ("FPGA Ethernet: {0}, {1}/{2}" -f $Adapter.Name,$HostAddress,$PrefixLength)
    if ($DryRun) { Write-Host 'Would save adapter settings, set the static IP and add a persistent board-only route.'; return }
    $backup = Join-Path $VoiceRoot ("build\voice_client\network_before_windows_{0}.json" -f $index)
    New-Item -ItemType Directory -Force -Path (Split-Path $backup) | Out-Null
    if (-not (Test-Path -LiteralPath $backup)) {
        [ordered]@{
            InterfaceAlias = $Adapter.Name
            InterfaceIndex = $index
            IPInterfaces = @(Get-NetIPInterface -InterfaceIndex $index)
            Addresses = @(Get-NetIPAddress -InterfaceIndex $index)
            Routes = @(Get-NetRoute -InterfaceIndex $index)
            DNS = @(Get-DnsClientServerAddress -InterfaceIndex $index)
        } | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $backup -Encoding UTF8
    }
    # This is a dedicated FPGA port. No default gateway or DNS is installed.
    Set-NetIPInterface -InterfaceIndex $index -AddressFamily IPv4 -Dhcp Disabled
    foreach ($store in @('PersistentStore','ActiveStore')) {
        $existing = @(Get-NetIPAddress -InterfaceIndex $index -AddressFamily IPv4 -PolicyStore $store -ErrorAction SilentlyContinue |
            Where-Object { $_.IPAddress -eq $HostAddress })
        if (-not $existing.Count) {
            New-NetIPAddress -InterfaceIndex $index -IPAddress $HostAddress -PrefixLength $PrefixLength -PolicyStore $store | Out-Null
        } elseif ($existing[0].PrefixLength -ne $PrefixLength) {
            Set-NetIPAddress -InterfaceIndex $index -IPAddress $HostAddress -PrefixLength $PrefixLength -PolicyStore $store
        }
        $route = @(Get-NetRoute -InterfaceIndex $index -DestinationPrefix "$BoardAddress/32" -PolicyStore $store -ErrorAction SilentlyContinue)
        if (-not $route.Count) {
            New-NetRoute -InterfaceIndex $index -DestinationPrefix "$BoardAddress/32" -NextHop '0.0.0.0' -RouteMetric 5 -PolicyStore $store | Out-Null
        }
    }
}

function Invoke-VoiceInstall {
    if (-not [Environment]::Is64BitOperatingSystem) { throw 'The voice client requires 64-bit Windows 10/11.' }
    Set-Location -LiteralPath $VoiceRoot
    foreach ($file in @('tools\zu3eg\requirements-voice.txt','build\zu3eg\lfm_board\deployment.json','build\zu3eg\lfm_board\image.bin')) {
        if (-not (Test-Path -LiteralPath (Join-Path $VoiceRoot $file) -PathType Leaf)) {
            throw "Copy the client and prepared model files first. Missing: $file"
        }
    }
    $runtimeReady=$true
    foreach ($dll in @('vcruntime140_1.dll','msvcp140.dll','msvcp140_atomic_wait.dll')) {
        $path=Join-Path $env:windir ('System32\'+$dll)
        if (-not (Test-Path -LiteralPath $path)) { $runtimeReady=$false }
        elseif ((Get-Item -LiteralPath $path).VersionInfo.FileMinorPart -lt 42) { $runtimeReady=$false }
    }
    if (-not $runtimeReady) {
        Install-SignedDownload 'https://aka.ms/vs/17/release/vc_redist.x64.exe' 'Microsoft Corporation' @('/install','/quiet','/norestart') @(0,3010,1638)
    }
    $venv = Join-Path $VoiceRoot '.venv-voice\Scripts\python.exe'
    $existing = Test-VoicePython $venv
    $basePython = Find-VoicePython
    if (-not $basePython -and $existing) { $basePython=$existing }
    if (-not $basePython) {
        # Fallback only when no supported installed Python was found.
        Install-SignedDownload 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe' 'Python Software Foundation' @(
            '/quiet','InstallAllUsers=0','Include_launcher=1','InstallLauncherAllUsers=0','Include_test=0','PrependPath=0')
        if (-not $DryRun) { $basePython = Find-VoicePython }
        else { $basePython = '<Python 3.12 x64>' }
    }
    if (-not $basePython) { throw 'Python installation did not produce a supported x64 interpreter.' }
    Write-Host ('Using Python: ' + $basePython)
    $recreate = -not $existing
    if ($existing -and (Get-VoicePythonVersion $existing) -ne (Get-VoicePythonVersion $basePython)) { $recreate=$true }
    if ($recreate) {
        if (Test-Path (Join-Path $VoiceRoot '.venv-voice')) {
            if ($DryRun) { Write-Host 'Would preserve the previous environment and recreate it with the selected Python.' }
            else {
                Rename-Item -LiteralPath (Join-Path $VoiceRoot '.venv-voice') -NewName ('.venv-voice.previous-' + (Get-Date -Format yyyyMMddHHmmss) + '-' + [guid]::NewGuid().ToString('N').Substring(0,8))
            }
        }
        Invoke-Checked $basePython @('-m','venv',(Join-Path $VoiceRoot '.venv-voice'))
    }
    Invoke-Checked $venv @('-m','pip','install','--only-binary=:all:','--upgrade','pip')
    Invoke-Checked $venv @('-m','pip','install','--only-binary=:all:','-r','tools\zu3eg\requirements-voice.txt')
    Invoke-Checked $venv @('-m','tools.zu3eg.voice_client','--check-install')
    Invoke-Checked $venv @('-m','tools.zu3eg.voice_client','--validate-network','--host-address',$HostAddress,
        '--board-address',$BoardAddress,'--prefix',"$PrefixLength")
    $chosen = ''
    if (-not $SkipNetwork) {
        $adapter = Select-VoiceAdapter
        Set-VoiceEthernet $adapter
        $chosen = $adapter.Name
    }
    $settingsArguments = @('-m','tools.zu3eg.voice_client','--write-settings','--host-address',$HostAddress,
        '--board-address',$BoardAddress,'--prefix',"$PrefixLength")
    if ($chosen) { $settingsArguments += @('--interface',$chosen) }
    Invoke-Checked $venv $settingsArguments
    if (-not $NoShortcut -and -not $DryRun) {
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) 'openTPU Voice.lnk'))
        $shortcut.TargetPath = Join-Path $VoiceRoot 'run_voice_ui.cmd'
        $shortcut.WorkingDirectory = $VoiceRoot
        $shortcut.Description = 'openTPU FPGA voice chat'
        $shortcut.Save()
    }
    Invoke-Checked $venv @('-m','tools.zu3eg.voice_client','--probe','--board-address',$BoardAddress)
    if ($DryRun) { Write-Host 'Dry run complete; no changes were made.' }
    else { Write-Host 'Setup complete. Start run_voice_ui.cmd or the openTPU Voice desktop shortcut.' }
    Write-Host 'The FPGA must boot its matching accelerator and Arm audio firmware.'
}

# Dot-sourcing exposes functions for non-mutating tests.
if ($MyInvocation.InvocationName -ne '.') {
    try {
        $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
        $principal = New-Object Security.Principal.WindowsPrincipal($identity)
        if (-not $DryRun -and (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) -or -not [Environment]::Is64BitProcess)) {
            $invocation = "& '" + $PSCommandPath.Replace("'","''") + "'"
            foreach ($name in $PSBoundParameters.Keys) {
                $value = $PSBoundParameters[$name]
                if ($value -is [System.Management.Automation.SwitchParameter]) {
                    if ($value.IsPresent) { $invocation += " -$name" }
                } else {
                    $invocation += " -$name '" + ([string]$value).Replace("'","''") + "'"
                }
            }
            $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($invocation))
            $engine = (Get-Process -Id $PID).Path
            if (-not [Environment]::Is64BitProcess) {
                $engine=Join-Path $env:windir 'Sysnative\WindowsPowerShell\v1.0\powershell.exe'
            }
            $process = Start-Process -FilePath $engine -Verb RunAs -Wait -PassThru `
                -ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-EncodedCommand',$encoded)
            exit $process.ExitCode
        }
        Invoke-VoiceInstall
        exit 0
    } catch {
        Write-Error $_ -ErrorAction Continue
        exit 1
    }
}
