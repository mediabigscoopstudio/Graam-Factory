# Master catalogue work: categories and product qualification

Branch `phase2bc-master-catalogue`, from `phase2bc-onboarding-storefront`. Master only (`master_required`). No
Razorpay, seller screens, storefront or notifications.

## What already exists, and what is added
| Item | Already there | Added |
|---|---|---|
| Category model | `Category` (name, unique slug, parent, risk tier, `is_active`, `sort_order`), max two levels (`validate_category_depth`), no self-parent | Services in `catalogue/services.py` for create, rename, move, reorder, hide or show, delete. Cycle check, live-product block, slug rules. Hidden categories cannot take new products. |
| Category screens | None (only Django admin) | `/categories/`: tree with product counts and every action |
| Product states | `PRODUCT_TRANSITIONS`: SUBMITTED to APPROVED, NEEDS_CHANGES or REJECTED by staff; only the seller publishes (APPROVED to LIVE); staff activate PAUSED to LIVE | Nothing changes. Sent back and rejected products already have no path to LIVE; a test now proves it. |
| Moderation | `moderate_product` (approve with no checks, reason for the other two) and a master view with three buttons | `review_product`: checklist, reason code, reviewer and an audit row. The master view calls only this. The old `/products/<pk>/moderate/` URL is removed. The Django admin "approve" bulk action is removed because it bypassed the checklist. |
| Queue | Products list puts SUBMITTED first | `/qualify/` "To qualify": oldest submission first (from the audit log), filter by seller and category, sidebar badge |
| Review page | Product detail (read-only content, decision buttons) | `/products/<pk>/review/` with the checklist and the three outcomes |
| Change category while reviewing | None | `change_product_category` (SUBMITTED only, audit row) |
| Fields | `moderated_by`, `moderated_at`, `rejection_reason` | `review_checklist` (JSON), `rejection_code`, `regulatory_details` (text) |

## Rules (all in `catalogue/services.py`)
- Active means LIVE. A category cannot be hidden or deleted while it, or a sub-category, has LIVE products.
- Delete is also refused if the category has any product, a sub-category, or a seller approved for it.
- Slug: unique, derived from the name, and frozen once the category or a sub-category has any product.
- Approve needs every required checklist item ticked and the seller's documents actually in order. Licence or label
  details are required for categories above LOW risk.
- Send back needs a reason. Reject needs a reason code and a note.
