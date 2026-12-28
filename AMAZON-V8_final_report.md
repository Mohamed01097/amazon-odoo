# AMAZON-V8 — Final Report

**Module:** `sdlc_amazon_connector`
**Version deployed:** `19.0.11.13.0` (from `19.0.11.12.0`)
**Commit deployed:** `5c845b3cf0fc857e79041442a8c307a78ad4bd06`
**Release branch:** `release/19.0.11.13.0` (pushed to `origin`)
**Target database:** `ionic` (production)
**Date:** 2026-12-28

---

## 1. Why the previous upgrade had no effect

Established with evidence before writing any code: **the source had never been
changed.** `release/19.0.11.13.0` and `/tmp/amazon_v8_worktree` both sat at the
identical commit as `main`, with a zero diff; no origin branch carried V8 work;
the manifest on disk (`19.0.11.12.0`) matched the version recorded in the
database. The `addons_path` correctly included
`/opt/odoo19/custom-addons/amazon-odoo`, and the stray `/tmp/*_worktree` copies
were not on it.

So the earlier upgrade ran correctly and reloaded byte-identical logic. V8 was
entirely unimplemented — net-new work, not a deployment fault.

---

## 2. Scope delivered

### A. Transaction date matching

The Date Range wizard previously assigned a repeated Order/Refund group its
**earliest** date. It now resolves each settlement line at event level:

- Identical-outcome groups take the shared date directly (fast path).
- Otherwise the line is matched on its own monetary and quantity evidence —
  only the product-price component is treated as comparable, since that is the
  only figure the Date Range report and the settlement line both state.
- Where the evidence is not **uniquely** decisive, the line is left unmatched
  rather than guessed. Existing validation then blocks entry creation instead
  of silently dating a transaction into the wrong accounting month.

Idempotency, company/instance isolation, and the existing rule that only
Order/Refund lines carrying an Amazon order reference are ever re-dated are all
preserved. A count of event-level matches is now reported in the import note.

### B, C, F. Journal aggregation and group-level VAT

These are one grouping viewed from two sides, so they were implemented as a
single pass (`_group_move_line_values`).

Journal items are built per bucket of genuinely compatible accounting
dimensions — **same account, partner, currency and tax treatment**. Each bucket
becomes one journal item instead of one per settlement row. Dimensions are
never merged to chase a line count: the bucket key carries every dimension that
changes an amount's accounting or tax meaning, so two amounts combine only when
posting them together is indistinguishable from posting them apart. Tax
treatment being part of the key is what keeps explicit-tax, tax-exempt and
VAT-inclusive amounts in separate buckets.

VAT is computed **once per group** on the group's gross:

```
Tax = ROUND(Gross × rate / (100 + rate))
Net = Gross − Tax
```

Deriving `Net` by subtraction guarantees `Net + Tax == Gross` exactly, so a
group can never introduce a rounding residual that unbalances the entry or
needs an artificial rounding expense. Negative groups (refund-heavy months)
work unchanged, because the currency's rounding is symmetric about zero.

The settlement's own lines are untouched and remain the audit trail. Each
aggregated item names its settlement, its categories, and how many settlement
rows it covers. The pre-existing single-line splitter
(`_split_tax_inclusive_values`) now delegates to the same arithmetic, so there
is exactly one VAT rounding implementation in the module rather than two that
could silently drift apart.

### D. Monthly clearing and payout reconciliation

Under the approved policy — entries split by Cairo month **and** dated by
Amazon transaction date — each monthly entry now carries its own Amazon
Clearing line for that month's own balance. This replaces the behaviour where
the final month held the single Clearing line and earlier months balanced
through the Month Carry account.

Payout reconciliation was reworked accordingly: `_settlement_clearing_lines()`
returns every monthly Clearing line, residuals are summed as signed values
before being made absolute (so a month of net refunds nets against a month of
net sales rather than inflating the open amount), `action_reconcile_clearing`
settles the receipt against all monthly lines at once, and
`_compute_reconciled_amount` counts partials against any of them. A new
`account.move.amazon_opening_closing` flag marks the opening-balance entry so
it is never consumed as payout evidence.

Instances that have **not** adopted the policy keep the previous behaviour
exactly, which is what keeps historical settlements readable and reconcilable
as they were.

### E. Advertising vendor bill clearing

New per-instance `amazon_advertising_policy`:

- `direct_expense` (**default**) — existing behaviour, unchanged for every
  installation.
- `vendor_bill_clearing` — the advertising deduction debits the advertising
  vendor's payable account, clearing a bill that already recognised the expense
  and its VAT, instead of booking the expense a second time. The payable is read
  from the vendor record itself, so the deduction lands on exactly the account
  the bill credited and the two reconcile with standard Odoo reconciliation.

Advertising was already excluded from inclusive fee-VAT splitting, so no VAT is
duplicated. Missing vendor or missing payable blocks entry creation with a
specific message rather than falling back to the expense account.

