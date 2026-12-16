# Idempotent installer for nwpu-campus CLI and matching AI agent skills (Windows PowerShell 5.1 / 7+).
# Strict rules: reuse existing uv/pipx/nwpu-campus/skills, never overwrite, never touch credentials.

& {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'

    $DefaultSource = 'https://github.com/Jerry2003sky/nwpu-campus/archive/refs/heads/main.zip'
    $DefaultUvInstaller = 'https://astral.sh/uv/install.ps1'

    $state = @{
        TmpDir       = $null
        CliBin       = $null
        CliVersion   = $null
        CliInstaller = 'existing'
        SkillMode    = 'prompt'
    }

    function Enable-Tls12 {
        try {
            $proto = [Net.ServicePointManager]::SecurityProtocol
            [Net.ServicePointManager]::SecurityProtocol = $proto -bor [Net.SecurityProtocolType]::Tls12
        } catch {
            # Ignore on runtimes where TLS is managed by the OS.
        }
    }

    function Ensure-TmpDir {
        if (-not $state.TmpDir) {
            $base = [IO.Path]::GetTempPath()
            $name = 'nwpu-campus-install-' + [Guid]::NewGuid().ToString('N').Substring(0, 8)
            $dir = Join-Path $base $name
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
            $state.TmpDir = $dir
        }
        return $state.TmpDir
    }

    function Normalize-WinPath {
        param([string]$Path)
        if (-not $Path) { return '' }
        $clean = $Path.Trim()
        if ($clean.StartsWith('\\?\')) { $clean = $clean.Substring(4) }
        try {
            $clean = [IO.Path]::GetFullPath($clean)
        } catch {
            # Keep original string if path cannot be canonicalized.
        }
        return $clean.TrimEnd('\', '/')
    }

    function Test-PathContainsDir {
        param([string]$Dir)
        if (-not $Dir) { return $false }
        $norm = $Dir.TrimEnd('\', '/')
        foreach ($entry in ($env:Path -split ';')) {
            if ($entry -and ($entry.TrimEnd('\', '/') -ieq $norm)) {
                return $true
            }
        }
        return $false
    }

    function Invoke-Capture {
        param(
            [string]$Exe,
            [string[]]$Arguments,
            [switch]$StdoutOnly
        )
        $prev = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            if ($StdoutOnly) {
                $output = & $Exe @Arguments 2>$null
            } else {
                $output = & $Exe @Arguments 2>&1
            }
            $code = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prev
        }
        $text = ($output | ForEach-Object { "$_" }) -join "`n"
        return [PSCustomObject]@{
            ExitCode = $code
            Output   = $text.Trim()
        }
    }

    function Get-FsEntry {
        param([string]$Path)
        if (-not $Path) { return $null }
        try {
            return (Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue)
        } catch {
            return $null
        }
    }

    function Test-CliBinary {
        param([string]$Candidate)
        if (-not $Candidate -or -not (Test-Path -LiteralPath $Candidate -PathType Leaf)) {
            return $false
        }
        try {
            $res = Invoke-Capture -Exe $Candidate -Arguments @('--version')
        } catch {
            throw "Found existing file at $Candidate, but it could not be executed. Refusing to overwrite; please fix or remove it manually."
        }
        if ($res.ExitCode -eq 0 -and $res.Output -like 'nwpu-campus *') {
            $state.CliBin = $Candidate
            $state.CliVersion = $res.Output
            return $true
        }
        throw "Found existing executable at $Candidate, but '--version' failed. Refusing to overwrite; please fix or remove it manually."
    }

    function Find-Uv {
        $cmd = Get-Command uv -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source) {
            $res = Invoke-Capture -Exe $cmd.Source -Arguments @('--version')
            if ($res.ExitCode -eq 0) { return $cmd.Source }
        }
        $dirs = @()
        if ($env:UV_INSTALL_DIR) { $dirs += $env:UV_INSTALL_DIR }
        if ($env:XDG_BIN_HOME) { $dirs += $env:XDG_BIN_HOME }
        if ($env:XDG_DATA_HOME) { $dirs += (Join-Path $env:XDG_DATA_HOME '..\bin') }
        $dirs += (Join-Path $env:USERPROFILE '.local\bin')
        if ($env:CARGO_HOME) { $dirs += (Join-Path $env:CARGO_HOME 'bin') }
        $dirs += (Join-Path $env:USERPROFILE '.cargo\bin')
        foreach ($d in $dirs) {
            $cand = Join-Path $d 'uv.exe'
            if (Test-Path -LiteralPath $cand -PathType Leaf) {
                $res = Invoke-Capture -Exe $cand -Arguments @('--version')
                if ($res.ExitCode -eq 0) { return $cand }
            }
        }
        return $null
    }

    function Find-Pipx {
        $cmd = Get-Command pipx -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source) {
            $res = Invoke-Capture -Exe $cmd.Source -Arguments @('--version')
            if ($res.ExitCode -eq 0) { return $cmd.Source }
        }
        $dirs = @()
        if ($env:PIPX_BIN_DIR) { $dirs += $env:PIPX_BIN_DIR }
        if ($env:XDG_BIN_HOME) { $dirs += $env:XDG_BIN_HOME }
        $dirs += (Join-Path $env:USERPROFILE '.local\bin')
        foreach ($d in $dirs) {
            $cand = Join-Path $d 'pipx.exe'
            if (Test-Path -LiteralPath $cand -PathType Leaf) {
                $res = Invoke-Capture -Exe $cand -Arguments @('--version')
                if ($res.ExitCode -eq 0) { return $cand }
            }
        }
        return $null
    }

    function Find-Python311 {
        $probe = 'import sys; print(sys.executable); raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'
        $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
        if ($pyLauncher -and $pyLauncher.Source) {
            foreach ($ver in @('-3.13', '-3.12', '-3.11')) {
                $res = Invoke-Capture -Exe $pyLauncher.Source -Arguments @($ver, '-c', $probe) -StdoutOnly
                if ($res.ExitCode -eq 0 -and $res.Output) {
                    $firstLine = ($res.Output -split "`r?`n")[0].Trim()
                    if ($firstLine -and (Test-Path -LiteralPath $firstLine -PathType Leaf)) {
                        return $firstLine
                    }
                }
            }
        }
        foreach ($name in @('python3.13', 'python3.12', 'python3.11', 'python3', 'python')) {
            $cmd = Get-Command $name -ErrorAction SilentlyContinue
            if ($cmd -and $cmd.Source) {
                $res = Invoke-Capture -Exe $cmd.Source -Arguments @('-c', $probe) -StdoutOnly
                if ($res.ExitCode -eq 0 -and $res.Output) {
                    $firstLine = ($res.Output -split "`r?`n")[0].Trim()
                    if ($firstLine -and (Test-Path -LiteralPath $firstLine -PathType Leaf)) {
                        return $firstLine
                    }
                }
            }
        }
        return $null
    }

    function Find-ExistingCli {
        $cmd = Get-Command nwpu-campus -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source) {
            if (Test-CliBinary -Candidate $cmd.Source) { return $true }
        }
        $dirs = @()
        if ($env:UV_TOOL_BIN_DIR) { $dirs += $env:UV_TOOL_BIN_DIR }
        if ($env:PIPX_BIN_DIR) { $dirs += $env:PIPX_BIN_DIR }
        if ($env:XDG_BIN_HOME) { $dirs += $env:XDG_BIN_HOME }
        $dirs += (Join-Path $env:USERPROFILE '.local\bin')
        foreach ($d in $dirs) {
            $cand = Join-Path $d 'nwpu-campus.exe'
            if (Test-Path -LiteralPath $cand -PathType Leaf) {
                if (Test-CliBinary -Candidate $cand) { return $true }
            }
        }
        $uvExisting = Find-Uv
        if ($uvExisting) {
            $dirRes = Invoke-Capture -Exe $uvExisting -Arguments @('tool', 'dir', '--bin') -StdoutOnly
            if ($dirRes.ExitCode -eq 0 -and $dirRes.Output) {
                $cand = Join-Path $dirRes.Output 'nwpu-campus.exe'
                if (Test-Path -LiteralPath $cand -PathType Leaf) {
                    if (Test-CliBinary -Candidate $cand) { return $true }
                }
            }
        }
        return $false
    }

    function Download-File {
        param(
            [string]$Url,
            [string]$Dest
        )
        Enable-Tls12
        Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $Dest
    }

    function Install-Uv {
        $uvSrc = if ($env:NWPU_CAMPUS_UV_INSTALLER) { $env:NWPU_CAMPUS_UV_INSTALLER } else { $DefaultUvInstaller }
        $dir = Ensure-TmpDir
        if (Test-Path -LiteralPath $uvSrc -PathType Leaf) {
            $uvScript = $uvSrc
        } else {
            $uvScript = Join-Path $dir 'uv-install.ps1'
            Write-Host 'Installing uv (official installer may update your user PATH)...'
            Download-File -Url $uvSrc -Dest $uvScript
        }
        $psExe = (Get-Process -Id $PID).Path
        & $psExe -NoProfile -ExecutionPolicy Bypass -File $uvScript | Out-Host
        if ($LASTEXITCODE -ne 0) {
            throw "uv installer exited with code $LASTEXITCODE."
        }
        if (-not (Find-Uv)) {
            throw 'uv installation finished, but uv.exe could not be found.'
        }
    }

    function Install-WithUv {
        param(
            [string]$UvBin,
            [string]$Source
        )
        $state.CliInstaller = 'uv'
        & $UvBin tool install $Source | Out-Host
        if ($LASTEXITCODE -ne 0) {
            throw "uv tool install failed with exit code $LASTEXITCODE."
        }
        $dirRes = Invoke-Capture -Exe $UvBin -Arguments @('tool', 'dir', '--bin') -StdoutOnly
        if ($dirRes.ExitCode -eq 0 -and $dirRes.Output) {
            $cand = Join-Path $dirRes.Output 'nwpu-campus.exe'
            if (Test-CliBinary -Candidate $cand) { return $true }
        }
        return $false
    }

    function Install-Cli {
        param([string]$Source)
        if (Find-ExistingCli) {
            $state.CliInstaller = 'existing'
            Write-Host "CLI already installed: $($state.CliVersion) ($($state.CliBin)); skipping CLI install."
            return
        }

        $uvBin = Find-Uv
        $pipxBin = $null
        if (-not $uvBin) {
            $pipxBin = Find-Pipx
        }

        if ($uvBin) {
            Write-Host "Reusing existing uv: $uvBin"
            if (Install-WithUv -UvBin $uvBin -Source $Source) { return }
        } elseif ($pipxBin) {
            $pyBin = Find-Python311
            if ($pyBin) {
                $state.CliInstaller = 'pipx'
                Write-Host "Reusing existing pipx ($pipxBin) with Python ($pyBin)"
                & $pipxBin install --python $pyBin $Source | Out-Host
                if ($LASTEXITCODE -ne 0) {
                    throw "pipx install failed with exit code $LASTEXITCODE."
                }
            } else {
                Write-Host 'Found pipx, but no Python 3.11+ was detected; installing uv to provide Python 3.11+.'
                Install-Uv
                $uvBin = Find-Uv
                if (Install-WithUv -UvBin $uvBin -Source $Source) { return }
            }
        } else {
            Install-Uv
            $uvBin = Find-Uv
            if (Install-WithUv -UvBin $uvBin -Source $Source) { return }
        }

        if (-not (Find-ExistingCli)) {
            throw 'nwpu-campus installation completed, but nwpu-campus.exe could not be located.'
        }
    }

    function Get-CanonicalSkillDir {
        return (Join-Path $env:USERPROFILE '.agents\skills\nwpu-campus')
    }

    function Test-ValidSkillDir {
        param([string]$Dir)
        if (-not $Dir) { return $false }
        return (Test-Path -LiteralPath (Join-Path $Dir 'SKILL.md') -PathType Leaf) -and
            (Test-Path -LiteralPath (Join-Path $Dir 'references\output-style.md') -PathType Leaf)
    }

    function Get-SkillDest {
        param([string]$Agent)
        switch ($Agent) {
            'claude-code' { return (Join-Path $env:USERPROFILE '.claude\skills\nwpu-campus') }
            'codex'       { return (Get-CanonicalSkillDir) }
            'cursor'      { return (Join-Path $env:USERPROFILE '.cursor\skills\nwpu-campus') }
            default       { throw "Unsupported skill target: $Agent" }
        }
    }

    function Test-CanPromptInteractive {
        if ($env:CI -or $env:NWPU_CAMPUS_NONINTERACTIVE) {
            return $false
        }
        if (-not [Environment]::UserInteractive) {
            return $false
        }
        try {
            if ([Console]::IsInputRedirected -or [Console]::IsOutputRedirected) {
                return $false
            }
        } catch {
            return $false
        }
        return $true
    }

    function Read-SkillSelection {
        $markClaude = if (Test-Path -LiteralPath (Join-Path $env:USERPROFILE '.claude') -PathType Container) { ' [detected]' } else { '' }
        $markCodex = if ((Test-Path -LiteralPath (Join-Path $env:USERPROFILE '.codex') -PathType Container) -or
            (Test-Path -LiteralPath (Join-Path $env:USERPROFILE '.agents') -PathType Container)) { ' [detected]' } else { '' }
        $markCursor = if (Test-Path -LiteralPath (Join-Path $env:USERPROFILE '.cursor') -PathType Container) { ' [detected]' } else { '' }

        Write-Host ''
        Write-Host 'Select AI clients to install the nwpu-campus skill'
        Write-Host '(stored once in %USERPROFILE%\.agents\skills\nwpu-campus and linked to other clients):'
        Write-Host "  1) claude-code$markClaude"
        Write-Host "  2) codex$markCodex"
        Write-Host "  3) cursor$markCursor"
        Write-Host '  0) Skip skill install (CLI only)'

        $fullWidthComma = [string][char]0xFF0C
        while ($true) {
            $reply = Read-Host 'Enter numbers separated by commas or spaces (e.g. 1,3) [default: 0]'
            $trimmed = if ($reply) { $reply.Replace($fullWidthComma, ',').Trim() } else { '' }
            if (-not $trimmed -or $trimmed -eq '0') {
                $state.SkillMode = 'none'
                return ,@()
            }

            $targets = @()
            $invalidItem = $null
            foreach ($part in ($trimmed -split '[,\s]+')) {
                $item = $part.Trim()
                if (-not $item) { continue }
                switch ($item) {
                    '0' {
                        $state.SkillMode = 'none'
                        return ,@()
                    }
                    '1' { if ($targets -notcontains 'claude-code') { $targets += 'claude-code' } }
                    '2' { if ($targets -notcontains 'codex') { $targets += 'codex' } }
                    '3' { if ($targets -notcontains 'cursor') { $targets += 'cursor' } }
                    default { $invalidItem = $item }
                }
                if ($invalidItem) { break }
            }
            if (-not $invalidItem -and $targets.Count -gt 0) {
                $state.SkillMode = 'explicit'
                return ,$targets
            }
            Write-Host "Invalid selection '$invalidItem'. Please enter numbers 1, 2, 3, or 0."
        }
    }

    function Resolve-SkillConfig {
        $raw = if ($env:NWPU_CAMPUS_SKILL) { $env:NWPU_CAMPUS_SKILL.Trim().ToLowerInvariant() } else { '' }
        if (-not $raw) {
            $state.SkillMode = 'prompt'
            return ,@()
        }
        if ($raw -eq 'none') {
            $state.SkillMode = 'none'
            return ,@()
        }

        $targets = @()
        foreach ($part in ($raw -split ',')) {
            $token = $part.Trim().ToLowerInvariant()
            if (-not $token) { continue }
            if ($token -notin @('claude-code', 'codex', 'cursor')) {
                throw "Invalid NWPU_CAMPUS_SKILL value '$token'. Expected none or a comma-separated list of: claude-code, codex, cursor."
            }
            if ($targets -notcontains $token) {
                $targets += $token
            }
        }
        if ($targets.Count -eq 0) {
            throw 'NWPU_CAMPUS_SKILL did not contain a valid client name. Expected none or: claude-code, codex, cursor.'
        }
        $state.SkillMode = 'explicit'
        return ,$targets
    }

    function Extract-SkillSource {
        param([string]$Source)
        $dir = Ensure-TmpDir
        if (Test-Path -LiteralPath $Source -PathType Leaf) {
            $zipPath = $Source
        } else {
            $zipPath = Join-Path $dir 'nwpu-campus.zip'
            Write-Host 'Downloading archive for skill files...'
            Download-File -Url $Source -Dest $zipPath
        }

        $extractDir = Join-Path $dir 'extract'
        New-Item -ItemType Directory -Path $extractDir -Force | Out-Null
        Expand-Archive -LiteralPath $zipPath -DestinationPath $extractDir -Force

        $direct = Join-Path $extractDir 'skills\nwpu-campus'
        if (Test-Path -LiteralPath (Join-Path $direct 'SKILL.md') -PathType Leaf) {
            return $direct
        }
        foreach ($child in (Get-ChildItem -LiteralPath $extractDir -Directory)) {
            $nested = Join-Path $child.FullName 'skills\nwpu-campus'
            if (Test-Path -LiteralPath (Join-Path $nested 'SKILL.md') -PathType Leaf) {
                return $nested
            }
        }
        throw "Could not locate skills/nwpu-campus/SKILL.md inside $Source."
    }

    function Ensure-CanonicalSkill {
        param([string]$Source)
        $canon = Get-CanonicalSkillDir
        $canonEntry = Get-FsEntry -Path $canon
        if ($canonEntry) {
            if (Test-ValidSkillDir -Dir $canon) {
                Write-Host "Canonical skill already present at $canon; reusing."
                return
            }
            throw "Found incomplete or broken skill entry at $canon. Refusing to overwrite; please remove it manually."
        }

        $skillSrc = Extract-SkillSource -Source $Source
        $parent = Split-Path -Path $canon -Parent
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
        $stage = Join-Path $parent ('.nwpu-campus.tmp.' + $PID)
        if (Test-Path -LiteralPath $stage) {
            Remove-Item -LiteralPath $stage -Recurse -Force
        }
        Copy-Item -LiteralPath $skillSrc -Destination $stage -Recurse -Force
        if (-not (Test-ValidSkillDir -Dir $stage)) {
            Remove-Item -LiteralPath $stage -Recurse -Force
            throw 'Extracted skill directory is incomplete.'
        }
        Move-Item -LiteralPath $stage -Destination $canon
        Write-Host "Installed skill files to $canon"
    }

    function Install-Skills {
        param(
            [string]$Source,
            [string[]]$Targets
        )
        if ($state.SkillMode -eq 'prompt') {
            if (Test-CanPromptInteractive) {
                $Targets = Read-SkillSelection
            } else {
                Write-Host 'Non-interactive session with NWPU_CAMPUS_SKILL unset; skipping skill install.'
                Write-Host 'To install the skill, set $env:NWPU_CAMPUS_SKILL="claude-code" (or codex/cursor, comma-separated) and re-run.'
                return
            }
        }

        if ($state.SkillMode -eq 'none' -or -not $Targets -or $Targets.Count -eq 0) {
            Write-Host 'Skipping skill install (CLI only).'
            return
        }

        $canon = Get-CanonicalSkillDir
        $canonNorm = Normalize-WinPath -Path $canon
        $needCanonical = $false
        $missingLinks = @()

        foreach ($agent in $Targets) {
            $dest = Get-SkillDest -Agent $agent
            $destNorm = Normalize-WinPath -Path $dest
            $entry = Get-FsEntry -Path $dest

            if ($destNorm -ieq $canonNorm) {
                if ($entry) {
                    if (Test-ValidSkillDir -Dir $canon) {
                        Write-Host "Skill ($agent) already present at $canon; skipping."
                    } else {
                        throw "Found incomplete or broken skill entry at $canon. Refusing to overwrite; please remove it manually."
                    }
                } else {
                    $needCanonical = $true
                }
            } elseif ($entry) {
                $isReparse = [bool]($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)
                if ($isReparse) {
                    if (Test-ValidSkillDir -Dir $dest) {
                        Write-Host "Skill ($agent) already present at $dest; skipping."
                    } else {
                        $rawTarget = if ($entry.Target -is [Array]) { $entry.Target[0] } else { [string]$entry.Target }
                        $targetNorm = Normalize-WinPath -Path $rawTarget
                        if ($targetNorm -ieq $canonNorm) {
                            Write-Host "Detected dangling link at $dest -> $canon; restoring canonical skill."
                            $needCanonical = $true
                        } else {
                            throw "Found broken link at $dest -> $rawTarget. Refusing to overwrite; please remove it manually."
                        }
                    }
                } elseif (Test-ValidSkillDir -Dir $dest) {
                    Write-Host "Skill ($agent) already present at $dest; skipping."
                } else {
                    throw "Found existing non-skill entry at $dest. Refusing to overwrite; please remove it manually."
                }
            } else {
                $needCanonical = $true
                $missingLinks += $agent
            }
        }
        if (-not $needCanonical) {
            return
        }

        Ensure-CanonicalSkill -Source $Source

        foreach ($agent in $missingLinks) {
            $dest = Get-SkillDest -Agent $agent
            if (Get-FsEntry -Path $dest) {
                if (Test-ValidSkillDir -Dir $dest) {
                    Write-Host "Skill ($agent) already available at $dest; skipping link."
                    continue
                }
                throw "Found unexpected entry at $dest before linking. Refusing to overwrite."
            }
            $parent = Split-Path -Path $dest -Parent
            New-Item -ItemType Directory -Path $parent -Force | Out-Null
            try {
                New-Item -ItemType Junction -Path $dest -Target $canon | Out-Null
                Write-Host "Linked skill ($agent): $dest -> $canon"
            } catch {
                if (Get-FsEntry -Path $dest) {
                    throw "Failed to link skill at $dest because an entry already exists."
                }
                Copy-Item -LiteralPath $canon -Destination $dest -Recurse -Force
                if (-not (Test-ValidSkillDir -Dir $dest)) {
                    Remove-Item -LiteralPath $dest -Recurse -Force -ErrorAction SilentlyContinue
                    throw "Copied skill directory at $dest is incomplete."
                }
                Write-Host "Copied skill ($agent) to $dest (junction unavailable on this filesystem)"
            }
        }
    }

    try {
        $skillTargets = Resolve-SkillConfig
        $sourceSpec = if ($env:NWPU_CAMPUS_SOURCE) { $env:NWPU_CAMPUS_SOURCE } else { $DefaultSource }
        Install-Cli -Source $sourceSpec
        if (-not $state.CliBin) {
            throw 'nwpu-campus CLI verification failed.'
        }
        Install-Skills -Source $sourceSpec -Targets $skillTargets

        Write-Host ''
        Write-Host "Verified CLI: $($state.CliVersion) ($($state.CliBin))"
        $cliDir = Split-Path -Path $state.CliBin -Parent
        if (-not (Test-PathContainsDir -Dir $cliDir)) {
            if ($state.CliInstaller -eq 'uv') {
                Write-Host "Note: $cliDir is not in your current PATH. Open a new terminal or run 'uv tool update-shell'."
            } elseif ($state.CliInstaller -eq 'pipx') {
                Write-Host "Note: $cliDir is not in your current PATH. Open a new terminal or run 'pipx ensurepath'."
            } else {
                Write-Host "Note: $cliDir is not in your current PATH. Add it to PATH or open a new terminal."
            }
        }
        Write-Host "Next step: run 'nwpu-campus auth login' in your terminal to sign in, then start a new AI chat."
    } finally {
        if ($state.TmpDir -and (Test-Path -LiteralPath $state.TmpDir)) {
            Remove-Item -LiteralPath $state.TmpDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}
