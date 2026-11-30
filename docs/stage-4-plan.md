# Stage 4 plan: master commerce screens

`claude/phase2bc-orders-payments-plan.md` was not in the repository or on this machine, so this plan is
written from the Stage 4 instruction. If the original plan differs, tell me where.

## Carry-overs (done first, commit 40b9ba5)
a. `resume_stuck_cancels`: cancels claimed more than 15 minutes ago (or with no timestamp) are finished.
b. `release_transfer` asks `payout_blockers` twice: in the check step and again right before the Razorpay call.
c. New FeeConfig row: payout hold = return window + 1 day.
d. `complete_refund` returns a `RefundOutcome` (`completed` or `pending`).
e. The return window is copied onto the seller order at delivery and `open_return_request` uses that copy.

## Screens (read-only; actions only where a service exists)
| Screen | Reads | Actions (service called) |
|---|---|---|
| Orders list and detail | orders, seller orders, transfers, payments, refunds, returns, audit log | none |
| Payments list and detail | payments, webhook events that mention the payment | none |
| Refunds list and detail | refunds and lines | approve (`approve_refund`, retype above threshold), resume (`resume_refund`) |
| Returns queue and detail | returns, check notes | check, approve all or part, reject, complete refund (`complete_refund`) |
| Needs attention | six queries | resume cancel, resume refund, retry webhook, release overdue payout |
| Ledger | postings, invariant per order | none |
| Webhooks list and detail | webhook events | retry a failed event (`retry_event`, local only) |

## Rules
- Every view is `master_required` (which calls `is_master_user` and needs the password-login session).
- A money action is a POST from a dialog that states the amount, writes an audit row (even when refused),
  and flashes the result. `MASTER_*` audit actions record who asked, the amount, and ok / pending / refused.
- No new Razorpay calls: the new screens call only services that already existed. Webhook retry is local.
- Razorpay's status: `rzp_status` on refunds and transfers; for payments and orders, what the latest webhook said.
  Where we never heard, the screen says "not reported".
