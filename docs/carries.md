# Carry ledger

This fork's `main` is upstream's `main` plus the ordered stack of feature
commits below, one per carry, each with a `carry/NN-name` branch at its tip.
Everything the fork adds is in one of them. Only the top of the stack is built
and tested: earlier branches mark where a feature ends and may not build alone,
because later carries lean on earlier ones and the fork's migrations are one chain.

## The stack

Base: upstream's `v0.29.0` tag at `2a9799b7` (synced 2026-12-30). Previous history: tag `pre-ledger-2026-11-02`.

| # | Branch | What it carries | Retire when |
|---|--------|-----------------|-------------|
| 1 | `carry/01-migrations` | Fork migrations `f001`+, the one-line links to upstream's chain (upstream's `102` follows `f023`, `f024` follows upstream's `170`, upstream's `171` follows `f024`), upstream's `172` leaving out the `recurring_transactions.payee_id` that `f012` already added, and upstream's `124` keeping the `amount_account` figures `f022` wrote | Never whole: applied migrations stay. A retired feature adds a migration that drops its tables |
| 2 | `carry/02-security` | Safe uploads, CSP, regex timeout, re-auth under 15 minutes, encrypted TOTP (on upstream's key fallbacks), Retry-After from the oldest attempt | Upstream ships each fix |
| 4 | `carry/04-backup` | Server-side database backups with retention, PostgreSQL 18 client in the backend image, compose defaults and CI on pgvector `pg18` | Upstream ships scheduled backups (the PostgreSQL 18 lines stay until upstream moves to 18) |
| 5 | `carry/05-akahu` | Akahu provider, pending rows, bank edits and removals | Upstream ships an Akahu provider |
| 6 | `carry/06-sync` | `PROVIDER_REFRESH_MINUTES`, rows the provider categorises or names later | Upstream makes the refresh interval configurable |
| 7 | `carry/07-rules-nz` | New Zealand rule pack (`app/data/rule_packs/nz.json`, upstream's pack format), Insurance and Loan repayments defaults (found by upstream's `source_key`; `f024` copies `default_key` into it) | Upstream takes the pack |
| 8 | `carry/08-payees` | Merchant logos and icons on payees; the payee summary leaves out ignored rows and keeps to the chosen dates | Upstream ships payee logos, and its payee summary does both |
| 9 | `carry/09-loans` | Akahu `loan_details`, loan card, revolving limits, equity chart and switch | Upstream models weekly repayments, revolving loans and connected loan details |
| 10 | `carry/10-transfers` | From-to pill with thumbnails, one row per pair | Upstream draws transfers as one row with both accounts |
| 11 | `carry/11-accounts-order` | Drag accounts into your own order | Upstream ships account ordering |
| 12 | `carry/12-goals` | Periodic targets, contribution history, ongoing goals | Upstream ships periodic goals |
| 13 | `carry/13-reports` | 5Y and 10Y ranges, money map timeline, per-tab defaults, investment and loan exclusions, Money Map measured again when data arrives | Upstream covers each |
| 14 | `carry/14-recurring` | Recurring transfers; on upstream's expected payee, its logo in the list, the payee passed on to a linked charge that has none, and a new payee made from the form; varying bills linked on payee; cross-currency matches without a payee left to the rules that read the wording | Upstream ships recurring transfers |
| 15 | `carry/15-budgets` | Budget end months, budget groups and caps, built onto upstream's budgets page (end month chip and forecast switch per row, groups section below) | Upstream ships capped groups |
| 16 | `carry/16-forecast` | Forecast page, scenarios, loan projection. Shares `/api/forecast` with upstream's backend-only forecast (`/recurring`, `/cashflow`) | Upstream's budget forecast grows to cover cash, loans and scenarios |
| 17 | `carry/17-insights` | Monthly insights briefing | Upstream ships an equivalent |
| 18 | `carry/18-ui` | Legend toggles on line, bar and area charts, recurring end options, navigation, small interface changes | Upstream covers each |
| 19 | `carry/19-locales` | Fork strings in every locale. Czech, Hungarian and both Chinese locales hold English text | With each feature's retirement |
| 20 | `carry/20-contract` | API contract baseline for fork routes | Regenerated on each sync |

The owner approves every retirement, with any functional loss spelled out first.

## Syncing with upstream

1. `git fetch upstream` and read `git log main..upstream/main`. Look for anything that overlaps the table above and put each retirement candidate to the owner.
2. Rebase the stack: `git switch -c sync/<date> main && git rebase --update-refs upstream/main`. `--update-refs` moves every `carry/*` branch with it. Turn on `rerere` so repeat conflicts resolve themselves.
3. Check whether upstream added migrations. The chain must stay one line (`backend/scripts/check_migration_chain.py`): upstream's first new migration moves onto the last fork migration applied, and later fork migrations go after upstream's newest.
4. In the contract baseline, take upstream's and regenerate: `UPDATE_API_CONTRACT=1 uv run pytest tests/api_contract -n 0`.
5. Test the top of the stack, including PostgreSQL. Rehearse any data migration on a copy of the database first.
6. Back up the database, force-push `main` and every `carry/*` branch with `--force-with-lease`, then deploy.

## Retiring a carry

Drop or shrink its commit during the rebase. Add a fork migration for any tables or columns it owned. Then remove its row here and add it below.

## Retired

| When | Carry | Replaced by | What was lost |
|------|-------|-------------|---------------|
| 2026-11 | Recorded loan payments, recurring loan payment schedules | Upstream's mortgage payment split | Recording a payment as transfer plus interest on a manual loan; schedules with a fixed interest share |
| 2026-11 | Loan type, secured asset link, dashboard loan row | Upstream's loan accounts | A loan can only be secured on a property or vehicle; "line of credit" and "vehicle" subtypes became "other" and "auto" |
| 2026-11 | Negative stored balance on connected loans | Upstream's positive amount owed | Nothing shown changes |
| 2026-11 | Recurring exact-amount fix | Upstream #1213 | Nothing |
| 2026-11 | `SYNC_STALE_MINUTES` | Upstream's `BANK_SYNC_MIN_INTERVAL_HOURS` | Nothing |
| 2026-11 | Legend toggle on the dashboard's comparison month | Upstream's month comparison | That one legend entry no longer hides its line |
| 2026-11 | Default account on a new recurring item | Upstream requires a choice | One more click |
| 2026-12 | `carry/03-money`: account-currency amounts, unstamped rows, opening rows | Upstream's `amount_account` (#124) and its balance rule | Rows the fork stamped keep their figures; new rows follow upstream's rule |
| 2026-12 | Hidden error details on bank connections | Upstream's `_unexpected` | Nothing |
| 2026-12 | Full history for a newly shared Akahu account | Upstream's per-feed link checkpoints | Nothing expected |
| 2026-12 | Default categories found by `default_key` | Upstream's `source_key` with `f024` | Nothing |
| 2026-12 | Wallet ordering | Upstream's wallet reorder (#1938, #1944) | Nothing |
| 2026-12 | Faster net worth series | Upstream's dated rate book and batched balances | Nothing; the loan and investment rules were moved onto upstream's code |
| 2026-12 | Per-tab report range save | Upstream's per-tab save | Nothing |
| 2026-12 | Pie chart slice toggles in chat charts, composition donut toggles | Upstream's ranked breakdown bars (#2403) | Parts of a breakdown can no longer be hidden |
| 2026-12 | The recurring item's own payee field, its workspace check and its clearing when a payee is deleted or merged | Upstream's expected payee (`172`) | The payee picker moved from under the description to the matching options, as "Expected payee"; a bill with a payee now links only charges from that payee, so a linked charge no longer takes the bill's payee (owner's choice, 2026-12-30) |
| 2026-12 | axios and react-router version pins | Upstream's newer versions | Nothing |
