# Run Graam Factory locally

Branch: `phase2bc-seller-screens` (stacked on `phase2bc-master-catalogue`, which is stacked on Stage 4).
Step 5 runs more migrations than before (`orders` 0008 and 0009, `catalogue` 0003, `accounts` 0003), so run `migrate` again after switching branch.
Python 3.14, PostgreSQL, Django 6.1.

## 1. Get the branch
```
cd /Volumes/Juggernut_Assist/Projects/Graamfactory/graam_factory
git fetch origin
git checkout phase2bc-seller-screens
```

## 2. Install
```
python3 -m venv .venv            # skip if .venv already exists
source .venv/bin/activate
python -m pip install -r requirements.txt
```
Always run commands with this virtual environment active (or call `./.venv/bin/python`).

## 3. Configure `.env`
Copy `.env.example` to `.env` if you do not have one, then check these values for local use:
```
DJANGO_DEBUG=True
DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1,.localhost
DJANGO_PARENT_HOST=localhost:8000
DJANGO_CSRF_TRUSTED_ORIGINS=http://www.localhost:8000,http://seller.localhost:8000,http://master.localhost:8000,http://support.localhost:8000,http://localhost:8000
DJANGO_DB_NAME=graam_factory_db
DJANGO_DB_USER=<your postgres user>
DJANGO_DB_PASSWORD=<your postgres password>
DJANGO_DB_HOST=localhost
DJANGO_DB_PORT=5432
```
Razorpay keys are not needed to run the site. Without them the payment screens work, and the demo data uses a fake gateway.

## 4. Create the database (first time only)
```
createdb -U <your postgres user> graam_factory_db
```

## 5. Migrate, create the master user, seed the catalogue
```
python manage.py migrate
python manage.py create_super_admin --email you@example.com      # asks for a password twice
python manage.py seed_catalogue
```
`create_super_admin` makes a superuser with the SUPER_ADMIN role. Only this kind of user can open the master dashboard. To change its password later:
```
python manage.py changepassword you@example.com
```

## 6. Optional: demo data (DEBUG only)
```
python manage.py seed_demo_data            # creates labelled DEMO sellers, products and orders
python manage.py seed_demo_data --reset    # removes only the demo rows
```
It refuses to run unless `DJANGO_DEBUG=True`. Run twice, the second run changes nothing.
What it creates, all labelled DEMO and all through the real services with a fake gateway (no Razorpay calls):
- 6 sellers: draft, under review, needs information, approved, rejected, suspended, with documents.
- Products in every status (draft, submitted, needs changes, approved, rejected, live, paused, archived).
- 21 orders: pending payment, paid, accepted, packed, dispatched, delivered and cancelled, including a partial
  refund, a full refund and a multi-seller order.
- Returns in every state: requested, being checked, approved (waiting for its refund), rejected, refunded.
- Refunds: processed, one waiting for approval, one stuck PROCESSING.
- Things that need attention: a cancellation that never finished, a payout that is overdue, a payout that failed,
  a failed webhook and a webhook that needs review.
Demo logins have no password, so they cannot be used to sign in. Look at the demo data from the master
dashboard (Sellers, Products, Audit log).
`--reset` removes the demo rows. The audit log is append-only, so the audit entries of the demo actions stay.

## 7. Start the server
```
python manage.py runserver 8000
```
The port must be 8000, because `DJANGO_PARENT_HOST` includes it.

## 8. Open the sites
| Site | URL |
|---|---|
| Front site | http://www.localhost:8000 (also http://localhost:8000) |
| Master dashboard | http://master.localhost:8000/login/ |
| Seller dashboard | http://seller.localhost:8000/login/ |
| Support | http://support.localhost:8000/login/ |

Modern browsers send `*.localhost` to 127.0.0.1. If yours does not, add this line to `/etc/hosts`:
```
127.0.0.1  www.localhost master.localhost seller.localhost support.localhost
```

## 9. Log in to the master dashboard
1. Open http://master.localhost:8000/login/
2. Enter the email and password from `create_super_admin`.
3. You land on `/dashboard/`. Other pages: `/sellers/`, `/products/`, `/audit/`, `/ui/`, and the Commerce
   section described below.

Master login is email and password only. There is no Google sign-in on the master host. Five wrong attempts lock that email and IP for 15 minutes.

### Seller sign-up, email links and password reset (seller host)
The flow follows the approved chart: sign up with Google or with a name, email and password; log in with Google or email;
forgot password. Try it at `http://seller.localhost:8000/login/`:
1. **Create a New Account** opens `/signup/`. After the form you see "Check your email". The same reply is shown for every address.
2. **The email is printed in the terminal running `runserver`** (no mail server needed while developing). Copy the link from there.
   The confirmation link works for 24 hours. Opening it confirms the address, creates the seller profile as a draft, and lets the seller log in.
3. **Forgot password?** opens `/login/forgot/`. The reply is word for word the same whether or not the address has an account.
   The emailed link works once and for one hour. The new password is typed twice. Saving it signs every other session out, emails a
   confirmation and leaves a notice under the bell (top right of the seller dashboard, `/notifications/`).
4. To send real mail, set these in `.env` (never in `.env.example`): `DJANGO_EMAIL_HOST`, `DJANGO_EMAIL_PORT`, `DJANGO_EMAIL_HOST_USER`,
   `DJANGO_EMAIL_HOST_PASSWORD`, `DJANGO_EMAIL_USE_TLS`, `DJANGO_DEFAULT_FROM_EMAIL`. Links use `http` while `DJANGO_DEBUG=True` and `https`
   otherwise (override with `DJANGO_URL_SCHEME`).

