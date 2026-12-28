# AMAZON-V9 — Final Report

**Release:** `19.0.11.14.0`
**Commit:** `fb68452d7f8ccbcd6c9f11bf046ead42cf4b6206`
**Branch:** `release/19.0.11.14.0` (pushed), `main` fast-forwarded to the same commit
**Database:** `ionic` · **Company:** ionic (id 2) · **Instance:** id 2
**Deployed:** 2026-12-29

---

## 1. Coverage matrix

| # | Requirement | Status | Evidence |
|---|---|---|---|
| 1 | Event-level date range matching | Implemented | 12 tests; both real refund cases reproduced |
| 2 | FBA Removal Order: Return Fee | Root-caused; classifier verified correct live | 7 tests using the exact reported description |
| 3 | Reset Accounting Entry | Implemented | 10 tests incl. posted/concurrent/unauthorized |
| 4 | Advertising vendor bill reconciliation | Implemented | 11 tests, synthetic bills only |
| 5 | Electronic fee invoices / Pending Input VAT | Technical foundation implemented | 11 tests; accounting mapping flagged below |
| 6 | Automatic analytic distribution | Implemented | 6 tests; off by default |
| 7 | Quantity reconciliation / reimbursements | Implemented as financial register | 9 tests; creates no stock movement |
| 8 | Configurable COD / Seller Rewards VAT | Implemented | 10 tests; both default off |
| 9 | FBA opening balance, quantities only | Implemented as opt-in verifier | 3 tests; see finding below |
| 10 | Bank & tax acceptance, Community | Verified | 2 tests + dependency audit |
| 11 | Preserve V8 behaviour | Verified | 879 pre-existing tests still pass |
| 12 | Testing | Complete | 960 executed, 0 failed, 0 errors |

---

## 2. Root cause — repeated-event matching (P0.1)

V8 matched a settlement line to a Date Range row using **only the per-line
product-sales component**. For order `403-8046855-8053902` / SKU
`A6-RDKR-RHZ6`, both refund events report product sales of exactly
**−144.50**, so no comparison on that figure could ever separate them. The
same applies to order `405-1547261-3201943`, where one event carries no
product sales at all.

The two sides also describe an event differently, which V8 did not account
for: the **Date Range report has one row per event, already netted**, while
the **settlement states the same event as several lines sharing an
`adjustment_id`**. Comparing a single settlement line against a netted event
total is not a like-for-like comparison.

**Verified production figures (instance 2 only):**

| Adjustment | Event total | Lines | Month |
|---|---|---|---|
| `amzn1:crow:U3vM…` | −124.73 | 2 | November |
| `amzn1:crow:QIH0…` | −128.69 | 3 | December |
| `amzn1:crow:EvAM…` | 0.00 | 2 | November |
| `amzn1:crow:DSEH…` | −116.53 | 4 | December |

`QIH0 + DSEH = −245.22`, matching the reported discrepancy exactly.

**Fix.** Settlement lines are grouped into events by `adjustment_id`, falling
back to `shipment_id`, then `(order, sku, type, posted timestamp)`. Each
event is matched on **event total first**, then shipping, then product sales.
Assignment is one-to-one by constraint propagation: a Date Range row is
consumed at most once, an assignment is made only when forced, and where two
events compete for one row **neither takes it**. Candidates that are
*accounting-equivalent* (same Cairo month, same side of the Cut-Off) are
still settled automatically, preserving the verified V7 rule, because every
candidate yields the identical journal entry. Anything genuinely ambiguous
goes to manual review.

**Manual review.** `amazon.transaction.date.review` exposes the affected
event with its adjustment/shipment identifiers, financial components,
candidate dates and the evidence tier used. Resolution is manager-only,
requires a reason, and records the previous date, new date, user, timestamp
and source. A populated date is **not** treated as proof of correctness: a
later upload that disagrees about the accounting month is recorded as a
conflict rather than overwriting, and dates attached to an existing
accounting entry are never changed. Journal generation is blocked while any
review is pending.

---

## 3. Root cause — remaining removal-fee discrepancy (P0.2)

**The classifier was already correct.** Run against the deployed code, the
exact reported row returns `('fba_fee', 'removal')`:

```
transaction_type   = FBAFees
amount_type        = FBA Removal Order: Return Fee     <- the description lives HERE
amount_description = Base fee  /  Tax on fee
```

The description Amazon sends is in **`amount_type`**, not
`amount_description`. The stored lines were imported **before** V8 and still
carry `normalized_category = amazon_fee`, `fee_category = other_amazon_fee`,
so they fall back to the generic fee account 400201.

