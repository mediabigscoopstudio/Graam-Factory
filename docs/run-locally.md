# Run Graam Factory locally

Branch: `phase2bc-stage-3-fulfilment` (stacked on Phase 1, Phase 2A, and Phase 2B/2C Stages 1 and 2).
On `phase2bc-stage-2-razorpay` every step works except step 6, because `seed_demo_data` arrives with Stage 3.
Python 3.14, PostgreSQL, Django 6.1.

## 1. Get the branch
```
cd /Volumes/Juggernut_Assist/Projects/Graamfactory/graam_factory
git fetch origin
git checkout phase2bc-stage-3-fulfilment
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
- 12 orders: pending payment, paid, accepted, packed, dispatched, delivered and cancelled, including one
  partial refund, one full refund, one open return request, and one multi-seller order.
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
3. You land on `/dashboard/`. Other pages: `/sellers/`, `/products/`, `/audit/`, `/ui/`.

Master login is email and password only. There is no Google sign-in on the master host. Five wrong attempts lock that email and IP for 15 minutes.
Orders, Payments and Refunds screens arrive with Stage 4 of the order and payment work.

## 10. Run the tests
```
python manage.py test
```

## Troubleshooting
- `Invalid HTTP_HOST header`: use `master.localhost:8000`, not `localhost:8000/master`, and check `DJANGO_ALLOWED_HOSTS` has `.localhost`.
- `No module named ...`: the virtual environment is not active. Run `source .venv/bin/activate`.
- Database errors: check the `DJANGO_DB_*` values and that Postgres is running.
