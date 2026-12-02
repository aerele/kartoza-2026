# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`kartoza_2026` ("Kartoza 2026", module "Kartoza 2026") is Aerele's sales-commission app for the client Kartoza (company currency ZAR), built on ERPNext + HRMS + the `kartoza` payroll app. It was renamed from `sales_commission`; old checkouts named `sales_commission` may still sit next to it and are not used.

One repo, two long-lived branches with the **same logic**: `version-15` (Frappe/ERPNext v15) and `version-16` (v16). They are checked out separately:

- v15: `~/frappe-15/frappe-bench/apps/kartoza_2026` (branch `version-15`)
- v16: `~/frappe-16/frappe-16/apps/kartoza_2026` (branch `version-16`)

Every change is made on both. Files that legitimately differ: `setup/custom_fields.py` (v16 section names, e.g. Sales Invoice `commission_section`, v16 `sales_commission_section` header, `REMOVED_FIELDS`, and the `SALES_TEAM_ORDER` field_order property setter: ERPNext 16 moves a custom Section / Column Break past the standard fields after its anchor, which loses the Sales Team row form's Company Currency section), `tests/helpers.py`, `tests/payment_helpers.py`, `tests/payroll_helpers.py` (v16 uses `IntegrationTestCase`, pins Banker's Rounding), the two doctype test stubs and `pyproject.toml`. After porting, `diff -r` of the two trees should show only these.

`kartoza` is a required app (`hooks.py` `required_apps`): our Salary Slip class extends kartoza's, and the employee's pay currency comes from kartoza's Employee field `payroll_payable_account` (Link to Bank Account). kartoza_2026 must be installed **after** kartoza (Frappe keeps only the last app's `override_doctype_class`; `setup/install.py` warns on migrate).

## Commands

Run from the bench folder (`~/frappe-15/frappe-bench` or `~/frappe-16/frappe-16`). Redis must be running (`bench start`, or `redis-server config/redis_cache.conf --daemonize yes` and the same for `redis_queue.conf`).

```bash
bench --site frappe-site.local migrate                     # v15 working site
bench --site frappe-site.local run-tests --module kartoza_2026.tests.test_target_sales
bench --site frappe-site.local run-tests --module kartoza_2026.tests.test_ledger --test <test_name>
bench --site kt-test-v16.localhost run-tests --module kartoza_2026.tests.test_calculation   # v16
```

- `run-tests --app kartoza_2026` does not work (it fails loading HRMS test records); run each module in `kartoza_2026/tests/` separately.
- `run-tests` can exit 0 on failure: grep the output for `FAILED` / `ERROR`.
- Test sites: v15 `frappe-site.local` (also the manual-test site), `kt-test.localhost`; v16 `kt-test-v16.localhost`, `kartoza-2026-v16.localhost` (fresh install). Known v15 failure: `test_scenarios_payroll ... test_slip_over_the_year_end_pays_exactly_the_rows_dated_in_its_period` on `frappe-site.local` (the site has no fiscal year covering Jan–Feb 2026), not a code bug.
- Lint/format inside the app: `ruff format` and `ruff check` (line length 110, tabs; config in `pyproject.toml`), or `pre-commit run --all-files`.
- The dev web server's auto-reload has been seen not to pick up Python changes; restart `bench serve` before browser-testing server changes. Form JS from `doctype_js` is served inside the DocType meta: `bench --site <site> clear-cache` and a hard reload after editing it.

## Architecture

Commission is estimated on Sales Order / Sales Invoice lines and **posted to the Commission Ledger only when money is received** (Payment Entry, advances, reconciled Journal Entries). Salary Slips pay the ledger rows of their period. All wiring is in `hooks.py`; logic is in `utils/`.

**DocTypes** (`kartoza_2026/doctype/`): `Commission Settings` (single: classification factors, escalator multiplier, commission salary component, "Include Commission for Credit Note"), `Commission Classification Factor` (child), `Commission Ledger` (the posted rows). Custom fields on standard doctypes are created in code by `setup/custom_fields.py` (`create_commission_fields`, run on install and every migrate via `setup/install.py`), never by fixtures; property setters there hide ERPNext's own commission section/figures, show the Sales Team section and adjust Target Detail.

