from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.urls import reverse

from contracts.models import Clin, Company, Contract, Note, Reminder
from users.models import UserCompanyMembership


class NotesPopupTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name='Notes Co', slug='notes-co', is_active=True)
        cls.user = get_user_model().objects.create_user(username='maya')
        UserCompanyMembership.objects.create(user=cls.user, company=cls.company, is_default=True)
        cls.contract = Contract.objects.create(company=cls.company, contract_number='SC-4821')
        cls.clin = Clin.objects.create(contract=cls.contract, item_number='0002', item_type='P')
        cls.contract_ct = ContentType.objects.get_for_model(Contract)
        cls.clin_ct = ContentType.objects.get_for_model(Clin)

    def setUp(self):
        self.client.force_login(self.user)
        session = self.client.session
        session['active_company_id'] = self.company.pk
        session.save()
        self.payload = dict(note='Supplier called', assigned_to=self.user.pk, create_reminder='on',
                            reminder_date='2026-12-18', reminder_title='Confirm ship date',
                            reminder_text='Supplier called', reminder_user=self.user.pk)

    def post(self, name, args, **data):
        return self.client.post(reverse('contracts:' + name, args=args), data,
                                HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def add(self, **overrides):
        return self.post('add_note', [self.contract_ct.pk, self.contract.pk], **(self.payload | overrides))

    def test_finance_and_clin_are_separate(self):
        page = self.client.get(reverse('contracts:notes_popup', args=[self.contract.pk]) + '?tab=finance')
        self.assertContains(page, 'notes-workspace')
        self.assertContains(page, 'notes_popup.js')
        self.assertContains(page, 'id="noteModalForm"', count=1)
        self.assertTrue(self.add(note_tag='finance').json()['success'])
        self.assertTrue(self.post('add_note', [self.clin_ct.pk, self.clin.pk],
                                  note='Line item only').json()['success'])
        for name, args, expected, excluded in [
            ('contract', ['contract'], None, ['Supplier called', 'Line item only']),
            ('finance', [], 'Supplier called', ['Line item only']),
            ('clin', ['clin', self.clin.pk], 'Line item only', ['Supplier called']),
        ]:
            url = reverse('contracts:notes_popup_tab_' + name, args=[self.contract.pk, *args])
            html = self.client.get(url).json()['notes_html']
            if expected:
                self.assertIn(expected, html)
            for value in excluded:
                self.assertNotIn(value, html)

    def test_invalid_or_failed_reminder_leaves_no_partial_note(self):
        for invalid in [{'reminder_date': 'bad'}, {'reminder_title': 'x' * 51}, {'reminder_user': 'bad'}]:
            self.assertEqual(self.add(**invalid).status_code, 400)
        with patch.object(Reminder.objects, 'create', side_effect=ValueError('failed write')):
            with self.assertRaises(ValueError):
                self.add()
        self.assertFalse(Note.objects.filter(object_id=self.contract.pk, content_type=self.contract_ct).exists())

    def test_update_completion_and_stale_link(self):
        self.add()
        reminder = Reminder.objects.get(company=self.company)
        data = dict(self.payload, note='Revised', reminder_action='update',
                    reminder_id=reminder.pk, reminder_completed='on')
        self.assertTrue(self.post('note_update', [reminder.note_id], **data).json()['success'])
        reminder.refresh_from_db()
        self.assertEqual(reminder.reminder_completed_user, self.user)
        self.assertIsNotNone(reminder.reminder_completed_date)
        for override, status in [({'reminder_date': ''}, 400), ({'reminder_id': reminder.pk + 1}, 409)]:
            response = self.post('note_update', [reminder.note_id], **(data | override | {'note': 'Lost'}))
            self.assertEqual(response.status_code, status)
            reminder.note.refresh_from_db()
            self.assertEqual(reminder.note.note, 'Revised')
        self.assertTrue(self.post('note_update', [reminder.note_id],
                                  **(data | {'reminder_action': 'delete'})).json()['success'])
        self.assertFalse(Reminder.objects.filter(pk=reminder.pk).exists())

    def test_ambiguous_reminders_do_not_get_overwritten(self):
        self.add()
        original = Reminder.objects.get(company=self.company)
        Reminder.objects.create(company=self.company, note=original.note, reminder_user=self.user)
        response = self.post('note_update', [original.note_id], note='Changed', reminder_action='delete')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(original.note.note_reminders.count(), 2)
        original.note.refresh_from_db()
        self.assertEqual(original.note.note, 'Supplier called')

    def test_other_company_popup_is_hidden(self):
        other = Company.objects.create(name='Other', slug='notes-other', is_active=True)
        contract = Contract.objects.create(company=other, contract_number='SC-5000')
        for name, args in [('notes_popup', []), ('notes_popup_tab_contract', ['contract']),
                           ('notes_popup_tab_finance', []), ('notes_popup_tab_clin', ['clin', self.clin.pk])]:
            url = reverse('contracts:' + name, args=[contract.pk, *args])
            self.assertEqual(self.client.get(url).status_code, 404)
