import importlib
from uuid import uuid4

from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from accounts import seller_states as states
from accounts.models import SellerProfile, StaffProfile
from accounts.redirects import get_post_login_redirect
from accounts.services import InvalidTransition, transition_seller
from audit.models import AuditLog

from .helpers import make_seller, make_staff, make_user

MIGRATION = importlib.import_module('accounts.migrations.0002_sellerprofile_approval_and_consent')


class DataMigrationTests(TestCase):
    def _forward(self, onboarding_state):
        profile = make_seller(f'{onboarding_state.lower()}@example.com')
        SellerProfile.objects.filter(pk=profile.pk).update(onboarding_state=onboarding_state)
        MIGRATION.migrate_onboarding_to_approval(apps, None)
        profile.refresh_from_db()
        return profile.approval_status

    def test_not_started_maps_to_draft(self):
        self.assertEqual(self._forward(SellerProfile.NOT_STARTED), states.DRAFT)

    def test_in_progress_maps_to_draft(self):
        self.assertEqual(self._forward(SellerProfile.IN_PROGRESS), states.DRAFT)

    def test_completed_maps_to_approved(self):
        self.assertEqual(self._forward(SellerProfile.COMPLETED), states.APPROVED)

    def test_blocked_maps_to_suspended(self):
        self.assertEqual(self._forward(SellerProfile.BLOCKED), states.SUSPENDED)

    def test_reverse_maps_approved_back_to_completed(self):
        profile = make_seller('reverse@example.com', status=states.APPROVED)
        MIGRATION.migrate_approval_to_onboarding(apps, None)
        profile.refresh_from_db()
        self.assertEqual(profile.onboarding_state, SellerProfile.COMPLETED)

    def test_reverse_maps_rejected_to_blocked(self):
        profile = make_seller('reject-rev@example.com', status=states.REJECTED)
        MIGRATION.migrate_approval_to_onboarding(apps, None)
        profile.refresh_from_db()
        self.assertEqual(profile.onboarding_state, SellerProfile.BLOCKED)


class RedirectByApprovalStatusTests(TestCase):
    def test_approved_seller_goes_to_dashboard(self):
        profile = make_seller('ok@example.com', status=states.APPROVED)
        self.assertIn('/dashboard/', get_post_login_redirect(profile.user, 'seller'))

    def test_every_other_status_goes_to_onboarding(self):
        for status in [
            states.DRAFT,
            states.DOCS_SUBMITTED,
            states.UNDER_REVIEW,
            states.NEEDS_INFO,
            states.REJECTED,
            states.SUSPENDED,
        ]:
            with self.subTest(status=status):
                profile = make_seller(f'{status.lower()}@example.com', status=status)
                self.assertIn('/onboarding/', get_post_login_redirect(profile.user, 'seller'))


class SellerTransitionTests(TestCase):
    def _seller_in(self, status):
        return make_seller(f'{status.lower()}-{uuid4().hex[:10]}@example.com', status=status)

    def test_every_allowed_transition_succeeds_for_its_driver(self):
        staff = make_staff('admin-t@example.com', StaffProfile.ADMIN)
        for (from_status, to_status), driver in states.TRANSITIONS.items():
            with self.subTest(transition=f'{from_status}->{to_status}'):
                profile = self._seller_in(from_status)
                actor = profile.user if driver == states.SELLER else staff
                updated = transition_seller(profile, to_status, actor=actor)
                self.assertEqual(updated.approval_status, to_status)

    def test_every_other_pair_is_refused(self):
        all_statuses = [s for s, _ in states.APPROVAL_STATUS_CHOICES]
        staff = make_staff('admin-x@example.com', StaffProfile.ADMIN)
        for from_status in all_statuses:
            for to_status in all_statuses:
                if (from_status, to_status) in states.TRANSITIONS:
                    continue
                with self.subTest(transition=f'{from_status}->{to_status}'):
                    profile = self._seller_in(from_status)
                    with self.assertRaises(InvalidTransition):
                        transition_seller(profile, to_status, actor=staff)

    def test_invalid_transition_is_a_validation_error(self):
        self.assertTrue(issubclass(InvalidTransition, ValidationError))

    def test_seller_cannot_drive_a_staff_only_transition(self):
        profile = self._seller_in(states.UNDER_REVIEW)
        with self.assertRaises(PermissionDenied):
            transition_seller(profile, states.APPROVED, actor=profile.user)

    def test_support_agent_cannot_approve(self):
        profile = self._seller_in(states.UNDER_REVIEW)
        agent = make_staff('agent-t@example.com', StaffProfile.SUPPORT_AGENT)
        with self.assertRaises(PermissionDenied):
            transition_seller(profile, states.APPROVED, actor=agent)

    def test_admin_can_approve_and_it_is_recorded(self):
        profile = self._seller_in(states.UNDER_REVIEW)
        admin = make_staff('admin-a@example.com', StaffProfile.ADMIN)
        approved = transition_seller(profile, states.APPROVED, actor=admin)
        self.assertIsNotNone(approved.approved_at)
        self.assertEqual(approved.approved_by, admin)

    def test_another_seller_cannot_drive_a_seller_transition(self):
        profile = self._seller_in(states.DRAFT)
        other = make_user('stranger@example.com')
        with self.assertRaises(PermissionDenied):
            transition_seller(profile, states.DOCS_SUBMITTED, actor=other)

    def test_each_transition_writes_one_audit_row(self):
        profile = self._seller_in(states.DRAFT)
        before_count = AuditLog.objects.count()
        transition_seller(profile, states.DOCS_SUBMITTED, actor=profile.user, note='submitted')
        self.assertEqual(AuditLog.objects.count(), before_count + 1)
        row = AuditLog.objects.latest('created_at')
        self.assertEqual(row.before, {'approval_status': states.DRAFT})
        self.assertEqual(row.after, {'approval_status': states.DOCS_SUBMITTED})
        self.assertEqual(row.note, 'submitted')

    def test_refused_transition_writes_no_audit_row(self):
        profile = self._seller_in(states.DRAFT)
        before_count = AuditLog.objects.count()
        with self.assertRaises(InvalidTransition):
            transition_seller(profile, states.APPROVED, actor=profile.user)
        self.assertEqual(AuditLog.objects.count(), before_count)


class VerifiedPhoneUniquenessTests(TestCase):
    def test_two_verified_profiles_cannot_share_a_phone(self):
        from django.utils import timezone

        make_seller('p1@example.com', phone='+919876543210', phone_verified_at=timezone.now())
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                make_seller('p2@example.com', phone='+919876543210', phone_verified_at=timezone.now())

    def test_unverified_profiles_may_share_a_phone(self):
        make_seller('u1@example.com', phone='+919876543210')
        make_seller('u2@example.com', phone='+919876543210')
        self.assertEqual(SellerProfile.objects.filter(phone='+919876543210').count(), 2)
