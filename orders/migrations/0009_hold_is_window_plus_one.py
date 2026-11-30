from datetime import datetime, timezone

from django.db import migrations


def add_row(apps, schema_editor):
    """A new FeeConfig row (history is append-only): the payout hold is the return window plus one day.

    The seller is paid the day after the customer can no longer open a return, so a return opened on the last
    day is never raced by the scheduled payout. Both values stay configurable through later rows.
    """
    FeeConfig = apps.get_model('orders', 'FeeConfig')
    latest = FeeConfig.objects.order_by('-effective_from').first()
    if latest is None:
        return
    FeeConfig.objects.create(
        effective_from=datetime(2026, 11, 30, 0, 0, 1, tzinfo=timezone.utc),
        commission_bps=latest.commission_bps,
        fee_mode=latest.fee_mode,
        payout_hold_days=latest.return_window_days + 1,
        accept_within_hours=latest.accept_within_hours,
        return_window_days=latest.return_window_days,
        refund_confirm_threshold_paise=latest.refund_confirm_threshold_paise,
        note='Payout hold set to the return window plus one day (Stage 4 carry-over). Change either with a new row.',
    )


def remove_row(apps, schema_editor):
    apps.get_model('orders', 'FeeConfig').objects.filter(note__startswith='Payout hold set to the return window plus one day').delete()


class Migration(migrations.Migration):

    dependencies = [('orders', '0008_return_window_snapshot')]

    operations = [migrations.RunPython(add_row, remove_row)]
