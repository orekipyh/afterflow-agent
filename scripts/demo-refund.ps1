param([string]$ApiBaseUrl = "http://127.0.0.1:18001")

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$envFile = Join-Path $projectRoot ".env"

# 做什么：仅从本地 .env 读取人工审批接口所需的 Token。
# 为什么：退款审批必须保持人工权限边界，脚本不能使用默认口令或将 Token 输出到屏幕。
# 结果：缺少本地配置时停止执行；读取到的 Token 只用于请求头。
if (-not (Test-Path -LiteralPath $envFile)) { throw "未找到 .env。请先从 .env.example 创建并配置 REVIEWER_API_TOKEN。" }
$reviewerLine = Get-Content -LiteralPath $envFile | Where-Object { $_ -match '^\s*REVIEWER_API_TOKEN\s*=' } | Select-Object -First 1
if (-not $reviewerLine) { throw ".env 未配置 REVIEWER_API_TOKEN。" }
$reviewerToken = ($reviewerLine -split '=', 2)[1].Trim()
if (-not $reviewerToken -or $reviewerToken -like 'replace_with_*') { throw "请在 .env 配置有效的 REVIEWER_API_TOKEN。" }

try {
    if ((Invoke-RestMethod "$ApiBaseUrl/health").status -ne "ok") { throw "API 健康检查失败。" }
    $ticket = Invoke-RestMethod -Method Post -Uri "$ApiBaseUrl/api/v1/tickets" -ContentType "application/json; charset=utf-8" -Body '{"message":"商品不符合预期，申请退款"}'
    $refund = Invoke-RestMethod -Method Post -Uri "$ApiBaseUrl/api/v1/tickets/$($ticket.id)/refund-requests" -ContentType "application/json; charset=utf-8" -Body '{"order_no":"202511150001","reason":"本地演示退款申请"}'
    $review = Invoke-RestMethod -Method Post -Uri "$ApiBaseUrl/api/v1/refund-requests/$($refund.id)/review" -ContentType "application/json; charset=utf-8" -Headers @{ "X-Reviewer-Token" = $reviewerToken } -Body '{"decision":"APPROVE","reviewer_note":"本地演示审核通过"}'
    $detail = Invoke-RestMethod "$ApiBaseUrl/api/v1/tickets/$($ticket.id)"
    $trace = Invoke-RestMethod "$ApiBaseUrl/api/v1/tickets/$($ticket.id)/trace"
    [pscustomobject]@{
        ticket_id = $ticket.id
        refund_request_id = $refund.id
        refund_status = $review.status
        ticket_status = $detail.status
        assistant_message = $review.assistant_message
        audit_runs = $trace.runs
    } | ConvertTo-Json -Depth 8
}
catch { Write-Error "退款演示失败：$($_.Exception.Message)"; exit 1 }
