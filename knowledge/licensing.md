# Licensing notes

- A user has Power Automate or Power Apps capability when an enabled service plan matches `FLOW*`, `POWERAPPS*`, `POWER_AUTOMATE*`, `POWER_VIRTUAL*`, `DYN365_CDS*`, `CDS*`, `DATAVERSE*` or `*RPA*`. The match is by service plan name, not hard-coded SKU IDs, so new SKUs are picked up automatically.
- Plans listed in a licence's `disabledPlans` are ignored.
- Tier heuristic in the app: names containing `VIRAL`, `FREE`, `TRIAL` or `DEV` are "Free / trial"; only `O365`/`M365` plans is "Microsoft 365 included"; anything else is "Premium / add-on". Check this against the real SKUs in the Licensing page and adjust `plan_tier()` in `tools/ppm_collect.py` if needed.
- Group-based licensing shows up in `assignedLicenses` as well, so group-assigned users are counted.
- Inactive = no interactive or non-interactive sign-in in `licensing.inactiveDays` (default 90). Requires `signInActivity`.
- Reclaim order: disabled accounts with Premium, never-signed-in Premium, inactive Premium, then free/trial clean-up.

## Things to record for your organization
Add confirmed facts below (SKU part numbers in use, who approves Premium, reclaim policy).
