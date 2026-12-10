param([string]$ApiBaseUrl = "http://127.0.0.1:18001")

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
try {
    if ((Invoke-RestMethod "$ApiBaseUrl/health").status -ne "ok") { throw "API 健康检查失败。" }
    $ticket = Invoke-RestMethod -Method Post -Uri "$ApiBaseUrl/api/v1/tickets" -ContentType "application/json; charset=utf-8" -Body '{"message":"订单 202511150001 到哪里了"}'
    $processed = Invoke-RestMethod -Method Post -Uri "$ApiBaseUrl/api/v1/tickets/$($ticket.id)/process"
    $detail = Invoke-RestMethod "$ApiBaseUrl/api/v1/tickets/$($ticket.id)"
    $trace = Invoke-RestMethod "$ApiBaseUrl/api/v1/tickets/$($ticket.id)/trace"
    [pscustomobject]@{
        ticket_id = $ticket.id
        final_status = $detail.status
        agent_decision = $processed.decision
        assistant_message = $processed.assistant_message
        tool_calls = @($trace.runs | ForEach-Object { $_.tool_calls } | ForEach-Object { $_.tool_name })
    } | ConvertTo-Json -Depth 8
}
catch { Write-Error "物流演示失败：$($_.Exception.Message)"; exit 1 }
