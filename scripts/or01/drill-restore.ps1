# ============================================================
# OR-01 Isolated Restore Drill - v4 (safe resource handling)
# ============================================================
param(
    [string]$DumpPath    = "$env:TEMP\or01_drill_work\or01.dump",
    [string]$GlobalsPath = "$env:TEMP\or01_drill_work\or01_globals.sql",
    [string]$BackendImage = "django-shop-main-backend"
)

$ErrorActionPreference = 'Stop'

# ---- Pre-flight checks ----
if (-not (Test-Path $DumpPath))    { throw "Missing dump: $DumpPath - decrypt first" }
if (-not (Test-Path $GlobalsPath)) { throw "Missing globals: $GlobalsPath - decrypt first" }
if (-not (Test-Path .env))         { throw "Missing .env in project root" }

$imgExists = docker images --format '{{.Repository}}' | Where-Object { $_ -eq $BackendImage }
if (-not $imgExists) {
    throw "Backend image '$BackendImage' not found. Run: docker compose build backend"
}

$DrillNet      = 'or01_recovery_net'
$ContainerName = 'or01-db'
$DbName        = 'or01_restore'
$RunId         = [guid]::NewGuid().ToString('N')
$AuditDir      = '.\backups\audit'

$ExitLog        = Join-Path $AuditDir 'or01_drill_v3_exit_codes.txt'
$GlobalsLog     = Join-Path $AuditDir 'or01_v2_globals_restore.log'
$RestoreLog     = Join-Path $AuditDir 'or01_v2_pg_restore.log'
$OwnershipOut   = Join-Path $AuditDir 'or01_v2_ownership.txt'
$TriggersOut    = Join-Path $AuditDir 'or01_v2_triggers.txt'
$AclOut         = Join-Path $AuditDir 'or01_final_six_financial_tables_acl.txt'
$DjangoCheckLog = Join-Path $AuditDir 'or01_v2_django_check.log'
$DjangoConnLog  = Join-Path $AuditDir 'or01_v2_django_conn.log'
$DjangoMigLog   = Join-Path $AuditDir 'or01_v2_makemigrations.log'

New-Item -ItemType Directory -Force -Path $AuditDir | Out-Null

$createdNetwork   = $false
$createdContainer = $false

# ---- Read runtime password from .env (no printing) ----
$envMap = @{}
Get-Content .env | ForEach-Object {
    if ($_ -match '^([A-Z_][A-Z0-9_]*)=(.*)$') { $envMap[$matches[1]] = $matches[2] }
}
if (-not $envMap.ContainsKey('DJANGO_RUNTIME_PASSWORD')) {
    throw 'DJANGO_RUNTIME_PASSWORD missing in .env'
}
$RuntimePass = $envMap['DJANGO_RUNTIME_PASSWORD']

# ---- Result tracking ----
$results = New-Object System.Collections.Generic.List[object]
function Add-Result {
    param([string]$Name, [int]$Code, [string]$Class, [string]$Note = '')
    $results.Add([pscustomobject]@{ Command=$Name; ExitCode=$Code; Class=$Class; Note=$Note }) | Out-Null
    Write-Host ("  {0,-32} exit={1,-4} {2}" -f $Name, $Code, $Class)
}

function Invoke-DockerSafe {
    param([string]$LogFile, [scriptblock]$Command)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $Command *> $LogFile
        return $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
}

