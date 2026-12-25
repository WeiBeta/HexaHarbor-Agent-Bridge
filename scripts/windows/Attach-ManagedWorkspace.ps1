# Scheduled Task action. Install with workspace.json in an administrator-owned directory.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function ConvertTo-IdentityGuid($Value) {
    $text = [string]$Value
    if ($text -match '^[\\]{2}\?\\Volume\{([0-9a-fA-F-]{36})\}\\?$') {
        $text = $Matches[1]
    }
    return ([Guid]$text).ToString()
}

function Assert-DirectItem([string]$Path, [bool]$Directory) {
    $item = Get-Item -LiteralPath $Path -Force
    if ([bool]$item.PSIsContainer -ne $Directory -or
        ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'path is a reparse point or has an unexpected type'
    }
    return $item
}

function Read-Settings([string]$Path) {
    $item = Assert-DirectItem $Path $false
    if ($item.Length -gt 4096) { throw 'attachment settings are unexpectedly large' }
    $settings = [IO.File]::ReadAllText($item.FullName) | ConvertFrom-Json
    if ($settings.image_path -notmatch '^[A-Z]:\\[A-Za-z0-9_.-]+\.vhdx$' -or
        $settings.drive_letter -cnotmatch '^[A-Z]$' -or
        $settings.drive_letter -eq $settings.image_path.Substring(0, 1) -or
        $settings.image_file_id -notmatch '^0x[0-9a-f]{16,32}$' -or
        $settings.disk_unique_id -notmatch '^[a-z0-9-]{8,128}$' -or
        $settings.workspace_relative -notmatch '^[a-z0-9_-]+(?:\\[a-z0-9_-]+)*$' -or
        [uint64]$settings.virtual_size_bytes -eq 0) {
        throw 'attachment settings do not match the fixed image and workspace schema'
    }
    foreach ($name in @('host_volume_id', 'partition_guid', 'workspace_volume_id')) {
        $settings.$name = ConvertTo-IdentityGuid $settings.$name
    }
    return $settings
}

function Get-HostVolume([string]$Letter) {
    $volumes = @(Get-Volume -ErrorAction Stop | Where-Object DriveLetter -eq $Letter)
    if ($volumes.Count -gt 1) { throw 'multiple volumes use the expected drive letter' }
    if ($volumes.Count -eq 1) { return $volumes[0] }
}

function Wait-ImageHost($Settings) {
    $hostLetter = $Settings.image_path.Substring(0, 1)
    $deadline = [DateTime]::UtcNow.AddSeconds(60)
    do {
        $volume = Get-HostVolume $hostLetter
        if ($volume) {
            if ((ConvertTo-IdentityGuid $volume.UniqueId) -ne $Settings.host_volume_id -or
                $volume.FileSystem -ne 'NTFS' -or $volume.DriveType -ne 'Fixed') {
                throw 'host drive letter identifies an unexpected volume'
            }
            $null = Assert-DirectItem ([IO.Path]::GetPathRoot($Settings.image_path)) $true
            return
        }
        Start-Sleep -Seconds 3
    } while ([DateTime]::UtcNow -lt $deadline)
    throw 'host volume is unavailable after 60 seconds'
}

function Read-Image($Settings) {
    $null = Assert-DirectItem $Settings.image_path $false
    $fsutil = [IO.Path]::Combine([Environment]::SystemDirectory, 'fsutil.exe')
    $fileIdText = & $fsutil 'file' 'queryfileid' $Settings.image_path 2>&1
    if ($LASTEXITCODE -ne 0) { throw "file identity query failed with exit code $LASTEXITCODE" }
    $ids = [regex]::Matches(($fileIdText -join ' '), '\b0x[0-9a-fA-F]{16,32}\b')
    if ($ids.Count -ne 1 -or $ids[0].Value -ne $Settings.image_file_id) {
        throw 'image file identity does not match'
    }
    $images = @(Get-DiskImage -ImagePath $Settings.image_path -ErrorAction Stop)
    if ($images.Count -ne 1 -or [uint64]$images[0].Size -ne [uint64]$Settings.virtual_size_bytes) {
        throw 'image identity or virtual size does not match'
    }
    return $images[0]
}

