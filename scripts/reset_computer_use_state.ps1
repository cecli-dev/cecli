<#
.SYNOPSIS
Resets Chrome tab/session and Notepad state left behind by computer_use rollouts.

.DESCRIPTION
Closes Chrome and Notepad, then clears Chrome session/tab files from Sessions,
Sessions_Encrypted, and legacy Current/Last Session/Tabs files. It also clears
Notepad TabState/WindowState/TempState, Run dialog history, and the clipboard.

Chrome profile data is preserved: cookies, login data, extensions, history,
settings, and sign-in state are intentionally left untouched.
#>
[CmdletBinding()]
param(
    [int]$CloseTimeoutSeconds = 10
)

$script:Failures = [System.Collections.Generic.List[string]]::new()
$script:ChromeProfilesReset = 0
$script:NotepadPackagesReset = 0
$script:NotepadStateDirsCleared = 0

function add_failure {
    param([string]$Message)

    $script:Failures.Add($Message)
}

function wait_for_no_process {
    param(
        [string[]]$Names,
        [int]$TimeoutSeconds
    )

    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        $running = @(Get-Process -Name $Names -ErrorAction SilentlyContinue)

        if ($running.Count -eq 0) {
            return $true
        }

        Start-Sleep -Milliseconds 250
    }

    return (@(Get-Process -Name $Names -ErrorAction SilentlyContinue).Count -eq 0)
}

function stop_notepad {
    Get-Process -Name notepad -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue

    if (-not (wait_for_no_process -Names @('notepad') -TimeoutSeconds 5)) {
        add_failure 'Notepad is still running.'
    }
}

function stop_chrome {
    $chrome_processes = @(Get-Process -Name chrome -ErrorAction SilentlyContinue)

    if ($chrome_processes.Count -eq 0) {
        return
    }

    foreach ($process in $chrome_processes) {
        try {
            if ($process.MainWindowHandle -ne 0) {
                [void]$process.CloseMainWindow()
            }
        } catch {
            add_failure ("Could not request Chrome close: " + $_.Exception.Message)
        }
    }

    $closed = wait_for_no_process -Names @('chrome') -TimeoutSeconds $CloseTimeoutSeconds

    if (-not $closed) {
        Get-Process -Name chrome -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        $closed = wait_for_no_process -Names @('chrome') -TimeoutSeconds 5
    }

    if (-not $closed) {
        add_failure 'Chrome is still running.'
    }
}

function remove_path_force {
    param([string]$Path)

    if (-not (Test-Path -LiteralPath $Path)) {
        return
    }

    try {
        Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop
    } catch {
        add_failure ("Could not remove " + $Path + ": " + $_.Exception.Message)
    }
}

function clear_directory_contents {
    param([string]$Directory)

    if (-not (Test-Path -LiteralPath $Directory)) {
        return 0
    }

    $removed = 0
    $items = @(Get-ChildItem -LiteralPath $Directory -Force -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName)

    foreach ($item in $items) {
        remove_path_force -Path $item

        if (-not (Test-Path -LiteralPath $item)) {
            $removed += 1
        }
    }

    return $removed
}

function reset_chrome_exit_type {
    param([string]$ProfilePath)

    $preferences_path = Join-Path $ProfilePath 'Preferences'

    if (-not (Test-Path -LiteralPath $preferences_path)) {
        return
    }

    try {
        $original = [System.IO.File]::ReadAllText($preferences_path)
        $updated = [regex]::Replace($original, '"exit_type"\s*:\s*"[^"]*"', '"exit_type":"Normal"')
        $updated = [regex]::Replace($updated, '"exited_cleanly"\s*:\s*(true|false)', '"exited_cleanly":true')

        if ($updated -ne $original) {
            $utf8_no_bom = [System.Text.UTF8Encoding]::new($false)
            [System.IO.File]::WriteAllText($preferences_path, $updated, $utf8_no_bom)
        }
    } catch {
        add_failure ("Could not reset Chrome exit state: " + $_.Exception.Message)
    }
}

