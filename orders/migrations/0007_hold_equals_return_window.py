from datetime import datetime, timezone

from django.db import migrations


def add_row(apps, schema_editor):
    """A new FeeConfig row (history is append-only): the payout hold equals the return window.

    The seller is paid once the customer can no longer open a return. Both values stay configurable: a later row
    can change either one on its own.
    """
    FeeConfig = apps.get_model('orders', 'FeeConfig')
    latest = FeeConfig.objects.order_by('-effective_from').first()
    if latest is None:
        return
    FeeConfig.objects.create(
        effective_from=datetime(2026, 11, 30, tzinfo=timezone.utc),
        commission_bps=latest.commission_bps,
        fee_mode=latest.fee_mode,
        payout_hold_days=latest.return_window_days,
        accept_within_hours=latest.accept_within_hours,
        return_window_days=latest.return_window_days,
        refund_confirm_threshold_paise=latest.refund_confirm_threshold_paise,
        note='Payout hold set equal to the return window (Stage 3 review). Change either with a new row.',
    )


def remove_row(apps, schema_editor):
    FeeConfig = apps.get_model('orders', 'FeeConfig')
    FeeConfig.objects.filter(note__startswith='Payout hold set equal to the return window').delete()


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0006_stage3_review'),
    ]

    operations = [
        migrations.RunPython(add_row, remove_row),
    ]
