# Checks what the agent needs on the REMOTE computer.
# Changes nothing, unless you add -Install: then missing programs are installed with winget.
param([switch]$Install)

function Test-Python {
    if (-not (Get-Command python -ErrorAction SilentlyContinue)) { return $false }
    return (& python -c "import sys; print(sys.version_info >= (3, 9))" 2>$null) -eq 'True'
}

function Test-Rclone {
    return [bool](Get-Command rclone -ErrorAction SilentlyContinue)
}

$needs = @(
    @{ Name = 'Python 3.9 or newer'; Id = 'Python.Python.3.13'; Test = ${function:Test-Python} },
    @{ Name = 'rclone'; Id = 'Rclone.Rclone'; Test = ${function:Test-Rclone} }
)
$missing = 0

foreach ($need in $needs) {
    $ok = & $need.Test
    if (-not $ok -and $Install) {
        Write-Output "Installing $($need.Name) ($($need.Id)) ..."
        & winget install -e --id $need.Id --source winget
        $env:Path = [Environment]::GetEnvironmentVariable('Path', 'User') + ';' +
                    [Environment]::GetEnvironmentVariable('Path', 'Machine')
        $ok = & $need.Test
    }
    if ($ok) {
        Write-Output "OK       $($need.Name)"
    } else {
        $missing++
        Write-Output "MISSING  $($need.Name)   -> winget install -e --id $($need.Id)"
    }
}

foreach ($drive in Get-PSDrive -PSProvider FileSystem) {
    Write-Output ("Drive    {0}:  {1:N0} GB used" -f $drive.Name, ($drive.Used / 1e9))
}

if ($missing) {
    Write-Output "Not ready. Run this again with -Install, or install the missing programs yourself."
} elseif (Test-Path (Join-Path $PSScriptRoot 'agent_data\rclone.conf')) {
    Write-Output "Ready and paired. Next: python agent.py start --roots D"
} else {
    Write-Output "Ready. Next, typed by the user in a visible terminal: python agent.py pair"
}
