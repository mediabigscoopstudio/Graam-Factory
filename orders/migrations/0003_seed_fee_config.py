from datetime import datetime, timezone

from django.db import migrations


def seed(apps, schema_editor):
    FeeConfig = apps.get_model('orders', 'FeeConfig')
    if FeeConfig.objects.exists():
        return
    FeeConfig.objects.create(
        effective_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
        commission_bps=500,
        fee_mode='SELLER_COMMISSION',
        payout_hold_days=2,
        accept_within_hours=48,
        refund_confirm_threshold_paise=500000,
        note='Seeded from the plan defaults (DECIDE items 1 to 3). Confirm with the owner before live.',
    )


def unseed(apps, schema_editor):
    FeeConfig = apps.get_model('orders', 'FeeConfig')
    FeeConfig.objects.filter(note__startswith='Seeded from the plan defaults').delete()


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0002_line_shares_client_token_fee_config'),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]
