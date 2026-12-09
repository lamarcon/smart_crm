[CmdletBinding()]
param(
    [string]$AppRoot = "C:\brbots\apps\smart-crm",
    [string]$EnvFile = "C:\ProgramData\SmartCRM\server.env",
    [string]$LogDirectory = "C:\ProgramData\SmartCRM\logs",
    [string]$SmtpPasswordSecretFile = "C:\ProgramData\SmartCRM\service-secrets\smtp-password.bin",
    [switch]$ValidateOnly,
    [switch]$SkipSecretDecryption,
    [string]$SmtpSmokeTo,
    [switch]$AiCheck
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "deployment-policy.ps1")

$allowedKeys = @(
    "SMART_CRM_DB_NAME", "SMART_CRM_DB_USER", "SMART_CRM_DB_PASSWORD",
    "SMART_CRM_DB_HOST", "SMART_CRM_DB_PORT", "SMART_CRM_BIND_IP", "SMART_CRM_PORT",
    "SMART_CRM_CONTROL_DATABASE_URL", "SMART_CRM_TENANT_SECRET_STORE",
    "SMART_CRM_EXPECTED_ORIGIN", "SMART_CRM_TENANT_MAX_CACHED_ENGINES",
    "SMART_CRM_TENANT_POOL_SIZE", "SMART_CRM_TENANT_MAX_OVERFLOW",
    "SMART_CRM_TENANT_POOL_TIMEOUT_SECONDS", "SMART_CRM_TENANT_CONNECT_TIMEOUT_SECONDS",
    "SMART_CRM_ALLOW_INSECURE_TENANT_LOOPBACK"
) + @(Get-SmartCrmSmtpEnvironmentKeys)
$optionalKeys = @(Get-SmartCrmOptionalEnvironmentKeys)

$runtimeKeys = @(
    "SMART_CRM_CONTROL_DATABASE_URL", "SMART_CRM_TENANT_SECRET_STORE",
    "SMART_CRM_EXPECTED_ORIGIN", "SMART_CRM_TENANT_MAX_CACHED_ENGINES",
    "SMART_CRM_TENANT_POOL_SIZE", "SMART_CRM_TENANT_MAX_OVERFLOW",
    "SMART_CRM_TENANT_POOL_TIMEOUT_SECONDS", "SMART_CRM_TENANT_CONNECT_TIMEOUT_SECONDS",
    "SMART_CRM_ALLOW_INSECURE_TENANT_LOOPBACK"
) + @(Get-SmartCrmSmtpEnvironmentKeys)

function Read-SmartCrmEnvironment {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "Arquivo de ambiente nao encontrado: $Path"
    }
    $values = @{}
    foreach ($rawLine in Get-Content -LiteralPath $Path) {
        $line = $rawLine.Trim()
        if (-not $line -or $line.StartsWith("#")) { continue }
        if ($line -notmatch "^(?<Key>[A-Z0-9_]+)=(?<Value>.*)$") {
            throw "Linha invalida no arquivo de ambiente."
        }
        $key = $Matches.Key
        if ($key -eq "SMART_CRM_SMTP_PASSWORD") {
            throw "A senha SMTP nao pode ficar no server.env; use set-smtp-password.ps1 (DPAPI)."
        }
        if ($key -eq "SMART_CRM_ANTHROPIC_API_KEY") {
            throw "A chave da Anthropic nao pode ficar no server.env; use set-anthropic-key.ps1 (DPAPI)."
        }
        if ($key -notin $allowedKeys -and $key -notin $optionalKeys) { throw "Variavel nao permitida: $key" }
        if ($values.ContainsKey($key)) { throw "Variavel duplicada: $key" }
        $values[$key] = $Matches.Value.Trim()
    }
    return $values
}

$settings = Read-SmartCrmEnvironment -Path $EnvFile
foreach ($requiredKey in $allowedKeys) {
    if (-not $settings.ContainsKey($requiredKey) -or -not $settings[$requiredKey]) {
        throw "Variavel obrigatoria ausente: $requiredKey"
    }
}

if ($settings.SMART_CRM_DB_NAME -ne "smartcrm") { throw "SMART_CRM_DB_NAME deve ser smartcrm." }
if ($settings.SMART_CRM_DB_USER -ne "smartcrm") { throw "SMART_CRM_DB_USER deve ser smartcrm." }
if ($settings.SMART_CRM_DB_PASSWORD -notmatch "^[0-9a-fA-F]{64}$") { throw "Senha deve ter 64 caracteres hexadecimais." }
if ($settings.SMART_CRM_DB_HOST -ne "127.0.0.1") { throw "Banco deve usar 127.0.0.1." }
if ($settings.SMART_CRM_DB_PORT -ne "5432") { throw "Banco deve usar a porta 5432." }
if ($settings.SMART_CRM_BIND_IP -ne "127.0.0.1") { throw "Uvicorn deve usar 127.0.0.1." }
if ($settings.SMART_CRM_PORT -ne "8080") { throw "Uvicorn deve usar a porta 8080." }
if ($settings.SMART_CRM_CONTROL_DATABASE_URL -eq "REPLACE_WITH_CONTROL_DATABASE_URL" -or
    $settings.SMART_CRM_CONTROL_DATABASE_URL -notmatch "^postgresql\+psycopg://[^\s]+$") {
    throw "SMART_CRM_CONTROL_DATABASE_URL invalida."
}
if ($settings.SMART_CRM_TENANT_SECRET_STORE -ne "C:\ProgramData\SmartCRM\tenant-secrets") {
    throw "SMART_CRM_TENANT_SECRET_STORE deve ficar em C:\ProgramData\SmartCRM\tenant-secrets."
}
if ($settings.SMART_CRM_EXPECTED_ORIGIN -ne "https://sc2030.brbots.com") {
    throw "SMART_CRM_EXPECTED_ORIGIN deve usar a origem HTTPS de producao."
}
if ($settings.SMART_CRM_ALLOW_INSECURE_TENANT_LOOPBACK -ne "1") {
    throw "SMART_CRM_ALLOW_INSECURE_TENANT_LOOPBACK deve ser 1 para o tenant local aprovado."
}

