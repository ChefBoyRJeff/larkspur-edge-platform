<#
.SYNOPSIS
Deploys the queue receiver (ADR-0014) into rg-lark-edge-integration.

Without -Code: the Azure resources in azure/receiver/main.bicep. Lint, validate (which checks
Azure Policy), what-if, a confirmation, deploy, then a second what-if that should report no
changes. Uses azure/receiver/main.bicepparam (no secrets in it). The poison check's
healthchecks.io ping URL is carried forward from the app's settings; -SetPingUrl reads a new one
from the clipboard instead (and clears the clipboard). It reaches Bicep through an environment
variable for this run only.

With -Code: zips receiver/ (function_app.py, host.json, requirements.txt and the
larkspur_receiver package) and deploys it to the function app with a remote build, then lists
the functions the app found. See docs/runbooks/receiver.md.
#>
param([switch]$Code, [switch]$SetPingUrl)
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
$group = 'rg-lark-edge-integration'
$template = Join-Path $here 'main.bicep'
$params = Join-Path $here 'main.bicepparam'
$common = @('--resource-group', $group, '--template-file', $template, '--parameters', $params, '--name', 'lark-edge-receiver')

if (-not $Code) {
    if ($SetPingUrl) {
        Read-Host 'Copy the ping URL of the receiver check in healthchecks.io, then press Enter' | Out-Null
        $ping = Get-Clipboard -Raw
        Set-Clipboard -Value ' '
        $ping = "$ping".Trim()
        if ($ping -notmatch '^https://hc-ping\.com/\S+$') { throw 'the clipboard does not hold a healthchecks.io ping URL (https://hc-ping.com/...); nothing deployed' }
        'ping URL read from the clipboard (not shown); clipboard cleared'
    }
    else {
        $ping = ''
        if (@(az deployment group list -g $group --query '[].name' -o tsv) -contains 'lark-edge-receiver') {
            $existing = az deployment group show -g $group -n lark-edge-receiver --query properties.outputs.functionAppName.value -o tsv
            $ping = @(az functionapp config appsettings list -g $group -n $existing -o json | ConvertFrom-Json | Where-Object name -eq 'POISON_CHECK_PING_URL').value
        }
        "poison check ping URL: $(if ($ping) { 'kept from the app (not shown)' } else { 'none (the check is skipped; set one with -SetPingUrl)' })"
    }
    $env:LARKSPUR_POISON_PING_URL = "$ping"
    try {
        az bicep lint --file $template
        if ($LASTEXITCODE) { throw 'lint failed' }
        az deployment group validate @common -o none
        if ($LASTEXITCODE) { throw 'validation failed (see the error above; RequestDisallowedByPolicy names the policy)' }
        az deployment group what-if @common
        if ($LASTEXITCODE) { throw 'what-if failed' }
        if ((Read-Host 'Deploy these changes? Type yes to continue') -ne 'yes') { 'Nothing deployed.'; return }
        $result = az deployment group create @common -o json | ConvertFrom-Json
        if ($LASTEXITCODE -or $result.properties.provisioningState -ne 'Succeeded') { throw 'deployment failed' }
        $result.properties.outputs | ConvertTo-Json -Depth 4
        '--- second what-if (expect no changes) ---'
        az deployment group what-if @common
    }
    finally { Remove-Item Env:LARKSPUR_POISON_PING_URL -ErrorAction SilentlyContinue }
    return
}

$source = (Resolve-Path (Join-Path $here '../../receiver')).Path
if (-not (Test-Path (Join-Path $source 'requirements.txt'))) { throw 'receiver/requirements.txt is missing (export it from uv.lock first)' }
$app = az deployment group show --resource-group $group --name lark-edge-receiver --query properties.outputs.functionAppName.value -o tsv
if ($LASTEXITCODE -or -not $app) { throw 'deploy the Azure resources first (run this script without -Code)' }

# Exactly these files, with forward slashes in the entry names (the app runs on Linux).
$files = @('function_app.py', 'host.json', 'requirements.txt') +
    (Get-ChildItem (Join-Path $source 'larkspur_receiver') -Filter *.py | ForEach-Object { "larkspur_receiver/$($_.Name)" })
$zip = Join-Path ([IO.Path]::GetTempPath()) "larkspur-receiver-$([guid]::NewGuid()).zip"
Add-Type -AssemblyName System.IO.Compression.FileSystem
$archive = [IO.Compression.ZipFile]::Open($zip, [IO.Compression.ZipArchiveMode]::Create)
try {
    foreach ($file in $files) {
        [IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive, (Join-Path $source $file), $file) | Out-Null
    }
}
finally { $archive.Dispose() }
try {
    "Deploying $($files.Count) files to $app (remote build)..."
    az functionapp deployment source config-zip --resource-group $group --name $app --src $zip --build-remote true -o none
    if ($LASTEXITCODE) { throw 'code deployment failed' }
}
finally { Remove-Item $zip -Force }
'Functions found by the app:'
az functionapp function list --resource-group $group --name $app --query '[].name' -o tsv
