param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("list-devices", "scan-device", "extract", "delete-items")]
    [string]$Action,

    [string]$DevicePath = "",
    [string]$DeviceName = "",
    [string]$StagingDir = "",
    [string]$ManifestPath = "",
    [string]$ScanOutputPath = ""
)

[Console]::InputEncoding  = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$shell = New-Object -ComObject Shell.Application
$thisPC = $shell.NameSpace(17) # ssfDRIVES (This PC)

function Is-PortableDevice($item) {
    if (-not $item.IsFolder) { return $false }
    $p = [string]$item.Path
    # Portable MTP/WPD devices have shell GUID / \\?\usb paths, NOT drive letters like C:\ or local paths
    if ($p -match '^[A-Za-z]:\\') { return $false }
    if ($p -like '::*' -or $p -like '\\?*') { return $true }
    return $false
}

function Find-TargetDevice {
    foreach ($it in $thisPC.Items()) {
        if (-not (Is-PortableDevice $it)) { continue }
        if ($DevicePath -and $it.Path -eq $DevicePath) { return $it }
        if ($DeviceName -and $it.Name -eq $DeviceName) { return $it }
    }
    return $null
}

function Get-DcimRoot($devItem) {
    $devFolder = $devItem.GetFolder
    if (-not $devFolder) { return $null }
    # Look for Internal Storage / 内部存储 / Storage / Card, then DCIM
    foreach ($stor in $devFolder.Items()) {
        if (-not $stor.IsFolder) { continue }
        $sf = $stor.GetFolder
        if (-not $sf) { continue }
        foreach ($sub in $sf.Items()) {
            if ($sub.IsFolder -and $sub.Name -ieq "DCIM") {
                return $sub.GetFolder
            }
        }
        # Some iPhones expose DCIM directly or date folders directly under Internal Storage
        if ($stor.Name -ieq "DCIM") {
            return $sf
        }
    }
    # Fallback: return first storage folder so we can scan it
    foreach ($stor in $devFolder.Items()) {
        if ($stor.IsFolder -and $stor.GetFolder) {
            return $stor.GetFolder
        }
    }
    return $devFolder
}

function Get-ItemMetaFast($item) {
    # Never call slow ExtendedProperty over iPhone MTP during scan; $item.Size is instant (0 on iOS PTP).
    $size = 0L
    try { $size = [int64]$item.Size } catch {}
    return @{ size = $size; modified = "" }
}

if ($Action -eq "list-devices") {
    $devices = @()
    foreach ($it in $thisPC.Items()) {
        if (-not (Is-PortableDevice $it)) { continue }
        $devices += [PSCustomObject]@{
            name = [string]$it.Name
            path = [string]$it.Path
            has_dcim = $true
            dcim_entries = -1
        }
    }
    ConvertTo-Json -InputObject @($devices) -Depth 4 -Compress
    exit 0
}