foreach ($key in @(
    "SMART_CRM_TENANT_MAX_CACHED_ENGINES", "SMART_CRM_TENANT_POOL_SIZE",
    "SMART_CRM_TENANT_CONNECT_TIMEOUT_SECONDS"
)) {
    $parsed = 0
    if (-not [int]::TryParse($settings[$key], [ref]$parsed) -or $parsed -le 0) {
        throw "$key deve ser um inteiro positivo."
    }
}
$maxOverflow = 0
if (-not [int]::TryParse($settings.SMART_CRM_TENANT_MAX_OVERFLOW, [ref]$maxOverflow) -or
    $maxOverflow -le 0) {
    throw "SMART_CRM_TENANT_MAX_OVERFLOW deve ser um inteiro positivo."
}
$poolTimeout = 0.0
if (-not [double]::TryParse(
    $settings.SMART_CRM_TENANT_POOL_TIMEOUT_SECONDS,
    [Globalization.NumberStyles]::Float,
    [Globalization.CultureInfo]::InvariantCulture,
    [ref]$poolTimeout
) -or $poolTimeout -le 0) {
    throw "SMART_CRM_TENANT_POOL_TIMEOUT_SECONDS deve ser positivo."
}

$trustedProxyIps = ConvertTo-SmartCrmTrustedProxyList -Value $settings["SMART_CRM_TRUSTED_PROXY_IPS"]

Assert-SmartCrmSmtpSettings -Settings $settings -SecretFile $SmtpPasswordSecretFile
if ($SkipSecretDecryption -and -not $ValidateOnly) {
    throw "-SkipSecretDecryption so pode ser usado com -ValidateOnly."
}
Assert-SmartCrmServiceSecretReadable `
    -Path $settings.SMART_CRM_SMTP_PASSWORD_SECRET_FILE `
    -SkipDecryption:$SkipSecretDecryption
$aiEnabled = Assert-SmartCrmAiSettings -Settings $settings -SkipDecryption:$SkipSecretDecryption
foreach ($key in @(Get-SmartCrmAiEnvironmentKeys)) {
    if ($settings.ContainsKey($key) -and $settings[$key]) { $runtimeKeys += $key }
}
if ($AiCheck -and ($ValidateOnly -or $SmtpSmokeTo -or -not $aiEnabled)) {
    throw "-AiCheck exige a chave da Anthropic configurada e nao pode ser combinado com -ValidateOnly ou -SmtpSmokeTo."
}
if ($SmtpSmokeTo -and ($ValidateOnly -or $SmtpSmokeTo -notmatch "^[^@\s]+@[^@\s]+\.[^@\s]+$")) {
    throw "-SmtpSmokeTo exige um e-mail valido e nao pode ser combinado com -ValidateOnly."
}

$python = Join-Path $AppRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw "Virtualenv ausente: $python" }
if ($ValidateOnly) {
    Write-Output "smart crm environment: VALID"
    exit 0
}

foreach ($key in $runtimeKeys) {
    [Environment]::SetEnvironmentVariable($key, $settings[$key], "Process")
}
if ($SmtpSmokeTo) {
    Push-Location $AppRoot
    try {
        & $python -m app.mail_cli smoke --to $SmtpSmokeTo
        $smokeExit = $LASTEXITCODE
    }
    finally {
        foreach ($key in $runtimeKeys) {
            [Environment]::SetEnvironmentVariable($key, $null, "Process")
        }
        Pop-Location
    }
    exit $smokeExit
}
if ($AiCheck) {
    Push-Location $AppRoot
    try {
        & $python -m app.ai_cli check
        $checkExit = $LASTEXITCODE
    }
    finally {
        foreach ($key in $runtimeKeys) {
            [Environment]::SetEnvironmentVariable($key, $null, "Process")
        }
        Pop-Location
    }
    exit $checkExit
}
New-Item -ItemType Directory -Path $LogDirectory -Force | Out-Null
$logPath = Join-Path $LogDirectory "smart-crm.log"

Push-Location $AppRoot
try {
    $uvicornArguments = Get-SmartCrmUvicornArguments -TrustedProxyIps $trustedProxyIps
    $exitCode = Invoke-SmartCrmLoggedProcess `
        -FilePath $python `
        -ArgumentList $uvicornArguments `
        -LogPath $logPath
    exit $exitCode
}
finally {
    foreach ($key in $runtimeKeys) {
        [Environment]::SetEnvironmentVariable($key, $null, "Process")
    }
    Pop-Location
}
