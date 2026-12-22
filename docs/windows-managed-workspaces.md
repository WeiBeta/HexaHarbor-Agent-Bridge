# Windows managed workspaces

[中文部署指南](#中文部署指南)

Use a local fixed NTFS volume with a stable drive letter. A VHDX is optional. A VHDX attached for the current session may need to be attached again after Windows starts.

## Fixed volume

From an administrator-reviewed setup, record the intended volume GUID and check that the drive letter and volume are correct. Prepare the work root and any requested task directory. Use `Get-Volume -DriveLetter X` and `Get-Volume -FilePath 'X:\Bridge\Work'` to check both paths. Inspect the root and each parent directory for reparse points before use.

Put the selected root, its volume GUID, and a local rules pointer in the Bridge home’s `agents.toml`. Substitute the placeholders and preserve unrelated settings. Append the pointer to any existing coordinator instructions.

```toml
[server]
managed_work_root = "X:/Bridge/Work"
managed_volume_id = "<verified-volume-guid>"

[coordinator]
instructions = "Read <local-dispatch-policy> before dispatch. Use the ticket’s explicit absolute working directory."
```

Reconnect the MCP host as appropriate so it reads the updated configuration. Check the coordinator settings from the active connection. `list_agents` can query quotas when enabled. New managed tasks use a prepared directory under the verified root. Explicit existing workspaces keep their original absolute paths. Follow-ups keep the same session ID and working directory. Bridge stops managed dispatch if the root is absent, the identity changes, or a path uses a reparse point. It does not choose a fallback. These checks govern workspace selection. Windows account and worker permissions still govern filesystem access.

## Optional VHDX attachment at boot

Use an existing, trusted VHDX on a local fixed NTFS host volume. Record the identity of the original known image before automating. Capture the host and workspace volume GUIDs using `Get-Volume`, the disk `UniqueId` using `Get-Disk`, and the GPT partition `Guid` using `Get-Partition`. Read the image file ID with `fsutil.exe file queryfileid 'Y:\workspace.vhdx'` and confirm its `Size` with `Get-DiskImage -ImagePath 'Y:\workspace.vhdx'`. Keep this inventory local. If the image has to be copied or replaced, stop and verify the new file identity before updating the task.

In an elevated Windows PowerShell, use one dedicated installation directory under the real Program Files directory. Verify the directory is not a reparse point and is writable only by trusted administrators and SYSTEM. Place a reviewed copy of [Attach-ManagedWorkspace.ps1](../scripts/windows/Attach-ManagedWorkspace.ps1) and the local `workspace.json` there. Confirm that ordinary users cannot modify the files or the task definition. Keep the image data trusted and control who can modify it. The task does not execute files on the image.

Use this shape for `workspace.json` and replace all placeholders. `image_path` is a root-level VHDX on the host drive. The relative workspace path is checked beneath the target drive.

```json
{
  "image_path": "Y:\\workspace.vhdx",
  "host_volume_id": "<host-volume-guid>",
  "image_file_id": "<hex-file-id-including-0x>",
  "virtual_size_bytes": 1073741824,
  "disk_unique_id": "<virtual-disk-unique-id>",
  "partition_guid": "<gpt-partition-guid>",
  "workspace_volume_id": "<workspace-volume-guid>",
  "drive_letter": "X",
  "workspace_relative": "Bridge\\Work"
}
```

Use the actual size in bytes. Choose a dedicated task name and confirm it is unused before registering. The example assumes you already created and secured the installation directory. Use the system Windows PowerShell binary, a boot trigger, and the local SYSTEM service account. If script execution is restricted, follow the host’s existing signing and execution policy before registering the task.

```powershell
$install = Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'Bridge-Workspace-Volume'
$name = 'Bridge-Workspace-Volume'
$exe = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
$actionArgs = '-NoProfile -NonInteractive -File "' + (Join-Path $install 'Attach-ManagedWorkspace.ps1') + '"'
if (Get-ScheduledTask -TaskName $name -TaskPath '\' -ErrorAction SilentlyContinue) {
    throw 'Task name already in use. Inspect the existing task.'
}
$action = New-ScheduledTaskAction -Execute $exe -Argument $actionArgs -WorkingDirectory $install
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$options = @{ ExecutionTimeLimit = (New-TimeSpan -Minutes 3); MultipleInstances = 'IgnoreNew' }
$settings = New-ScheduledTaskSettingsSet @options
$definition = @{ Action = $action; Trigger = $trigger; Principal = $principal; Settings = $settings }
$task = New-ScheduledTask @definition
Register-ScheduledTask -TaskName $name -TaskPath '\' -InputObject $task
```

The helper waits up to 60 seconds for the host drive to become available. It verifies the host and original image, attaches without a drive letter, then checks the virtual disk, partition and NTFS volume before assigning an unused letter. A conflicting letter or identity stops the run. A failure after attaching can leave the image attached without a letter. The helper does not dismount it automatically.

Read back the registered task’s action, boot trigger, principal, and permissions. Trigger only that verified task with `Start-ScheduledTask -TaskName $name -TaskPath '\'`. After the run exits, check `Get-ScheduledTaskInfo -TaskName $name -TaskPath '\'`, the protected `last-run.json`, and the actual volume and work path. Expected success has exit code 0 with phase `verified`. A repeat should also succeed with `attached_now` and `letter_assigned_now` both false. On the next authorized restart, verify the boot-trigger time, task result, drive letter, volume GUID and work path again before sending work. A manual trigger does not verify the next cold boot. See [Microsoft Mount-DiskImage](https://learn.microsoft.com/en-us/powershell/module/storage/mount-diskimage) and [Microsoft ScheduledTasks](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/).

To withdraw automation, disable the exact task in an elevated shell with `Disable-ScheduledTask -TaskName $name -TaskPath '\'`. The existing mount remains available. After work stops and handles close, an administrator may separately dismount just the verified image with `Dismount-DiskImage -ImagePath '<verified-image-path>'`. If removing the task, keep its settings and last result for rollback and unregister only the verified task. Remove the workspace fields from `agents.toml` only when intentionally returning to unmanaged selection, and preserve the remaining configuration.

## 中文部署指南

优先选择盘符固定的本地 NTFS 卷；也可用既有可信 VHDX。重启后应重新核实盘符和卷身份。先在 Windows 核对卷 GUID 与 `Get-Volume -FilePath 'X:\Bridge\Work'` 的结果，确认工位及各级父目录都没有重解析点。按上方 TOML 示例在 Bridge home 的 `agents.toml` 写入实际受管根、卷号和本地派工规则指针，保留其他设置，并将指针追加到已有协调说明。必要时让 MCP 宿主正常重新连接，再从实际连接读回协调设置。

新工单使用受管根下已准备好的绝对路径。既有工位保持原址，续聊保留原 `session_id` 和 `cwd`。卷缺失、身份不符或路径通过重解析点时，停止受管派工，不自动回落。这里校验的是工位选择，文件访问仍由 Windows 账户和执行端权限决定。

如需开机附加 VHDX，先从已核实的原映像记录宿主卷 GUID、文件 ID、标称容量、磁盘 `UniqueId`、GPT 分区 GUID 和工作卷 GUID。用管理员 Windows PowerShell，在系统 Program Files 下的专用保护目录安装上述脚本和按示例填写的 `workspace.json`。普通用户只能读取这些文件，不能修改计划任务。映像应保持可信，并限制能修改映像数据的账号。按上方命令注册一个新的专用开机任务，使用 SYSTEM 服务账户、系统绝对入口、无 profile、有限执行时间；已有同名任务先保留检查。若宿主限制脚本执行，注册前按其现行签名和执行策略处理。

任务最多等宿主盘 60 秒，再按身份核对原映像，先无盘符附加，核对 GPT 分区和 NTFS 卷后才分配空闲盘符。冲突或者身份不明确即停止，附加后失败时可能保留无盘符挂载。读回专用任务的动作、开机触发器、账号和权限。只手动触发已核准的该任务，退出后对照任务退出码、`last-run.json`、卷号和目录链。重复触发应当只核验，两个写入标志均为 `false`。下次获准重启后再核开机触发时点、退出码和真实工位，确保可用后才派工。

撤回自动附加时先禁用精确任务，现有卷继续可用。需要卸载时，等所有任务停止、文件句柄关闭后，请管理员只卸载已核实的原映像。注销任务前保留设置和末次结果。真正撤回受管工位时，仅移除 `agents.toml` 中对应字段并保留其他配置。
