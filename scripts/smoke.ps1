param([string]$ApiBaseUrl = "http://127.0.0.1:18001")

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot

# 做什么：为本次重复执行创建独立的创建工单幂等键。
# 为什么：冒烟测试会多次运行，不能因历史工单数据影响接口验证。
# 结果：每次测试都会创建独立工单，且不会复用或覆盖已有业务数据。
$idempotencyKey = "smoke-$(New-Guid)"

try {
    $health = Invoke-RestMethod "$ApiBaseUrl/health"
    if ($health.status -ne "ok") { throw "健康检查未返回 status=ok。" }
    Write-Host "[成功] 健康检查"

    $order = Invoke-RestMethod "$ApiBaseUrl/api/v1/orders/202511150001"
    if ($order.order_no -ne "202511150001") { throw "订单查询结果不正确。" }
    Write-Host "[成功] 演示订单查询"

    $ticket = Invoke-RestMethod -Method Post -Uri "$ApiBaseUrl/api/v1/tickets" -ContentType "application/json; charset=utf-8" -Headers @{ "Idempotency-Key" = $idempotencyKey } -Body '{"message":"冒烟测试工单"}'
    $ticketDetail = Invoke-RestMethod "$ApiBaseUrl/api/v1/tickets/$($ticket.id)"
    if ($ticketDetail.id -ne $ticket.id) { throw "工单查询结果不正确。" }
    Write-Host "[成功] 工单创建与查询"

    $policies = Invoke-RestMethod "$ApiBaseUrl/api/v1/policies/search?query=退货运费"
    if ($null -eq $policies.results) { throw "政策查询未返回 results。" }
    Write-Host "[成功] 政策查询"
    Write-Host "冒烟测试完成。"
}
catch {
    Write-Error "冒烟测试失败：$($_.Exception.Message)"
    exit 1
}