This is a **data state**, not a logic defect. No further implementation was
added — doing so would have been a second fix for a problem that did not
exist. Regression tests now pin the exact description so it cannot silently
change.

**Repair path for the implementer:** the existing manager-gated **Reclassify
Lines** action. Raw fields are intact (0 missing of 14,852 instance-2 lines),
and the action is blocked only where an accounting entry already exists.
Expected result: November 400206 = 798.36, with gross 28.23 split as
principal 24.75 + Amazon's explicit tax 3.48, the principal never re-split.

**Restocking Fee** (`Refund|ItemPrice|RestockingFee`, +45.60) still
classifies as `('amazon_fee','other_amazon_fee')` — deliberately unchanged,
pending an approved accounting decision.

---

## 4. Reset Accounting Entry (P0.3)

The settlement could not be reset because `clearing_move_line_id` and
`account_move_id` are both `ondelete='restrict'`.

The action:

* locks the settlement row (`SELECT … FOR UPDATE NOWAIT`) so a concurrent
  reset or journal generation cannot interleave;
* collects **every** blocking reason at once rather than failing on the
  first: non-draft moves, moves owned by another settlement, moves in
  another company, payout allocations, reconciled or partially reconciled
  items;
* **rejects the whole operation** if any move is posted;
* clears accounting references through the ORM, then deletes only verified
  settlement-owned draft moves — **no SQL deletion**;
* requires **both** Amazon manager and accounting rights, enforced
  server-side, not merely by button visibility;
* records an audit message on the settlement.

Settlement source lines, transaction dates, classifications and imported
evidence are preserved, and regeneration produces balanced entries.
Legacy single-move, V8 multi-month and pre-cutoff opening/closing moves are
all covered.

---

## 5. Implemented accounting and inventory workflows (P1)

**Advertising reconciliation (4).** A manager wizard over the advertising
vendor's payable, validating company, partner, account, currency, posting
state and prior reconciliation, using standard Odoo `reconcile()`. Supports
partial matches, multiple settlements and bills, and credit notes. **Equal
amounts never reconcile automatically.** An unreconciled report and a
configurable overdue warning (off by default) that fires once per item, never
repeatedly, are included.

*Note for the implementer:* a credit note is a counterpart to **the bill it
corrects**, not to the settlement deduction — both sit on the same side of
the payable. The wizard permits the correct selection (bill + credit note
against the settlement).

**Electronic fee invoices (5).** UUID, document reference and instance link
on vendor bills and credit notes, with a **partial unique index** on
`(company, uuid)` so only documents that actually carry a UUID are
constrained. The Pending → Recoverable Input VAT transfer is sized from the
**linked settlement "Tax on fee" evidence**, not the bill's own tax lines, so
no unexplainable residue can be left in the pending account. Guards prevent
transferring twice, transferring from an unposted document, releasing the
same evidence from two documents, and transferring with no recoverable
account configured. Credit notes release in the opposite direction. The
entry is left in **Draft**. **No UUID is ever generated.**

**Analytic distribution (6).** Optional per instance, applied to revenue and
expense items only, and **included in the journal aggregation compatibility
key** so two amounts with different analytic meaning never merge. Excluded:
Clearing, advertising payable, receivable, bank, equity and tax-only items.
Empty by default — existing instances post identically.

**Reimbursements (7).** Recorded idempotently on import as financial events
that create **no stock movement at all**. Reason codes are interpreted
informationally and every interpretation is marked `unverified`, because
Amazon also reinstates inventory it previously declared lost — a
reimbursement is not evidence of what happened to the unit. Unknown codes are
recorded as-is rather than guessed. Review requires a note.

**Optional VAT policies (8).** Customer-collected COD and Seller Rewards each
have an independent instance flag, **both default off**. Seller Rewards are
recognised from the Amazon transaction type rather than the coarse
`other_credit` category, so enabling the policy cannot sweep in unrelated
credits. The **approved merchant CODFee treatment is untouched** and
unreachable from these settings. Existing entries are never modified.

---

## 6. Finding — FBA opening balance, quantities only (9)

**ionic is already configured for quantities-only behaviour.** `ir_default`
sets `property_valuation = "periodic"` for company 2, and the Amazon FBA
category's only explicit `real_time` value belongs to **company 1**, the
archived My Company. Odoo's `stock_account` creates a valuation entry only
when `valuation == 'real_time'` (`_should_create_account_move()`), so an FBA
opening balance on ionic produces **quantities only, with no duplicate
valuation entry** — today, with no code change.

