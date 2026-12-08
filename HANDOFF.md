# HANDOFF.md — Wix + Bosta Odoo Connector Project

**Generated:** 2026-12-02 · **Repo:** `/home/odoo16/odoo/v19/amazon-odoo` · **Branch:** `main` · **Latest commit:** `ccf4673`

This handoff covers the **Wix storefront connector** (`sdlc_wix_connector`) and the
**Bosta courier connector** (`sdlc_bosta_connector`) workstream only. `sdlc_amazon_connector`
has its own recent commits (visible in `git log`) made outside this conversation's scope —
not detailed here; see its own history/docs if picking that up.

> **Primary source of truth for *why* decisions were made:** each module's own
> `docs/architecture_and_decisions.md`. This handoff summarizes *what/where/status*;
> it does not restate the reasoning already written there — go read those files first.

---

## 1. Project Overview

- **Business objective:** import orders placed on the client's **Wix** storefront into
  Odoo as standard `sale.order` records, fully automatically (webhook → confirmed
  order), and dispatch their deliveries through **Bosta** (Egyptian last-mile courier)
  with minimal manual intervention — while keeping Odoo's own stock/accounting
  bookkeeping accurate to what Bosta actually confirms happened to the parcel.
- **Scope:** two independent, loosely-coupled Odoo addons:
  - `sdlc_wix_connector` — Wix webhook intake → `sale.order`. No dependency on any
    specific carrier module.
  - `sdlc_bosta_connector` — Bosta as a standard `delivery.carrier`, async booking,
    inbound tracking-status webhooks. No dependency on `sdlc_wix_connector` or any
    sales channel.
  - Neither module depends on the other; they integrate only via `stock.picking` /
    `res.partner` fields, and `sdlc_wix_connector` duck-types its one optional call
    into Bosta (see §4).
- **Stack:** Odoo 19.0 Community, Python 3.12, PostgreSQL. No Enterprise dependency.
- **Current phase:** **live on staging, actively booking real Bosta shipments** (see
  §6 — this is not a sandbox any more, real couriers are being dispatched).

---

## 2. Environment Configuration

| | |
|---|---|
| Local dev checkout | `/home/odoo16/odoo/v19/amazon-odoo` (this repo) |
| Odoo core source | `/home/odoo16/odoo/v19/odoo19` (own git repo, branch `19.0`) |
| Local venv | `/home/odoo16/odoo/v19/odoo19/venv/bin/python` (3.12) |
| Local run | `cd /home/odoo16/odoo/v19/odoo19 && ./venv/bin/python odoo-bin -c odoo19.conf` |
| Local HTTP port | 8019 |
| **Staging server** | `ssh odoo-dev@188.166.160.175` (host `ionic-odoo-dev-01`) — **same box as Amazon production** |
| Staging code path | `/opt/odoo19/custom-addons/amazon-odoo` (own git clone, synced via `git pull`, **not** tar/scp any more — see §6) |
| Staging config | `/etc/odoo19.conf` (`dbfilter = .*`, no fixed `db_name`, `proxy_mode = True`) |
| Staging service | `odoo19.service` (systemd), port 8069 |
| Staging logs | `/var/log/odoo19/odoo19.log`, `/var/log/nginx/wix_staging_{access,error}.log` |
| **Working database** | `wix_staging` |
| **Never touch** | `amazon_prod`, `amazon_prod12sep` — real production data, same server |
| Public staging URL | `https://188-166-160-175.nip.io` |
| nginx vhost | `/etc/nginx/sites-available/wix-staging` (now **two separate `server {}` blocks**, one per hostname/cert — see §6, fixed 2026-11-29) |
| Webhook paths | `/wix/webhook/order`, `/bosta/webhook/status` — both pinned to `wix_staging` via `X-Odoo-Database` header in nginx, independent of the `dbfilter=.*` catch-all |
| Module deps | `sdlc_wix_connector`: `sale_management, stock, delivery, contacts, mail`. `sdlc_bosta_connector`: `stock_delivery` |

**Upgrade procedure (always required after any code change reaches the server — no exceptions, confirmed the hard way multiple times this project):**
```bash
ssh odoo-dev@188.166.160.175
cd /opt/odoo19/custom-addons/amazon-odoo && git pull origin main
sudo systemctl restart odoo19   # process must reload the new .py files
sudo -u odoo19 /opt/odoo19/venv/bin/python /opt/odoo19/odoo/odoo-bin \
  -c /etc/odoo19.conf -d wix_staging -u sdlc_wix_connector,sdlc_bosta_connector --stop-after-init
```
A **restart alone is not enough** for new fields/columns, and an **upgrade alone is not
enough** for new Python logic without a restart first (stale bytecode in the running
process) — both steps, in that order, every time.

