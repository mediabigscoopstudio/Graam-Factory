# Razorpay sandbox findings (Stage 5 prep, 2026-11-30)

Script: `scripts/sandbox_checks.py` (throwaway, outside the app; refuses any key that is not `rzp_test_`; the
Authorization header is never recorded). Keys are in `.env` only. Everything below is a real request and response
from the TEST account. No secrets appear in them.

## Result in one line
**Route is not enabled on this test account, so checks 1 to 6 could not run.** Every Route endpoint is refused.
Nothing in our gateway code has been changed.

## Check 8 first: is Route enabled? No.
| Call | Result |
|---|---|
| `GET /v1/orders?count=1` (plain auth check) | 200. The keys are valid. |
| `POST /v2/accounts` (create linked account) | **403** `{"error":{"code":"BAD_REQUEST_ERROR","description":"Access is forbidden"}}` |
| `POST /v2/accounts`, body exactly as the composite docs show | **403**, the same error. So the body is not the cause. |
| `GET /v2/accounts/acc_doesnotexist0` | 404 `{"message": "no Route matched with those values"}` |
| `POST /v1/orders` with `transfers[].account` = a well-formed but unknown id | **400** `"This transfer is not supported"` (a malformed id gives `"The account must be 18 characters."`, so field validation runs before the Route check) |
| `GET /v1/transfers` and `POST /v1/transfers` | 400 `"The requested URL was not found on the server."` The transfers resource does not exist for this account. |
| `POST /v1/payments/create/json` (server-to-server payment) | 400 the same "URL not found": direct payment creation is also off. |
| `POST /v1/orders` without transfers | 200. A plain order works. |

My reading (not stated by Razorpay): Route has not been activated for this account. The Razorpay pages I fetched
do not say how Route is enabled; the documented prerequisites are only "create an account" and "generate API keys".
The 403 on `/v2/accounts` and the "not supported" on transfers are consistent with a missing product, and the
Razorpay Dashboard or Razorpay support is where to ask. I could not confirm which.

## Checks 1 to 6: blocked
| # | Check | Status |
|---|---|---|
| 1 | Linked account, composite `POST /v2/accounts` | Blocked by the 403. Documented shape below. |
| 2 | Order with held transfers, pay, confirm held | Blocked: the order with a transfer is refused. Paying also needs a browser Checkout session; server-side payment creation is off. |
| 3 | Fetch the order's transfers, ids and notes round-trip | Blocked (needs 2). |
| 4 | Release, full and partial reversal | Blocked (needs 2). |
| 5 | Refund by notes, partial and full | Blocked (needs a captured payment). |
| 6 | Maximum transfers per order (2, 3, 5, 10) | Blocked (needs several activated linked accounts). Razorpay's pages state **no** maximum. |
| 7 | Webhook event-id header and signature on a real delivery | Not run: no public URL, no events. |

## What Razorpay's documentation says (read from the pages, NOT verified against the sandbox)
Composite account page (`/docs/api/payments/route/create-linked-account-composite`):
- If `settlement_accounts` is present, `POST /v2/accounts` runs in composite mode: account, Route product and
  settlement are created together, and if any part fails nothing is saved.
- Required at the top level: `type` ("route"), `tnc_accepted` (boolean), `reference_id` (unique, 1 to 512 chars),
  `legal_business_name` (4 to 200 chars), `business_type`, `settlement_accounts` (exactly one entry).
- `email` is only required if Dashboard access is needed. `phone` is top level (`+91...`). `legal_info.pan` is
  needed for registered business types and optional for `individual`.
- Settlement entry: `method` is `bank_account` or `upi`. Bank: `bank_account.account_number` (5 to 20 chars),
  `beneficiary_name`, `code_type` ("ifsc"), `code`, `currency` ("INR"), `is_default` (true).
  **UPI settlement accounts can be created only with live keys; bank accounts work in test and live.**
- Test-mode values from the page's bank example: PAN `BCEDP5678Q`, account `1234567890123456`, IFSC `HDFC0000317`,
  phone `+919812345678`, beneficiary `Priya Sharma`. The page does not label them as test values and does not say
  that test mode reaches `activated`. Its sample responses show `product_config.activation_status: "activated"`.
- Statuses: account `status` is `created` at creation (transfers can start from `created`); the bank penny-drop
  is asynchronous (`verification_status: pending`, 10 to 15 minutes), and a failed one comes back as a 422.
- Errors: 409 for a duplicate `reference_id` or PAN, 422 for a name mismatch or failed bank check.

Transfers pages:
- `on_hold: true` with `on_hold_until` omitted: "If no value is passed, the settlement is put on hold indefinitely."
  This matches what our code assumes. `on_hold_until` must be between 946684800 and 4765046400 when sent.
- Release: `PATCH /v1/transfers/{id}` with `on_hold` (boolean, required); `false` "Releases the settlement". The
  page shows no release example and does not say whether `on_hold_until` must be omitted.
