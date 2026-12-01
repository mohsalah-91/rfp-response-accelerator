param(
    [Parameter(Mandatory=$true)][string]$RevisionId,
    [Parameter(Mandatory=$true)][string]$Statement
)
$headers = @{ Authorization = "Bearer $env:SME_TOKEN" }
$body = @{ approval_statement = $Statement } | ConvertTo-Json
Invoke-RestMethod -Uri "http://127.0.0.1:8000/knowledge/revisions/$RevisionId/approve" `
  -Method Post -ContentType "application/json" -Headers $headers -Body $body