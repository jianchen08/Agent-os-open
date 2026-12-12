# bench_collect.ps1 -- 同负载基准：单次只读进程快照（CIM），向标准输出写一份 JSON。
# 只查询，不启停、不触碰任何 AgentOS 进程。由 bench_sampler.PowerShellCimCollector 逐拍调用。
#
# 三列同采 + CPU 时间 + 读 IO：
#   ws          总工作集   = Win32_Process.WorkingSetSize（含跨进程共享页的重复计数，参考列）
#   ws_private  私有工作集 = Win32_PerfRawData_PerfProc_Process.WorkingSetPrivate（主口径）
#   commit      提交量     = Win32_Process.PrivatePageCount
#   cpu_s       CPU 秒     = (KernelModeTime + UserModeTime) / 1e7（累计值，两拍相减）
#   read_ops / read_bytes  = ReadOperationCount / ReadTransferCount（累计值）
#   created     创建时刻   = CreationDate（UTC ISO 串；父子判定的 pid 复用闸）
# 输出：成功 {"ok":true,"rows":[...]}；失败退出码 1 + {"ok":false,"error":"..."}。
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ErrorActionPreference = "Stop"
try {
    $procs = Get-CimInstance Win32_Process -Property ProcessId, ParentProcessId, Name, WorkingSetSize, PrivatePageCount, KernelModeTime, UserModeTime, ReadOperationCount, ReadTransferCount, CommandLine, CreationDate
    $perf = Get-CimInstance Win32_PerfRawData_PerfProc_Process -Property IDProcess, WorkingSetPrivate
    $wsPrivate = @{}
    foreach ($p in $perf) {
        if ([int]$p.IDProcess -gt 0) { $wsPrivate[[int]$p.IDProcess] = [int64]$p.WorkingSetPrivate }
    }
    $rows = @(foreach ($p in $procs) {
        $procId = [int]$p.ProcessId
        $created = $null
        if ($p.CreationDate) { $created = $p.CreationDate.ToUniversalTime().ToString("o") }
        $cmd = $null
        if ($p.PSObject.Properties.Name -contains "CommandLine") { $cmd = [string]$p.CommandLine }
        [pscustomobject]@{
            pid         = $procId
            ppid        = [int]$p.ParentProcessId
            name        = [string]$p.Name
            ws          = [int64]$p.WorkingSetSize
            ws_private  = $(if ($wsPrivate.ContainsKey($procId)) { $wsPrivate[$procId] } else { $null })
            commit      = [int64]$p.PrivatePageCount
            cpu_s       = (([int64]$p.KernelModeTime + [int64]$p.UserModeTime) / 1e7)
            read_ops    = [int64]$p.ReadOperationCount
            read_bytes  = [int64]$p.ReadTransferCount
            cmdline     = $cmd
            created     = $created
        }
    })
    @{ ok = $true; rows = $rows } | ConvertTo-Json -Depth 4 -Compress
} catch {
    @{ ok = $false; error = [string]$_ } | ConvertTo-Json -Compress
    exit 1
}
