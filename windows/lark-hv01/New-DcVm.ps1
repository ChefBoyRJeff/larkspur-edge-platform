<#
.SYNOPSIS
Creates the domain controller VM lark-dc01 on lark-hv01 (Hyper-V). Run on lark-hv01 in PowerShell
as administrator. It creates the VM and boots it from the Windows Server ISO; the operating system
is then installed by hand in the VM's console. Refuses to run if the VM already exists.

Sizing: 2 vCPU, 4 GB fixed memory, 60 GB dynamic disk; Generation 2 with Secure Boot and a virtual
TPM. Plugged into the external switch LAN. See docs/runbooks/active-directory.md.
#>
param(
    [Parameter(Mandatory)][ValidateScript({ Test-Path $_ -PathType Leaf })][string]$IsoPath,
    [string]$Name = 'lark-dc01',
    [string]$Root = 'C:\Hyper-V',
    [string]$Switch = 'LAN'
)
$ErrorActionPreference = 'Stop'
if (Get-VM -Name $Name -ErrorAction SilentlyContinue) { throw "$Name already exists. Nothing was changed." }
if (-not (Get-VMSwitch -Name $Switch -ErrorAction SilentlyContinue)) { throw "There is no switch $Switch." }

$disk = Join-Path $Root "$Name\$Name.vhdx"
New-Item -ItemType Directory -Force -Path (Split-Path $disk) | Out-Null
New-VM -Name $Name -Generation 2 -MemoryStartupBytes 4GB -NewVHDPath $disk -NewVHDSizeBytes 60GB `
    -SwitchName $Switch -Path $Root | Out-Null
# Fixed memory: a domain controller should not have its memory taken away under pressure.
Set-VM -Name $Name -ProcessorCount 2 -StaticMemory -AutomaticCheckpointsEnabled $false `
    -AutomaticStartAction Start -AutomaticStartDelay 30 -AutomaticStopAction ShutDown
Set-VMFirmware -VMName $Name -SecureBootTemplate MicrosoftWindows
Set-VMKeyProtector -VMName $Name -NewLocalKeyProtector
Enable-VMTPM -VMName $Name
# The domain controller keeps time from NTP (it becomes the domain's time source), not from the host.
Disable-VMIntegrationService -VMName $Name -Name 'Time Synchronization'
$dvd = Add-VMDvdDrive -VMName $Name -Path $IsoPath -Passthru
Set-VMFirmware -VMName $Name -FirstBootDevice $dvd

$vm = Get-VM -Name $Name
"created: $($vm.Name)  generation $($vm.Generation)  cpu $($vm.ProcessorCount)  memory $($vm.MemoryStartup / 1GB) GB"
"disk: $disk ($((Get-VHD $disk).Size / 1GB) GB dynamic)  switch: $Switch"
"secure boot: $((Get-VMFirmware $Name).SecureBoot)  tpm: $((Get-VMSecurity $Name).TpmEnabled)"
"time sync from host: $((Get-VMIntegrationService -VMName $Name -Name 'Time Synchronization').Enabled)"
"Next: Start-VM $Name; vmconnect localhost $Name  (press a key when it says 'Press any key to boot from CD or DVD')"
