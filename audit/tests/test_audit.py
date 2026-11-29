from django.test import RequestFactory, TestCase

from accounts.models import User
from audit.models import AppendOnlyError, AuditLog
from audit.services import log_action, mask_pan_values


class AppendOnlyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='audit-user@example.com')
        self.row = log_action(actor=self.user, action='TEST', target=self.user)

    def test_updating_an_existing_row_raises(self):
        self.row.note = 'changed'
        with self.assertRaises(AppendOnlyError):
            self.row.save()

    def test_deleting_a_row_raises(self):
        with self.assertRaises(AppendOnlyError):
            self.row.delete()

    def test_queryset_update_raises(self):
        with self.assertRaises(AppendOnlyError):
            AuditLog.objects.filter(pk=self.row.pk).update(note='changed')

    def test_queryset_delete_raises(self):
        with self.assertRaises(AppendOnlyError):
            AuditLog.objects.filter(pk=self.row.pk).delete()

    def test_queryset_bulk_update_raises(self):
        with self.assertRaises(AppendOnlyError):
            AuditLog.objects.bulk_update([self.row], ['note'])

    def test_row_is_still_present_after_refused_changes(self):
        with self.assertRaises(AppendOnlyError):
            AuditLog.objects.filter(pk=self.row.pk).delete()
        self.assertTrue(AuditLog.objects.filter(pk=self.row.pk).exists())


class LogActionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='logger@example.com')

    def test_derives_target_fields_from_instance(self):
        row = log_action(actor=self.user, action='DOC_UPLOADED', target=self.user)
        self.assertEqual(row.target_app_label, 'accounts')
        self.assertEqual(row.target_model, 'user')
        self.assertEqual(row.target_id, str(self.user.pk))
        self.assertEqual(row.actor, self.user)

    def test_ip_is_stored_as_hash_not_raw(self):
        request = RequestFactory().get('/', REMOTE_ADDR='203.0.113.7')
        row = log_action(actor=self.user, action='LOGIN', target=self.user, request=request)
        self.assertNotIn('203.0.113.7', row.ip_hash)
        self.assertEqual(len(row.ip_hash), 64)

    def test_no_request_means_no_ip_hash(self):
        row = log_action(actor=self.user, action='SYSTEM', target=self.user)
        self.assertEqual(row.ip_hash, '')

    def test_system_action_allows_null_actor(self):
        row = log_action(actor=None, action='EXPIRED', target=self.user)
        self.assertIsNone(row.actor)

    def test_pan_values_are_masked_in_before_and_after(self):
        row = log_action(
            actor=self.user,
            action='EDIT',
            target=self.user,
            before={'pan': 'ABCDE1234F'},
            after={'nested': {'pan': 'ZZZZZ9999Z'}, 'note': 'ok'},
        )
        self.assertEqual(row.before, {'pan': '******234F'})
        self.assertEqual(row.after, {'nested': {'pan': '******999Z'}, 'note': 'ok'})


class MaskPanTests(TestCase):
    def test_masks_pan_shaped_strings_to_last_four(self):
        self.assertEqual(mask_pan_values('ABCDE1234F'), '******234F')

    def test_leaves_other_strings_alone(self):
        self.assertEqual(mask_pan_values('hello'), 'hello')

    def test_masks_inside_lists(self):
        self.assertEqual(mask_pan_values(['ABCDE1234F', 'x']), ['******234F', 'x'])
