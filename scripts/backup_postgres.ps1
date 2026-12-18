<#
.SYNOPSIS
    Create a timestamped, custom-format PostgreSQL backup from the Compose db service.
.DESCRIPTION
    Uses pg_dump -Fc inside the running db container without passing passwords on
    the command line, verifies non-empty output, and computes a SHA-256 checksum.
#>
param(
    [string]$BackupDir = (Join-Path $PSScriptRoot "..\backups\postgres"),
    [string]$DbUser = $(if ($env:DB_USER) { $env:DB_USER } else { "postgres" }),
    [string]$DbName = $(if ($env:DB_NAME) { $env:DB_NAME } else { "bg_remover" }),
    [string]$ComposeFile = (Join-Path $PSScriptRoot "..\docker-compose.yml")
)

$ErrorActionPreference = "Stop"

New-Item -ItemType Directory -Path $BackupDir -Force | Out-Null
$ResolvedDir = (Resolve-Path $BackupDir).Path

$Timestamp = (Get-Date).ToUniversalTime().ToString("yyyyMMdd_HHmmss")
$BackupFile = Join-Path $ResolvedDir "${DbName}_${Timestamp}.dump"

if (Test-Path $BackupFile) {
    throw "Refusing to overwrite existing backup file: $BackupFile"
}

Write-Host "Creating PostgreSQL backup for '$DbName' -> $BackupFile"

$DumpCmd = "docker compose -f `"$ComposeFile`" exec -T db pg_dump -U `"$DbUser`" -d `"$DbName`" -Fc > `"$BackupFile`""
cmd /c $DumpCmd
if ($LASTEXITCODE -ne 0) {
    if (Test-Path $BackupFile) { Remove-Item $BackupFile -Force }
    throw "pg_dump failed with exit code $LASTEXITCODE"
}

$FileInfo = Get-Item $BackupFile
if ($FileInfo.Length -le 0) {
    Remove-Item $BackupFile -Force
    throw "Backup file is empty; removed $BackupFile"
}

$Hash = (Get-FileHash -Path $BackupFile -Algorithm SHA256).Hash
"$Hash  $(Split-Path $BackupFile -Leaf)" | Set-Content -Path "$BackupFile.sha256" -Encoding ascii

Write-Host "Backup completed: $($FileInfo.Length) bytes | SHA256: $Hash"