function Read-WorkspacePartition($Image, $Settings) {
    $disks = @($Image | Get-Disk -ErrorAction Stop)
    if ($disks.Count -ne 1 -or $disks[0].UniqueId -ne $Settings.disk_unique_id -or
        $disks[0].PartitionStyle -ne 'GPT' -or $disks[0].IsOffline -or
        $disks[0].IsReadOnly -or [uint64]$disks[0].Size -ne [uint64]$Settings.virtual_size_bytes) {
        throw 'attached disk is not the expected online GPT disk'
    }
    $partitions = @(Get-Partition -DiskNumber $disks[0].Number -ErrorAction Stop |
        Where-Object { $_.Guid -and (ConvertTo-IdentityGuid $_.Guid) -eq $Settings.partition_guid })
    if ($partitions.Count -ne 1 -or $partitions[0].IsBoot -or $partitions[0].IsSystem -or
        $partitions[0].IsOffline -or $partitions[0].IsReadOnly) {
        throw 'attached partition identity is wrong, ambiguous or not writable'
    }
    $volumes = @(Get-Volume -Partition $partitions[0] -ErrorAction Stop)
    if ($volumes.Count -ne 1 -or $volumes[0].FileSystem -notin @('NTFS', 'ReFS') -or
        $volumes[0].HealthStatus -ne 'Healthy' -or
        (ConvertTo-IdentityGuid $volumes[0].UniqueId) -ne $Settings.workspace_volume_id) {
        throw 'attached NTFS/ReFS volume identity or health does not match'
    }
    return $partitions[0]
}