**Document side (SO/SI validate)** — `utils/validation.py` → `calculation.LineCalculator`:
- Each line gets a classification (New/Renewal, from the customer's earlier sales of the item group via `history.py`, or the user's choice; `classification_by_user` keeps a manual pick, also blank), % from the Item, factor from Commission Settings, and an amount; invoice lines made from an order copy the order line (`order_links.py`).
- The annual-target escalator (`target_estimate.TargetMultipliers`, `target_sales.document_split`): sales before this document plus this document, compared with the salesperson's annual target; the part above the target earns the escalator multiplier. The split is frozen as JSON on submit (`freeze_split`, field `commission_target_split`) and payments follow it.
- `sales_team.py` writes each salesperson's `incentives` and stamps employee-currency fields on the Sales Team row.
- `preview.py` (`get_line_commission`) runs the same calculation for the unsaved form; `public/js/commission.js` shows it live.

**Employee currency** (`utils/target_currency.py`): a salesperson's pay currency = Employee > Payroll Payable Bank Account > Account currency, else the company currency. Targets (`Target Detail.target_currency`) and sales are compared in that currency: each SO/SI Sales Team row stores `employee_currency`, `employee_exchange_rate` (1 employee unit in ZAR, document date, frozen at submit) and `employee_net_total`. Rates come from ERPNext's own `get_exchange_rate(employee currency, company currency, date, "for_selling")`, the same function the order uses for the customer's currency: Currency Exchange selling records on or before the date (stale-days rules), else the online provider of Currency Exchange Settings when enabled. `target_currency.latest_rate` remembers a miss for 10 minutes (cache key `kartoza_2026:rate_miss:...`, forgotten by the Currency Exchange hook) so the provider is not asked again, and removes what ERPNext queued in `frappe.local.message_log` (a refusal for non-system users, a failed provider). The form preview writes no Error Log (`without_error_logs`). SO/SI use the document date, ledger rows the payment date. Records from before this feature (rate 0) count only for ZAR salespeople.

**Ledger side (money received)** — compare-and-post: `sync.py` (entry points from `hooks.py`) builds `expected.ExpectedEntries` — what each ledger key (line + payment or credit note + salesperson, `entry.Expected`) should hold now, from `events.PaymentSlices` (payments read from the payment ledgers) and `walk.LineWalk` (one line's payments and credit notes in time order). `poster.LedgerPoster` compares that with the existing ledger rows and posts only the differences through `earned_poster.py`, `deduction_poster.py` (credit notes) and `ledger_writer.py` (reversals, cancels); `escalator.py` keeps the running year-to-date totals. Rows carry sales-currency, company-currency (`commission_amount`, what is paid) and employee-currency (`employee_commission_amount`, payment-date rate) amounts; reversals take back the group's share rather than converting again (`ledger_rows.follow_ratio`). `sync_document` runs inside a savepoint and **swallows exceptions into an Error Log** (with the document as reference), except `QueryDeadlockError` / `QueryTimeoutError`, which stop the payment so it is tried again; code on this path must never throw for expected situations (e.g. a missing rate posts rate 0 and logs; `EmployeeFill` and the Currency Exchange hook fill those rows later). `DocumentSync.run` order: build the expected entries, `RatePrefetch` (every rate, so no provider call runs under a lock), lock the salespeople in name order, post, `EmployeeFill`. `EmployeeFill` moves the employee year-to-date of every later row of the person and year when it fills one. The Currency Exchange hook queues one `fill_waiting_rows` job per pair (job id + deduplicate), which works page by page (100 documents, oldest posting first), commits per document and queues the next page.

**Payroll** — `overrides/salary_slip.CommissionSalarySlip` adds the sum of the period's ledger `commission_amount` (ZAR) as the Commission Settings salary component; `utils/payroll.py` links rows to draft slips on save and marks them paid on submit / releases them on cancel. `utils/dashboards.py` adds Commission Ledger to the Connections of SO, SI, Payment Entry, Journal Entry and Salary Slip.

## Conventions

- Tests: real documents, no mocks (the only fault injection is a real doc event hook in `test_ledger`, for the lock timeout), built with `tests/helpers.py` (own test company "Commission Test Company", ZAR, fiscal years from 1 March, dates from a fixed anchor), `payment_helpers.py`, `payroll_helpers.py`. Add tests to the existing test modules (`test_patches.py` is for the migrate patches). `fill_waiting_rows` commits only when the queued job passes `commit=True`: never commit in a test, the kt-test sites keep what is committed.
- `frappe.throw` messages say what is wrong and what to do, with a short Title Case `title`; one-line docstrings.
- Client-facing user guide lives outside the repo: `apps/KARTOZA_2026_USER_GUIDE.html` / `.pdf`.
