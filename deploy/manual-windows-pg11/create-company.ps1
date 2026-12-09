[CmdletBinding(DefaultParameterSetName = "Create")]
param(
    [Parameter(Mandatory = $true)]
    [string]$AppRoot,
    [string]$EnvFile = "C:\ProgramData\SmartCRM\server.env",
    [Parameter(ParameterSetName = "Create", Mandatory = $true)]
    [ValidatePattern("^[a-z0-9][a-z0-9-]{0,59}$")]
    [string]$Slug,
    [Parameter(ParameterSetName = "Create", Mandatory = $true)]
    [string]$DisplayName,
    [Parameter(ParameterSetName = "Create", Mandatory = $true)]
    [string]$AdminEmail,
    [Parameter(ParameterSetName = "Create", Mandatory = $true)]
    [string]$AdminName,
    [Parameter(ParameterSetName = "Create")]
    [ValidateSet("pt-BR", "pt-PT", "en", "es")]
    [string]$Locale = "pt-BR",
    [Parameter(ParameterSetName = "Secret", Mandatory = $true)]
    [switch]$StoreProvisionerSecret
)

# Creates a company automatically: its own PostgreSQL role and database (made by
# the restricted smartcrm_provisioner role), the encrypted connection secret,
# the migrations, and the welcome e-mail with the administrator's password link.
# Running it again resumes a creation that stopped in the middle, or re-sends the
# welcome e-mail while the administrator has not created the password.
#
# With -StoreProvisionerSecret it only saves the smartcrm_provisioner connection
# (typed at a hidden prompt) in the DPAPI secret store, once.
#
# Run it in a PowerShell opened as SmartCRMService (runas): the secrets are
# protected with DPAPI for that account.
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "deployment-policy.ps1")

$currentName = ([Security.Principal.WindowsIdentity]::GetCurrent().Name -split "\\")[-1]
if ($currentName -ine "SmartCRMService") {
    throw "Execute este script em uma sessao do PowerShell aberta como SmartCRMService."
}
$python = Join-Path $AppRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "O Python da release nao foi encontrado em $AppRoot."
}

$settings = Read-SmartCrmEnvironment -Path $EnvFile -AllowedKeys @(Get-SmartCrmEnvironmentAllowedKeys)
foreach ($requiredKey in @(
    "SMART_CRM_CONTROL_DATABASE_URL",
    "SMART_CRM_TENANT_SECRET_STORE",
    "SMART_CRM_ALLOW_INSECURE_TENANT_LOOPBACK"
)) {
    if (-not $settings.ContainsKey($requiredKey) -or [string]::IsNullOrWhiteSpace($settings[$requiredKey])) {
        throw "Variavel obrigatoria ausente: $requiredKey."
    }
}

$runtimeKeys = @(
    "SMART_CRM_CONTROL_DATABASE_URL",
    "SMART_CRM_TENANT_SECRET_STORE",
    "SMART_CRM_ALLOW_INSECURE_TENANT_LOOPBACK",
    "SMART_CRM_EXPECTED_ORIGIN",
    "SMART_CRM_DB_HOST",
    "SMART_CRM_DB_PORT"
) + @(Get-SmartCrmSmtpEnvironmentKeys)

$originalEnvironment = @{}
$exitCode = 1
Push-Location $AppRoot
try {
    foreach ($key in $runtimeKeys + @("SMART_CRM_SECRET_STORE")) {
        $originalEnvironment[$key] = [Environment]::GetEnvironmentVariable($key, "Process")
    }
    foreach ($key in $runtimeKeys) {
        $value = if ($settings.ContainsKey($key)) { $settings[$key] } else { $null }
        [Environment]::SetEnvironmentVariable($key, $value, "Process")
    }
    [Environment]::SetEnvironmentVariable(
        "SMART_CRM_SECRET_STORE", $settings["SMART_CRM_TENANT_SECRET_STORE"], "Process"
    )

    if ($StoreProvisionerSecret) {
        & $python -m app.admin_cli set-provisioner-secret
    }
    else {
        & $python -m app.admin_cli create-company $Slug `
            --display-name $DisplayName `
            --admin-email $AdminEmail `
            --admin-name $AdminName `
            --locale $Locale
    }
    $exitCode = $LASTEXITCODE
}
finally {
    Pop-Location
    foreach ($key in $originalEnvironment.Keys) {
        [Environment]::SetEnvironmentVariable($key, $originalEnvironment[$key], "Process")
    }
}

if ($exitCode -eq 0) {
    if ($StoreProvisionerSecret) {
        Write-Output "PROVISIONER_SECRET=PASS"
    }
    else {
        Write-Output "CREATE_COMPANY=PASS slug=$Slug"
    }
}
exit $exitCode
