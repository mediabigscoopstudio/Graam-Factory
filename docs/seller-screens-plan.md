# Seller screens

Branch `phase2bc-seller-screens`, from `phase2bc-master-catalogue`.

## Part 1: fixes
1. `_assert_publishable` also refuses a hidden category, so publish and activate both stop.
2. Regulated products (above LOW risk, or with claims) need licence or label details to submit and to approve.
3. `moderate_product` is gone. The Django admin is read-only for categories, and no product review field can be changed there.

## Part 2: what exists and what is new
| Need | Already there | Added |
|---|---|---|
| Documents and submit | `upload_document`, `submit_documents`, master review | Resubmit from NEEDS_INFO, reopen after REJECTED, a profile check (`require_profile`), a document checklist |
| Profile | business name, entity type, phone | maker story, state and pincode (migration), `update_profile` which also keeps the pick-up address |
| Categories | master approves a seller category | `apply_for_category`, `submit_category_for_review` |
| Products | create, update, variants, images, submit, publish | Drafts allowed before approval (publishing still needs it), image checks (type, 5 MB, 8 photos), `remove_product_image`, first photo is the main one |
| Stock | `Stock` model, order reservation | `set_variant_stock`, `save_variant_with_stock` |
| Screens | stub pages | seller base, dashboard, onboarding, products list, create and detail |

Rules live in `seller/services.py` and `catalogue/services.py`. Views only read the form, call a service, and show the result.
Every product, image and application is looked up with the signed-in seller as part of the query, so another seller's data is a 404.