### Google sign-in: `redirect_uri_mismatch`
Google only accepts the exact redirect address you registered. The app sends the value of `GOOGLE_OAUTH_REDIRECT_URI`
(`http://localhost:8000/accounts/google/callback/` locally). In Google Cloud Console, open the OAuth client, and under
**Authorised redirect URIs** add that exact line (http, port 8000, trailing slash), and the production one:
`https://www.<yourdomain>/accounts/google/callback/`. It can take a few minutes to apply. The "Continue with Google" buttons now start on the
same host as that address, so the login state survives the round trip.

### Seller screens (seller host)
Base URL `http://seller.localhost:8000`. The login page at `/login/` follows the approved desktop and mobile mockups: email and password
(five wrong tries lock that email for 15 minutes), Continue with Google, and Create a New Account (which starts Google sign-up).
Its illustration is cut from the mockups into `static/images/seller-login/`; replace those files with the original artwork when you have it
(`scripts/cut_login_art.py` shows how they were made). Sign in with Google (an account that signs in becomes a seller with a draft profile), or
look at the demo sellers without Google:
```
python manage.py seed_demo_data
python manage.py demo_seller_session approved     # draft | review | needsinfo | approved | rejected | suspended
```
That prints a cookie value (DEBUG only, demo sellers only). In the browser's developer tools for
`seller.localhost:8000`, add a cookie named `sessionid` with that value, then open `/dashboard/`.

| Screen | URL | What to check |
|---|---|---|
| Get approved | `/onboarding/` | 1 profile (name, type, phone, story, state, pincode, pick-up address), 2 categories to apply for (from the visible tree) and send for review, 3 documents with upload and the team's note on a rejected one, 4 submit with the declaration. The status box shows the master's reason when sent back or rejected, and "Start again" after a rejection. |
| Products | `/products/` | Status, and the team's note on sent-back and rejected products. |
| Add or open a product | `/products/new/`, `/products/<id>/` | Details, claims, licence and label details, variants with SKU, price, MRP and stock, up to 8 photos (JPEG, PNG or WebP, 5 MB) with one main photo, Submit for review, and Publish when approved. The decision box shows the reason, the reason code and which checks passed. |

A seller who is not approved can fill everything in, but Publish stays disabled and the service refuses it.
Editing an approved or live product sends it back for review. Every seller sees only their own data: another
seller's product or application is a 404.

### Catalogue screens, all master-only
Run `python manage.py seed_demo_data` first. Base URL `http://master.localhost:8000`.

| Screen | URL | What to check |
|---|---|---|
| To qualify | `/qualify/` | Submitted products, oldest first; filter by seller or product name and by category; the sidebar shows how many are waiting. |
| Review | open any product from the queue | Photos, variants and prices, story, licence details, the seller's documents, and the checklist. Approve needs every required tick (licence or label details only for categories above low risk, or products with claims). Send back needs a reason; Reject needs a reason code and a note. "Wrong category?" moves it to another category the seller is approved for. Approving does not publish: the seller publishes, and activation stays separate. |
| Categories | `/categories/` | Tree with active / all product counts. New, rename, move (two levels at most, no cycles), reorder with the arrows, hide or show, delete. Hiding or deleting a category with active products is refused with the count. The slug cannot change once products exist. |

The demo data has three products waiting, one sent back, one rejected and one approved, each with its stored checklist.
Every change writes an audit row (`CATEGORY_*`, `PRODUCT_REVIEWED`, `PRODUCT_CATEGORY_CHANGED`) that you can see under Audit log.

### The Commerce screens (Stage 4), all master-only
Run `python manage.py seed_demo_data` first so every state has something to look at. Base URL
`http://master.localhost:8000`.

| Screen | URL | What to check |
|---|---|---|
| Needs attention | `/attention/` | Six lists: stuck cancel (Resume cancel), processing refund (Resume), payment needing review, failed webhook (Retry), failed payout, overdue payout (Release). The sidebar badge counts them. |
| Orders | `/orders/` and an order | Our status and "Razorpay: ..." side by side, the per-seller split with each payout, the audit timeline, links to the payment, refunds, returns and ledger. |
| Payments | `/payments/` and a payment | Webhook events received for that payment. |
| Refunds | `/refunds/` and a refund | Pending approval and processing are first and pink. Approve or resume opens a dialog that states the amount. |
| Returns | `/returns/` and a return | Check note, approve all or part, reject, complete refund. A refund that is still processing says so and stays approved. |
| Ledger | `/ledger/` and an order | The invariant for every order, failing orders first and in red. |
| Webhooks | `/webhooks/` | Status counts, filter, Retry on failed events. |

To see the retype-amount check, lower the threshold with a new `FeeConfig` row (rows are append-only) or approve
a refund of ₹500 or more: the dialog then asks you to type the amount again.
The demo uses a fake gateway for seeding only. Buttons on these screens call the real gateway
(`RAZORPAY_*` in `.env`), so with test keys a refund or payout you press is a real sandbox call. Without keys,
the button reports "Razorpay is not available" and changes nothing.

## 10. Run the tests
```
python manage.py test
```

## Troubleshooting
- `Invalid HTTP_HOST header`: use `master.localhost:8000`, not `localhost:8000/master`, and check `DJANGO_ALLOWED_HOSTS` has `.localhost`.
- `No module named ...`: the virtual environment is not active. Run `source .venv/bin/activate`.
- Database errors: check the `DJANGO_DB_*` values and that Postgres is running.
