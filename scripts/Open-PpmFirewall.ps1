# Append to (or call from) a script that already runs elevated at boot. Idempotent; needs SYSTEM/admin.
# PowerPlatform Manager listens on TCP 8780. The app also enforces its own allowedCidrs list,
# so this rule is defence in depth, not the only control.
$ruleName = 'PowerPlatform Manager (8780)'
if (-not (Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue)) {
  New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Action Allow -Protocol TCP -LocalPort 8780 -Profile Domain,Private -RemoteAddress 10.81.2.237/32 | Out-Null
}