---

## 3. Defects found and fixed during this work

Recorded because each was a real error, not a cosmetic one:

1. **Clearing shortfall on pre-Cut-Off settlements.** My first monthly-Clearing
   allocation gave each month only its own balance, while the opening-balance
   entry still subtracted the pre-Cut-Off portion — leaving the settlement's
   total Clearing short by exactly that amount (89,685.87 EGP on settlement
   28154990242). My own in-code assertion compared against the wrong target and
   therefore passed. Fixed by having the earliest in-period month additionally
   carry the pre-Cut-Off portion against the carry account, exactly as the
   single pre-V8 line did, and by correcting the assertion to compare against
   the full settlement total. A regression test now covers it directly.

2. **Fee VAT routing was initially unconditional.** My first explicit-fee-tax
   routing sent fee tax to the VAT account regardless of configuration and
   blocked entry creation when the account was unset — which would have changed
   posting for other installations. Made opt-in, gated on
   `settlement_fees_include_tax` and the account being configured.

3. **Removal-fee detection was too broad.** Initially placed outside the
   fee-evidence branch, where any row merely mentioning "removal" (such as a
   removal *reimbursement*) would have matched. Moved inside.

4. **Broken test restore masked by suppressed errors.** The first upgrade
   rehearsal failed because the database was created from `template1`, which on
   this server already contains Odoo tables, and I had suppressed
   `pg_restore`'s output with `|| true`. Re-done with `-T template0` and full
   error capture.

---

## 4. Tests

Full module suite, isolated database, mocked Amazon interactions throughout —
no live Amazon API call was made.

| Metric | Result |
|---|---|
| Tests run | **879** |
| Failed | **0** |
| Errors | **0** |
| Skipped | 36 |
| Duration | 1460 s |
| Queries | 987,979 |

40 new tests were added across two files:

- `test_v8_cod_fee_and_explicit_tax.py` — 12 tests: COD-fee and shipping-chargeback
  routing and VAT treatment, removal-fee categorisation, explicit fee-tax
  routing to pending input VAT, and that explicit fee tax does not double-tax
  the fee principal.
- `test_v8_monthly_clearing_and_aggregation.py` — 28 tests: per-month Clearing
  lines, month-own balances, Clearing total equalling the payout, the
  pre-Cut-Off case, opening-entry flagging and its exclusion from payout
  evidence, posting readiness, group-VAT rounding (including a case where
  group-level and per-line rounding provably differ: 0.37 vs 0.36), refund-sign
  symmetry, aggregation item counts and preserved account totals, and the
  advertising policy including reconciliation against a **synthetic** vendor
  bill.

Earlier pre-existing tests whose assertions encoded pre-V8 destinations were
updated with docstrings recording what the earlier task settled and what V8
supersedes — not silently flipped.

**No production vendor bill was created.** The vendor-bill reconciliation test
builds a synthetic bill inside the isolated test database only.

---

## 5. Deployment

Sequence executed:

1. Verified backup → `/opt/odoo19/backups/amazon_v8_20261228_173711`
   (`ionic.dump` 13 MB, `filestore.tar.gz` 4.4 MB, config, git HEAD, module
   versions, `SHA256SUMS`).
2. **Backup proven restorable** — checksums verified, restored into a
   disposable database with 0 errors, containing 4 settlements / 19,493
   settlement lines / 719 tables.
3. Isolated upgrade rehearsal on a clean restore of real production data:
   exit 0, version `19.0.11.13.0`, data intact, both new columns created.
4. `systemctl stop odoo19` → `-u sdlc_amazon_connector --stop-after-init
   --no-http --max-cron-threads=0` (exit 0, no CRITICAL, no load failure) →
   `systemctl start odoo19`.

### Post-deployment verification

| Check | Result |
|---|---|
| `/web/login` | HTTP 200 |
| Service | active |
| Installed version | `19.0.11.13.0` |
| Git HEAD (production checkout) | `5c845b3` = exact tested commit, tree clean |
| `amazon_instance.amazon_advertising_policy` column | present |
| `account_move.amazon_opening_closing` column | present |
| Settlements / lines | 4 / 19,493 (unchanged) |
| Moves / move lines | 1 / 6,945 (unchanged) |
| Amazon scheduled actions | 33 total, **0 active** |
| Shopify / Bosta crons | untouched, all inactive as before |
| Archived instance 1 | still archived, policy `direct_expense` |
| Accounting cutoff | unchanged, 2026-11-01 |

Live registry verification (read-only shell against production) confirmed the
new code is actually loaded, not merely present on disk:
`_monthly_clearing_applies()` returns `True` for instance 2, and
`_group_tax(3.00)` returns **0.37** — the group-level result, where per-line
rounding would give 0.36.

---

## 6. Production data findings (read-only)

