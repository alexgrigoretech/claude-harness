param([Parameter(Mandatory = $true)][string]$Root, [switch]$DryRun)
$ErrorActionPreference = 'Stop'
function Invoke-Icacls {
    # Windows PowerShell 5.1 turns redirected native stderr into error records.
    $ErrorActionPreference = 'SilentlyContinue'
    & icacls @args 2>$null | Out-Null
    return ($LASTEXITCODE -eq 0)
}
$sidType = [System.Security.Principal.SecurityIdentifier]
$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$Root = (Resolve-Path -LiteralPath $Root).ProviderPath
$rootAcl = Get-Acl -LiteralPath $Root
if ($rootAcl.GetOwner($sidType).Value -ne $me) { 'skipped=root-not-owned'; exit 0 }
$full = [System.Security.AccessControl.FileSystemRights]::FullControl
$both = [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
$noPropagate = [System.Security.AccessControl.PropagationFlags]::NoPropagateInherit
$explicit = @($rootAcl.GetAccessRules($true, $false, $sidType) | Where-Object { $_.AccessControlType -eq 'Allow' -and ($_.InheritanceFlags -band $both) -eq $both -and ($_.PropagationFlags -band $noPropagate) -eq 0 })
$granted = 0
if (-not ($explicit | Where-Object { $_.IdentityReference.Value -eq $me -and ($_.FileSystemRights -band $full) -eq $full })) {
    if ($DryRun) {
        $granted = 1
    } else {
        if (Invoke-Icacls $Root /grant "*${me}:(OI)(CI)F" /Q) { $granted = 1 }
    }
}
# Windows replaces these with the real creator on inheritance, so children never carry them.
$creatorPlaceholders = @('S-1-3-0', 'S-1-3-1')
$need = @($explicit | ForEach-Object { $_.IdentityReference.Value } | Where-Object { $_ -ne $me -and $_ -notin $creatorPlaceholders } | Sort-Object -Unique)
function Test-ItemEntries($Acl) {
    if ($need.Count -eq 0) { return $true }
    $have = @(foreach ($rule in $Acl.GetAccessRules($true, $true, $sidType)) { $rule.IdentityReference.Value })
    foreach ($sid in $need) {
        if ($have -notcontains $sid) { return $false }
    }
    return $true
}
$skip = @('.git', 'node_modules')
$scanned = 0; $repaired = 0; $failed = 0; $limit = 20000
$stack = New-Object System.Collections.Stack
$stack.Push($Root)
while ($stack.Count -gt 0 -and $scanned -lt $limit) {
    $folder = $stack.Pop()
    foreach ($item in @(Get-ChildItem -LiteralPath $folder -Force -ErrorAction SilentlyContinue)) {
        if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { continue }
        if ($item.PSIsContainer -and $skip -contains $item.Name) { continue }
        if ($item.PSIsContainer) { $stack.Push($item.FullName) }
        $scanned++
        try {
            $acl = Get-Acl -LiteralPath $item.FullName
            $owned = $acl.GetOwner($sidType).Value -eq $me
            if ($acl.AreAccessRulesProtected) {
                if (-not $owned) { $failed++ }
                continue
            }
            $bad = -not ($owned -and (Test-ItemEntries $acl))
        } catch { $bad = $true }
        if (-not $bad) { continue }
        if ($DryRun) { $repaired++; continue }
        Invoke-Icacls $item.FullName /setowner "*$me" /C /Q | Out-Null
        Invoke-Icacls $item.FullName /reset /C /Q | Out-Null
        try {
            $acl = Get-Acl -LiteralPath $item.FullName
            $owned = $acl.GetOwner($sidType).Value -eq $me
            if ($owned -and (Test-ItemEntries $acl)) { $repaired++ } else { $failed++ }
        } catch { $failed++ }
    }
}
$summary = "scanned=$scanned repaired=$repaired failed=$failed granted=$granted"
if ($stack.Count -gt 0) { $summary += ' truncated=1' }
$summary
