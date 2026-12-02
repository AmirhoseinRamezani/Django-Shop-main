# ============================================================
# OR-01 Isolated Restore Drill - v3 (final)
# Uses docker run (not docker compose run) for --network support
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
$AuditDir      = '.\backups\audit'
$ExitLog       = Join-Path $AuditDir 'or01_drill_v2_exit_codes.txt'
$GlobalsLog    = Join-Path $AuditDir 'or01_v2_globals_restore.log'
$RestoreLog    = Join-Path $AuditDir 'or01_v2_pg_restore.log'
$OwnershipOut  = Join-Path $AuditDir 'or01_v2_ownership.txt'
$TriggersOut   = Join-Path $AuditDir 'or01_v2_triggers.txt'
$AclOut        = Join-Path $AuditDir 'or01_v2_runtime_acl.txt'
$DjangoCheckLog = Join-Path $AuditDir 'or01_v2_django_check.log'
$DjangoConnLog  = Join-Path $AuditDir 'or01_v2_django_conn.log'
$DjangoMigLog   = Join-Path $AuditDir 'or01_v2_makemigrations.log'

New-Item -ItemType Directory -Force -Path $AuditDir | Out-Null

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

# ---- Safe docker invocation (suppress NativeCommandError on stderr) ----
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

$cleanup = {
    Write-Host "`n[cleanup]"
    docker rm -f $ContainerName 2>$null | Out-Null
    docker network rm $DrillNet 2>$null | Out-Null
}

try {
    # ---- 1. cleanup any prior state ----
    Write-Host "`n[1/9] Pre-cleanup"
    if (docker ps -aq -f "name=^${ContainerName}$") { docker rm -f $ContainerName | Out-Null }
    if (docker network ls --format '{{.Name}}' | Where-Object { $_ -eq $DrillNet }) {
        docker network rm $DrillNet | Out-Null
    }

    # ---- 2. isolated network + db ----
    Write-Host "`n[2/9] Create isolated network and DB container"
    docker network create $DrillNet | Out-Null
    $tempPw = "temp_drill_$(Get-Random -Maximum 999999)"
    docker run -d --name $ContainerName --network $DrillNet `
        --health-cmd "pg_isready -U postgres -d $DbName" `
        --health-interval 2s --health-timeout 2s --health-retries 30 `
        -e POSTGRES_PASSWORD=$tempPw -e POSTGRES_DB=$DbName `
        postgres:15-alpine | Out-Null

    $maxWait = 90; $waited = 0
    while ($true) {
        docker exec $ContainerName pg_isready -U postgres -d $DbName 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { Write-Host "  DB ready after $waited s"; break }
        if ($waited -ge $maxWait) { throw "postgres timeout" }
        Start-Sleep 2; $waited += 2
    }

    # ---- 3. copy archive ----
    Write-Host "`n[3/9] Copy archive"
    docker cp $DumpPath    "${ContainerName}:/tmp/drill.dump"    | Out-Null
    docker cp $GlobalsPath "${ContainerName}:/tmp/globals.sql"  | Out-Null

    # ---- 4. globals ----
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

    # Sync runtime password from .env (globals may carry old password)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    docker exec $ContainerName psql -U postgres -d postgres `
        -c "ALTER ROLE django_runtime PASSWORD '$RuntimePass';" *> $null
    $syncRc = $LASTEXITCODE
    $ErrorActionPreference = $prev
    Add-Result 'runtime_password_sync' $syncRc $(if ($syncRc -eq 0) {'PASS'} else {'FAIL'})

    # ---- 5. schema ownership ----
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

    # ---- 7. integrity ----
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

    docker exec $ContainerName psql -U postgres -d $DbName -Atc `
        "SELECT tablename, tableowner FROM pg_tables WHERE schemaname='public' ORDER BY tablename;" 2>$null |
        Out-File $OwnershipOut -Encoding utf8
    docker exec $ContainerName psql -U postgres -d $DbName -Atc `
        "SELECT tgname, tgenabled FROM pg_trigger WHERE NOT tgisinternal AND tgname LIKE '%financial%' ORDER BY tgname;" 2>$null |
        Out-File $TriggersOut -Encoding utf8
    docker exec $ContainerName psql -U postgres -d $DbName -Atc `
        "SELECT table_name, privilege_type FROM information_schema.table_privileges WHERE grantee='django_runtime' AND table_schema='public' ORDER BY table_name, privilege_type;" 2>$null |
        Out-File $AclOut -Encoding utf8

    # ---- 8. Django checks via docker run (NOT docker compose run) ----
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

    # ---- 9. exit log ----
    Write-Host "`n[9/9] Writing exit log"
    $ts = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    $failCount = ($results | Where-Object { $_.Class -eq 'FAIL' }).Count
    $overall = if ($failCount -eq 0) { 'PASS' } else { 'FAIL' }

    @"
OR-01 Restore Drill - Exit Codes (v3 fresh isolated restore)
Timestamp (UTC): $ts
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