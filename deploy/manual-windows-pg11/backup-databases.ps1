[CmdletBinding()]
param(
    [string]$PgBinDirectory = "C:\Program Files\PostgreSQL\11\bin",
    [string]$OutputRoot = "C:\ProgramData\SmartCRM\backups",
    [string]$DatabaseHost = "127.0.0.1",
    [int]$Port = 5432,
    [string]$UserName = "postgres",
    [string]$Label = "pre-deploy",
    [securestring]$Password,
    [scriptblock]$NativeProcessInvoker
)

# Backup de todos os bancos do Smart Control: o legado `smartcrm`, o controle
# `smartcrm_control` e cada empresa criada automaticamente (`sc_<slug>`).
# Cada arquivo e conferido com `pg_restore --list` e recebe o hash SHA-256 no
# manifesto. A senha do PostgreSQL e digitada pelo operador e nunca e gravada.

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "deployment-policy.ps1")

if ($Label -notmatch "^[A-Za-z0-9][A-Za-z0-9_.-]{0,40}$") {
    throw "Rotulo do backup invalido."
}
$psql = Join-Path $PgBinDirectory "psql.exe"
$pgDump = Join-Path $PgBinDirectory "pg_dump.exe"
$pgRestore = Join-Path $PgBinDirectory "pg_restore.exe"
if ($null -eq $NativeProcessInvoker) {
    foreach ($tool in @($psql, $pgDump, $pgRestore)) {
        if (-not (Test-Path -LiteralPath $tool -PathType Leaf)) {
            throw "Ferramenta do PostgreSQL nao encontrada: $tool"
        }
    }
    $NativeProcessInvoker = {
        param($FilePath, $ArgumentList, $WorkingDirectory)
        Invoke-SmartCrmNativeProcess `
            -FilePath $FilePath `
            -ArgumentList $ArgumentList `
            -WorkingDirectory $WorkingDirectory
    }
}
if ($null -eq $Password) {
    $Password = Read-Host -AsSecureString "Senha do usuario $UserName do PostgreSQL"
}
$plainPassword = (New-Object System.Net.NetworkCredential("", $Password)).Password
if (-not $plainPassword) {
    throw "A senha do PostgreSQL nao pode estar vazia."
}

$connection = @("-h", $DatabaseHost, "-p", [string]$Port, "-U", $UserName, "-w")
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$backupDirectory = Join-Path $OutputRoot "$Label-$stamp"
$originalPassword = [Environment]::GetEnvironmentVariable("PGPASSWORD", "Process")
$manifest = New-Object System.Collections.Generic.List[object]
try {
    [Environment]::SetEnvironmentVariable("PGPASSWORD", $plainPassword, "Process")

    $listQuery = "SELECT datname FROM pg_database " +
        "WHERE datname IN ('smartcrm', 'smartcrm_control') " +
        "OR datname LIKE 'sc\_%' ORDER BY datname"
    $listResult = & $NativeProcessInvoker $psql (
        $connection + @("-d", "postgres", "-At", "-v", "ON_ERROR_STOP=1", "-c", $listQuery)
    ) $null
    if ($listResult.ExitCode -ne 0) {
        throw "Nao foi possivel listar os bancos do Smart Control."
    }
    $databases = @(
        ([string]$listResult.StdOut -split "`r?`n") |
            ForEach-Object { $_.Trim() } |
            Where-Object { $_ }
    )
    foreach ($database in $databases) {
        if ($database -notmatch "^(smartcrm|smartcrm_control|sc_[a-z0-9_]{1,60})$") {
            throw "Nome de banco inesperado na listagem."
        }
    }
    if ($databases -notcontains "smartcrm_control") {
        throw "O banco de controle smartcrm_control nao foi encontrado."
    }

    New-Item -ItemType Directory -Path $backupDirectory -ErrorAction Stop | Out-Null
    foreach ($database in $databases) {
        $file = Join-Path $backupDirectory "$database.dump"
        $dumpResult = & $NativeProcessInvoker $pgDump (
            $connection + @("-d", $database, "-Fc", "-f", $file)
        ) $null
        if ($dumpResult.ExitCode -ne 0 -or
            -not (Test-Path -LiteralPath $file -PathType Leaf)) {
            throw "Backup do banco $database falhou."
        }
        $verifyResult = & $NativeProcessInvoker $pgRestore @("--list", $file) $null
        if ($verifyResult.ExitCode -ne 0) {
            throw "O arquivo de backup de $database nao pode ser lido pelo pg_restore."
        }
        $item = Get-Item -LiteralPath $file
        $manifest.Add([ordered]@{
            database = $database
            file = $item.Name
            bytes = $item.Length
            sha256 = (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash
        })
        Write-Output ("BACKUP {0} bytes={1}" -f $database, $item.Length)
    }

    $manifestPath = Join-Path $backupDirectory "manifest.json"
    $document = [ordered]@{
        schemaVersion = 1
        createdAt = (Get-Date).ToUniversalTime().ToString("o")
        host = $DatabaseHost
        port = $Port
        databases = $manifest.ToArray()
    }
    [System.IO.File]::WriteAllText(
        $manifestPath,
        ($document | ConvertTo-Json -Depth 4),
        (New-Object System.Text.UTF8Encoding($false))
    )
}
finally {
    $plainPassword = $null
    [Environment]::SetEnvironmentVariable("PGPASSWORD", $originalPassword, "Process")
}

Write-Output ("BACKUP=PASS databases={0} path={1}" -f $manifest.Count, $backupDirectory)
