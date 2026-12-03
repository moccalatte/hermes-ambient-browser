#!/bin/bash
# Kill stale ambient-browser MCP server processes by PID.
# Safe: this script's own argv contains no matchable pattern.
for pid in $(ps -eo pid,args | grep "[a]mbient-browser-mcp.py" | awk '{print $1}'); do
  kill "$pid" 2>/dev/null && echo "killed $pid"
done
sleep 2
ps -eo pid,args | grep "[a]mbient-browser-mcp" || echo NONE-REMAINING