- Orders: "transfers via orders can only be done using APIs"; the transfer amount cannot exceed the order amount;
  INR only; `partial_payment` must be 0.
- Webhooks: the Route pages list `transfer.processed`, `transfer.failed`, `settlement.processed`. They do not name
  the signature or event-id headers. Our code reads `X-Razorpay-Signature` and `X-Razorpay-Event-Id`. That is from
  Razorpay's general webhook documentation and is **unverified here**.

## Table: assumption in our code, what Razorpay did, change needed
| Assumption in our code | What Razorpay did | Change needed |
|---|---|---|
| `create_linked_account` posts `type`, `profile`, `legal_info`, `brand`, `settlement_accounts` (flat bank dict) | 403 before any validation, so unverified. The docs' shape differs: `tnc_accepted` and `reference_id` are required, `settlement_accounts[]` entries are `{method, bank_account:{account_number, beneficiary_name, code_type, code, currency, is_default}}`, and `phone` has `+91` | Rewrite the body to the documented shape once Route is enabled, then test. We send no `tnc_accepted` or `reference_id` today. |
| Linked account reaches ACTIVATED in test mode | Unknown (no account could be created). Docs show `created` at creation and `activated` only in samples; bank verification is asynchronous | Check `fetch_linked_account` after 15 minutes; add a status refresh (planned in Step 2). |
| Order with `transfers[]`, `on_hold: true`, no `on_hold_until`, is accepted | 400 "This transfer is not supported" for an unknown account; indefinite hold is documented | None expected, confirm with a real activated account. |
| Fetch transfers with `GET /v1/orders/:id?expand[]=transfers` | Not testable. `GET /v1/transfers` does not exist for this account | Unverified. |
| Release with `PATCH /v1/transfers/:id {on_hold:false}` | Documented as the release; not testable | Unverified. |
| Per-transfer reversals, partial allowed | Not testable | Unverified. |
| Refund lookup by `notes` on `GET /v1/payments/:id/refunds` | Not testable | Unverified. |
| `RAZORPAY_MAX_TRANSFERS_PER_ORDER` is unset (single-seller payments only) | No limit is documented; not testable | **Leave unset.** Do not guess a number. |
| Webhook headers `X-Razorpay-Signature`, `X-Razorpay-Event-Id` | Not testable | Unverified. |

## What is needed to unblock
1. Route enabled on this test account (Dashboard or Razorpay support). Then re-run `scripts/sandbox_checks.py`
   (checks 1 to 6 still need to be written against a working account).
2. A public URL (a tunnel) pointing at `/webhooks/razorpay/` on the `payments` host, with the webhook secret set,
   for check 7. Paying the test order needs a browser Checkout session.

## Raw log of every call made
**connect** — `GET /v1/orders` params `{'count': 1}` → **200**

Response:
```json
{
  "entity": "collection",
  "count": 0,
  "items": []
}
```

**route_enabled** — `POST /v2/accounts` → **403**

Request body:
```json
{
  "email": "sandbox.cd284805@example.org",
  "phone": "9000090000",
  "type": "route",
  "reference_id": "gf-sbx-cd284805",
  "legal_business_name": "Sandbox Seller cd284805",
  "business_type": "proprietorship",
  "contact_name": "Sandbox Owner",
  "profile": {
    "category": "food",
    "subcategory": "food_and_beverage",
    "addresses": {
      "registered": {
        "street1": "507 Koramangala 1st Block",
        "street2": "MG Road",
        "city": "Bengaluru",
        "state": "KARNATAKA",
        "postal_code": "560034",
        "country": "IN"
      }
    }
  },
  "legal_info": {
    "pan": "AAACL1234C"
  }
}
```

Response:
```json
{
  "error": {
    "description": "Access is forbidden",
    "code": "BAD_REQUEST_ERROR"
  }
}
```

**composite** — `POST /v2/accounts` → **403**

Request body:
```json
{
  "email": "sandbox.1a078521@example.org",
  "phone": "9000090000",
  "type": "route",
  "reference_id": "gf-sbx-1a078521",
  "legal_business_name": "Sandbox Seller 1a078521",
  "business_type": "proprietorship",
  "contact_name": "Sandbox Owner",
  "profile": {
    "category": "food",
    "subcategory": "food_and_beverage",
    "addresses": {
      "registered": {
        "street1": "507 Koramangala 1st Block",
        "street2": "MG Road",
        "city": "Bengaluru",
        "state": "KARNATAKA",
        "postal_code": "560034",
        "country": "IN"
      }
    }
  },
  "legal_info": {
    "pan": "AAACL1234C"
  },
  "settlement_accounts": [
    {
      "beneficiary_name": "Sandbox Owner",
      "account_number": "1234567890",
      "ifsc_code": "HDFC0000001"
    }
  ]
}
```