if ($Action -eq "scan-device") {
    $dev = Find-TargetDevice
    if (-not $dev) {
        [Console]::Out.WriteLine((@{ event = "error"; message = "未找到已连接的手机设备，请确认已解锁 iPhone 并点击「信任此电脑」" } | ConvertTo-Json -Compress))
        exit 1
    }
    $dcim = Get-DcimRoot $dev
    if (-not $dcim) {
        [Console]::Out.WriteLine((@{ event = "error"; message = "已检测到设备，但无法访问内部存储/DCIM，请先解锁手机屏幕并允许访问照片" } | ConvertTo-Json -Compress))
        exit 1
    }

    $topItems = @()
    foreach ($ti in $dcim.Items()) { $topItems += $ti }
    $topFolderCount = ($topItems | Where-Object { $_.IsFolder }).Count
    if ($topFolderCount -eq 0) { $topFolderCount = 1 }
    [Console]::Out.WriteLine((@{ event = "scan_start"; device_name = [string]$dev.Name; top_folders = $topFolderCount } | ConvertTo-Json -Compress))
    [Console]::Out.Flush()

    $files = New-Object System.Collections.Generic.List[object]
    $folders = New-Object System.Collections.Generic.List[string]
    $script:topIdx = 0

    function Walk-MtpFolder($folderObj, $relPath, $isRoot) {
        $subDirs = New-Object System.Collections.Generic.List[object]
        $cntHere = 0
        foreach ($item in $folderObj.Items()) {
            if ($item.IsFolder) {
                $subDirs.Add($item)
            } else {
                $meta = Get-ItemMetaFast $item
                $name = [string]$item.Name
                $ext = [System.IO.Path]::GetExtension($name).ToLower()
                $files.Add([PSCustomObject]@{
                    rel_folder = $relPath
                    name = $name
                    ext = $ext
                    size = $meta.size
                    modified = $meta.modified
                })
                $cntHere++
                if ($files.Count % 150 -eq 0) {
                    $ev = @{ event = "tick"; folder = $(if ($relPath) { $relPath } else { "DCIM" }); folder_index = $script:topIdx; top_folders = $topFolderCount; files_so_far = $files.Count } | ConvertTo-Json -Compress
                    [Console]::Out.WriteLine($ev)
                    [Console]::Out.Flush()
                }
            }
        }
        if ($relPath) {
            $ev = @{ event = "folder"; folder = $relPath; folder_index = $script:topIdx; top_folders = $topFolderCount; files_in_folder = $cntHere; files_so_far = $files.Count } | ConvertTo-Json -Compress
            [Console]::Out.WriteLine($ev)
            [Console]::Out.Flush()
        }
        foreach ($sd in $subDirs) {
            if ($isRoot) { $script:topIdx++ }
            $nextRel = if ($relPath) { "$relPath/$($sd.Name)" } else { "$($sd.Name)" }
            $folders.Add($nextRel)
            if ($sd.GetFolder) {
                Walk-MtpFolder $sd.GetFolder $nextRel $false
            }
        }
    }

    Walk-MtpFolder $dcim "" $true

    $result = [PSCustomObject]@{
        ok = $true
        device_name = [string]$dev.Name
        folder_count = $folders.Count
        folders = $folders
        files = $files
    }
    if ($ScanOutputPath) {
        $json = ConvertTo-Json -InputObject $result -Depth 5 -Compress
        [System.IO.File]::WriteAllText($ScanOutputPath, $json, [System.Text.UTF8Encoding]::new($false))
        [Console]::Out.WriteLine((@{ event = "scan_done"; folder_count = $folders.Count; file_count = $files.Count; output_path = $ScanOutputPath } | ConvertTo-Json -Compress))
    } else {
        ConvertTo-Json -InputObject $result -Depth 5 -Compress
    }
    [Console]::Out.Flush()
    exit 0
}

