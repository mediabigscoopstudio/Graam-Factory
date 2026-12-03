from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from audit.services import log_action

from . import seller_states as states
from .models import ConsentRecord, SellerProfile


class InvalidTransition(ValidationError):
    """Raised when a seller approval move is not in the transition table."""


def transition_seller(profile, to_status, *, actor, note='', request=None):
    """Move a seller to `to_status`, enforcing the transition table and roles.

    Writes one AuditLog row in the same transaction as the change.
    """
    with transaction.atomic():
        profile = SellerProfile.objects.select_for_update().get(pk=profile.pk)
        from_status = profile.approval_status

        required = states.TRANSITIONS.get((from_status, to_status))
        if required is None:
            raise InvalidTransition(
                f'Cannot move seller from {from_status} to {to_status}.'
            )

        if required == states.STAFF:
            is_staff_reviewer = actor is not None and (
                actor.staff_role in states.STAFF_ROLES_FOR_SELLER_REVIEW
            )
            if not is_staff_reviewer:
                raise PermissionDenied('Only admins can make this seller transition.')
        else:
            if actor is None or actor.pk != profile.user_id:
                raise PermissionDenied('Only the seller can make this transition.')

        profile.approval_status = to_status
        if to_status == states.APPROVED:
            profile.approved_at = timezone.now()
            profile.approved_by = actor
        profile.save()

        log_action(
            actor=actor,
            action='SELLER_STATUS_CHANGED',
            target=profile,
            before={'approval_status': from_status},
            after={'approval_status': to_status},
            note=note,
            request=request,
        )
        _tell_seller(profile, to_status, note)
        return profile


SELLER_NOTICES = {
    states.NEEDS_INFO: 'We need a little more information from you',
    states.APPROVED: 'Your seller account is approved',
    states.REJECTED: 'Your seller application was not approved',
    states.SUSPENDED: 'Your seller account is suspended',
    states.UNDER_REVIEW: 'We received your application',
}


def _tell_seller(profile, to_status, note):
    """Bell notice and email when the team moves the seller (or the seller sends the application in)."""
    title = SELLER_NOTICES.get(to_status)
    if title:
        from .notices import notify
        notify(profile.user, title, note if to_status != states.UNDER_REVIEW else
               'The Graam Factory team will review it and email you when there is a decision.')


def record_consent(user, purpose, *, granted, policy_version, source, actor=None, request=None):
    """Append a consent decision. Changing consent always creates a new row."""
    with transaction.atomic():
        record = ConsentRecord.objects.create(
            user=user,
            purpose=purpose,
            granted=granted,
            policy_version=policy_version,
            source=source,
        )
        log_action(
            actor=actor or user,
            action='CONSENT_RECORDED',
            target=user,
            after={'purpose': purpose, 'granted': granted, 'policy_version': policy_version},
            request=request,
        )
        return record


def current_consent(user, purpose):
    """True if the latest decision for `purpose` is a grant. False if none exists."""
    latest = (
        ConsentRecord.objects.filter(user=user, purpose=purpose)
        .order_by('-granted_at', '-pk')
        .first()
    )
    return bool(latest and latest.granted)