Response:
```json
{
  "error": {
    "code": "BAD_REQUEST_ERROR",
    "description": "Access is forbidden"
  }
}
```

**fetch_unknown_account** — `GET /v2/accounts/acc_doesnotexist0` → **404**

Response:
```json
{
  "message": "no Route matched with those values"
}
```

**list_transfers** — `GET /v1/transfers` params `{'count': 1}` → **400**

Response:
```json
{
  "error": {
    "code": "BAD_REQUEST_ERROR",
    "description": "The requested URL was not found on the server.",
    "source": "internal",
    "step": "NA",
    "reason": "NA",
    "metadata": {}
  }
}
```

**order_with_fake_transfer** — `POST /v1/orders` → **400**

Request body:
```json
{
  "amount": 10000,
  "currency": "INR",
  "receipt": "gf-sbx-7690508a",
  "transfers": [
    {
      "account": "acc_doesnotexist0",
      "amount": 10000,
      "currency": "INR",
      "on_hold": true
    }
  ]
}
```

Response:
```json
{
  "error": {
    "code": "BAD_REQUEST_ERROR",
    "description": "The account must be 18 characters.",
    "metadata": {},
    "reason": "input_validation_failed",
    "source": "business",
    "step": "payment_initiation"
  }
}
```

**plain_order** — `POST /v1/orders` → **200**

Request body:
```json
{
  "amount": 10000,
  "currency": "INR",
  "receipt": "gf-sbx-1036fdc8"
}
```

Response:
```json
{
  "amount": 10000,
  "amount_due": 10000,
  "amount_paid": 0,
  "attempts": 0,
  "created_at": 1796031100,
  "currency": "INR",
  "entity": "order",
  "id": "order_U6L1vCQ8WIVkJ1",
  "notes": [],
  "offer_id": null,
  "receipt": "gf-sbx-1036fdc8",
  "status": "created"
}
```

**s2s_payment** — `POST /v1/payments/create/json` → **400**

Request body:
```json
{
  "amount": 10000,
  "currency": "INR",
  "email": "a@example.org",
  "contact": "9000090000",
  "method": "upi",
  "vpa": "success@razorpay",
  "order_id": "order_x"
}
```

Response:
```json
{
  "error": {
    "code": "BAD_REQUEST_ERROR",
    "description": "The requested URL was not found on the server.",
    "source": "internal",
    "step": "NA",
    "reason": "NA",
    "metadata": {
      "order_id": "order_x"
    }
  }
}
```

**order_with_wellformed_fake_account** — `POST /v1/orders` → **400**

Request body:
```json
{
  "amount": 10000,
  "currency": "INR",
  "receipt": "gf-sbx-19692e06",
  "transfers": [
    {
      "account": "acc_AAAAAAAAAAAAAA",
      "amount": 10000,
      "currency": "INR",
      "on_hold": true
    }
  ]
}
```

Response:
```json
{
  "error": {
    "code": "BAD_REQUEST_ERROR",
    "description": "This transfer is not supported",
    "metadata": {},
    "reason": "input_validation_failed",
    "source": "business",
    "step": "payment_initiation"
  }
}
```

**direct_transfer** — `POST /v1/transfers` → **400**

Request body:
```json
{
  "account": "acc_AAAAAAAAAAAAAA",
  "amount": 100,
  "currency": "INR"
}
```

Response:
```json
{
  "error": {
    "code": "BAD_REQUEST_ERROR",
    "description": "The requested URL was not found on the server.",
    "source": "internal",
    "step": "NA",
    "reason": "NA",
    "metadata": {}
  }
}
```

**payment_links_probe** — `GET /v1/payments` params `{'count': 1}` → **200**

Response:
```json
{
  "entity": "collection",
  "count": 0,
  "items": []
}
```

**settlements_probe** — `GET /v1/settlements` params `{'count': 1}` → **200**

Response:
```json
{
  "entity": "collection",
  "count": 0,
  "items": [],
  "has_more": false
}
```

**composite_documented** — `POST /v2/accounts` → **403**

Request body:
```json
{
  "type": "route",
  "tnc_accepted": true,
  "reference_id": "gf-sbx-fd8a9487",
  "legal_business_name": "Priya Sharma",
  "business_type": "individual",
  "email": "priya.fd8a9487@example.com",
  "phone": "+919812345678",
  "legal_info": {
    "pan": "BCEDP5678Q"
  },
  "settlement_accounts": [
    {
      "method": "bank_account",
      "bank_account": {
        "account_number": "1234567890123456",
        "beneficiary_name": "Priya Sharma",
        "code_type": "ifsc",
        "code": "HDFC0000317",
        "currency": "INR",
        "is_default": true
      }
    }
  ]
}
```

Response:
```json
{
  "error": {
    "code": "BAD_REQUEST_ERROR",
    "description": "Access is forbidden"
  }
}
```
