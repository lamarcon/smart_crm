[CmdletBinding()]
param(
    [string]$SecretFile = "C:\ProgramData\SmartCRM\service-secrets\anthropic-api-key.bin",
    [string]$ServiceAccount = "$env:COMPUTERNAME\SmartCRMService"
)

# Stores the Anthropic API key (in-app Assistant) with Windows DPAPI for the
# account that runs this script. Run it in a PowerShell opened as SmartCRMService
# (for example with runas); the key is typed at a hidden prompt and never printed,
# logged or written in plaintext.
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "deployment-policy.ps1")

$accountName = ($ServiceAccount -split "\\")[-1]
$currentName = ([Security.Principal.WindowsIdentity]::GetCurrent().Name -split "\\")[-1]
if ($accountName -ine "SmartCRMService" -or $currentName -ine "SmartCRMService") {
    throw "Execute este script em uma sessao do PowerShell aberta como SmartCRMService."
}
if ($SecretFile -ne (Get-SmartCrmAnthropicKeySecretPath)) {
    throw "O arquivo da chave deve ser $(Get-SmartCrmAnthropicKeySecretPath)."
}
$directory = Split-Path -Parent $SecretFile
if (-not (Test-Path -LiteralPath $directory -PathType Container)) {
    throw "Diretorio de segredos de servico ausente. Execute install-offline.ps1 antes."
}

$secure = Read-Host -AsSecureString "Chave da API da Anthropic (nao sera exibida)"
$plainPointer = [IntPtr]::Zero
$plainBytes = $null
$protected = $null
try {
    $plainPointer = [Runtime.InteropServices.Marshal]::SecureStringToGlobalAllocUnicode($secure)
    $plain = [Runtime.InteropServices.Marshal]::PtrToStringUni($plainPointer)
    if (-not $plain) { throw "A chave nao pode ser vazia." }
    if ($plain -notmatch "^sk-ant-[A-Za-z0-9_-]{20,}$") {
        throw "A chave da Anthropic comeca com sk-ant- e nao tem espacos. Copie de novo da Console."
    }
    $plainBytes = [Text.Encoding]::UTF8.GetBytes($plain)
    $protected = Protect-SmartCrmServiceSecret -Plaintext $plainBytes
    $temporary = "$SecretFile.next"
    [IO.File]::WriteAllBytes($temporary, $protected)
    Move-Item -LiteralPath $temporary -Destination $SecretFile -Force
}
finally {
    if ($plainPointer -ne [IntPtr]::Zero) { [Runtime.InteropServices.Marshal]::ZeroFreeGlobalAllocUnicode($plainPointer) }
    if ($null -ne $plainBytes) { [Array]::Clear($plainBytes, 0, $plainBytes.Length) }
    Remove-Variable plain, secure -ErrorAction SilentlyContinue
}

Assert-SmartCrmServiceSecretReadable -Path $SecretFile -Label "da Anthropic"
Write-Output "anthropic api key secret: STORED"
