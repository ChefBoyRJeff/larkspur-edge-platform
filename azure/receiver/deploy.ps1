<#
.SYNOPSIS
Deploys the queue receiver (ADR-0014) into rg-lark-edge-integration.

Without -Code: the Azure resources in azure/receiver/main.bicep. Lint, validate (which checks
Azure Policy), what-if, a confirmation, deploy, then a second what-if that should report no
changes. Uses azure/receiver/main.bicepparam (no secrets in it).

With -Code: zips receiver/ (function_app.py, host.json, requirements.txt and the
larkspur_receiver package) and deploys it to the function app with a remote build, then lists
the functions the app found. See docs/runbooks/receiver.md.
#>
param([switch]$Code)
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
$group = 'rg-lark-edge-integration'
$template = Join-Path $here 'main.bicep'
$params = Join-Path $here 'main.bicepparam'
$common = @('--resource-group', $group, '--template-file', $template, '--parameters', $params, '--name', 'lark-edge-receiver')

if (-not $Code) {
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
    az deployment group what-if @common --result-format ResourceIdOnly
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