No suppression mode was built, because none can be built safely: under
perpetual valuation the only ways to stop the entry are changing the
valuation method, the costing method, or the product cost, all of which
corrupt every other movement of that product. Instead, `quantities_only` is
an **opt-in verifier**: it confirms the products are under periodic valuation
and **refuses with an explanation** where they are not.

**No opening balance was applied.**

---

## 7. Community edition (10)

* No Enterprise module is referenced in the manifest or any source file.
* `account_accountant` and `account_reports` are **not installed**.
* Reconciliation uses the standard Community `account.move.line.reconcile()`.
* No replacement tax reporting engine was introduced; native Odoo tax
  reporting is untouched.

No bank reconciliation or quarterly VAT closing was executed.

---

## 8. Test results

Run on an isolated database (`tmp_v9_full`), module installed from the exact
released source.

| Metric | Count |
|---|---|
| Executed | **960** |
| Passed | **960** |
| Failed | **0** |
| Errors | **0** |
| Skipped | **32** |

Duration 1789.47 s, 1,084,591 queries.

**Every skipped test explained:**

| Count | Test class | Reason |
|---|---|---|
| 31 | `TestPhase24DiagnosticSafety` | `phase24_diagnostic.py` is a standalone diagnostic script, not part of the module |
| 1 | `TestOpeningBalance` | requires `sdlc_shopify_connector`, not installed in the test database |

Both pre-date V9 and are unrelated to these changes.

**81 of the 960 are new V9 tests**, including both repeated-refund cases
reproduced with their real figures, ambiguous matching and manual
resolution, conflict detection against already-stored dates, the exact
removal-fee description, the reclassification lifecycle, and the reset action
under posted, mixed, unauthorized, cross-company, repeated and concurrent
conditions.

### Defects the tests caught in this work

Four were found and fixed before release; three were mine:

1. Reimbursement reason codes were read from `amount_type` (the generic
   header) instead of `amount_description` (the actual code) — every code
   would have fallen through to "unknown" and no damage event would ever
   have been flagged.
2. `quantities_only` was used in `action_apply_opening_balance` without
   being declared, because an earlier atomic patch had failed silently.
3. **An accounting-equivalence regression**: candidates that produce the
   identical journal entry were being sent to manual review, which both
   contradicted the verified V7 rule and would have blocked journal
   generation for no benefit. Caught by the *pre-existing* test suite, not
   by the V9 tests — those were written on the same wrong assumption.
4. A contested-candidate gap found by review, not by test: where two events
   each had the same single candidate row, the first in dictionary order
   took it. Now neither does.

---

## 9. Evidence-dependent and unsupported items

* **Requirement 5 accounting mapping.** The technical foundation is complete
  and safe. The final account mapping depends on accountant-approved
  evidence that is not in the project files; no treatment was invented. The
  transfer refuses rather than guessing when the recoverable account is
  unset. Expected ionic values per the requirement: Pending Input VAT
  **104043**, supplier payable **201102**.
* **Payable account numbers.** Requirement 4 names **201002** (advertising
  vendor payable, cleared by settlement deductions) and requirement 5 names
  **201102** (Amazon fee supplier payable for e-invoices). These sit on
  different sides of the flow and are plausibly both correct, but the
  implementer should confirm before configuring. **No account code is
  hardcoded in business logic.**
* **Requirement 7 stock semantics.** Only the financial side is implemented.
  Physical inventory consequences are deliberately not derived from
  financial rows. Reason codes beyond the eight recognised remain
  informational.
* **Real-data acceptance is PENDING.** No authorised Amazon Date Range report
  file exists in the project, so the matcher was verified against
  representative fixtures reproducing the real event shapes, plus read-only
  arithmetic against production that confirms `−245.22` exactly. The
  acceptance targets (November 102101 = 417,974.79; settlement 28348412692
  November = 122,995.55 / December = 52,723.47) require the implementer to
  upload the real report and regenerate the entries.

---

## 10. Backup and rollback

```
/opt/odoo19/backups/amazon_v9_20261229_000142/
  ionic.dump          12,967,599 bytes   (pg_dump -Fc)
  filestore.tar.gz     4,538,690 bytes
  odoo19.conf
  git_state.txt        HEAD 7be548b (pre-deployment)
  module_versions.txt
  SHA256SUMS           verified OK
```

**Proven restorable, not merely checksummed.** Restored into a disposable
database with **0 error lines** (errors were not suppressed): 719 tables,
4 settlements, 19,493 lines, version `19.0.11.13.0`.

