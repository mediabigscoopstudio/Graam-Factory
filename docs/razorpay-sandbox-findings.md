# Razorpay sandbox findings (Stage 0)

Date: 29 November 2026
Status: PARTIAL. No sandbox checks were run.

## Environment
- Python 3.14.7, Django 6.1.1 (project `.venv`).
- `razorpay` Python package: NOT installed.
- Test keys (`RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`): NOT present in `.env` or the shell.
- `payments` app before Stage 1: stub (no models, no views, no URLs).

## Sandbox checks (plan Stage 0, steps 2a to 2g)
Not run. No test keys were available, so no sandbox calls were made. Every item below is UNVERIFIED.

| Step | Check | Status |
|---|---|---|
| 2a | Create a linked account (`POST /v2/accounts`, `settlement_accounts`) | UNVERIFIED |
| 2b | Order with `transfers` for three linked accounts, each `on_hold: true`; maximum transfers per order | UNVERIFIED |
| 2c | Pay the order in test mode; transfers are held | UNVERIFIED |
| 2d | Release one transfer with `PATCH /v1/transfers/:id` `on_hold: false` | UNVERIFIED |
| 2e | Reverse part of a held transfer; reverse part of a released transfer | UNVERIFIED |
| 2f | Full refund with `reverse_all: 1`; partial refund after a manual reversal; `amount_reversed` values | UNVERIFIED |
| 2g | Webhook headers, including whether an event-id header exists | UNVERIFIED |

## Documentation check (public docs, not a sandbox run)
Source: Razorpay API reference for transfers on orders (`razorpay.com/docs/api/payments/route/create-transfers-orders`), and the Razorpay partner documentation.

- Transfers are set with a `transfers` array in `POST /v1/orders`. Each entry takes an account, an amount, optional notes, `on_hold`, and `on_hold_until`.
- The examples show `on_hold` combined with `on_hold_until` (a Unix timestamp). The plan assumes `on_hold: true` with no `on_hold_until` holds indefinitely. The docs I read do not confirm this. UNVERIFIED.
- Transfers cannot be created on an order with `partial_payment` enabled. The order must set it to 0.
- Transfers are INR only.
- Transfers are created automatically once the payment is captured and the order is paid.
- No maximum length for the `transfers` array was found. UNVERIFIED.

## Consequence for the build
- Stage 1 (models, pricing, ledger, stock) does not call Razorpay and is not affected.
- Stage 2 must not start until the sandbox checks 2a to 2g are run, or the owner accepts the documented behaviour as the basis.
- The hold-until behaviour (plan section 4, step 2) needs step 2c to confirm it. If transfers are not held indefinitely, `on_hold_until` must be set from the release rule.

## Update: Stage 2 (code written, sandbox still not run)
- Razorpay test keys are NOT yet in `.env`. The sandbox checks 2a to 2g are still pending.
- `payments/gateway.py` calls the REST API with `requests` (already pinned). The official SDK is not added.
- Public documentation (checked 29 Nov 2026):
  - Transfer entity documentation: when `on_hold_until` is not sent, the settlement stays on hold with no end date. The plan's assumption. Still to be confirmed in the sandbox (check 2c).
  - Documented: `partial_payment` must be 0 for transfers on an order; INR only.
- Items marked VERIFY in the code, all to be settled by the sandbox run:
  - Linked account payload shape (`POST /v2/accounts`) and the `settlements` field.
  - Idempotency header name (`X-Idempotency-Key`).
  - Maximum transfers per order (`MAX_TRANSFERS_PER_ORDER = 10` is a placeholder guard).
  - Reversal of a held transfer, and reverse_all on refunds (checks 2e, 2f).
  - Webhook headers (event id) and product.route.* payload shape (check 2g).
