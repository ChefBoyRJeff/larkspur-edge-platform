<#
.SYNOPSIS
Creates the domain controller VM lark-dc01 on lark-hv01 (Hyper-V). Run on lark-hv01 in PowerShell
as administrator. It creates the VM and boots it from the Windows Server ISO; the operating system
is then installed by hand in the VM's console. Refuses to run if the VM already exists.

Sizing: 2 vCPU, 4 GB fixed memory, 60 GB fixed-size system disk and a separate 10 GB fixed-size
disk for the AD database, logs and SYSVOL (Microsoft's guidance for a domain controller on Hyper-V:
fixed-size disks, the AD files on their own virtual SCSI disk, the disk files off the host's system
drive, so -Root defaults to V:, lark-hv01's NVMe drive). Generation 2 with Secure Boot and a virtual
TPM. Plugged into the external switch LAN. See docs/runbooks/active-directory.md.
For lark-sync01 (not a domain controller) pass -AdDiskGB 0.
After Windows is installed: eject the ISO and boot from the disk, as the last line says.
#>
param(
    [Parameter(Mandatory)][ValidateScript({ Test-Path $_ -PathType Leaf })][string]$IsoPath,
    [string]$Name = 'lark-dc01',
    [string]$Root = 'V:\Hyper-V',
    [string]$Switch = 'LAN',
    # Size of the separate disk for the AD files; 0 creates none.
    [ValidateRange(0, 100)][int]$AdDiskGB = 10
)
$ErrorActionPreference = 'Stop'
if (Get-VM -Name $Name -ErrorAction SilentlyContinue) { throw "$Name already exists. Nothing was changed." }
if (-not (Get-VMSwitch -Name $Switch -ErrorAction SilentlyContinue)) { throw "There is no switch $Switch." }

$disk = Join-Path $Root "$Name\Virtual Hard Disks\$Name.vhdx"
New-Item -ItemType Directory -Force -Path (Split-Path $disk) | Out-Null
New-VHD -Path $disk -SizeBytes 60GB -Fixed | Out-Null
New-VM -Name $Name -Generation 2 -MemoryStartupBytes 4GB -VHDPath $disk -SwitchName $Switch -Path $Root | Out-Null
# Fixed memory: a domain controller should not have its memory taken away under pressure.
Set-VM -Name $Name -ProcessorCount 2 -StaticMemory -AutomaticCheckpointsEnabled $false `
    -AutomaticStartAction Start -AutomaticStartDelay 30 -AutomaticStopAction ShutDown
Set-VMFirmware -VMName $Name -SecureBootTemplate MicrosoftWindows
Set-VMKeyProtector -VMName $Name -NewLocalKeyProtector
Enable-VMTPM -VMName $Name
# The domain controller keeps time from NTP (it becomes the domain's time source), not from the host.
Disable-VMIntegrationService -VMName $Name -Name 'Time Synchronization'
if ($AdDiskGB -gt 0) {
    # Second SCSI disk for NTDS and SYSVOL; formatted as N: inside the VM before promotion.
    $adDisk = Join-Path $Root "$Name\Virtual Hard Disks\$Name-ntds.vhdx"
    New-VHD -Path $adDisk -SizeBytes ($AdDiskGB * 1GB) -Fixed | Out-Null
    Add-VMHardDiskDrive -VMName $Name -ControllerType SCSI -ControllerNumber 0 -Path $adDisk
}
$dvd = Add-VMDvdDrive -VMName $Name -Path $IsoPath -Passthru
Set-VMFirmware -VMName $Name -FirstBootDevice $dvd

$vm = Get-VM -Name $Name
"created: $($vm.Name)  generation $($vm.Generation)  cpu $($vm.ProcessorCount)  memory $($vm.MemoryStartup / 1GB) GB"
"disk: $disk ($((Get-VHD $disk).Size / 1GB) GB $((Get-VHD $disk).VhdType))  switch: $Switch"
if ($AdDiskGB -gt 0) { "AD disk: $adDisk ($((Get-VHD $adDisk).Size / 1GB) GB $((Get-VHD $adDisk).VhdType))" }
"secure boot: $((Get-VMFirmware $Name).SecureBoot)  tpm: $((Get-VMSecurity $Name).TpmEnabled)"
"time sync from host: $((Get-VMIntegrationService -VMName $Name -Name 'Time Synchronization').Enabled)"
"Next: Start-VM $Name; vmconnect localhost $Name  (press a key when it says 'Press any key to boot from CD or DVD')"
"After installing Windows: Set-VMDvdDrive -VMName $Name -ControllerNumber $($dvd.ControllerNumber) -ControllerLocation $($dvd.ControllerLocation) -Path `$null; Set-VMFirmware -VMName $Name -FirstBootDevice (Get-VMHardDiskDrive -VMName $Name -ControllerNumber 0 -ControllerLocation 0)"