**Rollback:** stop `odoo19`, `git checkout 7be548b`, restore `ionic.dump`
and the filestore, start the service, then `-u sdlc_amazon_connector`.

---

## 11. Deployment verification

| Check | Result |
|---|---|
| Upgrade rehearsal on clean restore | exit 0, `19.0.11.13.0` → `19.0.11.14.0`, 0 criticals |
| Production Git HEAD | `fb68452` (fast-forward only; no reset) |
| Manifest version on disk | `19.0.11.14.0` |
| Installed DB module version | `19.0.11.14.0` |
| Runtime addons path | `/opt/odoo19/custom-addons/amazon-odoo` (loaded) |
| Module upgrade on ionic | exit 0, 0 errors |
| Service | active, PID 1184141, `NRestarts=0` |
| `/web/login` | HTTP 200 |
| nginx | active |
| New tables | 4 of 4 created |
| New columns | 9 of 9 created |
| Partial unique index | created |
| V9 methods/models live in registry | all 10 confirmed |
| Live classifier, exact removal row | `('fba_fee','removal')` |
| V8 monthly clearing preserved | `_monthly_clearing_applies()` = True |
| V8 group VAT preserved | `_group_tax(3.00)` = **0.37** (not per-line 0.36) |

### Production business data unchanged

* The **5 existing draft entries** created by the implementer are byte-for-byte
  identical to the pre-deployment fingerprint — same move ids, states, line
  counts and debit/credit totals:

| Settlement | Move | State | Lines | Debit |
|---|---|---|---|---|
| 5 (28154990242) | 19 | draft | 2 | 89,685.87 |
| 5 (28154990242) | 20 | draft | 16 | 224,388.68 |
| 7 (28250517272) | 18 | draft | 12 | 300,506.66 |
| 8 (28348412692) | 23 | draft | 10 | 169,501.24 |
| 8 (28348412692) | 24 | draft | 15 | 88,818.40 |

* Scheduled actions unchanged: **Amazon 33 inactive, Bosta 6 inactive,
  Shopify 6 inactive**. None activated.
* Archived instance 1 (My Company) untouched; `active = f`.
* Accounting cut-off unchanged at 2026-11-01 on both instances.
* Shopify and Bosta module versions unchanged.
* All new V9 settings defaulted to off/empty on both instances.
* No reimbursement rows and no review rows were created — nothing re-imported.
* No entry posted, no payout created, no reconciliation run, no stock
  adjusted, no opening balance applied, no live Amazon API called, no
  credential printed.

---

## 12. Implementer handover

Configuration and business operations are **out of scope for development**
and were not performed. To realise the acceptance targets:

1. **Reclassify the removal fees.** Open each affected settlement →
   **Reclassify Lines**. Expect November 400206 = 798.36. Blocked where an
   accounting entry exists, so reset first (step 4) if needed.
2. **Upload the real Date Range report** for the affected period. Review
   anything that lands in **Amazon → Accounting → Transaction Date Review**;
   each resolution needs a reason and is audited. Journal generation stays
   blocked until the queue is clear.
3. **Verify the date split** for settlement 28348412692: `QIH0` and `DSEH`
   should move to December, a shift of 245.22.
4. **Reset and regenerate** the affected draft entries via **Reset Accounting
   Entry** (manager + accounting rights; draft only). Expect November
   122,995.55 and December 52,723.47, totalling 175,719.02.
5. **Optional features**, all off until deliberately enabled: analytic
   distribution (assign the Amazon Seller account on the Channel plan),
   customer COD VAT, Seller Rewards VAT, advertising overdue days, and the
   Recoverable Input VAT account.
6. **Confirm the payable accounts** (201002 vs 201102) with the accountant
   before configuring requirement 5.

### Caution — duplicate settlement across instances

Settlement **28348412692 exists twice**: report id 4 under archived instance
1 / company 1, and report id 8 under ionic instance 2. Any SQL analysis
**must filter by `instance_id`** or every figure doubles. This is the
expected production situation — both instances share one real Amazon seller
account — and the connector's upload isolation already accounts for it.

---

## 13. Known limitations and remaining risk

* Real-data acceptance is pending the authorised Date Range report (§9).
* Requirement 5's final accounting mapping awaits accountant-approved
  evidence; only the safe technical foundation is in place.
* Requirement 7 covers the financial side only; stock semantics are not
  inferred from financial rows.
* Reason-code interpretations are marked `unverified` and are informational.
* Quantities-only opening balance is supported under periodic valuation
  only, and refuses elsewhere by design.
* No Egyptian Tax Authority integration exists and none is claimed.