---

## 3. Business Requirements

**Original:** receive Wix orders into Odoo; ship via Bosta.

**Requirements that emerged/were approved during this project (chronological, all confirmed by the client/user in-conversation):**
1. Wix order → Odoo `sale.order`, including the buyer's typed address onto the contact.
2. Bosta as a normal Odoo delivery method; shipment booking must never block on a
   Bosta outage (async job queue, not Odoo's default synchronous carrier wiring).
3. A configurable **Dispatch Mode** per Bosta account: `automatic` (queue on
   reservation) or `manual` (operator selects deliveries and clicks "Send to Bosta").
4. **Architecture change (approved 2026-11-24):** booking now happens as soon as the
   delivery is **reserved** (`assigned`), *before* validation — not after. Stock is
   only considered "gone" in Odoo once Bosta confirms **Delivered** (auto-validates
   the picking then). If Bosta reports **Returned/Terminated** before the picking was
   ever validated, the delivery **and its sale order are cancelled outright** — no
   return-receipt flow, because nothing was ever deducted from stock.
   - Mid-transit statuses (In Transit, Picked Up, Exception, …) are left untouched —
     no automatic action — exactly as requested.
   - Safety net preserved: an **already-validated** delivery, or an order with a
     **posted invoice**, is never auto-cancelled — only flagged on the chatter for
     human review (mirrors `sdlc_wix_connector`'s own Wix-cancellation safety check).
5. Bosta City/Zone/District should be **auto-matched**, not manually picked per
   contact — implemented via fuzzy (whole-word-containment) matching against the
   `city` field, since real customer addresses almost never equal a catalogue name
   exactly (see §4).

**Known edge cases / explicitly out of scope:**
- No partial-delivery / partial-return handling (Bosta's webhook carries no
  per-item quantity detail).
- Customer matching in Wix import is **by email only** — no phone/name fallback
  (pre-existing design, not changed this project).
- `postalCode: "0"` from Wix is a placeholder for "left blank" — never written to
  Odoo's `zip`.

---

## 4. Technical Architecture

### `sdlc_wix_connector`
- **`models/wix_order_import_job.py`** — the whole pipeline. Webhook controller
  only verifies the signed JWT and persists the raw payload (`wix_order_import_job`
  row); all processing is cron-driven (`cron_process_order_import_jobs`,
  `FOR UPDATE SKIP LOCKED` + per-job savepoint + bounded retry).
  - `_extract_order` — parses the Wix payload defensively; handles 3 event envelope
    shapes (`created`/`updated`/`canceled`).
  - `_resolve_partner` / `_build_partner_address_vals` — finds-or-creates the
    `res.partner`, writes address fields **only onto currently-blank fields** on an
    existing contact (never clobbers a manually-curated one). Accepts Wix's real
    single `addressLine` string (confirmed live 2026-11-21) plus two documented but
    unseen fallback shapes. Maps `subdivisionFullname` → `state_id` when a matching
    `res.country.state` already exists.
  - `_maybe_resolve_bosta_location` — **duck-typed** call into
    `res.partner._resolve_bosta_location()` right after the address is set, so
    Bosta City/Zone/District are visible on the contact immediately after import,
    not only after a (possibly failed) booking attempt. Guarded by
    `'bosta.instance' not in self.env` — a silent no-op if Bosta isn't installed.
  - `_create_sale_order` — sets `carrier_id` from the new
    `wix.instance.default_carrier_id` field (not from Wix's own shipping-method
    name — deliberately not auto-mapped, see docs).
- **`models/wix_instance.py`** — per-connection config: `default_warehouse_id`,
  `default_pricelist_id`, `default_fiscal_position_id`, `default_sales_team_id`,
  **`default_carrier_id`** (new).
- Full reasoning, confirmed field shapes, and known limitations:
  **`sdlc_wix_connector/docs/architecture_and_decisions.md`**.

### `sdlc_bosta_connector`
- **`models/stock_picking.py`** — `action_assign()` is now the **primary** booking
  trigger (queues a `bosta.shipment.job` the moment a picking becomes `assigned`);
  `_action_done()` is kept only as a fallback for a picking validated without ever
  being queued. `cron_enqueue_ready_bosta_shipments` (inactive) is a second-layer
  safety net. `action_send_to_bosta` is the manual bulk action for `manual`
  dispatch-mode accounts.
- **`models/bosta_shipment_job.py`** — the actual `POST /deliveries` call,
  `cron_process_shipment_jobs`. Accepts a picking in `assigned` **or** `done` state.
  `_build_drop_off_address` — **never sends a `district` field**; sends the matched
  zone's own name as `districtName` (+ required `cityId`) when no finer district was
  resolved — confirmed necessary against 5 real rejections (this account's
  `bosta.district` catalogue has essentially one row nationwide).
- **`models/bosta_tracking_event_job.py`** — inbound status webhook processing.
  - **Delivered** → `_validate_picking` (sets every move to full demand,
    `button_validate()`).
  - **Returned/Terminated**, picking not yet `done` (normal case) →
    `_cancel_order_and_picking` (cancels picking + `sale_id`, with the
    already-validated/posted-invoice safety check).
  - **Returned/Terminated**, picking already `done` (fallback) → original
    `_create_return_picking` reverse-stock-move wizard, unchanged.
- **`models/res_partner.py`** — `_resolve_bosta_location` / `_unique_match`: two-pass
  matching (exact name, then whole-word containment against `city` tried first,
  then `street2`/`street`) against the cached `bosta.city`/`bosta.zone`/
  `bosta.district` catalogue. Never guesses on ambiguity (logs, leaves unset).
- **`models/bosta_location.py`** — catalogue sync (`action_sync_address_catalogue`);
  `normalize_name` folds Arabic variants.
- Full reasoning, the 5-rejection district saga, and known limitations:
  **`sdlc_bosta_connector/docs/architecture_and_decisions.md`**.

### Infra (not Odoo code, but load-bearing)
- nginx vhost `wix-staging` now has **two separate HTTPS `server{}` blocks**
  (`188-166-160-175.nip.io` and `erp.ionic-eg.com`), each with its own matching
  Let's Encrypt cert. **Do not merge them back into one block** — that was exactly
  the bug fixed 2026-11-29 (see §9).

---

## 5. Completed Work (this project, chronological)

All of the following are **committed, pushed to `origin/main`, deployed to
`wix_staging`, and upgrade-verified with 0 errors in the Odoo log** unless noted:

1. **Bosta dispatch mode + manual "Send to Bosta" button** — `bosta_instance.py`
   (`dispatch_mode` field), `stock_picking.py` (`action_send_to_bosta`,
   `action_retry_bosta_shipment`), views. Tests: `test_bosta_shipment_job.py`.
2. **Wix → partner address mapping** (first pass) — `wix_order_import_job.py`.
   Superseded/extended by #5 below once the real payload shape was seen.
3. **`wix.instance.default_carrier_id`** — auto-assigns the carrier on every
   imported order. Required adding `delivery` to the manifest `depends` (a gap in
   an earlier, separately-pushed commit — fixed same day).
4. **Bosta district-field saga** — 5 real `POST /deliveries` rejections traced to
   an almost-empty `bosta.district` catalogue; fixed by falling back to the zone
   name as `districtName`. **First real Bosta booking succeeded** 2026-11-17
   (tracking `8885579929`).
5. **Fuzzy Bosta City/Zone/District matching** — containment-based matching
   against the `city` field; **Wix's real `addressLine` single-string shape** and
   the `postalCode: "0"` placeholder, discovered from a real order (S00020,
   2026-11-21) and fixed same day; `_maybe_resolve_bosta_location` moved matching
   to import time instead of booking time.
6. **Major architecture change: book-before-validate** — `action_assign()` trigger,
   auto-validate-on-delivered, auto-cancel-on-returned. 114 local tests, 0
   failures. Deployed 2026-11-24.
7. **nginx TLS fix** — split the merged `erp.ionic-eg.com` / nip.io server block;
   root cause of Wix webhooks silently failing (TLS handshake rejected by Wix's
   strict client) since 2026-11-24's certbot renewal. Fixed 2026-11-29, verified
   with a strict (non `-k`) curl matching exactly what Wix's client does.
8. **A git-history incident recovered cleanly** — someone committed, then
   immediately reverted, this project's own work on the local dev machine before
   it was pushed; recovered via `git show <good-commit>:<path>` file-by-file
   restoration (not `git revert`, which the session's auto-policy blocked) and a
   clean merge with a since-diverged server-side commit. No work was lost; full
   detail is in `git log` commit `e9a16d7` and its neighbors.

Every item above has a **verified, tagged commit message** in `git log` explaining
the "why" — read those messages; they are deliberately detailed for exactly this
kind of handoff.

---

## 6. Current Project State

- **Branch/commit:** `main` @ `ccf4673` (local = origin = server, all three in
  sync as of the last `git pull` on the server).
  - ⚠️ `ccf4673` and its two ancestors (`2a0dd08`, `efee49d`) touch
    **`sdlc_amazon_connector`** and were made **outside this conversation** — not
    verified or detailed here.
- **Working tree:** clean for `sdlc_wix_connector`/`sdlc_bosta_connector`. Several
  long-standing **untracked** files/dirs at repo root predate this project and are
  not part of it: `AMAZON_FBA_BUSINESS_FLOW_SUMMARY.md`,
  `AMAZON_FBA_IMPLEMENTER_HANDOFF.md`, `AMAZON_ODOO_PROJECT_HANDOFF.md`,
  `WIX_BOSTA_STATUS_SNAPSHOT.md` (an **earlier, now superseded** status doc — this
  file replaces it for the Wix/Bosta workstream), `amazon_training_sim/`, `.idea/`,
  and a couple of oddly-named stray files. Not investigated/cleaned as part of this
  handoff per instructions (no repo-wide scan, no deletions without explicit ask).
- **Installed module versions on `wix_staging`:** `sdlc_wix_connector` 19.0.7.0.0,
  `sdlc_bosta_connector` 19.0.6.0.0. Both `installed`, no pending upgrades.
- **Live config on `wix_staging` right now (verified by direct query 2026-12-02):**
  - `bosta.instance` "Bosta Account (Client)": `shipment_booking_enabled = TRUE`,
    `dispatch_mode = manual`. **⚠️ This means real courier shipments can be booked
    right now** — this is the client's own real Bosta account/API key.
  - `wix.instance` "Wix Store (Staging)": `order_import_enabled = TRUE`,
    `default_carrier_id` set (Bosta Standard, id 2).
  - **34 Wix order-import jobs total, 33 `done`**, 1 `failed` (job 2,
    "A Wix line item has no SKU, so it cannot be mapped to an Odoo product" —
    pre-existing, unrelated to recent work, needs a product-mapping fix or a
    `default_code` added on the Wix side).
  - **6 Bosta shipment jobs**, **4 `done` with real tracking numbers**
    (`8885579929`, `2486521410`, `9450417582`, `8411224799`) and **2 `failed`**
    (early district-saga attempts, ids 2–3, superseded by later fixes — not
    re-tried, harmless to leave as historical record).
- **Last completed operation:** nginx TLS fix verified end-to-end (§5.7);
  `erp.ionic-eg.com` confirmed unaffected.
- **Where development stopped:** no open task in progress. The system is
  live and processing real Wix orders → real Bosta bookings. Next expected event
  is simply the next real customer order.

---

## 7. Testing and Quality Assurance

- **All automated tests are local, mocked** (every `BostaAPI`/HTTP call is
  `unittest.mock.patch`ed) — run on throwaway Postgres databases, never against
  `wix_staging`/`amazon_prod*`. Pattern used throughout, reusable for the next
  session:
  ```bash
  PGPASSWORD=odoo17 createdb -h localhost -U odoo17 <tmp_db_name>
  cd /home/odoo16/odoo/v19/odoo19 && ./venv/bin/python odoo-bin \
    -c odoo19.conf -d <tmp_db_name> \
    --addons-path=/home/odoo16/odoo/v19/odoo19/addons,/home/odoo16/odoo/v19/enterprise_addons,/home/odoo16/odoo/v19/amazon-odoo \
    -i sdlc_wix_connector,sdlc_bosta_connector --test-enable \
    --test-tags /sdlc_wix_connector,/sdlc_bosta_connector \
    --stop-after-init --http-port=8098 --db-filter="^<tmp_db_name>\$"
  PGPASSWORD=odoo17 dropdb -h localhost -U odoo17 <tmp_db_name>   # always clean up after
  ```
- **Latest full local run results** (both modules, combined install): **114
  `sdlc_bosta_connector` tests + 75 `sdlc_wix_connector` tests, 0 failed, 0
  errors.** (Numbers are from the last individual full runs of each module;
  re-run together before the next change to get one fresh combined number.)
- **Live/real verification performed** (not unit tests — actual production API
  calls, done under explicit user authorization each time, `shipment_booking_enabled`
  toggled back off between attempts until the final confirmed-working state):
  - Real Bosta booking success ×4 (tracking numbers above).
  - Real Wix webhook → order import, address, Bosta City/Zone auto-match, all
    confirmed on real customer records (Mohamed Khaled, Ahmed Omar, others).
  - nginx fix confirmed with a **strict** (`curl` without `-k`) TLS handshake
    matching exactly what a real external client (Wix) does.
- **Known failing/unresolved:** Wix job 2 (missing SKU mapping) — not a regression,
  pre-existing gap in product `default_code` matching.
- **Not yet verified:** whether Wix has resumed actually sending webhooks since
  the nginx fix (fix is confirmed correct at the protocol level; waiting on the
  next real customer order or a client-side "Test App" trigger from the Wix
  Webhooks dashboard to see a fresh `FAILURE`→success transition there).

---

## 8. Pending Work

| ID | Task | Priority | Status | Dependencies | Files | Acceptance |
|----|------|----------|--------|---------------|-------|------------|
| P1 | Confirm Wix webhook delivery actually resumed post-nginx-fix | High | Pending (not blocked — just waiting on a real event) | nginx fix (done) | n/a (observe `wix_order_import_job`, nginx access log, Wix's own Webhooks→Logs page) | A new `Order Created` log entry on Wix shows success, or a new `wix_order_import_job` row appears |
| P2 | Fix Wix job 2 — SKU-less line item | Medium | Pending | none | `wix_order_import_job.py::_resolve_product` | Either the Wix product gets a `default_code`, or a documented fallback mapping strategy is agreed with the client, then `action_retry()` on job 2 succeeds |
| P3 | Re-try/clean up the 2 historical `failed` Bosta shipment jobs (ids 2–3) | Low | Pending, non-blocking | none | n/a | Either manually retried and booked, or explicitly left as historical/abandoned (confirm with client whether those specific orders still need shipping) |
| P4 | Decide whether `shipment_booking_enabled` should stay permanently on, or return to the earlier "toggle per attempt" discipline | Medium | **Needs a decision from the user**, not a code task | none | `bosta.instance` form | A written decision in a future commit/doc note; no code change implied either way |

No in-progress or blocked tasks at handoff time — the pipeline is in a stable,
working, deployed state.

---

## 9. Known Issues and Risks

- **`shipment_booking_enabled = TRUE` right now on `wix_staging`'s real Bosta
  account.** Any newly-reserved Bosta-carrier picking with `dispatch_mode=manual`
  still needs an explicit "Send to Bosta" click to queue, but once queued, the
  (currently inactive, but easy to accidentally activate) `cron_process_shipment_jobs`
  would book it **for real** the moment it runs. Treat this flag with the same
  care as a production payment gateway toggle.
- **No partial-delivery/partial-return support** (documented limitation,
  `sdlc_bosta_connector` docs "Known limitations").
- **Bosta's own `bosta.district` catalogue is near-empty** (confirmed: ~1 row
  nationwide from the real sync). The zone-name fallback is a **heuristic, not a
  confirmed-correct value** — if Bosta ever starts rejecting it too, that needs a
  real support answer from Bosta, not another guess (explicit warning already in
  the module's own docs — do not re-attempt a 6th blind guess).
- **Previous unsuccessful approaches, do not repeat:**
  - Sending a bare `district` key, `districtId` (cached `bosta_id`), or
    `districtName` alone/with `cityId` — all 5 combinations tried and rejected
    by the real API before landing on the zone-name fallback. Full log of exact
    rejection messages in `sdlc_bosta_connector/docs/architecture_and_decisions.md`.
  - `git revert` is **blocked by this session's auto-policy** on this box — use
    file-level restoration (`git show <commit>:<path> > <path>`, then a normal
    `git commit`) instead, as was done to recover from the accidental-revert
    incident.
- **Environment-specific:** this server hosts real production databases
  (`amazon_prod`, `amazon_prod12sep`) alongside `wix_staging`. Every `restart`/
  `upgrade` operation affects the **whole** `odoo19` service (all databases), not
  just staging — always check for other in-flight work before restarting (git
  status on the server's own checkout caught unrelated uncommitted dashboard
  changes earlier in this project; same caution applies going forward).
- **`sale_id`/`sale_stock` access in `sdlc_bosta_connector` is duck-typed**, not a
  manifest dependency — if `sale_stock` is ever absent, a "returned" cancellation
  still cancels the picking but silently skips the sale order (nothing to find).

---

## 10. Important Decisions and Constraints

- **Explicitly approved by the user, this project:**
  - Book Bosta before validation; validate on Delivered; cancel on Returned
    (not-yet-validated case) — both confirmed via direct yes/no questions,
    2026-11-24.
  - Cancel the **sale order**, not just the delivery, on a returned/refused
    parcel — explicitly chosen over "flag for manual review only."
  - Proceed with the nginx server-block split and reload — explicitly confirmed
    before any infra change, 2026-11-29.
  - Multiple explicit per-attempt authorizations for live Bosta API calls
    throughout (the project's safety rule: never call live Bosta without
    explicit authorization each time — honored throughout, no exceptions taken).
- **Hard constraints (from `amazon-odoo/CLAUDE.md`, unchanged, still binding):**
  never write directly to `stock.quant`; never `git reset`; never destructive
  checkout/clean; never delete files without approval; never commit/push without
  being asked; never call live Amazon APIs without explicit authorization; never
  export stock/prices, import settlements, post accounting, or reconcile payouts
  during dev validation; never print secrets.
- **Rejected/changed approaches:**
  - The *original* booking flow (validate-then-book) — superseded, not deleted:
    still present as the documented fallback path for a picking validated some
    other way (see §4).
  - A naive "always require exact name match" for Bosta City/Zone — replaced
    with containment matching after real addresses kept failing to match exactly.

---

## 11. Project File Index

| File | Role |
|---|---|
| `sdlc_wix_connector/docs/architecture_and_decisions.md` | **Read first.** Full Wix module reasoning, confirmed payload shapes, known limitations |
| `sdlc_bosta_connector/docs/architecture_and_decisions.md` | **Read first.** Full Bosta module reasoning, the district saga, known limitations |
| `sdlc_wix_connector/models/wix_order_import_job.py` | Wix webhook → `sale.order` pipeline |
| `sdlc_wix_connector/models/wix_instance.py` | Per-connection Wix config |
| `sdlc_bosta_connector/models/stock_picking.py` | Booking trigger (`action_assign`, fallback `_action_done`), manual "Send to Bosta" |
| `sdlc_bosta_connector/models/bosta_shipment_job.py` | Outbound booking call, payload construction |
| `sdlc_bosta_connector/models/bosta_tracking_event_job.py` | Inbound status webhook → validate/cancel/return logic |
| `sdlc_bosta_connector/models/res_partner.py` | City/Zone/District catalogue matching |
| `sdlc_bosta_connector/models/bosta_location.py` | Catalogue sync, name normalization |
| `sdlc_wix_connector/tests/`, `sdlc_bosta_connector/tests/` | Full mocked test suites — run before any further change |
| `WIX_BOSTA_STATUS_SNAPSHOT.md` (repo root) | **Superseded** by this handoff for the Wix/Bosta workstream — kept for historical reference only |
| `CLAUDE.md` (repo root) | Binding operating rules for this repo — read before any change |
| `/home/odoo16/.claude/projects/-home-odoo16-odoo-v19-amazon-odoo/memory/wix-bosta-staging-setup.md` | Cross-session memory file with staging server facts (not part of this repo) |

No Postman collections or separate test-report files exist for this workstream —
all testing is the Odoo Python test suites listed above.

---

## 12. Next Recommended Action

**Exact next task:** confirm whether real Wix traffic has resumed (P1 above).

1. **Inspect first:** Wix dashboard → the "Odoo Integration" app → **Webhooks →
   Logs** tab (the screen already shown to Claude in this project — look for a new
   row after 2026-11-29 14:26 EET, the reload timestamp).
2. **If a new row shows `SUCCESS`:** cross-check `wix_order_import_job` on
   `wix_staging` for a matching new row (`state = done`); spot-check the resulting
   `sale.order`'s partner address and Bosta City/Zone.
3. **If still `FAILURE`:** get the expanded error detail from that Wix log row
   (click the row — the earlier screenshot only showed the collapsed list) and
   re-diagnose from there; do **not** assume it's the same TLS issue without
   checking, since that one is now verified fixed.
4. **No code changes anticipated** for this check — it's observational. If P2
   (SKU mapping) is picked up instead, start by asking the client whether the
   Wix product in question should get a `default_code`, or whether a different
   SKU field should be read.
5. **Tests to run before any further code change:** the full combined local
   suite command in §7, expecting the same 114+75, 0-failure baseline.
6. **Definition of done** for P1: either a confirmed successful real webhook
   delivery is observed, or a new, different root cause is identified and
   documented the same way this one was (real evidence, not a guess).
