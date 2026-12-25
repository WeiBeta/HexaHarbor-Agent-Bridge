# Run with Windows PowerShell. Storage calls are replaced in this process only.
. (Join-Path $PSScriptRoot '../../scripts/windows/Attach-ManagedWorkspace.ps1')

function Assert-Equal($Actual, $Expected, [string]$Case) {
    if ($Actual -ne $Expected) { throw "$($Case): expected '$Expected', received '$Actual'" }
}

$settings = [pscustomobject]@{
    host_volume_id = '11111111-1111-4111-8111-111111111111'
    workspace_volume_id = '22222222-2222-4222-8222-222222222222'
    partition_guid = '33333333-3333-4333-8333-333333333333'
    disk_unique_id = 'AABBCCDD00112233'
    image_path = 'Y:\sample.vhdx'
    drive_letter = 'X'
    virtual_size_bytes = 1073741824
    workspace_relative = 'Bridge\Work'
}
$script:current = $null

function Get-Volume {
    param($Partition, $FilePath, $ErrorAction)
    if ($Partition -or $FilePath) {
        return [pscustomobject]@{
            DriveLetter = $script:current.letter
            FileSystem = $script:current.filesystem
            HealthStatus = 'Healthy'
            UniqueId = "\\?\Volume{$($settings.workspace_volume_id)}\"
        }
    }
    [pscustomobject]@{
        DriveLetter = 'Y'; FileSystem = 'NTFS'; DriveType = 'Fixed'
        UniqueId = "\\?\Volume{$($settings.host_volume_id)}\"
    }
    if ($script:current.letter) {
        [pscustomobject]@{
            DriveLetter = $script:current.letter
            UniqueId = "\\?\Volume{$($script:current.volume)}\"
        }
    }
}

function Get-Disk {
    param([Parameter(ValueFromPipeline = $true)]$Image)
    process {
        [pscustomobject]@{
            UniqueId = $script:current.disk; PartitionStyle = 'GPT'; IsOffline = $false
            IsReadOnly = $false; Size = $settings.virtual_size_bytes; Number = 4
        }
    }
}

function Get-Partition {
    param($DiskNumber, $ErrorAction)
    Assert-Equal $DiskNumber 4 'virtual disk number'
    [pscustomobject]@{
        Guid = $settings.partition_guid; DriveLetter = $script:current.letter
        IsBoot = $false; IsSystem = $false; IsOffline = $false; IsReadOnly = $false
    }
}

function Get-CimInstance { }
function Get-PSDrive { }
function Test-SystemDriveLetter { return $false }

function Assert-DirectItem([string]$Path, [bool]$Directory) {
    if (-not $Directory -and $script:current.missing) { throw 'sample image is missing' }
    if ($Directory -and $script:current.indirect -and $Path -eq 'X:\Bridge\Work') {
        throw 'workspace is a reparse point'
    }
    return [pscustomobject]@{ FullName = $Path }
}

function Read-Image($Settings) {
    $null = Assert-DirectItem $Settings.image_path $false
    return [pscustomobject]@{ Attached = $script:current.attached }
}

function Open-ImagePin($Settings) { return [IO.MemoryStream]::new() }
function Mount-DiskImage {
    param($ImagePath, $Access, [switch]$NoDriveLetter, $ErrorAction)
    Assert-Equal $ImagePath $settings.image_path 'image mount path'
    Assert-Equal $Access ReadWrite 'image mount write access'
    Assert-Equal $NoDriveLetter.IsPresent $true 'image mount without letter'
    $script:current.mounts += 1
    $script:current.attached = $true
}
function Add-PartitionAccessPath {
    param($InputObject, $AccessPath, $ErrorAction)
    Assert-Equal $InputObject.Guid $settings.partition_guid 'letter assignment partition'
    Assert-Equal $AccessPath 'X:\' 'letter assignment path'
    $script:current.letters += 1
    $script:current.letter = 'X'
}

$cases = @(
    @{name='ReFS workspace'; filesystem='ReFS'; phase='verified'; mounts=1; letters=1},
    @{name='FAT32 rejected'; filesystem='FAT32'; phase='partition_identity'; mounts=1; letters=0},
    @{name='exFAT rejected'; filesystem='exFAT'; phase='partition_identity'; mounts=1; letters=0},
    @{name='first mount'; phase='verified'; mounts=1; letters=1},
    @{name='already attached and assigned'; attached=$true; letter='X'; phase='verified'; mounts=0; letters=0},
    @{name='already attached without letter'; attached=$true; phase='verified'; mounts=0; letters=1},
    @{name='occupied drive letter'; letter='X'; volume='44444444-4444-4444-8444-444444444444'; phase='drive_conflict'; mounts=0; letters=0},
    @{name='other letter on original partition'; attached=$true; letter='Z'; phase='partition_identity'; mounts=0; letters=0},
    @{name='wrong disk'; disk='00000000'; phase='partition_identity'; mounts=1; letters=0},
    @{name='missing image'; missing=$true; phase='image'; mounts=0; letters=0},
    @{name='indirect workspace'; attached=$true; letter='X'; indirect=$true; phase='workspace_path'; mounts=0; letters=0}
)
foreach ($case in $cases) {
    $script:current = @{
        attached = [bool]$case['attached']; letter = $case['letter']
        disk = $settings.disk_unique_id; volume = $settings.workspace_volume_id
        missing = [bool]$case['missing']; indirect = [bool]$case['indirect']
        mounts = 0; letters = 0
    }
    $script:current.filesystem = if ($case['filesystem']) { $case['filesystem'] } else { 'NTFS' }
    if ($case['disk']) { $script:current.disk = $case['disk'] }
    if ($case['volume']) { $script:current.volume = $case['volume'] }
    $result = Invoke-WorkspaceAttachment $settings
    Assert-Equal $result.phase $case.phase "$($case.name) ($($result.error))"
    Assert-Equal $result.ok ($case.phase -eq 'verified') $case.name
    Assert-Equal $script:current.mounts $case.mounts $case.name
    Assert-Equal $script:current.letters $case['letters'] $case.name
    Write-Output "PASS $($case.name)"
}
