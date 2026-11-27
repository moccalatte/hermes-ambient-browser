# Kill stale ambient-browser MCP server processes (Windows).
# Run from PowerShell. Finds Python processes whose command line runs
# ambient-browser-mcp.py and stops them, then reports what is left.
# NOTE: untested on Windows — if it misbehaves, use Task Manager
# (find the python.exe running ambient-browser-mcp.py, End task).
$pattern = 'ambient-browser-mcp\.py'
$procs = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -match $pattern }
foreach ($p in $procs) {
    Stop-Process -Id $p.ProcessId -Force
    "stopped $($p.ProcessId)"
}
$remaining = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -match $pattern }
if (-not $remaining) { "NONE-REMAINING" } else { $remaining | ForEach-Object { "still running: $($_.ProcessId)" } }
