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

function Split-CommandLine([string]$CommandLine) {
    $tokens = [Collections.Generic.List[string]]::new()
    $current = [Text.StringBuilder]::new()
    $inToken = $false
    $inQuotes = $false
    for ($i = 0; $i -lt $CommandLine.Length; $i++) {
        $ch = $CommandLine[$i]
        if ($ch -eq '"') {
            $inQuotes = -not $inQuotes
            $inToken = $true
        } elseif (-not $inQuotes -and [char]::IsWhiteSpace($ch)) {
            if ($inToken) {
                $tokens.Add($current.ToString())
                $null = $current.Clear()
                $inToken = $false
            }
        } else {
            $null = $current.Append($ch)
            $inToken = $true
        }
    }
    if ($inQuotes) {
        throw "Existing sshd service PathName has an unterminated quote: $CommandLine"
    }
    if ($inToken) {
        $tokens.Add($current.ToString())
    }
    return $tokens.ToArray()
}

function Get-SshdServiceSpec {
    $cim = Get-CimInstance Win32_Service -Filter "Name='sshd'" -ErrorAction Stop
    if ($null -eq $cim) {
        throw 'Existing sshd service was not found via Win32_Service; cannot attach.'
    }
    $pathName = if ($cim.PathName) { ([string]$cim.PathName).Trim() } else { '' }
    if (-not $pathName) {
        throw ("Existing sshd service has an empty ImagePath/PathName; repair the Windows OpenSSH Server " +
            "service (or remove it with Remove-WindowsCapability -Online -Name $capability) and retry.")
    }
    if ($pathName -notmatch '["]' -and (Test-Path -LiteralPath $pathName -PathType Leaf)) {
        return @{
            Executable = $pathName
            ConfigPath = (Join-Path $sshDirectory 'sshd_config')
        }
    }
    $tokens = @(Split-CommandLine $pathName)
    $candidate = if ($tokens.Count -gt 0) { $tokens[0] } else { '' }
    if (-not $candidate -or -not (Test-Path -LiteralPath $candidate -PathType Leaf)) {
        throw ("Existing sshd service executable was not found at '$candidate'; " +
            "repair the Windows OpenSSH Server installation (or remove it with " +
            "Remove-WindowsCapability -Online -Name $capability) and retry.")
    }
    $defaultConfig = Join-Path $sshDirectory 'sshd_config'
    return @{
        Executable = $candidate
        ConfigPath = (Resolve-SshdServiceConfigPath -PathName $pathName -Tokens $tokens -DefaultConfigPath $defaultConfig)
    }
}

function Resolve-SshdServiceConfigPath([string]$PathName, [string[]]$Tokens, [string]$DefaultConfigPath) {
    $configPath = $DefaultConfigPath
    $seenConfigFlag = $false
    for ($idx = 1; $idx -lt $Tokens.Count; $idx++) {
        $arg = $Tokens[$idx]
        if ($arg -ceq '-f') {
            if ($seenConfigFlag -or ($idx + 1) -ge $Tokens.Count -or -not $Tokens[$idx + 1].Trim()) {
                throw "Existing sshd service command line has an invalid -f argument ('$PathName'); fix the sshd service path and retry."
            }
            $configPath = $Tokens[$idx + 1].Trim()
            $seenConfigFlag = $true
            $idx++
        } elseif ($arg.StartsWith('-f', [StringComparison]::Ordinal)) {
            $gluedConfig = $arg.Substring(2).Trim()
            if ($seenConfigFlag -or -not $gluedConfig) {
                throw "Existing sshd service command line has an invalid -f argument ('$PathName'); fix the sshd service path and retry."
            }
            $configPath = $gluedConfig
            $seenConfigFlag = $true
        } else {
            throw ("Existing sshd service command line uses unsupported argument '$arg' ('$PathName'); " +
                "remove command-line overrides from the sshd service and put settings in $DefaultConfigPath instead, then retry.")
        }
    }
    if ($seenConfigFlag -and $configPath -notmatch '^(?:[A-Za-z]:[\\/]|\\\\[^\\/]+[\\/][^\\/]+)') {
        throw ("Existing sshd service command line uses a relative -f config path '$configPath' ('$PathName'); " +
            "configure an absolute config path in the sshd service (or use default $DefaultConfigPath) and retry.")
    }
    return $configPath
}

