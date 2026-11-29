<#
.SYNOPSIS
Seals Larkspur Track's Entra ID sign-in settings for one environment into
platform/config/entra/larkspur-track-entra-<environment>.sealedsecret.yaml (ADR-0013).

It asks for the tenant ID, the app registration's client ID and the object IDs of the three
Larkspur Track groups (shown in the Entra admin center; none of them is secret), then reads the
client secret's Value from the clipboard after you press Enter, so the secret is never typed,
shown or passed on a command line. Before sealing, it checks the tenant, client ID and secret
together by asking Microsoft for an app-only token (client credentials); the token is thrown
away unseen. The clipboard is cleared afterwards. See docs/runbooks/entra.md.
#>
param(
    [Parameter(Mandatory)][ValidateSet('dev', 'prod')][string]$Environment
)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$namespace = "larkspur-$Environment"
$target = Join-Path $repo "platform/config/entra/larkspur-track-entra-$Environment.sealedsecret.yaml"
$kubeseal = (Get-Command kubeseal -ErrorAction SilentlyContinue).Source
if (-not $kubeseal) { $kubeseal = Join-Path $env:LOCALAPPDATA 'Programs\kubeseal\kubeseal.exe' }
if (-not (Test-Path $kubeseal)) { throw 'kubeseal was not found' }
$controller = @('--controller-name', 'sealed-secrets-controller', '--controller-namespace', 'kube-system')

function Read-Guid([string]$Prompt) {
    $value = (Read-Host $Prompt).Trim()
    $parsed = [guid]::Empty
    if (-not [guid]::TryParse($value, [ref]$parsed)) { throw "$Prompt`: not an ID (expected xxxxxxxx-xxxx-...)" }
    return $parsed.ToString()
}

"Larkspur Track $Environment sign-in settings. Copy each ID from the Entra admin center."
$values = [ordered]@{
    ENTRA_TENANT_ID           = Read-Guid 'Directory (tenant) ID (app registration Overview)'
    ENTRA_CLIENT_ID           = Read-Guid "Application (client) ID of larkspur-track-$Environment"
    ENTRA_ADMIN_GROUP_ID      = Read-Guid 'Object ID of the group Larkspur Track Admins'
    ENTRA_SUPERVISOR_GROUP_ID = Read-Guid 'Object ID of the group Larkspur Track Supervisors'
    ENTRA_CLERK_GROUP_ID      = Read-Guid 'Object ID of the group Larkspur Track Clerks'
}
$groups = @($values.ENTRA_ADMIN_GROUP_ID, $values.ENTRA_SUPERVISOR_GROUP_ID, $values.ENTRA_CLERK_GROUP_ID)
if (($groups | Select-Object -Unique).Count -ne 3) { throw 'the three group IDs must all be different' }

Read-Host "Now copy the client secret's VALUE (not its Secret ID) in the Entra admin center, then press Enter" | Out-Null
$secret = (Get-Clipboard -Raw)
Set-Clipboard -Value ' '
if ($null -eq $secret) { throw 'the clipboard is empty; nothing sealed' }
$secret = $secret.Trim()
$asGuid = [guid]::Empty
if ([guid]::TryParse($secret, [ref]$asGuid)) { throw 'that is the Secret ID, not its Value; nothing sealed' }
if ($secret.Length -lt 30) { throw "the clipboard holds $($secret.Length) characters, too short for a client secret; nothing sealed" }

# Check tenant + client ID + secret together. Only the error code is shown on failure.
$tokenUri = "https://login.microsoftonline.com/$($values.ENTRA_TENANT_ID)/oauth2/v2.0/token"
$form = @{
    client_id     = $values.ENTRA_CLIENT_ID
    client_secret = $secret
    grant_type    = 'client_credentials'
    scope         = 'https://graph.microsoft.com/.default'
}
$check = Invoke-WebRequest -Method Post -Uri $tokenUri -Body $form -SkipHttpErrorCheck
if ($check.StatusCode -ne 200) {
    $code = ([regex]::Match($check.Content, 'AADSTS\d+')).Value
    Remove-Variable secret, form
    throw "Microsoft refused the tenant, client ID or secret (HTTP $($check.StatusCode) $code); nothing sealed"
}
Remove-Variable check
"Tenant, client ID and secret accepted by Microsoft."

$dir = New-Item -ItemType Directory (Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid()))
try {
    foreach ($name in $values.Keys) { [IO.File]::WriteAllText((Join-Path $dir.FullName $name), $values[$name]) }
    [IO.File]::WriteAllText((Join-Path $dir.FullName 'ENTRA_CLIENT_SECRET'), $secret)
    New-Item -ItemType Directory -Force (Split-Path $target) | Out-Null
    kubectl create secret generic larkspur-track-entra -n $namespace --from-file=$($dir.FullName) --dry-run=client -o json |
        & $kubeseal --format yaml @controller | Out-File -Encoding utf8 $target
    if ($LASTEXITCODE) { throw 'kubeseal failed' }
}
finally { Remove-Item -Recurse -Force $dir.FullName; Remove-Variable secret, form -ErrorAction SilentlyContinue }
Get-Content $target | & $kubeseal --validate @controller
if ($LASTEXITCODE) { throw 'the cluster cannot decrypt the sealed file' }
$keys = (Select-String -Path $target -Pattern '^\s{4}(ENTRA_[A-Z_]+):').Matches | ForEach-Object { $_.Groups[1].Value }
"Sealed keys: $($keys -join ', ')"
"Sealed the $Environment Entra sign-in settings. Commit $([IO.Path]::GetRelativePath($repo, $target))."
