# Mock Windows networking so installer decisions can also be checked on Linux.
param([string]$Installer,[string]$Scratch)
$ErrorActionPreference='Stop'
. $Installer
$script:OriginalFindPython=${function:Find-VoicePython}
$VoiceRoot=$Scratch
$DryRun=$false
$script:Changes=New-Object 'System.Collections.Generic.List[object]'
$script:Addresses=@{}
$script:Routes=@{}
function Assert-True($Condition,$Message) { if(-not $Condition){ throw $Message } }
function Get-NetAdapter {
    param([switch]$Physical)
    @(
        [pscustomobject]@{Name='Wi-Fi';InterfaceType=71;ifIndex=5;Status='Up'},
        [pscustomobject]@{Name='Internet Ethernet';InterfaceType=6;ifIndex=9;Status='Up'},
        [pscustomobject]@{Name='Ethernet 2';InterfaceType=6;ifIndex=12;Status='Up'}
    )
}
function Get-NetRoute {
    [CmdletBinding()]param([int]$InterfaceIndex,[string]$DestinationPrefix,[string]$PolicyStore)
    if(-not $InterfaceIndex) {
        return @([pscustomobject]@{InterfaceIndex=5;DestinationPrefix='0.0.0.0/0'},
                 [pscustomobject]@{InterfaceIndex=9;DestinationPrefix='::/0'})
    }
    if($PolicyStore -and $script:Routes.ContainsKey($PolicyStore)) { return $script:Routes[$PolicyStore] }
}
function Get-NetIPAddress {
    [CmdletBinding()]param([int]$InterfaceIndex,[string]$AddressFamily,[string]$PolicyStore)
    if($PolicyStore -and $script:Addresses.ContainsKey($PolicyStore)) { return $script:Addresses[$PolicyStore] }
}
function Get-NetIPInterface { param([int]$InterfaceIndex); return [pscustomobject]@{InterfaceIndex=$InterfaceIndex;Dhcp='Enabled'} }
function Get-DnsClientServerAddress { param([int]$InterfaceIndex); return [pscustomobject]@{InterfaceIndex=$InterfaceIndex;ServerAddresses=@()} }
function Set-NetIPInterface {
    param([int]$InterfaceIndex,[string]$AddressFamily,[string]$Dhcp)
    $script:Changes.Add([pscustomobject]@{Kind='DHCP';Index=$InterfaceIndex;Value=$Dhcp})
}
function New-NetIPAddress {
    param([int]$InterfaceIndex,[string]$IPAddress,[int]$PrefixLength,[string]$PolicyStore)
    $script:Changes.Add([pscustomobject]@{Kind='IP';Index=$InterfaceIndex;Store=$PolicyStore})
    $script:Addresses[$PolicyStore]=[pscustomobject]@{IPAddress=$IPAddress;PrefixLength=$PrefixLength}
}
function Set-NetIPAddress {
    param([int]$InterfaceIndex,[string]$IPAddress,[int]$PrefixLength,[string]$PolicyStore)
    $script:Changes.Add([pscustomobject]@{Kind='IP update';Index=$InterfaceIndex;Store=$PolicyStore})
    $script:Addresses[$PolicyStore]=[pscustomobject]@{IPAddress=$IPAddress;PrefixLength=$PrefixLength}
}
function New-NetRoute {
    param([int]$InterfaceIndex,[string]$DestinationPrefix,[string]$NextHop,[int]$RouteMetric,[string]$PolicyStore)
    Assert-True ($DestinationPrefix -eq "$BoardAddress/32") 'Created a route broader than the board'
    Assert-True ($NextHop -eq '0.0.0.0') 'Installed a gateway'
    $script:Changes.Add([pscustomobject]@{Kind='Route';Index=$InterfaceIndex;Store=$PolicyStore})
    $script:Routes[$PolicyStore]=[pscustomobject]@{DestinationPrefix=$DestinationPrefix}
}
$adapter=Select-VoiceAdapter
Assert-True ($adapter.ifIndex -eq 12) 'Did not select the dedicated port'
$InterfaceAlias='Internet Ethernet'
$rejected=$false
try { [void](Select-VoiceAdapter) } catch { $rejected=$true }
Assert-True $rejected 'Selected an interface with a default route'
$InterfaceAlias='Ethernet 2'
$DryRun=$true
Set-VoiceEthernet $adapter
Assert-True ($script:Changes.Count -eq 0) 'Dry run changed networking'
$DryRun=$false
Set-VoiceEthernet $adapter
Assert-True (@($script:Changes | Where-Object { $_.Index -ne 12 }).Count -eq 0) 'Changed another adapter'
Assert-True ($script:Addresses.Count -eq 2 -and $script:Routes.Count -eq 2) 'Missing active or persistent settings'
$initial=@($script:Changes | Where-Object { $_.Kind -eq 'IP' -or $_.Kind -eq 'Route' }).Count
Set-VoiceEthernet $adapter
$repeated=@($script:Changes | Where-Object { $_.Kind -eq 'IP' -or $_.Kind -eq 'Route' }).Count
Assert-True ($initial -eq $repeated) 'Repeated setup duplicated IP addresses or routes'
Assert-True (Test-Path (Join-Path $Scratch 'build/voice_client/network_before_windows_12.json')) 'No network backup'
# Exercise the whole installation plan with downloads, Python and COM disabled.
$DryRun=$true
$NoShortcut=$true
$env:windir=Join-Path $Scratch 'Windows'
foreach($relative in @('tools/zu3eg/requirements-voice.txt','build/zu3eg/lfm_board/deployment.json','build/zu3eg/lfm_board/image.bin')) {
    $file=Join-Path $Scratch $relative
    New-Item -ItemType Directory -Force -Path (Split-Path $file) | Out-Null
    Set-Content -LiteralPath $file -Value 'test'
}
function Test-VoicePython { param([string]$Executable); return $null }
function Find-VoicePython { return 'C:\Python313\python.exe' }
Invoke-VoiceInstall
# A requested/selected 3.13 must replace an existing 3.12 client environment,
# while preserving it rather than continuing to use the old interpreter.
New-Item -ItemType Directory -Force -Path (Join-Path $Scratch '.venv-voice') | Out-Null
$keep=Join-Path $Scratch '.venv-voice/keep.txt';Set-Content -LiteralPath $keep -Value 'preserve'
$script:InstallCalls=New-Object 'System.Collections.Generic.List[object]'
function Invoke-Checked {
    param([string]$Executable,[string[]]$Arguments)
    $script:InstallCalls.Add([pscustomobject]@{Executable=$Executable;Arguments=$Arguments})
}
function Test-VoicePython { param([string]$Executable); return $Executable }
$script:OldPythonVersion='3.12'
function Get-VoicePythonVersion {
    param([string]$Executable)
    if($Executable -like '*Scripts*'){return $script:OldPythonVersion}
    return '3.13'
}
Invoke-VoiceInstall
$venvCalls=@($script:InstallCalls | Where-Object { $_.Arguments.Count -gt 1 -and $_.Arguments[1] -eq 'venv' })
Assert-True ($venvCalls.Count -eq 1 -and $venvCalls[0].Executable -eq 'C:\Python313\python.exe') 'An older environment overrode selected Python 3.13'
Assert-True (Test-Path -LiteralPath $keep) 'Dry-run migration removed the previous environment'
$script:InstallCalls.Clear();$script:OldPythonVersion='3.13'
Invoke-VoiceInstall
$venvCalls=@($script:InstallCalls | Where-Object { $_.Arguments.Count -gt 1 -and $_.Arguments[1] -eq 'venv' })
Assert-True ($venvCalls.Count -eq 0) 'Matching 3.13 environment was unnecessarily recreated'
# Prefer an already active 3.13 (including Store Python) without falling back
# to a different Python merely because an older launcher version is present.
function Get-Command {
    [CmdletBinding()]param([string]$Name)
    if($Name -eq 'python.exe') { return [pscustomobject]@{Source='C:\Users\user\AppData\Local\Microsoft\WindowsApps\python.exe'} }
    throw 'An older launcher was searched before the active Python 3.13'
}
function Test-VoicePython { param([string]$Executable); return 'C:\Python313\python.exe' }
function Get-VoicePythonVersion { param([string]$Executable); return '3.13' }
$Python=''
$selected=& $script:OriginalFindPython
Assert-True ($selected -eq 'C:\Python313\python.exe') 'The active Python 3.13 was not selected'
'WINDOWS_NETWORK_MOCKS_OK'