function Test-SystemDriveLetter([string]$Letter) {
    return [bool]([IO.DriveInfo]::GetDrives() | Where-Object Name -eq "$($Letter):\")
}

function Read-TargetDrive([string]$Letter) {
    $volume = Get-HostVolume $Letter
    if ($volume) { return (ConvertTo-IdentityGuid $volume.UniqueId) }
    if ((Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='$($Letter):'" -ErrorAction Stop) -or
        (Get-PSDrive -Name $Letter -PSProvider FileSystem -ErrorAction SilentlyContinue) -or
        (Test-SystemDriveLetter $Letter)) {
        throw 'target drive letter is occupied by a mapping without the expected volume'
    }
}

function Assert-WorkspacePath($Settings) {
    $path = "$($Settings.drive_letter):\"
    $null = Assert-DirectItem $path $true
    foreach ($name in $Settings.workspace_relative.Split('\')) {
        $path = [IO.Path]::Combine($path, $name)
        $null = Assert-DirectItem $path $true
    }
    $volumes = @(Get-Volume -FilePath $path -ErrorAction Stop)
    if ($volumes.Count -ne 1 -or
        (ConvertTo-IdentityGuid $volumes[0].UniqueId) -ne $Settings.workspace_volume_id) {
        throw 'workspace is not on the verified volume'
    }
}

function Open-ImagePin($Settings) {
    # Prevent replacement while allowing the storage stack to open the image read/write.
    return [IO.File]::Open(
        $Settings.image_path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite
    )
}

function Mount-WorkspaceImage($Settings) {
    $null = Mount-DiskImage -ImagePath $Settings.image_path -Access ReadWrite -NoDriveLetter -ErrorAction Stop
}

function Set-WorkspaceDrive($Partition, [string]$Letter) {
    $null = Add-PartitionAccessPath -InputObject $Partition -AccessPath "$($Letter):\" -ErrorAction Stop
}

function Invoke-WorkspaceAttachment($Settings) {
    $result = [ordered]@{
        ok = $false
        phase = 'host'
        attached_now = $false
        letter_assigned_now = $false
        error = $null
    }
    try {
        Wait-ImageHost $Settings
        $result.phase = 'image'
        $image = Read-Image $Settings
        $result.phase = 'drive_conflict'
        $existing = Read-TargetDrive $Settings.drive_letter
        if ($existing -and ($existing -ne $Settings.workspace_volume_id -or -not $image.Attached)) {
            throw 'target drive letter is already occupied'
        }
        if (-not $image.Attached) {
            $result.phase = 'attach'
            $pin = Open-ImagePin $Settings
            try {
                Wait-ImageHost $Settings
                $image = Read-Image $Settings
                if (-not $image.Attached) {
                    if (Read-TargetDrive $Settings.drive_letter) { throw 'target drive letter became occupied' }
                    Mount-WorkspaceImage $Settings
                    $result.attached_now = $true
                    $image = Read-Image $Settings
                }
            } finally {
                $pin.Dispose()
            }
        }
        $result.phase = 'partition_identity'
        if (-not $image.Attached) { throw 'image attachment is unconfirmed' }
        $partition = Read-WorkspacePartition $image $Settings
        if ([string]$partition.DriveLetter -match '^[A-Z]$' -and
            [string]$partition.DriveLetter -ne $Settings.drive_letter) {
            throw 'verified partition already has a different drive letter'
        }
        $result.phase = 'drive_letter'
        $existing = Read-TargetDrive $Settings.drive_letter
        if ($existing -and $existing -ne $Settings.workspace_volume_id) {
            throw 'target drive letter became occupied'
        }
        if (-not $existing) {
            Set-WorkspaceDrive $partition $Settings.drive_letter
            $result.letter_assigned_now = $true
        }
        if ((Read-TargetDrive $Settings.drive_letter) -ne $Settings.workspace_volume_id) {
            throw 'assigned drive letter did not resolve to the verified volume'
        }
        $result.phase = 'workspace_path'
        Assert-WorkspacePath $Settings
        $result.phase = 'verified'
        $result.ok = $true
    } catch {
        $result.error = $_.Exception.Message
    }
    return [pscustomobject]$result
}

if ($MyInvocation.InvocationName -ne '.') {
    try {
        $null = Assert-DirectItem $PSScriptRoot $true
        # Resolve Windows storage commands from the protected system modules only.
        $modules = [IO.Path]::Combine([Environment]::SystemDirectory, 'WindowsPowerShell\v1.0\Modules')
        $env:PSModulePath = $modules
        Import-Module (Join-Path $modules 'Storage\Storage.psd1')
        Import-Module (Join-Path $modules 'CimCmdlets\CimCmdlets.psd1')
        $settings = Read-Settings (Join-Path $PSScriptRoot 'workspace.json')
        $result = Invoke-WorkspaceAttachment $settings
    } catch {
        $result = [pscustomobject]@{ok = $false; phase = 'initialization'; error = $_.Exception.Message}
    }
    $result | Add-Member -NotePropertyName utc -NotePropertyValue ([DateTime]::UtcNow.ToString('o'))
    $json = $result | ConvertTo-Json -Compress
    $target = Join-Path $PSScriptRoot 'last-run.json'
    $temp = Join-Path $PSScriptRoot ('last-run-' + [Guid]::NewGuid().ToString() + '.tmp')
    try {
        [IO.File]::WriteAllText($temp, $json, [Text.Encoding]::UTF8)
        if ([IO.File]::Exists($target)) {
            [IO.File]::Replace($temp, $target, [NullString]::Value)
        } else {
            [IO.File]::Move($temp, $target)
        }
    } catch {
        Write-Error "Attachment result could not be saved: $($_.Exception.Message)" -ErrorAction Continue
        Write-Output $json
        exit 2
    }
    Write-Output $json
    if (-not $result.ok) { exit 1 }
    exit 0
}
