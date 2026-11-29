from django.apps import apps


def seller_can_receive_payouts(seller):
    """True only if the seller has a Razorpay linked account that is ACTIVATED."""
    SellerPayoutAccount = apps.get_model('payments', 'SellerPayoutAccount')
    return SellerPayoutAccount.objects.filter(
        seller=seller, activation_status=SellerPayoutAccount.ACTIVATED,
    ).exists()
