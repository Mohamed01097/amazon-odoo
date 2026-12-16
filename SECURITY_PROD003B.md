# Security Findings and Remediation — PROD-003 / PROD-003B

Sanitized summary. No secret values, exploit payloads, or customer data appear below.

## Confirmed findings and status

| # | Finding | Status |
|---|---|---|
| 1 | Generic warehouse role could fabricate trusted Bosta courier events (`bosta.tracking.event.job`) and forge shipment-job state, leading to real stock deduction with no courier involved | **Fixed** (ACL tightened, PROD-003), not yet deployed |
| 2 | Amazon/Shopify/Bosta credential fields readable by low-privilege roles via the ORM | **Fixed** (field-level `groups=` added, PROD-003 + PROD-003B), not yet deployed |
| 3 | `shopify.order.import.job.action_retry()` bypassed its own model's write restriction via an unguarded `sudo()` | **Fixed** (PROD-003), not yet deployed |
| 4 | Catch-all nginx vhost trusts a client-supplied database-selection header | **Remediation designed, not applied** — requires approval |
| 5 | `list_db` not yet disabled | **Change prepared and compatibility-verified in isolation, not applied** — requires approval |
| 6 | Plaintext staging PostgreSQL credential committed to a repo doc | **Current file sanitized**; historical exposure remains (git history not rewritten, per policy) — **credential must be rotated**, not yet done |
| 7 | Hardcoded vendor support-ticket token in a bundled third-party module | **Assessed**: appears to be a vendor-shared, non-tenant-specific identifier (Cybrosys Technologies support-request tagging) — no action taken pending vendor confirmation |
| 8 | Bosta/Shopify/Amazon multi-company isolation (`ir.rule`) for job-queue models | **Re-investigated**: the underlying rules were already correct; an earlier report of a leak was a test-script artifact. New regression tests added to codify and prove the correct behavior going forward |
| 9 | Public-method / `sudo()` boundary review (shipment dispatch/retry, tracking processing, order-import retry, inventory-approval actions, manual sync actions) | **Reviewed in full** — one defect found and fixed (#3); all other reviewed methods already correctly gated |

## What changed in this repository

See the PROD-003B final report for the exact file list. In summary: ACL tightening on three Bosta models, field-level credential restrictions on `bosta.instance`/`shopify.instance`/`amazon.instance`, an authorization check added to one Shopify method, new regression tests across all three connector modules, a sanitized documentation file, and `.gitignore` additions.

## What remains before production acceptance

1. Deploy the code/ACL fixes (requires a per-database module upgrade for the ACL change, plus one coordinated shared-service restart for the Python-level fixes — see the deployment matrix in the PROD-003B report).
2. Apply the nginx header-trust remediation (requires approval; config diff prepared).
3. Apply `list_db = False` (requires approval; compatibility verified in isolation).
4. Rotate the credentials listed in the PROD-003B credential rotation matrix — in particular the exposed staging PostgreSQL credential, and, as standard incident hygiene, the Bosta API key/webhook secret, Shopify client secret, and Amazon LWA credentials.
5. Confirm with the Cybrosys vendor whether their bundled module's token is tenant-specific (unlikely) before taking any action on it.

## Incident remediation status (December 11 event)

Confirmed-effective: `dbfilter` narrowed to the five real databases (active in the running process); nginx denial of `/xmlrpc/`, `/jsonrpc/`, and `/web/database/{manager,create,duplicate,drop,restore,backup,change_password}`. Not yet effective: `list_db` disable (prepared, pending approval). Not fully closed: the catch-all vhost's header-trust gap is the same root-cause class as the incident and remains open pending the nginx change above.
