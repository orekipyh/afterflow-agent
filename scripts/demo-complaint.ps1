param([string]$ApiBaseUrl = "http://127.0.0.1:18001")

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
try {
    if ((Invoke-RestMethod "$ApiBaseUrl/health").status -ne "ok") { throw "API 健康检查失败。" }
    $ticket = Invoke-RestMethod -Method Post -Uri "$ApiBaseUrl/api/v1/tickets" -ContentType "application/json; charset=utf-8" -Body '{"message":"我要投诉，你们欺骗消费者"}'
    $processed = Invoke-RestMethod -Method Post -Uri "$ApiBaseUrl/api/v1/tickets/$($ticket.id)/process"
    $detail = Invoke-RestMethod "$ApiBaseUrl/api/v1/tickets/$($ticket.id)"
    $handoffs = Invoke-RestMethod "$ApiBaseUrl/internal/tickets/$($ticket.id)/handoffs"
    $trace = Invoke-RestMethod "$ApiBaseUrl/api/v1/tickets/$($ticket.id)/trace"
    [pscustomobject]@{
        ticket_id = $ticket.id
        ticket_status = $detail.status
        handoffs = $handoffs.handoffs
        handoff_runs = @($trace.runs | Where-Object { $_.status -eq "HANDOFF" })
        process_result = $processed
    } | ConvertTo-Json -Depth 8
}
catch { Write-Error "投诉演示失败：$($_.Exception.Message)"; exit 1 }
