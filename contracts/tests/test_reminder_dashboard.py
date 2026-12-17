import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from contracts.models import Clin, Company, Contract, Note, NoteActivity, Reminder
from contracts.services.reminders import CUSTOM, create_note_reminder
from users.models import UserCompanyMembership


class DashboardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name='Notes Co', slug='notes-co')
        cls.other = Company.objects.create(name='Other', slug='other-notes')
        cls.user, cls.peer, cls.outsider = [
            get_user_model().objects.create_user(username=name) for name in ['maya', 'jon', 'outsider']
        ]
        for user in (cls.user, cls.peer):
            UserCompanyMembership.objects.create(user=user, company=cls.company, is_default=True)
        cls.contract = Contract.objects.create(company=cls.company, contract_number='SC-4821')
        cls.clin = Clin.objects.create(contract=cls.contract, item_number='0002', item_type='P')
        cls.today = timezone.localdate()
        cls.reminder = create_note_reminder(user=cls.user, target=cls.clin, label='Call Arrow',
                                             reminder_date=cls.today - timedelta(days=1),
                                             preset_key=CUSTOM, company=cls.company)
        cls.url = reverse('contracts:reminders_popup')
        cls.activity = reverse('contracts:notes_popup', args=[cls.contract.pk])

    def setUp(self):
        self.client.force_login(self.user)
        session = self.client.session
        session['active_company_id'] = self.company.pk
        session.save()

    def action(self, action, **params):
        r = self.reminder
        data = dict(id=r.pk, action=action, original_date=r.reminder_date.isoformat(),
                    was_done='1' if r.reminder_completed else '0')
        return self.client.post(self.url, data | params)

    def test_personal_buckets_and_search(self):
        for owner, company, label, day in [
            (self.user, self.company, 'Today task', self.today),
            (self.user, self.company, 'Missing date', None),
            (self.user, self.other, 'Other company task', self.today),
            (self.peer, self.company, 'Other user task', self.today),
        ]:
            Reminder.objects.create(company=company, reminder_user=owner, reminder_title=label, reminder_date=day)
        response = self.client.get(self.url)
        self.assertEqual([r.reminder_title for r in response.context['rows']], ['Call Arrow', 'Today task'])
        self.assertContains(response, '1 day late')
        self.assertContains(response, 'Open CLIN')
        self.assertContains(self.client.get(self.url, {'view': 'undated'}), 'Missing date')
        self.assertContains(self.client.get(self.url, {'q': '4821', 'source': 'clin'}), 'Call Arrow')
        self.assertNotContains(self.client.get(self.url, {'view': 'today'}), 'Call Arrow')
        self.assertEqual(self.client.get(reverse('contracts:reminder_counts_api')).json()['total'], 2)

    def test_contract_number_links_to_contract(self):
        response = self.client.get(self.url)
        contract_url = reverse('contracts:contract_management', args=[self.contract.pk])
        link = f'<a href="{contract_url}" target="_blank" rel="noopener" data-open-main'
        # Once in the list row and once in the detail heading, each followed by the CLIN suffix.
        self.assertContains(response, link + f' title="Open contract SC-4821">SC-4821</a> · CLIN 0002')
        self.assertContains(response, link + '>SC-4821</a> · CLIN 0002')

    def test_lifecycle_and_timeline(self):
        for action, extra in [('extend', {'days': 3}), ('complete', {}), ('reopen', {}),
                              ('reassign', {'owner': self.peer.pk})]:
            self.assertEqual(self.action(action, **extra).status_code, 200)
            self.reminder.refresh_from_db()
        self.assertEqual(self.reminder.reminder_date, self.today + timedelta(days=3))
        self.assertEqual(self.reminder.reminder_user, self.peer)
        self.assertEqual(self.action('delete').status_code, 404)
        self.assertNotContains(self.client.get(self.url, {'view': 'all'}), 'Call Arrow')
        response = self.client.get(self.activity, {'tab': 'activity', 'actor': 'may', 'target': self.clin.pk})
        self.assertEqual(response.context['page'].paginator.count, 6)
        for label in ['Note added', 'Reminder created', 'Reminder extended', 'Reminder completed',
                      'Reminder reopened', 'Reminder reassigned']:
            self.assertIn(label, [row['action'] for row in response.context['rows']])
        self.assertContains(response, 'maya → jon')

    def test_history_scope_and_filters(self):
        finance = Note.objects.create(content_object=self.contract, created_by=self.peer,
                                      note='Invoice check', note_tag='finance')
        Note.objects.create(content_object=self.contract, created_by=self.peer, company=self.other, note='Wrong scope')
        Note.objects.create(content_object=self.contract, created_by=self.user, note='Contract note')
        result = self.client.get(self.activity, {'tab': 'activity'})
        self.assertContains(result, 'Invoice check')
        self.assertContains(result, 'Contract note')
        self.assertNotContains(result, 'Wrong scope')
        result = self.client.get(self.activity, {'tab': 'activity', 'target': 'finance', 'q': 'invoice',
                                                 'start': self.today, 'end': self.today})
        self.assertEqual([row['note'] for row in result.context['rows']], [finance])
        result = self.client.get(self.activity, {'tab': 'activity', 'kind': 'created'})
        self.assertEqual(len(result.context['rows']), 1)
        self.assertContains(result, 'Call Arrow')

    def test_invalid_assignment_and_stale_state(self):
        self.assertEqual(self.action('reassign', owner=self.outsider.pk).status_code, 400)
        self.assertEqual(self.action('extend', days=7).status_code, 200)
        self.assertEqual(self.action('complete').status_code, 409)
        self.assertFalse(NoteActivity.objects.filter(kind='completed').exists())

    def test_standalone_and_paging(self):
        self.assertEqual(self.client.post(self.url, dict(action='add', title='Personal', date=self.today)).status_code, 200)
        self.assertContains(self.client.get(self.url, {'source': 'standalone'}), 'Personal')
        Note.objects.bulk_create([Note(content_object=self.contract, company=self.company, note=f'Older {i}')
                                  for i in range(45)])
        result = self.client.get(self.activity, {'tab': 'activity', 'page': 2})
        self.assertEqual(len(result.context['rows']), 7)

    def test_existing_entry_points_use_same_history(self):
        for name in ['mark_reminder_complete', 'toggle_reminder']:
            response = self.client.post(reverse('contracts:' + name, args=[self.reminder.pk]),
                                        HTTP_X_REQUESTED_WITH='XMLHttpRequest')
            self.assertTrue(response.json()['success'])
        response = self.client.post(reverse('contracts:reminder_extend_api', args=[self.reminder.pk]),
                                    data=json.dumps({'days': 3}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(NoteActivity.objects.order_by('pk').values_list('kind', flat=True)),
                         ['created', 'completed', 'reopened', 'extended'])
        self.assertFalse(NoteActivity.objects.exclude(actor=self.user).exists())
        self.clin.supplier_due_date = self.today + timedelta(days=80)
        self.clin.save()
        response = self.client.post(reverse('contracts:toggle_clin_acknowledgment', args=[self.clin.pk]),
                                    data=json.dumps({'field': 'po_to_supplier_bool'}), content_type='application/json')
        self.assertTrue(response.json()['reminder_created'])
        self.assertEqual(NoteActivity.objects.filter(kind='created').count(), 2)

    def test_dashboard_edits_and_deletes_keep_source(self):
        self.assertEqual(self.action('edit', title='Updated', text='Check delivery',
                                     date=self.reminder.reminder_date.isoformat()).status_code, 200)
        self.assertEqual(self.action('delete').status_code, 200)
        self.assertTrue(Note.objects.filter(pk=self.reminder.note_id).exists())
        self.assertEqual(list(NoteActivity.objects.order_by('pk').values_list('kind', flat=True)),
                         ['created', 'changed', 'removed'])

    def test_cross_company_actions_and_history_are_rejected(self):
        target = Contract.objects.create(company=self.other, contract_number='OTHER-123')
        response = self.client.get(reverse('contracts:notes_popup', args=[target.pk]), {'tab': 'activity'})
        self.assertEqual(response.status_code, 404)
        foreign = Reminder.objects.create(company=self.other, reminder_user=self.user)
        self.assertEqual(self.action('complete', id=foreign.pk).status_code, 404)
