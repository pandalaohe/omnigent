param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Preflight', 'Install', 'CheckOwned', 'Remove')]
    [string]$Action,
    [Parameter(Mandatory = $true)][string]$PublicKeyPath,
    [Parameter(Mandatory = $true)][string]$Username,
    [string]$EnrollmentId = '',
    [Parameter(Mandatory = $true)][string]$ResultPath,
    [switch]$Elevated
)

$ErrorActionPreference = 'Stop'
$sshDirectory = Join-Path $env:ProgramData 'ssh'
$marker = Join-Path $env:ProgramData 'Omnigent\admin-terminal-installed'
$capability = 'OpenSSH.Server~~~~0.0.1.0'
$systemSsh = Join-Path $env:SystemRoot 'System32\OpenSSH'
$hostKeyNames = @('ssh_host_ed25519_key', 'ssh_host_ecdsa_key', 'ssh_host_rsa_key')

function Test-IsAdministrator {
    $principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-SshdExecutable {
    $cim = Get-CimInstance Win32_Service -Filter "Name='sshd'" -ErrorAction SilentlyContinue
    $pathName = if ($null -ne $cim -and $cim.PathName) { [string]$cim.PathName } else { '' }
    $pathName = $pathName.Trim()
    $candidate = ''
    if ($pathName -match '^\s*"([^"]+)"') {
        $candidate = $Matches[1]
    } elseif ($pathName -match '^\s*(.+?\.exe)(?:\s|$)') {
        $candidate = $Matches[1]
    } elseif ($pathName) {
        $candidate = ($pathName -split '\s+', 2)[0]
    }
    if (-not $candidate) {
        $candidate = Join-Path $systemSsh 'sshd.exe'
    }
    if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) {
        throw ("Existing sshd service executable was not found at '$candidate'; " +
            "repair the Windows OpenSSH Server installation (or remove it with " +
            "Remove-WindowsCapability -Online -Name $capability) and retry.")
    }
    return $candidate
}