# ---- Safe cleanup (only removes resources created by THIS run) ----
$cleanup = {
    Write-Host "`n[cleanup]"

    if ($createdContainer) {
        $labelsJson = docker inspect --format '{{json .Config.Labels}}' $ContainerName 2>$null
        if ($LASTEXITCODE -eq 0 -and $labelsJson) {
            try {
                $labels = $labelsJson | ConvertFrom-Json
                if ($labels.'or01.run' -eq $RunId) {
                    docker rm -f $ContainerName | Out-Null
                    if ($LASTEXITCODE -ne 0) { Write-Warning "Failed to remove owned recovery container." }
                } else {
                    Write-Warning "Container ownership mismatch. Leaving untouched."
                }
            } catch {
                Write-Warning "Failed to parse container labels. Leaving untouched."
            }
        } else {
            Write-Warning "Container not found or inspect failed. Skipping."
        }
    }

    if ($createdNetwork) {
        $netLabelsJson = docker network inspect --format '{{json .Labels}}' $DrillNet 2>$null
        if ($LASTEXITCODE -eq 0 -and $netLabelsJson) {
            try {
                $netLabels = $netLabelsJson | ConvertFrom-Json
                if ($netLabels.'or01.run' -eq $RunId) {
                    docker network rm $DrillNet | Out-Null
                    if ($LASTEXITCODE -ne 0) { Write-Warning "Failed to remove owned recovery network." }
                } else {
                    Write-Warning "Network ownership mismatch. Leaving untouched."
                }
            } catch {
                Write-Warning "Failed to parse network labels. Leaving untouched."
            }
        } else {
            Write-Warning "Network not found or inspect failed. Skipping."
        }
    }
}