function Assert-SupportedDefaultShell([bool]$RequireCmdOnly) {
    $regPath = 'HKLM:\SOFTWARE\OpenSSH'
    $shell = ''
    $cmdOption = ''
    if (Test-Path -LiteralPath $regPath -ErrorAction Stop) {
        $props = Get-ItemProperty -LiteralPath $regPath -ErrorAction Stop
        $shellProp = $props.PSObject.Properties['DefaultShell']
        if ($null -ne $shellProp) {
            if ($shellProp.Value -isnot [string] -or -not $shellProp.Value.Trim()) {
                throw 'Invalid HKLM:\SOFTWARE\OpenSSH\DefaultShell value; set it to a valid shell path or remove it to use cmd.exe, then retry.'
            }
            $shell = $shellProp.Value.Trim()
        }
        $optProp = $props.PSObject.Properties['DefaultShellCommandOption']
        if ($null -ne $optProp) {
            if ($optProp.Value -isnot [string] -or -not $optProp.Value.Trim()) {
                throw 'Invalid HKLM:\SOFTWARE\OpenSSH\DefaultShellCommandOption value; set it to a non-empty option or remove it, then retry.'
            }
            $cmdOption = $optProp.Value.Trim()
        }
    }
    if ($RequireCmdOnly) {
        if ($shell -and $shell -ine (Join-Path $env:SystemRoot 'System32\cmd.exe')) {
            throw "Existing OpenSSH DefaultShell '$shell' is not cmd.exe; refusing to change it."
        }
        if ($cmdOption -and $cmdOption.ToLowerInvariant() -ne '/c') {
            throw ("Unsupported OpenSSH DefaultShellCommandOption '$cmdOption' for cmd.exe; " +
                "remove HKLM:\SOFTWARE\OpenSSH\DefaultShellCommandOption or set it to '/c', then retry.")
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

function Invoke-SshdDumpConfig([string]$SshdPath, [string]$ConfigPath, [string]$User, [int]$LocalPort) {
    if ($User -notmatch '^[\w .-]+$' -or $User.StartsWith('-')) {
        throw 'Invalid local username.'
    }
    if ($LocalPort -lt 1 -or $LocalPort -gt 65535) {
        throw "Invalid OpenSSH local port: $LocalPort"
    }
    $context = "user=$($User.ToLowerInvariant()),addr=127.0.0.1,host=localhost,laddr=127.0.0.1,lport=$LocalPort"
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
    return $stdoutLines
}

function ConvertFrom-SshdConfigDump([string[]]$DumpLines) {
    $single = @{}
    $listenAddresses = [Collections.Generic.List[string]]::new()
    $hostKeys = [Collections.Generic.List[string]]::new()
    foreach ($rawLine in $DumpLines) {
        $trimmed = ([string]$rawLine).Trim()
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
    return @{
        Single = $single
        ListenAddresses = $listenAddresses
        HostKeys = $hostKeys
    }
}

function Assert-AdminKeysAcl([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    if ($item.PSIsContainer -or (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) {
        throw "$Path must be a regular file (not a directory or reparse point)."
    }
    $acl = Get-Acl -LiteralPath $Path
    $allowedSids = @(
        'S-1-5-18',
        'S-1-5-32-544'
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
    $serviceSpec = Get-SshdServiceSpec
    $sshdPath = $serviceSpec.Executable
    $configPath = $serviceSpec.ConfigPath
    if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) {
        throw ("Existing sshd service has no $configPath; initialize or configure $configPath " +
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
    $servicePid = (Get-CimInstance Win32_Service -Filter "Name='sshd'").ProcessId
    if (-not $servicePid) {
        throw ("Existing sshd service has no active process ID (status: $((Get-Service sshd).Status)). " +
            'Run "Restart-Service sshd", then retry.')
    }
    $allListeners = @(Get-NetTCPConnection -ErrorAction Stop | Where-Object { $_.State -eq 'Listen' })
    $probePort = 22
    $sshdIpv4 = @($allListeners | Where-Object {
        $_.OwningProcess -eq $servicePid -and $_.LocalAddress -in @('127.0.0.1', '0.0.0.0') -and
        $_.LocalPort -ge 1 -and $_.LocalPort -le 65535
    })
    $sshdLoopbackSeed = @($sshdIpv4 | Where-Object { $_.LocalAddress -eq '127.0.0.1' })
    if ($sshdLoopbackSeed.Count -gt 0) {
        $probePort = [int]$sshdLoopbackSeed[0].LocalPort
    } elseif ($sshdIpv4.Count -gt 0) {
        $probePort = [int]$sshdIpv4[0].LocalPort
    }
    $parsed = ConvertFrom-SshdConfigDump @(Invoke-SshdDumpConfig -SshdPath $sshdPath -ConfigPath $configPath -User $Username -LocalPort $probePort)
    $listenAddresses = $parsed.ListenAddresses
    $loopbackPort = $null
    $wildcardPort = $null
    foreach ($entry in $listenAddresses) {
        $addrToken = ($entry -split '\s+', 2)[0]
        if ($addrToken -match '^127\.0\.0\.1:(\d+)$') {
            $parsedPort = [int]$Matches[1]
            if ($parsedPort -ge 1 -and $parsedPort -le 65535 -and $null -eq $loopbackPort) { $loopbackPort = $parsedPort }
        } elseif ($addrToken -match '^0\.0\.0\.0:(\d+)$') {
            $parsedPort = [int]$Matches[1]
            if ($parsedPort -ge 1 -and $parsedPort -le 65535 -and $null -eq $wildcardPort) { $wildcardPort = $parsedPort }
        }
    }
    $attachPort = if ($null -ne $loopbackPort) { $loopbackPort } else { $wildcardPort }
    if ($null -eq $attachPort) {
        throw ("Existing sshd config has no IPv4 loopback-reachable ListenAddress " +
            "(effective ListenAddress: $($listenAddresses -join ', ')). Add `"ListenAddress 127.0.0.1`" " +
            "(or `"ListenAddress 0.0.0.0`") to $configPath and run `"Restart-Service sshd`", then retry.")
    }
    $listeners = @($allListeners | Where-Object { $_.LocalPort -eq $attachPort })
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
    if ($attachPort -ne $probePort) {
        $parsed = ConvertFrom-SshdConfigDump @(Invoke-SshdDumpConfig -SshdPath $sshdPath -ConfigPath $configPath -User $Username -LocalPort $attachPort)
    }
    $single = $parsed.Single
    $hostKeys = $parsed.HostKeys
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
    $authorization = Join-Path $sshDirectory 'administrators_authorized_keys'
    try {
        $authItem = Get-Item -LiteralPath $authorization -Force -ErrorAction Stop
    } catch [System.Management.Automation.ItemNotFoundException] {
        $authItem = $null
    }
    if ($null -eq $authItem) {
        throw ("$authorization does not exist; attach mode only appends to an existing regular file with " +
            "SYSTEM and Administrators ACL. Create an empty UTF-8 file there (e.g. New-Item -ItemType File " +
            "-Path `"$authorization`"; icacls `"$authorization`" /setowner `"*S-1-5-32-544`" /inheritance:r " +
            '/grant "*S-1-5-18:F" /grant "*S-1-5-32-544:F"), then retry.')
    }
    if ($authItem.PSIsContainer) {
        throw "$authorization is a directory, not a file. Replace it with a regular file (ACL: SYSTEM and Administrators only), then retry."
    }
    if (($authItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "$authorization is a reparse point (symlink/junction); refusing to modify it. Replace it with a regular file, then retry."
    }
    Assert-AdminKeysAcl $authorization
    [byte[]]$existingBytes = [IO.File]::ReadAllBytes($authorization)
    if (($existingBytes.Length -ge 2 -and $existingBytes[0] -eq 0xFF -and $existingBytes[1] -eq 0xFE) -or
        ($existingBytes.Length -ge 2 -and $existingBytes[0] -eq 0xFE -and $existingBytes[1] -eq 0xFF)) {
        throw ("$authorization is UTF-16 encoded (BOM present), which OpenSSH cannot parse. " +
            'Convert it to UTF-8 without BOM while keeping its SYSTEM/Administrators ACL, then retry.')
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
    $trimmedMarker = ([string]$markerText).TrimStart([char]0xFEFF).Trim()
    try {
        $record = ConvertFrom-Json -InputObject $trimmedMarker
    } catch {
        throw 'Omnigent enrollment marker is not valid JSON; refusing removal.'
    }
    if (-not ($trimmedMarker.StartsWith('{') -and $trimmedMarker.EndsWith('}')) -or
        $null -eq $record -or $record -is [System.Array] -or
        $record -isnot [System.Management.Automation.PSCustomObject]) {
        throw 'Omnigent enrollment marker must be a JSON object; refusing removal.'
    }
    $idProp = $record.PSObject.Properties['id']
    if (-not $idProp -or $idProp.Value -isnot [string] -or $idProp.Value -cnotmatch '\A[a-f0-9]{32}\z') {
        throw 'Enrollment marker id is missing or invalid; refusing removal.'
    }
    $propNames = @($record.PSObject.Properties | ForEach-Object { $_.Name })
    $kindProp = $record.PSObject.Properties['kind']
    $kind = if ($kindProp -and $kindProp.Value -is [string]) { $kindProp.Value } else { '' }
    if ($kind -ceq 'omnigent-admin-terminal-v1') {
        $unexpected = @($propNames | Where-Object { $_ -cnotin @('kind', 'id') })
        if ($unexpected.Count -gt 0) {
            throw "Fresh enrollment marker contains unexpected fields ($($unexpected -join ', ')); refusing removal."
        }
    } elseif ($kind -ceq 'omnigent-admin-terminal-attached-v1') {
        $modeProp = $record.PSObject.Properties['mode']
        if (-not $modeProp -or $modeProp.Value -isnot [string] -or $modeProp.Value -cne 'attached') {
            throw 'Enrollment marker mode is invalid; refusing removal.'
        }
        $portProp = $record.PSObject.Properties['port']
        if (-not $portProp -or ($portProp.Value -isnot [int] -and $portProp.Value -isnot [long]) -or
            $portProp.Value -lt 1 -or $portProp.Value -gt 65535) {
            throw 'Enrollment marker port is invalid; refusing removal.'
        }
        $sepProp = $record.PSObject.Properties['leading_separator_length']
        if (-not $sepProp -or ($sepProp.Value -isnot [int] -and $sepProp.Value -isnot [long]) -or
            $sepProp.Value -lt 0 -or $sepProp.Value -gt 2) {
            throw 'Enrollment marker leading_separator_length is invalid; refusing removal.'
        }
        $unexpected = @($propNames | Where-Object {
            $_ -cnotin @('kind', 'id', 'mode', 'port', 'leading_separator_length')
        })
        if ($unexpected.Count -gt 0) {
            throw "Attached enrollment marker contains unexpected fields ($($unexpected -join ', ')); refusing removal."
        }
    } else {
        throw 'Enrollment marker kind is invalid; refusing removal.'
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

function Write-EnrollmentMarker([string]$Mode, [int]$Port = 22, [int]$LeadingSeparatorLength = 0) {
    New-Item -ItemType Directory -Path (Split-Path $marker) -Force | Out-Null
    $handle = [IO.File]::Open($marker, [IO.FileMode]::CreateNew)
    $handle.Dispose()
    try {
        Protect-File $marker
        & icacls.exe $marker /grant '*S-1-5-32-545:R' | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Could not make enrollment marker readable.' }
        $payload = if ($Mode -ceq 'attached') {
            @{
                kind = 'omnigent-admin-terminal-attached-v1'
                id = $EnrollmentId
                mode = 'attached'
                port = $Port
                leading_separator_length = $LeadingSeparatorLength
            }
        } else {
            @{ kind = 'omnigent-admin-terminal-v1'; id = $EnrollmentId }
        }
        $payload | ConvertTo-Json | Set-Content -LiteralPath $marker -Encoding ascii
    } catch {
        Remove-Item -LiteralPath $marker -Force -ErrorAction SilentlyContinue
        throw
    }
}

function Add-AttachedAuthorizedKey(
    [string]$Path,
    [string]$PublicBlob,
    [string]$EnrollmentId,
    [scriptblock]$BeforeWrite = $null
) {
    $tag = 'omnigent-admin-terminal:' + $EnrollmentId
    $entry = 'from="127.0.0.1",no-port-forwarding,no-agent-forwarding,no-X11-forwarding ' +
        $PublicBlob + ' ' + $tag
    $utf8 = [Text.UTF8Encoding]::new($false)
    try {
        $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    } catch [System.Management.Automation.ItemNotFoundException] {
        $item = $null
    }
    if ($null -eq $item) {
        throw "$Path does not exist; attach mode requires an existing regular file with SYSTEM and Administrators ACL."
    }
    if ($item.PSIsContainer -or (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) {
        throw "$Path must be a regular file."
    }
    Assert-AdminKeysAcl $Path
    $file = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    try {
        [byte[]]$existing = Read-StreamAllBytes $file
        if (($existing.Length -ge 2 -and $existing[0] -eq 0xFF -and $existing[1] -eq 0xFE) -or
            ($existing.Length -ge 2 -and $existing[0] -eq 0xFE -and $existing[1] -eq 0xFF)) {
            throw "$Path is UTF-16 encoded (BOM present); convert to UTF-8 without BOM, then retry."
        }
        $existingText = $utf8.GetString($existing)
        if ($existingText -cmatch ('(?m)^\s*[^#\s].*\s+' + [regex]::Escape($tag) + '\s*$')) {
            throw "Enrollment tag '$tag' already exists in $Path; refusing duplicate entry."
        }
        $usesCrlf = $false
        for ($i = 0; $i -lt ($existing.Length - 1); $i++) {
            if ($existing[$i] -eq 0x0D -and $existing[$i + 1] -eq 0x0A) {
                $usesCrlf = $true
                break
            }
        }
        $eol = if ($usesCrlf) { "`r`n" } else { "`n" }
        $leadingSeparator = if ($existing.Length -gt 0 -and $existing[$existing.Length - 1] -ne 0x0A) { $eol } else { '' }
        $prefixBytes = $utf8.GetBytes($leadingSeparator)
        $entryBytes = $utf8.GetBytes($entry + $eol)
        if ($null -ne $BeforeWrite) {
            & $BeforeWrite ([int]$prefixBytes.Length)
        }
        $file.Position = $file.Length
        if ($prefixBytes.Length -gt 0) {
            $file.Write($prefixBytes, 0, $prefixBytes.Length)
        }
        $file.Write($entryBytes, 0, $entryBytes.Length)
        $file.Flush()
        return [int]$prefixBytes.Length
    } finally {
        $file.Dispose()
    }
}

function Remove-AttachedAuthorizedKey([string]$Path, [string]$EnrollmentId, [int]$LeadingSeparatorLength) {
    try {
        $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    } catch [System.Management.Automation.ItemNotFoundException] {
        return
    }
    if ($item.PSIsContainer -or (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)) {
        throw "$Path must be a regular file; refusing removal."
    }
    Assert-AdminKeysAcl $Path
    $file = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    try {
        [byte[]]$bytes = Read-StreamAllBytes $file
        if ($bytes.Length -eq 0) { return }
        if (($bytes.Length -ge 2 -and $bytes[0] -eq 0xFF -and $bytes[1] -eq 0xFE) -or
            ($bytes.Length -ge 2 -and $bytes[0] -eq 0xFE -and $bytes[1] -eq 0xFF)) {
            throw "$Path is UTF-16 encoded (BOM present); refusing removal."
        }
        $segments = [Collections.Generic.List[hashtable]]::new()
        $start = 0
        for ($i = 0; $i -lt $bytes.Length; $i++) {
            if ($bytes[$i] -eq 0x0A) {
                $segments.Add(@{ Start = $start; End = $i + 1 })
                $start = $i + 1
            }
        }
        if ($start -lt $bytes.Length) {
            $segments.Add(@{ Start = $start; End = $bytes.Length })
        }
        $utf8 = [Text.UTF8Encoding]::new($false)
        $tag = 'omnigent-admin-terminal:' + $EnrollmentId
        $pattern = '^\s*[^#\s].*\s+' + [regex]::Escape($tag) + '\s*$'
        $matchesFound = [Collections.Generic.List[int]]::new()
        for ($idx = 0; $idx -lt $segments.Count; $idx++) {
            $seg = $segments[$idx]
            $segLen = [int]$seg.End - [int]$seg.Start
            $lineText = $utf8.GetString($bytes, [int]$seg.Start, $segLen).TrimStart([char]0xFEFF).TrimEnd("`r", "`n")
            if ($lineText -cmatch $pattern) {
                $matchesFound.Add($idx)
            }
        }
        if ($matchesFound.Count -eq 0) { return }
        if ($matchesFound.Count -gt 1) {
            throw ("Found $($matchesFound.Count) matching enrollment lines for '$tag' in $Path; " +
                'refusing removal to avoid altering unrelated entries.')
        }
        $matchIdx = $matchesFound[0]
        $removeStart = [int]$segments[$matchIdx].Start
        $removeEnd = [int]$segments[$matchIdx].End
        $isLastSegment = ($matchIdx -eq ($segments.Count - 1))
        if ($isLastSegment -and $LeadingSeparatorLength -gt 0 -and $removeStart -ge $LeadingSeparatorLength) {
            $sepMatches = if ($LeadingSeparatorLength -eq 2) {
                ($bytes[$removeStart - 2] -eq 0x0D -and $bytes[$removeStart - 1] -eq 0x0A)
            } elseif ($LeadingSeparatorLength -eq 1) {
                ($bytes[$removeStart - 1] -eq 0x0A)
            } else {
                $false
            }
            if ($sepMatches) {
                $removeStart -= $LeadingSeparatorLength
            }
        }
        $prefixLen = $removeStart
        $suffixLen = $bytes.Length - $removeEnd
        $file.Position = 0
        if ($prefixLen -gt 0) {
            $file.Write($bytes, 0, $prefixLen)
        }
        if ($suffixLen -gt 0) {
            $file.Write($bytes, $removeEnd, $suffixLen)
        }
        $newLength = [int64]($prefixLen + $suffixLen)
        $file.SetLength($newLength)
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
        if ($EnrollmentId -cnotmatch '\A[a-f0-9]{32}\z') { throw 'Invalid enrollment id.' }
        if ($Username -notmatch '^[\w .-]+$' -or $Username.StartsWith('-')) { throw 'Invalid local username.' }
        $public = (Get-Content -LiteralPath $PublicKeyPath -Raw).Trim()
        if ($public -notmatch '^(ssh-ed25519 [A-Za-z0-9+/=]+)(?: [^\r\n]*)?$') { throw 'Invalid enrollment public key.' }
        $publicBlob = $Matches[1]
        if ($mode -ceq 'attached') {
            $step = 'attach preflight'
            $attachPort = Assert-Attachable -RunSshdConfigCheck:$true
            $authorization = Join-Path $sshDirectory 'administrators_authorized_keys'
            Add-AttachedAuthorizedKey -Path $authorization -PublicBlob $publicBlob -EnrollmentId $EnrollmentId -BeforeWrite {
                param([int]$LeadingSeparatorLength)
                Write-EnrollmentMarker -Mode 'attached' -Port $attachPort -LeadingSeparatorLength $LeadingSeparatorLength
                $script:step = 'authorized keys'
            } | Out-Null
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
    if ($record.kind -ceq 'omnigent-admin-terminal-attached-v1') {
        $authorization = Join-Path $sshDirectory 'administrators_authorized_keys'
        $sepLen = [int]$record.leading_separator_length
        $step = 'authorized keys'
        Remove-AttachedAuthorizedKey -Path $authorization -EnrollmentId $record.id -LeadingSeparatorLength $sepLen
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