function Assert-SupportedDefaultShell([bool]$RequireCmdOnly) {
    $props = Get-ItemProperty 'HKLM:\SOFTWARE\OpenSSH' -ErrorAction SilentlyContinue
    $shell = if ($null -ne $props) { [string]$props.DefaultShell } else { '' }
    $shell = $shell.Trim()
    $cmdOption = if ($null -ne $props) { [string]$props.DefaultShellCommandOption } else { '' }
    $cmdOption = $cmdOption.Trim()
    if ($RequireCmdOnly) {
        if ($shell -and $shell -ine (Join-Path $env:SystemRoot 'System32\cmd.exe')) {
            throw "Existing OpenSSH DefaultShell '$shell' is not cmd.exe; refusing to change it."
        }
        return
    }
    $leaf = if ($shell) { [IO.Path]::GetFileName($shell.Replace('/', '\')).ToLowerInvariant() } else { '' }
    if (-not $shell -or $leaf -eq 'cmd.exe') {
        if ($cmdOption -and $cmdOption.ToLowerInvariant() -ne '/c') {
            throw ("Unsupported OpenSSH DefaultShellCommandOption '$cmdOption' for cmd.exe; " +
                "remove HKLM:\SOFTWARE\OpenSSH\DefaultShellCommandOption or set it to '/c', then retry.")
        }
        return
    }
    if ($leaf -eq 'pwsh.exe' -or $leaf -eq 'powershell.exe') {
        if ($cmdOption -and $cmdOption.ToLowerInvariant() -notin @('-c', '-command')) {
            throw ("Unsupported OpenSSH DefaultShellCommandOption '$cmdOption' for $leaf; " +
                "remove HKLM:\SOFTWARE\OpenSSH\DefaultShellCommandOption or set it to '-c' or '-Command', then retry.")
        }
        return
    }
    throw ("Unsupported OpenSSH DefaultShell '$shell'; set HKLM:\SOFTWARE\OpenSSH\DefaultShell " +
        "to cmd.exe, powershell.exe, or pwsh.exe (or remove DefaultShell to use cmd.exe), then retry.")
}

function Resolve-InstallMode {
    $service = Get-Service sshd -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $marker) {
        $refusal = "Existing Omnigent enrollment marker at $marker; refusing to take ownership."
        try { Assert-Owned | Out-Null } catch { throw "$refusal $($_.Exception.Message)" }
        throw "$refusal Run `"omni host admin-terminal remove`" to remove this enrollment before retrying."
    }
    if ($service) {
        return 'attached'
    }
    $sshEntries = @(if (Test-Path -LiteralPath $sshDirectory) {
        Get-ChildItem -LiteralPath $sshDirectory -Force
    })
    if ($sshEntries.Count) {
        throw ("Existing ProgramData\ssh entries without an sshd service or Omnigent enrollment marker: " +
            "$($sshEntries.Name -join ', '). Refusing to take ownership. " +
            "For a fresh install, remove or move $sshDirectory after confirming nothing uses it; " +
            "to share an existing OpenSSH server instead, install and start sshd, then retry.")
    }
    Assert-SupportedDefaultShell -RequireCmdOnly:$true
    return 'fresh'
}

function Read-StreamAllBytes([IO.Stream]$Stream) {
    $Stream.Position = 0
    $ms = [IO.MemoryStream]::new()
    try {
        $Stream.CopyTo($ms)
        [byte[]]$bytes = $ms.ToArray()
        return ,$bytes
    } finally {
        $ms.Dispose()
    }
}

function Invoke-SshdDumpConfig([string]$SshdPath, [string]$ConfigPath, [string]$User) {
    if ($User -notmatch '^[\w .-]+$' -or $User.StartsWith('-')) {
        throw 'Invalid local username.'
    }
    $context = "user=$($User.ToLowerInvariant()),addr=127.0.0.1,host=localhost,laddr=127.0.0.1"
    $ErrorActionPreference = 'Continue'
    $output = & $SshdPath -T -f $ConfigPath -C $context 2>&1
    if ($LASTEXITCODE -ne 0) {
        $allLines = @($output | ForEach-Object {
            if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.Exception.Message } else { [string]$_ }
        })
        $detail = ($allLines -join "`n").Trim()
        throw ("Failed to read existing sshd configuration via sshd -T (exit $LASTEXITCODE): $detail. " +
            "Fix $ConfigPath (and host key permissions if reported) so `"sshd -T`" succeeds, then retry.")
    }
    $stdoutLines = @($output | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] } | ForEach-Object {
        [string]$_
    })
    return ,$stdoutLines
}

function Assert-AdminKeysAcl([string]$Path) {
    $acl = Get-Acl -LiteralPath $Path
    $allowedSids = @(
        'S-1-5-18',
        'S-1-5-32-544',
        'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
    )
    $ownerSid = $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
    if ($ownerSid -notin $allowedSids) {
        throw ("$Path has unexpected owner SID '$ownerSid' (must be Administrators or SYSTEM). " +
            "Fix ownership and ACL with icacls `"$Path`" /setowner `"*S-1-5-32-544`" /inheritance:r " +
            "/grant `"*S-1-5-18:F`" /grant `"*S-1-5-32-544:F`", then retry.")
    }
    foreach ($rule in $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
        if ($rule.AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow) { continue }
        $sidValue = $rule.IdentityReference.Value
        if ($sidValue -notin $allowedSids) {
            throw ("$Path grants access to '$sidValue' (must allow only SYSTEM and Administrators). " +
                "Fix ACL with icacls `"$Path`" /inheritance:r /grant `"*S-1-5-18:F`" /grant `"*S-1-5-32-544:F`", then retry.")
        }
    }
}

function Assert-Attachable([bool]$RunSshdConfigCheck) {
    if ($Username -notmatch '^[\w .-]+$' -or $Username.StartsWith('-')) {
        throw 'Invalid local username.'
    }
    $service = Get-Service sshd -ErrorAction SilentlyContinue
    if (-not $service) {
        throw 'Existing sshd service was not found; cannot attach.'
    }
    if ($service.Status -ne 'Running') {
        throw ("An existing sshd service is present (status: $($service.Status)), not running, " +
            "with no Omnigent enrollment marker. Start it with `"Start-Service sshd`" to attach, " +
            "or remove it with `"Remove-WindowsCapability -Online -Name $capability`" in elevated PowerShell " +
            'and restart Windows if asked.')
    }
    $sshdPath = Get-SshdExecutable
    $configPath = Join-Path $sshDirectory 'sshd_config'
    if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) {
        throw ("Existing sshd service has no $configPath; initialize or configure sshd_config " +
            "(or remove $capability and restart Windows if asked), then retry.")
    }
    $hostPubPath = Join-Path $sshDirectory 'ssh_host_ed25519_key.pub'
    if (-not (Test-Path -LiteralPath $hostPubPath -PathType Leaf)) {
        throw ("Existing sshd service is missing $hostPubPath required for host-key pinning; " +
            'generate host keys (run "ssh-keygen -A" and "Restart-Service sshd"), then retry.')
    }
    $hostPubText = (Get-Content -LiteralPath $hostPubPath -Raw).Trim()
    if ($hostPubText -notmatch '^ssh-ed25519 [A-Za-z0-9+/=]+(?: [^\r\n]*)?$') {
        throw ("Existing host public key at $hostPubPath is not a valid ssh-ed25519 public key; " +
            'regenerate it (run "ssh-keygen -A" and "Restart-Service sshd"), then retry.')
    }
    Assert-SupportedDefaultShell -RequireCmdOnly:$false
    if (-not $RunSshdConfigCheck) {
        return 0
    }
    $dumpLines = @(Invoke-SshdDumpConfig -SshdPath $sshdPath -ConfigPath $configPath -User $Username)
    $single = @{}
    $listenAddresses = [Collections.Generic.List[string]]::new()
    $hostKeys = [Collections.Generic.List[string]]::new()
    foreach ($rawLine in $dumpLines) {
        $trimmed = $rawLine.Trim()
        if (-not $trimmed) { continue }
        if ($trimmed -match '^(\S+)\s+(.*)$') {
            $key = $Matches[1].ToLowerInvariant()
            $val = $Matches[2].Trim()
            if ($key -eq 'listenaddress') {
                $listenAddresses.Add($val)
            } elseif ($key -eq 'hostkey') {
                $hostKeys.Add($val)
            } else {
                $single[$key] = $val
            }
        }
    }
    $pubkeyAuth = if ($single.ContainsKey('pubkeyauthentication')) { $single['pubkeyauthentication'] } else { '' }
    if ($pubkeyAuth.ToLowerInvariant() -ne 'yes') {
        throw ("Existing sshd config has PubkeyAuthentication '$pubkeyAuth' (must be 'yes'). " +
            "Set `"PubkeyAuthentication yes`" in $configPath and run `"Restart-Service sshd`", then retry.")
    }
    if ($single.ContainsKey('authenticationmethods')) {
        $methodsRaw = $single['authenticationmethods'].Trim()
        $methodsLower = $methodsRaw.ToLowerInvariant()
        $chains = @($methodsLower -split '\s+')
        if ($methodsLower -ne 'any' -and -not ($chains -contains 'publickey')) {
            throw ("Existing sshd config AuthenticationMethods '$methodsRaw' does not allow single-factor " +
                "'publickey' authentication. Include 'publickey' (or remove AuthenticationMethods) in $configPath " +
                'and run "Restart-Service sshd", then retry.')
        }
    }
    $authKeysRaw = if ($single.ContainsKey('authorizedkeysfile')) { $single['authorizedkeysfile'] } else { '' }
    $authTokens = @([regex]::Matches($authKeysRaw, '"([^"]+)"|(\S+)') | ForEach-Object {
        $tok = if ($_.Groups[1].Success) { $_.Groups[1].Value } else { $_.Groups[2].Value }
        $tok.Replace('\', '/').ToLowerInvariant()
    })
    $expectedAuthToken = '__programdata__/ssh/administrators_authorized_keys'
    $expectedAuthExpanded = ($env:ProgramData.Replace('\', '/').TrimEnd('/') + '/ssh/administrators_authorized_keys').ToLowerInvariant()
    if (-not (($authTokens -contains $expectedAuthToken) -or ($authTokens -contains $expectedAuthExpanded))) {
        throw ("Existing sshd config does not read administrator keys from __PROGRAMDATA__/ssh/administrators_authorized_keys " +
            "for user '$Username' (effective AuthorizedKeysFile: '$authKeysRaw'). " +
            "Ensure $configPath has `"Match Group administrators`" with " +
            '"AuthorizedKeysFile __PROGRAMDATA__/ssh/administrators_authorized_keys" and run "Restart-Service sshd", then retry.')
    }
    if ($hostKeys.Count -gt 0) {
        $normalizedHostKeys = @($hostKeys | ForEach-Object { $_.Trim('"').Replace('\', '/').ToLowerInvariant() })
        $expectedHostKeyToken = '__programdata__/ssh/ssh_host_ed25519_key'
        $expectedHostKeyExpanded = ($env:ProgramData.Replace('\', '/').TrimEnd('/') + '/ssh/ssh_host_ed25519_key').ToLowerInvariant()
        if (-not (($normalizedHostKeys -contains $expectedHostKeyToken) -or ($normalizedHostKeys -contains $expectedHostKeyExpanded))) {
            throw ("Existing sshd config does not enable __PROGRAMDATA__/ssh/ssh_host_ed25519_key " +
                "(effective HostKey: $($hostKeys -join ', ')). Add `"HostKey __PROGRAMDATA__/ssh/ssh_host_ed25519_key`" " +
                "to $configPath and run `"Restart-Service sshd`", then retry.")
        }
    }
    $loopbackPort = $null
    $wildcardPort = $null
    foreach ($entry in $listenAddresses) {
        $addrToken = ($entry -split '\s+', 2)[0]
        if ($addrToken -match '^127\.0\.0\.1:(\d+)$') {
            $parsed = [int]$Matches[1]
            if ($parsed -ge 1 -and $parsed -le 65535 -and $null -eq $loopbackPort) { $loopbackPort = $parsed }
        } elseif ($addrToken -match '^0\.0\.0\.0:(\d+)$') {
            $parsed = [int]$Matches[1]
            if ($parsed -ge 1 -and $parsed -le 65535 -and $null -eq $wildcardPort) { $wildcardPort = $parsed }
        }
    }
    $attachPort = if ($null -ne $loopbackPort) { $loopbackPort } else { $wildcardPort }
    if ($null -eq $attachPort) {
        throw ("Existing sshd config has no IPv4 loopback-reachable ListenAddress " +
            "(effective ListenAddress: $($listenAddresses -join ', ')). Add `"ListenAddress 127.0.0.1`" " +
            "(or `"ListenAddress 0.0.0.0`") to $configPath and run `"Restart-Service sshd`", then retry.")
    }
    $servicePid = (Get-CimInstance Win32_Service -Filter "Name='sshd'").ProcessId
    if (-not $servicePid) {
        throw ("Existing sshd service has no active process ID (status: $((Get-Service sshd).Status)). " +
            'Run "Restart-Service sshd", then retry.')
    }
    $listeners = @(Get-NetTCPConnection -ErrorAction Stop | Where-Object {
        $_.LocalPort -eq $attachPort -and $_.State -eq 'Listen'
    })
    $squatters = @($listeners | Where-Object {
        $_.OwningProcess -ne $servicePid -and $_.LocalAddress -in @('127.0.0.1', '0.0.0.0')
    })
    if ($squatters.Count) {
        $pids = ($squatters.OwningProcess | Select-Object -Unique) -join ', '
        throw ("Port $attachPort on 127.0.0.1/0.0.0.0 is bound by another process (PID: $pids), not sshd (PID: $servicePid). " +
            "Stop the conflicting listener or move sshd to an unused port in $configPath and run `"Restart-Service sshd`", then retry.")
    }
    $sshdLoopback = @($listeners | Where-Object {
        $_.OwningProcess -eq $servicePid -and $_.LocalAddress -in @('127.0.0.1', '0.0.0.0')
    })
    if (-not $sshdLoopback.Count) {
        throw ("sshd (PID: $servicePid) is not listening on 127.0.0.1:$attachPort or 0.0.0.0:$attachPort. " +
            "Run `"Restart-Service sshd`" and confirm $configPath binds 127.0.0.1:$attachPort, then retry.")
    }
    $authorization = Join-Path $sshDirectory 'administrators_authorized_keys'
    if (Test-Path -LiteralPath $authorization) {
        $item = Get-Item -LiteralPath $authorization -Force
        if ($item.PSIsContainer) {
            throw "$authorization is a directory, not a file. Replace it with a regular file (ACL: SYSTEM and Administrators only), then retry."
        }
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "$authorization is a reparse point (symlink/junction); refusing to modify it. Replace it with a regular file, then retry."
        }
        Assert-AdminKeysAcl $authorization
        [byte[]]$existingBytes = [IO.File]::ReadAllBytes($authorization)
        if (($existingBytes.Length -ge 2 -and $existingBytes[0] -eq 0xFF -and $existingBytes[1] -eq 0xFE) -or
            ($existingBytes.Length -ge 2 -and $existingBytes[0] -eq 0xFE -and $existingBytes[1] -eq 0xFF)) {
            throw ("$authorization is UTF-16 encoded (BOM present), which OpenSSH cannot parse. " +
                'Convert it to UTF-8 without BOM while keeping its SYSTEM/Administrators ACL, then retry.')
        }
    }
    return [int]$attachPort
}

function Assert-Owned {
    if (-not (Test-Path -LiteralPath $marker)) {
        throw 'Omnigent enrollment marker is missing; refusing removal.'
    }
    try {
        $markerText = Get-Content -LiteralPath $marker -Raw
    } catch {
        throw "Omnigent enrollment marker at $marker is not readable; refusing removal. $($_.Exception.Message)"
    }
    try {
        $record = ConvertFrom-Json -InputObject $markerText
    } catch {
        throw 'Omnigent enrollment marker is not valid JSON; refusing removal.'
    }
    if ($record.kind -cne 'omnigent-admin-terminal-v1') {
        throw 'Enrollment marker kind is not omnigent-admin-terminal-v1; refusing removal.'
    }
    if ($record.id -isnot [string] -or $record.id -notmatch '^[a-f0-9]{32}$') {
        throw 'Enrollment marker id is missing or invalid; refusing removal.'
    }
    if ($record.PSObject.Properties['mode'] -and ($record.mode -isnot [string] -or $record.mode -cnotin @('fresh', 'attached'))) {
        throw 'Enrollment marker mode is invalid; refusing removal.'
    }
    if ($EnrollmentId -and $record.id -cne $EnrollmentId) {
        throw 'Enrollment marker id does not match this installation; refusing removal.'
    }
    return $record
}

function Protect-File([string]$Path) {
    $acl = [Security.AccessControl.FileSecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner([Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'))
    foreach ($sid in @('S-1-5-18', 'S-1-5-32-544')) {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            [Security.Principal.SecurityIdentifier]::new($sid), 'FullControl', 'Allow'))
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
}

function Write-EnrollmentMarker([string]$Mode, [int]$Port = 22, [bool]$AddedLeadingNewline = $false) {
    New-Item -ItemType Directory -Path (Split-Path $marker) -Force | Out-Null
    $handle = [IO.File]::Open($marker, [IO.FileMode]::CreateNew)
    $handle.Dispose()
    Protect-File $marker
    & icacls.exe $marker /grant '*S-1-5-32-545:R' | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Could not make enrollment marker readable.' }
    $payload = if ($Mode -ceq 'attached') {
        @{
            kind = 'omnigent-admin-terminal-v1'
            id = $EnrollmentId
            mode = 'attached'
            port = $Port
            added_leading_newline = $AddedLeadingNewline
        }
    } else {
        @{ kind = 'omnigent-admin-terminal-v1'; id = $EnrollmentId }
    }
    $payload | ConvertTo-Json | Set-Content -LiteralPath $marker -Encoding ascii
}

function Add-AttachedAuthorizedKey([string]$Path, [string]$PublicBlob, [string]$EnrollmentId) {
    $entry = 'from="127.0.0.1",no-port-forwarding,no-agent-forwarding,no-X11-forwarding ' +
        $PublicBlob + ' omnigent-admin-terminal:' + $EnrollmentId
    $utf8 = [Text.UTF8Encoding]::new($false)
    if (-not (Test-Path -LiteralPath $Path)) {
        $created = [IO.File]::Open($Path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
        try {
            $data = $utf8.GetBytes($entry + "`n")
            $created.Write($data, 0, $data.Length)
        } finally {
            $created.Dispose()
        }
        Protect-File $Path
        return $false
    }
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.PSIsContainer -or (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) {
        throw "$Path must be a regular file."
    }
    $file = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    try {
        [byte[]]$existing = Read-StreamAllBytes $file
        if (($existing.Length -ge 2 -and $existing[0] -eq 0xFF -and $existing[1] -eq 0xFE) -or
            ($existing.Length -ge 2 -and $existing[0] -eq 0xFE -and $existing[1] -eq 0xFF)) {
            throw "$Path is UTF-16 encoded (BOM present); convert to UTF-8 without BOM, then retry."
        }
        $usesCrlf = $false
        for ($i = 0; $i -lt ($existing.Length - 1); $i++) {
            if ($existing[$i] -eq 0x0D -and $existing[$i + 1] -eq 0x0A) {
                $usesCrlf = $true
                break
            }
        }
        $eol = if ($usesCrlf) { "`r`n" } else { "`n" }
        $addedLeadingNewline = ($existing.Length -gt 0 -and $existing[$existing.Length - 1] -ne 0x0A)
        $prefix = if ($addedLeadingNewline) { $eol } else { '' }
        $appendBytes = $utf8.GetBytes($prefix + $entry + $eol)
        $file.Position = $file.Length
        $file.Write($appendBytes, 0, $appendBytes.Length)
        $file.Flush()
        return $addedLeadingNewline
    } finally {
        $file.Dispose()
    }
}

function Remove-AttachedAuthorizedKey([string]$Path, [string]$EnrollmentId, [bool]$TrimLeadingNewline) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.PSIsContainer -or (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) {
        throw "$Path must be a regular file; refusing removal."
    }
    $file = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    try {
        [byte[]]$bytes = Read-StreamAllBytes $file
        if ($bytes.Length -eq 0) { return }
        $segments = [Collections.Generic.List[byte[]]]::new()
        $start = 0
        for ($i = 0; $i -lt $bytes.Length; $i++) {
            if ($bytes[$i] -eq 0x0A) {
                $len = $i - $start + 1
                $slice = [byte[]]::new($len)
                [Array]::Copy($bytes, $start, $slice, 0, $len)
                $segments.Add($slice)
                $start = $i + 1
            }
        }
        if ($start -lt $bytes.Length) {
            $len = $bytes.Length - $start
            $slice = [byte[]]::new($len)
            [Array]::Copy($bytes, $start, $slice, 0, $len)
            $segments.Add($slice)
        }
        $utf8 = [Text.UTF8Encoding]::new($false)
        $tag = 'omnigent-admin-terminal:' + $EnrollmentId
        $pattern = '^\s*[^#\s].*\s+' + [regex]::Escape($tag) + '\s*$'
        $kept = [Collections.Generic.List[byte[]]]::new()
        $removedAny = $false
        $removedLast = $false
        for ($idx = 0; $idx -lt $segments.Count; $idx++) {
            $seg = $segments[$idx]
            $lineText = $utf8.GetString($seg).TrimStart([char]0xFEFF).TrimEnd("`r", "`n")
            if ($lineText -cmatch $pattern) {
                $removedAny = $true
                $removedLast = ($idx -eq ($segments.Count - 1))
                continue
            }
            $kept.Add($seg)
        }
        if (-not $removedAny) { return }
        if ($TrimLeadingNewline -and $removedLast -and $kept.Count -gt 0) {
            $last = $kept[$kept.Count - 1]
            $newLen = $last.Length
            if ($newLen -ge 2 -and $last[$newLen - 2] -eq 0x0D -and $last[$newLen - 1] -eq 0x0A) {
                $newLen -= 2
            } elseif ($newLen -ge 1 -and $last[$newLen - 1] -eq 0x0A) {
                $newLen -= 1
            }
            $trimmed = [byte[]]::new($newLen)
            if ($newLen -gt 0) { [Array]::Copy($last, 0, $trimmed, 0, $newLen) }
            $kept[$kept.Count - 1] = $trimmed
        }
        $file.Position = 0
        $total = [int64]0
        foreach ($seg in $kept) {
            if ($seg.Length -gt 0) {
                $file.Write($seg, 0, $seg.Length)
                $total += $seg.Length
            }
        }
        $file.SetLength($total)
        $file.Flush()
    } finally {
        $file.Dispose()
    }
}

function Write-Failure([string]$Message) {
    # Open only an existing result file and verify its marker before writing.
    $name = [IO.Path]::GetFileName($ResultPath)
    if ($name -cnotmatch '^\.omnigent-admin-terminal-[a-z0-9_]+\.result$') { return }
    $file = [IO.File]::Open($ResultPath, 'Open', 'ReadWrite', 'None')
    try {
        $markerBytes = [byte[]]::new($name.Length)
        if ($file.Length -ne $markerBytes.Length -or
            $file.Read($markerBytes, 0, $markerBytes.Length) -ne $markerBytes.Length -or
            [Text.Encoding]::ASCII.GetString($markerBytes) -cne $name) { return }
        $bytes = [Text.Encoding]::UTF8.GetBytes($Message)
        $file.Position = 0
        $file.Write($bytes, 0, $bytes.Length)
        $file.SetLength($bytes.Length)
    } finally {
        $file.Dispose()
    }
}

function Invoke-OpenSsh([string]$Name, [string[]]$Arguments) {
    $executable = Get-Command -Name (Join-Path $systemSsh $Name) -CommandType Application
    # Windows PowerShell treats redirected native stderr as PowerShell errors.
    $ErrorActionPreference = 'Continue'
    $output = & $executable.Path @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) {
        $message = ($output -join "`n").Trim()
        throw "$Name exited with code $LASTEXITCODE. $message"
    }
}

$step = $Action
try {
    if ($Action -eq 'Preflight') {
        $mode = Resolve-InstallMode
        if ($mode -ceq 'attached') {
            $step = 'attach preflight'
            Assert-Attachable -RunSshdConfigCheck:(Test-IsAdministrator) | Out-Null
        }
        exit 0
    }
    if ($Action -eq 'CheckOwned') {
        Assert-Owned | Out-Null
        exit 0
    }
    if (-not $Elevated) {
        $step = 'elevation'
        # Start-Process on Windows joins arguments; each path must retain its quotes.
        foreach ($value in @($PSCommandPath, $PublicKeyPath, $Username, $EnrollmentId, $ResultPath)) {
            if ($value.Contains('"') -or $value.Contains("`n") -or $value.Contains("`r")) {
                throw 'Invalid enrollment argument.'
            }
        }
        $arguments = @('-NoLogo', '-NoProfile', '-ExecutionPolicy', 'Bypass',
            '-File', ('"' + $PSCommandPath + '"'),
            '-Action', $Action, '-PublicKeyPath', ('"' + $PublicKeyPath + '"'),
            '-Username', ('"' + $Username + '"'), '-EnrollmentId', ('"' + $EnrollmentId + '"'),
            '-ResultPath', ('"' + $ResultPath + '"'), '-Elevated')
        $child = Start-Process -FilePath (Get-Process -Id $PID).Path -ArgumentList $arguments `
            -Verb RunAs -Wait -PassThru
        exit $child.ExitCode
    }
    $step = 'elevation'
    if (-not (Test-IsAdministrator)) {
        throw 'Run the enrollment step with administrator permission.'
    }
    if ($Action -eq 'Install') {
        $step = 'preflight'
        $mode = Resolve-InstallMode
        if ($EnrollmentId -notmatch '^[a-f0-9]{32}$') { throw 'Invalid enrollment id.' }
        if ($Username -notmatch '^[\w .-]+$' -or $Username.StartsWith('-')) { throw 'Invalid local username.' }
        $public = (Get-Content -LiteralPath $PublicKeyPath -Raw).Trim()
        if ($public -notmatch '^(ssh-ed25519 [A-Za-z0-9+/=]+)(?: [^\r\n]*)?$') { throw 'Invalid enrollment public key.' }
        $publicBlob = $Matches[1]
        if ($mode -ceq 'attached') {
            $step = 'attach preflight'
            $attachPort = Assert-Attachable -RunSshdConfigCheck:$true
            $authorization = Join-Path $sshDirectory 'administrators_authorized_keys'
            $addedLeadingNewline = $false
            if (Test-Path -LiteralPath $authorization -PathType Leaf) {
                [byte[]]$existingBytes = [IO.File]::ReadAllBytes($authorization)
                if ($existingBytes.Length -gt 0 -and $existingBytes[$existingBytes.Length - 1] -ne 0x0A) {
                    $addedLeadingNewline = $true
                }
            }
            $step = 'enrollment marker'
            Write-EnrollmentMarker -Mode 'attached' -Port $attachPort -AddedLeadingNewline $addedLeadingNewline
            $step = 'authorized keys'
            $actualAdded = Add-AttachedAuthorizedKey -Path $authorization -PublicBlob $publicBlob -EnrollmentId $EnrollmentId
            if ($actualAdded -ne $addedLeadingNewline) {
                @{
                    kind = 'omnigent-admin-terminal-v1'
                    id = $EnrollmentId
                    mode = 'attached'
                    port = $attachPort
                    added_leading_newline = $actualAdded
                } | ConvertTo-Json | Set-Content -LiteralPath $marker -Encoding ascii
            }
            exit 0
        }
        $step = 'enrollment marker'
        Write-EnrollmentMarker -Mode 'fresh'
        $step = 'capability'
        Add-WindowsCapability -Online -Name $capability | Out-Null
        $step = 'acl'
        New-Item -ItemType Directory -Path $sshDirectory -Force | Out-Null
        $directoryAcl = [Security.AccessControl.DirectorySecurity]::new()
        $directoryAcl.SetAccessRuleProtection($true, $false)
        $directoryAcl.SetOwner([Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'))
        foreach ($sid in @('S-1-5-18', 'S-1-5-32-544', 'S-1-5-32-545')) {
            $rights = if ($sid -eq 'S-1-5-32-545') { 'ReadAndExecute' } else { 'FullControl' }
            $directoryAcl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
                [Security.Principal.SecurityIdentifier]::new($sid), $rights,
                'ContainerInherit, ObjectInherit', 'None', 'Allow'))
        }
        Set-Acl -LiteralPath $sshDirectory -AclObject $directoryAcl
        $configPath = Join-Path $sshDirectory 'sshd_config'
        $authorization = Join-Path $sshDirectory 'administrators_authorized_keys'
        $step = 'config'
        @"
Port 22
ListenAddress 127.0.0.1
HostKey __PROGRAMDATA__/ssh/ssh_host_ed25519_key
PubkeyAuthentication yes
PasswordAuthentication no
AuthenticationMethods publickey
AllowUsers "$($Username.ToLowerInvariant())"
AllowTcpForwarding no
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
PermitUserEnvironment no
MaxAuthTries 3
LoginGraceTime 30
Match Group administrators
    AuthorizedKeysFile __PROGRAMDATA__/ssh/administrators_authorized_keys
"@ | Set-Content -LiteralPath $configPath -Encoding ascii
        ('from="127.0.0.1",no-port-forwarding,no-agent-forwarding,no-X11-forwarding ' + $public) |
            Set-Content -LiteralPath $authorization -Encoding ascii
        $step = 'acl'
        Protect-File $authorization
        Protect-File $configPath
        $step = 'host keys'
        Invoke-OpenSsh 'ssh-keygen.exe' @('-A')
        # Keygen runs as the installing administrator. The service loads keys as SYSTEM.
        foreach ($name in $hostKeyNames) {
            $path = Join-Path $sshDirectory $name
            if (Test-Path -LiteralPath $path -PathType Leaf) { Protect-File $path }
        }
        $step = 'sshd -t'
        Invoke-OpenSsh 'sshd.exe' @('-t', '-e', '-f', $configPath)
        $step = 'service start'
        Remove-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue
        Set-Service sshd -StartupType Automatic
        Start-Service sshd
        $step = 'listener check'
        # Win32-OpenSSH reports Running before it binds its listening socket.
        $elapsed = [Diagnostics.Stopwatch]::StartNew()
        do {
            $listeners = @(Get-NetTCPConnection -ErrorAction Stop | Where-Object {
                $_.LocalPort -eq 22 -and $_.State -eq 'Listen'
            })
            if ($listeners.Count -or $elapsed.Elapsed.TotalSeconds -ge 5) { break }
            Start-Sleep -Milliseconds 200
        } while ($true)
        if (-not $listeners.Count) {
            throw "No listener on port 22 after 5 seconds (sshd status: $((Get-Service sshd).Status))."
        }
        $servicePid = (Get-CimInstance Win32_Service -Filter "Name='sshd'").ProcessId
        if ($listeners.Count -ne 1 -or $listeners[0].LocalAddress -ne '127.0.0.1' -or
            $listeners[0].OwningProcess -ne $servicePid) {
            throw 'sshd did not exclusively bind 127.0.0.1:22.'
        }
        exit 0
    }
    $step = 'ownership check'
    $record = Assert-Owned
    if ($record.PSObject.Properties['mode'] -and $record.mode -ceq 'attached') {
        $authorization = Join-Path $sshDirectory 'administrators_authorized_keys'
        $trimLeadingNewline = [bool]($record.PSObject.Properties['added_leading_newline'] -and $record.added_leading_newline)
        $step = 'authorized keys'
        Remove-AttachedAuthorizedKey -Path $authorization -EnrollmentId $record.id -TrimLeadingNewline $trimLeadingNewline
        $step = 'enrollment marker'
        Remove-Item -LiteralPath $marker -Force
        exit 0
    }
    $step = 'service removal'
    Stop-Service sshd -ErrorAction SilentlyContinue
    if (Get-Service sshd -ErrorAction SilentlyContinue) { Set-Service sshd -StartupType Disabled }
    # This enrollment refused all pre-existing sshd state, so these are its sessions.
    Get-CimInstance Win32_Process -Filter "Name='sshd.exe'" | Where-Object {
        $_.ExecutablePath -ieq (Join-Path $systemSsh 'sshd.exe')
    } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    $step = 'capability removal'
    Remove-WindowsCapability -Online -Name $capability | Out-Null
    Remove-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue
    $step = 'file cleanup'
    $hostPublicKeyNames = $hostKeyNames | ForEach-Object { "$_.pub" }
    foreach ($name in @('sshd_config', 'administrators_authorized_keys') + $hostKeyNames + $hostPublicKeyNames) {
        $path = Join-Path $sshDirectory $name
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }
    }
    $logs = Join-Path $sshDirectory 'logs'
    if (Test-Path -LiteralPath $logs -PathType Container) { [IO.Directory]::Delete($logs, $true) }
    if ((Test-Path -LiteralPath $sshDirectory -PathType Container) -and
        -not @(Get-ChildItem -LiteralPath $sshDirectory -Force).Count) {
        [IO.Directory]::Delete($sshDirectory)
    }
    Remove-Item -LiteralPath $marker -Force
} catch {
    $failure = "${step}: $($_.Exception.Message)"
    try { Write-Failure $failure } catch { Write-Error $failure -ErrorAction Continue }
    exit 1
}