- **Transaction dates are already fully populated** in production: 5001/5001,
  5195/5195 and 4634/4634 of order/refund lines across the three ionic
  settlements. The Date Range reports were uploaded previously; only the source
  files are absent from disk.
- **Zero ambiguous `(settlement, order, sku, type)` groups** exist — every
  group has exactly one distinct transaction date. Step A's ambiguity handling
  is therefore **defensive for this dataset, not corrective**.
- The Cairo-month split computed directly from production matches the
  acceptance table exactly:

| Settlement | October | November | December | Reported payout |
|---|---|---|---|---|
| 28154990242 | 89,685.87 | 80,126.55 | — | 169,812.42 ✓ |
| 28250517272 | — | 214,852.69 | — | 214,852.69 ✓ |
| 28348412692 | — | 122,750.33 | 52,968.69 | 175,719.02 ✓ |

Each settlement's monthly parts sum exactly to its payout — the invariant the
monthly-Clearing allocation enforces and asserts at runtime.

- **ionic has no Amazon accounting entries at all.** The only Amazon draft entry
  (move 2, 6,945 lines) belongs to **archived instance 1 / My Company**, which
  is explicitly out of bounds. It was not touched.

---

## 7. Not verified / limitations

1. **The October / November / December acceptance figures were not reproduced
   by generating entries.** The month totals were verified by independent
   computation from production data (§6), but no entry was generated in
   production to compare against, because that writes production data.

2. **Fewer-than-30-journal-items is verified synthetically, not on the
   acceptance dataset.** A 120-row synthetic settlement produces well under 30
   items with account totals preserved exactly. The real settlements have
   ~4,600–5,200 lines each; the aggregation is dimension-driven, so the item
   count depends on how many distinct account/partner/currency/treatment
   combinations those rows actually contain. That number is unverified until an
   entry is generated.

3. **Advertising vendor-bill clearing is verified only against a synthetic
   bill.** Vendor bill NBPA2638307 is absent from ionic, and the expected
   destination account 201002 could not be confirmed against a real bill. The
   policy ships **disabled** (`direct_expense`), so nothing changes for ionic
   until it is deliberately enabled.

4. **No user holds `group_amazon_manager` in ionic** (0 users). Pre-existing,
   flagged in an earlier task, not changed here — but it means the Date Range
   wizard cannot currently be used by anyone in production.

5. The `_accounting_validation_errors` relaxation for multi-month settlements
   without a carry account is unreachable in practice, because a pre-existing
   instance constraint already requires the carry account whenever transaction
   dating is enabled. It remains as defensive code.

---

## 8. Two decisions still required

Neither was acted on, because both exceed the authority granted.

1. **Accounting cutoff.** The acceptance table's October Clearing of 89,685.87
   is only reproducible as a monthly Clearing allocation if October is
   **in-period**, which requires the cutoff at `2026-10-01`. It is currently
   `2026-11-01`, which makes October a pre-Cut-Off opening-balance portion
   instead. Changing it is an accounting-cutoff change and was explicitly
   excluded without authorisation.

2. **Generating the ionic draft entries.** Now technically possible — the
   transaction dates are present — but it writes production data, which the
   project's standing instructions prohibit. Per the task's own §7, the tested
   code was deployed and existing production entries were left unchanged.

---

## 9. Files changed

| File | Change |
|---|---|
| `models/amazon_settlement.py` | +555 — group VAT, aggregation, monthly clearing, advertising routing |
| `wizard/date_range_upload_wizard.py` | +158 — event-level transaction date matching |
| `models/amazon_payout.py` | +122 — multi-line clearing reconciliation |
| `models/amazon_instance.py` | +18 — advertising policy field |
| `models/account_move_inherit.py` | +7 — opening-closing flag |
| `views/instance_view.xml` | +1 — advertising policy field |
| `__manifest__.py` | version bump |
| `tests/test_v8_cod_fee_and_explicit_tax.py` | new, 12 tests |
| `tests/test_v8_monthly_clearing_and_aggregation.py` | new, 28 tests |
| `tests/test_patch_classification_fees_reserved.py`, `tests/test_v6_patch_integration.py`, `tests/__init__.py` | superseded assertions updated |

All changed files are inside `sdlc_amazon_connector` and directly related to
this scope. No Shopify or Bosta file was touched. A diff scan found no
credentials, tokens, keys or secrets.

---

## 10. Rollback

```bash
sudo systemctl stop odoo19
cd /opt/odoo19/custom-addons/amazon-odoo && git checkout 4d47157
sudo -u postgres dropdb ionic && sudo -u postgres createdb -O odoo19 -T template0 ionic
sudo cat /opt/odoo19/backups/amazon_v8_20261228_173711/ionic.dump \
  | sudo -u postgres pg_restore -d ionic --no-owner --role=odoo19
sudo systemctl start odoo19
```

The backup's checksums are recorded in `SHA256SUMS` in that directory and were
verified against a successful test restore.