try {
    # ---- 1. Preflight collision check (never removes existing resources) ----
    Write-Host "`n[1/9] Preflight resource collision check"

    $existingContainer = docker ps -aq --filter "name=^${ContainerName}$"
    if ($LASTEXITCODE -ne 0) { throw "Docker container inspection failed." }

    $existingNetwork = docker network ls --filter "name=^${DrillNet}$" --format '{{.Name}}'
    if ($LASTEXITCODE -ne 0) { throw "Docker network inspection failed." }

    if ($existingContainer -or $existingNetwork) {
        throw "OR-01 resource collision detected. No existing resource was removed. Resolve manually before re-running."
    }

    # ---- 2. Create isolated network + DB container ----
    Write-Host "`n[2/9] Create isolated network and DB container"

    $networkId = docker network create `
        --label "or01.drill=true" `
        --label "or01.run=$RunId" `
        $DrillNet
    if ($LASTEXITCODE -ne 0) { throw "Failed to create recovery network." }
    $createdNetwork = $true

    $tempPw = "temp_drill_$(Get-Random -Maximum 999999)"
    $containerId = docker run -d `
        --name $ContainerName `
        --network $DrillNet `
        --label "or01.drill=true" `
        --label "or01.run=$RunId" `
        --health-cmd "pg_isready -U postgres -d $DbName" `
        --health-interval 2s --health-timeout 2s --health-retries 30 `
        -e "POSTGRES_PASSWORD=$tempPw" `
        -e "POSTGRES_DB=$DbName" `
        postgres:15-alpine
    if ($LASTEXITCODE -ne 0) { throw "Failed to create recovery container." }
    $createdContainer = $true

    $maxWait = 90; $waited = 0
    while ($true) {
        docker exec $ContainerName pg_isready -U postgres -d $DbName 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { Write-Host "  DB ready after $waited s"; break }
        if ($waited -ge $maxWait) { throw "postgres timeout" }
        Start-Sleep 2; $waited += 2
    }

    # ---- 3. Copy archive ----
    Write-Host "`n[3/9] Copy archive"
    docker cp $DumpPath    "${ContainerName}:/tmp/drill.dump"    | Out-Null
    docker cp $GlobalsPath "${ContainerName}:/tmp/globals.sql"  | Out-Null

    # ---- 4. Globals ----
    Write-Host "`n[4/9] Restore globals"
    $rc = Invoke-DockerSafe -LogFile $GlobalsLog -Command {
        docker exec $ContainerName psql -U postgres -d postgres `
            -v ON_ERROR_STOP=0 -f /tmp/globals.sql
    }
    $fatal = Select-String -Path $GlobalsLog -Pattern '^psql.*ERROR:' |
        Where-Object { $_.Line -notmatch 'already exists' }
    if ($fatal) { Add-Result 'globals_restore' $rc 'FAIL' 'unexpected error' }
    elseif ($rc -ne 0) { Add-Result 'globals_restore' $rc 'TOLERATED' 'duplicate roles only' }
    else { Add-Result 'globals_restore' $rc 'PASS' }

    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    docker exec $ContainerName psql -U postgres -d postgres `
        -c "ALTER ROLE django_runtime PASSWORD '$RuntimePass';" *> $null
    $syncRc = $LASTEXITCODE
    $ErrorActionPreference = $prev
    Add-Result 'runtime_password_sync' $syncRc $(if ($syncRc -eq 0) {'PASS'} else {'FAIL'})

    # ---- 5. Schema ownership ----
    Write-Host "`n[5/9] Schema ownership"
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    docker exec $ContainerName psql -U postgres -d $DbName `
        -c "ALTER SCHEMA public OWNER TO django_migrator;" *> $null
    $schemaRc = $LASTEXITCODE
    $ErrorActionPreference = $prev
    Add-Result 'schema_ownership' $schemaRc $(if ($schemaRc -eq 0) {'PASS'} else {'FAIL'})

    # ---- 6. pg_restore ----
    Write-Host "`n[6/9] pg_restore"
    $rc = Invoke-DockerSafe -LogFile $RestoreLog -Command {
        docker exec $ContainerName pg_restore -U postgres --role=django_migrator `
            -d $DbName /tmp/drill.dump
    }
    $errs = (Select-String -Path $RestoreLog -Pattern 'error:' -SimpleMatch).Count
    if ($rc -eq 0 -and $errs -eq 0) { Add-Result 'pg_restore' $rc 'PASS' }
    else { Add-Result 'pg_restore' $rc 'FAIL' "errors=$errs" }

    # ---- 7. Integrity ----
    Write-Host "`n[7/9] Integrity"
    $migCount = docker exec $ContainerName psql -U postgres -d $DbName -Atc `
        "SELECT count(*) FROM django_migrations;" 2>$null
    Add-Result 'integrity_migrations' $(if ([int]$migCount -gt 0) {0} else {1}) `
        $(if ([int]$migCount -gt 0) {'PASS'} else {'FAIL'}) "migrations=$migCount"

    $trgCount = docker exec $ContainerName psql -U postgres -d $DbName -Atc `
        "SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal AND tgenabled='O' AND tgname LIKE '%financial%';" 2>$null
    Add-Result 'integrity_triggers' $(if ([int]$trgCount -eq 4) {0} else {1}) `
        $(if ([int]$trgCount -eq 4) {'PASS'} else {'FAIL'}) "triggers=$trgCount"

    $aclDel = docker exec $ContainerName psql -U postgres -d $DbName -Atc `
        "SELECT has_table_privilege('django_runtime','payment_paymentmodel','DELETE');" 2>$null
    Add-Result 'integrity_acl_delete' $(if ($aclDel.Trim() -eq 'f') {0} else {1}) `
        $(if ($aclDel.Trim() -eq 'f') {'PASS'} else {'FAIL'}) "runtime_DELETE=$aclDel"

    # Ownership
    docker exec $ContainerName psql -U postgres -d $DbName -Atc `
        "SELECT tablename, tableowner FROM pg_tables WHERE schemaname='public' ORDER BY tablename;" 2>$null |
        Out-File $OwnershipOut -Encoding utf8

    # Triggers
    docker exec $ContainerName psql -U postgres -d $DbName -Atc `
        "SELECT tgname, tgenabled FROM pg_trigger WHERE NOT tgisinternal AND tgname LIKE '%financial%' ORDER BY tgname;" 2>$null |
        Out-File $TriggersOut -Encoding utf8

    # ACL six financial tables (new query)
    $aclQuery = @"
SELECT
    tbl AS table_name,
    has_table_privilege('django_runtime', tbl, 'SELECT')     AS can_select,
    has_table_privilege('django_runtime', tbl, 'INSERT')     AS can_insert,
    has_table_privilege('django_runtime', tbl, 'UPDATE')     AS can_update,
    has_table_privilege('django_runtime', tbl, 'DELETE')     AS can_delete,
    has_table_privilege('django_runtime', tbl, 'TRUNCATE')   AS can_truncate,
    has_table_privilege('django_runtime', tbl, 'REFERENCES') AS can_references,
    has_table_privilege('django_runtime', tbl, 'TRIGGER')    AS can_trigger
FROM (
    VALUES
        ('order_ordermodel'),
        ('payment_paymentmodel'),
        ('payment_paymentattempt'),
        ('payment_refund'),
        ('payment_paymentresolution'),
        ('payment_gatewaylog')
) AS financial_tables(tbl)
ORDER BY tbl;
"@

    $aclRows = docker exec $ContainerName psql -U postgres -d $DbName -v ON_ERROR_STOP=1 -c $aclQuery 2>$null
    if ($LASTEXITCODE -ne 0) { throw "Failed to capture six-table runtime ACL evidence." }
    $aclRows | Out-File $AclOut -Encoding utf8

    # ---- 8. Django checks via docker run ----
    Write-Host "`n[8/9] Django checks via temporary backend container"

    $mountPath = (Resolve-Path .\core).Path
    $commonArgs = @(
        'run','--rm',
        '--network',$DrillNet,
        '-v',"${mountPath}:/usr/src/app",
        '-w','/usr/src/app',
        '-e','DJANGO_SETTINGS_MODULE=core.settings',
        '-e',"PGDB_HOST=$ContainerName",
        '-e',"PGDB_NAME=$DbName",
        '-e','PGDB_USER=django_runtime',
        '-e',"PGDB_PASSWORD=$RuntimePass",
        '-e','SECRET_KEY=dummy-for-check-min-32-bytes-xxxxxxxx',
        '-e','JWT_ACCESS_SECRET=dummy-for-check-min-32-bytes-xxxxxxxx',
        '-e','JWT_REFRESH_SECRET=dummy-for-check-min-32-bytes-yyyyyyyy',
        '-e','DEBUG=False',
        $BackendImage
    )

    $rc = Invoke-DockerSafe -LogFile $DjangoCheckLog -Command {
        & docker @commonArgs python manage.py check
    }
    Add-Result 'django_check' $rc $(if ($rc -eq 0) {'PASS'} else {'FAIL'})

    $rc = Invoke-DockerSafe -LogFile $DjangoConnLog -Command {
        & docker @commonArgs python manage.py shell -c "from django.db import connection; connection.ensure_connection(); print({'user': connection.settings_dict['USER'], 'db': connection.settings_dict['NAME'], 'host': connection.settings_dict['HOST']})"
    }
    Add-Result 'django_live_connection' $rc $(if ($rc -eq 0) {'PASS'} else {'FAIL'})

    $rc = Invoke-DockerSafe -LogFile $DjangoMigLog -Command {
        & docker @commonArgs python manage.py makemigrations --check --dry-run
    }
    Add-Result 'makemigrations_check' $rc $(if ($rc -eq 0) {'PASS'} else {'FAIL'})

    # ---- 9. Exit log ----
    Write-Host "`n[9/9] Writing exit log"
    $ts = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    $failCount = ($results | Where-Object { $_.Class -eq 'FAIL' }).Count
    $overall = if ($failCount -eq 0) { 'PASS' } else { 'FAIL' }

    @"
OR-01 Restore Drill - Exit Codes (v4 fresh isolated restore)
Timestamp (UTC): $ts
Run ID: $RunId
Network: $DrillNet
Container: $ContainerName (postgres:15-alpine)
Target DB: $DbName
Backend image: $BackendImage

$($results | Format-Table -AutoSize | Out-String)

Overall: $overall
Fails: $failCount
"@ | Out-File $ExitLog -Encoding utf8

    Write-Host "`nExit log: $ExitLog"
    Write-Host "Overall: $overall"
} finally {
    & $cleanup
}