function clear_chrome_sessions {
    $local_app_data = [Environment]::GetFolderPath('LocalApplicationData')
    $user_data_roots = @(
        (Join-Path $local_app_data 'Google\Chrome\User Data'),
        (Join-Path $local_app_data 'Google\Chrome Beta\User Data'),
        (Join-Path $local_app_data 'Google\Chrome SxS\User Data')
    )
    $legacy_files = @('Current Session', 'Current Tabs', 'Last Session', 'Last Tabs')
    $state_dirs = @('Sessions', 'Sessions_Encrypted')

    foreach ($user_data_root in $user_data_roots) {
        if (-not (Test-Path -LiteralPath $user_data_root)) {
            continue
        }

        $profiles = @(Get-ChildItem -LiteralPath $user_data_root -Directory -Force -ErrorAction SilentlyContinue | Where-Object {
            Test-Path -LiteralPath (Join-Path $_.FullName 'Preferences')
        })

        foreach ($profile in $profiles) {
            $profile_path = $profile.FullName

            foreach ($state_dir in $state_dirs) {
                $state_path = Join-Path $profile_path $state_dir
                [void](clear_directory_contents -Directory $state_path)

                $remaining = @(Get-ChildItem -LiteralPath $state_path -Force -ErrorAction SilentlyContinue)
                if ($remaining.Count -gt 0) {
                    add_failure ("Chrome state remains in " + $state_path + ".")
                }
            }

            foreach ($legacy_file in $legacy_files) {
                remove_path_force -Path (Join-Path $profile_path $legacy_file)
            }

            reset_chrome_exit_type -ProfilePath $profile_path
            $script:ChromeProfilesReset += 1
        }
    }
}

function clear_notepad_tabs {
    $local_app_data = [Environment]::GetFolderPath('LocalApplicationData')
    $packages_root = Join-Path $local_app_data 'Packages'
    $packages = @(Get-ChildItem -LiteralPath $packages_root -Directory -Filter 'Microsoft.WindowsNotepad_*' -ErrorAction SilentlyContinue)
    $state_dir_names = @('TabState', 'WindowState', 'TempState')

    foreach ($package in $packages) {
        $local_state = Join-Path $package.FullName 'LocalState'

        foreach ($state_dir_name in $state_dir_names) {
            $state_dir = Join-Path $local_state $state_dir_name

            if (-not (Test-Path -LiteralPath $state_dir)) {
                continue
            }

            [void](clear_directory_contents -Directory $state_dir)
            $script:NotepadStateDirsCleared += 1

            $remaining = @(Get-ChildItem -LiteralPath $state_dir -Force -ErrorAction SilentlyContinue)
            if ($remaining.Count -gt 0) {
                add_failure ("Notepad state remains in " + $state_dir + ".")
            }
        }

        $script:NotepadPackagesReset += 1
    }
}

function clear_run_history {
    $run_mru = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\RunMRU'

    if (-not (Test-Path -LiteralPath $run_mru)) {
        return
    }

    try {
        Remove-Item -LiteralPath $run_mru -Recurse -Force -ErrorAction Stop
    } catch {
        add_failure ("Could not clear Run dialog history: " + $_.Exception.Message)
    }
}

function clear_clipboard {
    try {
        $cmd = Join-Path $env:SystemRoot 'System32\cmd.exe'
        $process = Start-Process -FilePath $cmd -ArgumentList '/d', '/c', 'echo off|clip' -WorkingDirectory $env:TEMP -WindowStyle Hidden -Wait -PassThru

        if ($process.ExitCode -ne 0) {
            add_failure ('Clipboard clear exited with code ' + $process.ExitCode + '.')
        }
    } catch {
        add_failure ("Could not clear clipboard: " + $_.Exception.Message)
    }
}

function verify_reset {
    if (@(Get-Process -Name chrome -ErrorAction SilentlyContinue).Count -gt 0) {
        add_failure 'Verification failed: Chrome is still running.'
    }

    if (@(Get-Process -Name notepad -ErrorAction SilentlyContinue).Count -gt 0) {
        add_failure 'Verification failed: Notepad is still running.'
    }

    $run_mru = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\RunMRU'
    if (Test-Path -LiteralPath $run_mru) {
        add_failure 'Verification failed: Run dialog history still exists.'
    }
}

stop_notepad
stop_chrome
clear_chrome_sessions
clear_notepad_tabs
clear_run_history
clear_clipboard
verify_reset

Write-Host ("Chrome profiles reset: " + $script:ChromeProfilesReset)
Write-Host ("Notepad packages reset: " + $script:NotepadPackagesReset + " (" + $script:NotepadStateDirsCleared + " state directories cleared)")

if ($script:Failures.Count -gt 0) {
    foreach ($failure in $script:Failures) {
        Write-Error $failure
    }

    exit 1
}

Write-Host 'Computer-use rollout state reset complete.'
exit 0