if ($Action -eq "extract") {
    $dev = Find-TargetDevice
    if (-not $dev) {
        [Console]::Out.WriteLine((@{ event = "error"; message = "设备已断开连接" } | ConvertTo-Json -Compress))
        exit 1
    }
    $dcim = Get-DcimRoot $dev
    if (-not $dcim) {
        [Console]::Out.WriteLine((@{ event = "error"; message = "无法访问 DCIM 目录" } | ConvertTo-Json -Compress))
        exit 1
    }
    if (-not (Test-Path -LiteralPath $StagingDir)) {
        New-Item -ItemType Directory -Path $StagingDir -Force | Out-Null
    }
    $manifest = Get-Content -LiteralPath $ManifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    # Build lookup: rel_folder -> HashSet of file names to extract
    $wantedByFolder = @{}
    foreach ($entry in $manifest) {
        $rf = [string]$entry.rel_folder
        if (-not $wantedByFolder.ContainsKey($rf)) {
            $wantedByFolder[$rf] = @{}
        }
        $wantedByFolder[$rf][[string]$entry.name] = [int64]$entry.size
    }

    # CopyFlags: 4 (no progress dialog) + 16 (yes to all) + 512 (no confirm mkdir) + 1024 (no error UI)
    $copyFlags = 4 + 16 + 512 + 1024

    function Extract-MtpFolder($folderObj, $relPath) {
        if ($wantedByFolder.ContainsKey($relPath)) {
            $wantMap = $wantedByFolder[$relPath]
            $subStage = if ($relPath) { Join-Path $StagingDir ($relPath -replace '/', '\') } else { $StagingDir }
            if (-not (Test-Path -LiteralPath $subStage)) {
                New-Item -ItemType Directory -Path $subStage -Force | Out-Null
            }
            $dstShell = $shell.NameSpace($subStage)

            foreach ($item in $folderObj.Items()) {
                if ($item.IsFolder) { continue }
                $fname = [string]$item.Name
                if (-not $wantMap.ContainsKey($fname)) { continue }

                $expectedSize = $wantMap[$fname]
                $targetFile = Join-Path $subStage $fname
                if (Test-Path -LiteralPath $targetFile) {
                    Remove-Item -LiteralPath $targetFile -Force -ErrorAction SilentlyContinue
                }

                try {
                    $dstShell.CopyHere($item, $copyFlags)
                    # Wait for async Shell CopyHere to finish writing and release file lock
                    $waitMs = 0
                    $maxWaitMs = 240000 # up to 4 min for huge 4K videos
                    $lastSize = -1L
                    $stableTicks = 0
                    while ($waitMs -lt $maxWaitMs) {
                        Start-Sleep -Milliseconds 150
                        $waitMs += 150
                        if (Test-Path -LiteralPath $targetFile) {
                            $curSize = (Get-Item -LiteralPath $targetFile -ErrorAction SilentlyContinue).Length
                            if ($curSize -gt 0) {
                                $unlocked = $false
                                try {
                                    $fs = [System.IO.File]::Open($targetFile, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::None)
                                    $fs.Close()
                                    $unlocked = $true
                                } catch {}
                                if ($unlocked -and $curSize -eq $lastSize) {
                                    $stableTicks++
                                    if ($stableTicks -ge 2) { break }
                                } else {
                                    $stableTicks = 0
                                }
                            }
                            $lastSize = $curSize
                        }
                    }
                    if (Test-Path -LiteralPath $targetFile) {
                        $out = @{ event = "copied"; rel_folder = $relPath; name = $fname; staged_path = $targetFile } | ConvertTo-Json -Compress
                    } else {
                        $out = @{ event = "copy_failed"; rel_folder = $relPath; name = $fname; message = "复制超时或未生成文件" } | ConvertTo-Json -Compress
                    }
                } catch {
                    $out = @{ event = "copy_failed"; rel_folder = $relPath; name = $fname; message = $_.Exception.Message } | ConvertTo-Json -Compress
                }
                [Console]::Out.WriteLine($out)
                [Console]::Out.Flush()
            }
        }

        foreach ($item in $folderObj.Items()) {
            if ($item.IsFolder -and $item.GetFolder) {
                $nextRel = if ($relPath) { "$relPath/$($item.Name)" } else { "$($item.Name)" }
                Extract-MtpFolder $item.GetFolder $nextRel
            }
        }
    }

    Extract-MtpFolder $dcim ""
    [Console]::Out.WriteLine((@{ event = "done" } | ConvertTo-Json -Compress))
    [Console]::Out.Flush()
    exit 0
}

if ($Action -eq "delete-items") {
    $dev = Find-TargetDevice
    if (-not $dev) {
        [Console]::Out.WriteLine((@{ event = "error"; message = "设备已断开连接，无法删除来源文件" } | ConvertTo-Json -Compress))
        exit 1
    }
    $dcim = Get-DcimRoot $dev
    if (-not $dcim) {
        [Console]::Out.WriteLine((@{ event = "error"; message = "无法访问 DCIM 目录" } | ConvertTo-Json -Compress))
        exit 1
    }

    $cs = @'
using System;
using System.Runtime.InteropServices;

public static class SilentShellDelete {
    [ComImport, Guid("947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IFileOperation {
        uint Advise(IntPtr pfops, out uint pdwCookie);
        uint Unadvise(uint dwCookie);
        uint SetOperationFlags(uint dwOperationFlags);
        uint SetProgressMessage([MarshalAs(UnmanagedType.LPWStr)] string pszMessage);
        uint SetProgressDialog(IntPtr popd);
        uint SetProperties(IntPtr pproparray);
        uint SetOwnerWindow(IntPtr hwndOwner);
        uint ApplyPropertiesToItem(IShellItem psiItem);
        uint ApplyPropertiesToItems(IntPtr punkItems);
        uint RenameItem(IShellItem psiItem, [MarshalAs(UnmanagedType.LPWStr)] string pszNewName, IntPtr pfopsItem);
        uint RenameItems(IntPtr pUnkItems, [MarshalAs(UnmanagedType.LPWStr)] string pszNewName);
        uint MoveItem(IShellItem psiItem, IShellItem psiDestinationFolder, [MarshalAs(UnmanagedType.LPWStr)] string pszNewName, IntPtr pfopsItem);
        uint MoveItems(IntPtr punkItems, IShellItem psiDestinationFolder);
        uint CopyItem(IShellItem psiItem, IShellItem psiDestinationFolder, [MarshalAs(UnmanagedType.LPWStr)] string pszCopyName, IntPtr pfopsItem);
        uint CopyItems(IntPtr punkItems, IShellItem psiDestinationFolder);
        uint DeleteItem(IShellItem psiItem, IntPtr pfopsItem);
        uint DeleteItems(IntPtr punkItems);
        uint NewItem(IShellItem psiDestinationFolder, uint dwFileAttributes, [MarshalAs(UnmanagedType.LPWStr)] string pszName, [MarshalAs(UnmanagedType.LPWStr)] string pszTemplateName, IntPtr pfopsItem);
        uint PerformOperations();
        uint GetAnyOperationsAborted([MarshalAs(UnmanagedType.Bool)] out bool pfAnyOperationsAborted);
    }
    [ComImport, Guid("43826d1e-e718-42ee-bc55-a1e261c37bfe"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IShellItem {}
    [ComImport, Guid("3ad05575-8857-4850-9277-11b85bdb8e09")]
    class FileOperation {}
    [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
    static extern void SHCreateItemFromParsingName(
        [MarshalAs(UnmanagedType.LPWStr)] string pszPath, IntPtr pbc,
        [MarshalAs(UnmanagedType.LPStruct)] Guid riid,
        [MarshalAs(UnmanagedType.Interface)] out IShellItem ppv);

    public static bool DeleteShellPath(string parsingPath) {
        IShellItem item;
        SHCreateItemFromParsingName(parsingPath, IntPtr.Zero, new Guid("43826d1e-e718-42ee-bc55-a1e261c37bfe"), out item);
        var op = (IFileOperation)new FileOperation();
        op.SetOperationFlags(0x0004 | 0x0010 | 0x0400);
        op.DeleteItem(item, IntPtr.Zero);
        uint hr = op.PerformOperations();
        bool aborted;
        op.GetAnyOperationsAborted(out aborted);
        Marshal.ReleaseComObject(op);
        Marshal.ReleaseComObject(item);
        return hr == 0 && !aborted;
    }
}
'@
    Add-Type -TypeDefinition $cs

    $manifest = Get-Content -LiteralPath $ManifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $wantedByFolder = @{}
    foreach ($entry in $manifest) {
        $rf = [string]$entry.rel_folder
        if (-not $wantedByFolder.ContainsKey($rf)) { $wantedByFolder[$rf] = @{} }
        $wantedByFolder[$rf][[string]$entry.name] = $true
    }

    function Delete-MtpFolder($folderObj, $relPath) {
        if ($wantedByFolder.ContainsKey($relPath)) {
            $wantMap = $wantedByFolder[$relPath]
            # Snapshot matching paths before mutating folder items
            $targets = @()
            foreach ($item in $folderObj.Items()) {
                if ($item.IsFolder) { continue }
                $fname = [string]$item.Name
                if ($wantMap.ContainsKey($fname)) {
                    $targets += @{ name = $fname; path = [string]$item.Path }
                }
            }
            foreach ($t in $targets) {
                try {
                    $ok = [SilentShellDelete]::DeleteShellPath($t.path)
                    if ($ok) {
                        $out = @{ event = "deleted"; rel_folder = $relPath; name = $t.name } | ConvertTo-Json -Compress
                    } else {
                        $out = @{ event = "delete_failed"; rel_folder = $relPath; name = $t.name; message = "设备拒绝删除（可能受 iCloud 保护或已锁屏）" } | ConvertTo-Json -Compress
                    }
                } catch {
                    $out = @{ event = "delete_failed"; rel_folder = $relPath; name = $t.name; message = $_.Exception.Message } | ConvertTo-Json -Compress
                }
                [Console]::Out.WriteLine($out)
                [Console]::Out.Flush()
            }
        }
        foreach ($item in $folderObj.Items()) {
            if ($item.IsFolder -and $item.GetFolder) {
                $nextRel = if ($relPath) { "$relPath/$($item.Name)" } else { "$($item.Name)" }
                Delete-MtpFolder $item.GetFolder $nextRel
            }
        }
    }

    Delete-MtpFolder $dcim ""
    [Console]::Out.WriteLine((@{ event = "done" } | ConvertTo-Json -Compress))
    [Console]::Out.Flush()
    exit 0
}
