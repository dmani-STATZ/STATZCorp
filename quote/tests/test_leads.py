"""Supplier leads: drawer, writes through services/leads.py, Leads page, hide / restore, supplier create prefill."""
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from dibbs.models import ApprovedSource, DibbsAward, Solicitation, SolicitationLine
from quote.models import (
    QuoteCageExclusion,
    QuoteFlisCage,
    QuoteFlisLoad,
    QuoteLeadActivity,
    QuoteLeadContact,
    QuoteSupplierLead,
)
from quote.services import leads as lead_service
from suppliers.models import Contact, Supplier
from users.models import AppPermission, AppRegistry

XHR = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
NSN = '5340011234567'


def quote_user(username='rep', **extra):
    user = User.objects.create_user(username, password='pw', **extra)
    AppPermission.objects.create(user=user, app_name=AppRegistry.objects.get(app_name='quote'), has_access=True)
    return user


def lead_data(**overrides):
    data = {
        'company_name': 'Acme Machine', 'status': 'NEW', 'phone': '', 'general_email': '', 'website': '',
        'city': '', 'state': '', 'zip': '', 'country': '', 'notes': '', 'next_follow_up': '',
        'ctx_nsn': NSN, 'ctx_sol': 'SPE1-TEST',
    }
    data.update(overrides)
    return data


@override_settings(REQUIRE_LOGIN=True)
class LeadFlowTests(TestCase):
    def setUp(self):
        self.user = quote_user()
        self.client = Client()
        self.client.force_login(self.user)
        load = QuoteFlisLoad.objects.create(status='CURRENT', run_by='ops', part_file='p', cage_file='c', finished_at=timezone.now())
        QuoteFlisCage.objects.create(load=load, cage='ABC12', company='ABC MACHINE', city='DAYTON', state='OH', zip='45402', country='UNITED STATES')

    def _counts(self):
        return (Supplier.objects.count(), Contact.objects.count(), Solicitation.objects.count(),
                SolicitationLine.objects.count(), ApprovedSource.objects.count(), DibbsAward.objects.count())

    def test_drawer_draft_writes_nothing_and_is_prefilled(self):
        response = self.client.get(reverse('quote:lead_drawer', args=['abc12']), {'nsn': NSN, 'sol': 'SPE1-X'}, **XHR)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="ABC MACHINE"')
        self.assertContains(response, 'value="DAYTON"')
        self.assertContains(response, 'Start lead')
        self.assertContains(response, 'Add to directory')
        self.assertContains(response, 'Add before you send an RFQ or log a quote. Both need a directory supplier.')
        self.assertNotContains(response, '<script')
        self.assertFalse(QuoteSupplierLead.objects.exists())

    def test_direct_drawer_visit_redirects_to_leads(self):
        response = self.client.get(reverse('quote:lead_drawer', args=['ABC12']))
        self.assertRedirects(response, reverse('quote:leads') + '?open=ABC12', fetch_redirect_response=False)
        page = self.client.get(reverse('quote:leads') + '?open=ABC12')
        self.assertContains(page, 'data-open-url="/quote/leads/ABC12/drawer/"')

    def test_start_contact_call_status_flow(self):
        before = self._counts()
        r = self.client.post(reverse('quote:lead_save', args=['ABC12']), lead_data(), **XHR)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()['ok'])
        lead = QuoteSupplierLead.objects.get(cage='ABC12')
        self.assertEqual(lead.created_by, self.user)
        self.assertIsNotNone(lead.last_activity_at)
        self.assertFalse(lead.activities.exists())  # a new lead left at "Not contacted" logs no status
        self.assertIn('value="SPE1-TEST"', r.json()['html'])  # SOL context survives the swap

        r = self.client.post(reverse('quote:lead_contact_save', args=['ABC12']), {
            'name': 'Sam Seller', 'phone': '555-0100', 'is_sales': 'on', 'ctx_nsn': NSN,
        }, **XHR)
        self.assertEqual(r.status_code, 200, r.content)
        contact = lead.contacts.get()
        self.assertTrue(contact.is_sales)

        stamp = QuoteSupplierLead.objects.get(pk=lead.pk).last_activity_at
        r = self.client.post(reverse('quote:lead_activity_add', args=['ABC12']), {
            'kind': 'CALL', 'summary': 'Called, they quote by email.', 'contact_id': contact.pk,
            'nsn': '5340-01-123-4567', 'sol_number': 'spe1-test',
        }, **XHR)
        self.assertEqual(r.status_code, 200, r.content)
        call = lead.activities.get(kind='CALL')
        self.assertEqual((call.nsn, call.sol_number, call.contact_id, call.created_by), (NSN, 'SPE1-TEST', contact.pk, self.user))
        self.assertGreaterEqual(QuoteSupplierLead.objects.get(pk=lead.pk).last_activity_at, stamp)

        r = self.client.post(reverse('quote:lead_save', args=['ABC12']), lead_data(status='CONTACTED'), **XHR)
        self.assertEqual(r.status_code, 200)
        r = self.client.post(reverse('quote:lead_save', args=['ABC12']), lead_data(status='WILL_QUOTE'), **XHR)
        statuses = list(lead.activities.filter(kind='STATUS').order_by('pk').values_list('summary', flat=True))
        self.assertEqual(statuses, ['Status: Not contacted → Contacted', 'Status: Contacted → Will quote'])
        self.assertIn('Status: Contacted → Will quote', r.json()['html'])

        page = self.client.get(reverse('quote:leads'))
        self.assertContains(page, 'ABC12')
        self.assertContains(page, 'Will quote')
        self.assertEqual(self._counts(), before)  # never writes Supplier, Contact or dibbs

    def test_new_lead_with_a_status_logs_it(self):
        self.client.post(reverse('quote:lead_save', args=['ABC12']), lead_data(status='WONT_QUOTE'), **XHR)
        self.assertEqual(
            QuoteLeadActivity.objects.get().summary, "Status: Not contacted → Won't quote",
        )

    def test_directory_cage_without_lead_is_409_and_creates_nothing(self):
        Supplier.objects.create(name='Already Here', cage_code='ABC12')
        r = self.client.post(reverse('quote:lead_save', args=['ABC12']), lead_data(), **XHR)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()['error'], 'Already in the directory')
        self.assertFalse(QuoteSupplierLead.objects.exists())
        drawer = self.client.get(reverse('quote:lead_drawer', args=['ABC12']), **XHR)
        self.assertContains(drawer, 'In the directory')
        self.assertNotContains(drawer, 'data-lead-form="lead"')
        self.assertNotContains(drawer, 'Add to directory')

    def test_promotion_is_derived_and_lead_stays_editable(self):
        lead = QuoteSupplierLead.objects.create(cage='ABC12', company_name='Acme')
        lead.contacts.create(name='Pat', email='pat@acme.example', is_sales=True)
        modified = QuoteSupplierLead.objects.get(pk=lead.pk).modified_on
        Supplier.objects.create(name='Acme', cage_code='ABC12')  # rep used the supplier create page
        page = self.client.get(reverse('quote:leads'))
        self.assertContains(page, 'In directory')
        drawer = self.client.get(reverse('quote:lead_drawer', args=['ABC12']), **XHR)
        self.assertContains(drawer, 'Carry these over on the supplier page; mark RFQ recipients Sales')
        self.assertContains(drawer, 'pat@acme.example')
        self.assertContains(drawer, 'data-lead-form="lead"')
        self.assertNotContains(drawer, 'Add to directory')
        self.assertEqual(QuoteSupplierLead.objects.get(pk=lead.pk).modified_on, modified)
        r = self.client.post(reverse('quote:lead_save', args=['ABC12']), lead_data(status='CONTACTED'), **XHR)
        self.assertEqual(r.status_code, 200)

    def test_validation_errors(self):
        url = reverse('quote:lead_save', args=['ABC12'])
        for overrides, field in (
            ({'company_name': '  '}, 'company_name'),
            ({'website': 'javascript:alert(1)'}, 'website'),
            ({'website': 'ftp://acme.example'}, 'website'),
            ({'general_email': 'not-an-email'}, 'general_email'),
            ({'status': 'PROMOTED'}, 'status'),
            ({'phone': 'x' * 51}, 'phone'),
        ):
            r = self.client.post(url, lead_data(**overrides), **XHR)
            self.assertEqual(r.status_code, 400, overrides)
            self.assertIn(field, r.json()['errors'], overrides)
        self.assertFalse(QuoteSupplierLead.objects.exists())
        r = self.client.post(url, lead_data(website='acme.example'), **XHR)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(QuoteSupplierLead.objects.get().website, 'https://acme.example')
        self.assertEqual(self.client.post(reverse('quote:lead_save', args=['AB-12']), lead_data(), **XHR).status_code, 404)

    def test_contact_and_activity_rules(self):
        lead = QuoteSupplierLead.objects.create(cage='ABC12', company_name='Acme')
        other = QuoteSupplierLead.objects.create(cage='XYZ98', company_name='Other')
        foreign_contact = other.contacts.create(name='Not yours', phone='1')
        url = reverse('quote:lead_contact_save', args=['ABC12'])
        r = self.client.post(url, {'name': 'No way to reach'}, **XHR)
        self.assertEqual(r.status_code, 400)
        self.assertIn('phone', r.json()['errors'])
        r = self.client.post(url, {'name': 'Bad', 'email': 'nope'}, **XHR)
        self.assertEqual(r.status_code, 400)
        r = self.client.post(url, {'name': 'X', 'phone': '1', 'contact_id': foreign_contact.pk}, **XHR)
        self.assertEqual(r.status_code, 404)
        # Contacts need a saved lead.
        self.assertEqual(self.client.post(reverse('quote:lead_contact_save', args=['NEW01']), {'name': 'A', 'phone': '1'}, **XHR).status_code, 404)

        act = reverse('quote:lead_activity_add', args=['ABC12'])
        for data, field in (
            ({'kind': 'STATUS', 'summary': 'sneaky'}, 'kind'),
            ({'kind': 'CALL', 'summary': '   '}, 'summary'),
            ({'kind': 'CALL', 'summary': 'x' * 2001}, 'summary'),
            ({'kind': 'NOTE', 'summary': 'ok', 'nsn': '123'}, 'nsn'),
            ({'kind': 'NOTE', 'summary': 'ok', 'sol_number': 'S' * 31}, 'sol_number'),
        ):
            r = self.client.post(act, data, **XHR)
            self.assertEqual(r.status_code, 400, data)
            self.assertIn(field, r.json()['errors'], data)
        r = self.client.post(act, {'kind': 'NOTE', 'summary': 'x', 'contact_id': foreign_contact.pk}, **XHR)
        self.assertEqual(r.status_code, 404)
        self.assertFalse(QuoteLeadActivity.objects.exists())

        mine = lead.contacts.create(name='Mine', phone='2')
        self.client.post(act, {'kind': 'CALL', 'summary': 'Talked', 'contact_id': mine.pk}, **XHR)
        r = self.client.post(reverse('quote:lead_contact_remove', args=['ABC12', mine.pk]), {}, **XHR)
        self.assertEqual(r.status_code, 200)
        mine.refresh_from_db()
        self.assertFalse(mine.is_active)
        self.assertTrue(QuoteLeadContact.objects.filter(pk=mine.pk).exists())
        html = r.json()['html']
        self.assertIn('with Mine (removed)', html)
        self.assertNotIn(f'<option value="{mine.pk}">', html)
        self.assertEqual(self.client.post(reverse('quote:lead_contact_remove', args=['ABC12', mine.pk]), {}, **XHR).status_code, 404)
        self.assertEqual(self.client.post(reverse('quote:lead_contact_remove', args=['ABC12', foreign_contact.pk]), {}, **XHR).status_code, 404)

    def test_activity_is_append_only(self):
        lead = QuoteSupplierLead.objects.create(cage='ABC12', company_name='Acme')
        entry = QuoteLeadActivity.objects.create(lead=lead, kind='NOTE', summary='x', created_by=self.user)
        with self.assertRaises(ValueError):
            entry.summary = 'changed'
            entry.save()
        with self.assertRaises(ValueError):
            entry.delete()
        from quote import urls as quote_urls
        names = [p.name for p in quote_urls.urlpatterns]
        activity_routes = sorted(n for n in names if 'activity' in n)
        self.assertEqual(activity_routes, ['lead_activity_add'])

    def test_methods_and_csrf(self):
        self.assertEqual(self.client.get(reverse('quote:lead_save', args=['ABC12'])).status_code, 405)
        self.assertEqual(self.client.get(reverse('quote:nsn_hide_cage')).status_code, 405)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        r = strict.post(reverse('quote:lead_save', args=['ABC12']), lead_data(), **XHR)
        self.assertEqual(r.status_code, 403)
        self.assertFalse(QuoteSupplierLead.objects.exists())


@override_settings(REQUIRE_LOGIN=True)
class LeadsPageTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.client.force_login(quote_user())
        today = timezone.localdate()
        a = QuoteSupplierLead.objects.create(cage='AAA01', company_name='Alpha', status='CONTACTED', next_follow_up=today)
        a.contacts.create(name='Jordan Smith', phone='1')
        a.contacts.create(name='Jordan Smythe', phone='2')
        a.contacts.create(name='Hidden Former', phone='3', is_active=False)
        QuoteSupplierLead.objects.create(cage='BBB02', company_name='Bravo', next_follow_up=today + timedelta(days=3))
        QuoteSupplierLead.objects.create(cage='CCC03', company_name='Charlie', status='WILL_QUOTE')

    def _cages(self, **params):
        response = self.client.get(reverse('quote:leads'), params)
        self.assertEqual(response.status_code, 200)
        return [row['cage'] for row in response.context['rows']]

    def test_filters(self):
        self.assertEqual(sorted(self._cages()), ['AAA01', 'BBB02', 'CCC03'])
        self.assertEqual(self._cages(status='WILL_QUOTE'), ['CCC03'])
        self.assertEqual(self._cages(due='1'), ['AAA01'])
        self.assertEqual(self._cages(q='jordan'), ['AAA01'])  # two matching contacts, one row
        self.assertEqual(self._cages(q='former'), [])  # removed contacts are not searched
        self.assertEqual(self._cages(q='bbb'), ['BBB02'])
        self.assertEqual(self._cages(q='charl'), ['CCC03'])
        rows = self.client.get(reverse('quote:leads')).context['rows']
        self.assertEqual({r['cage']: r['active_contacts'] for r in rows}['AAA01'], 2)

    def test_subnav_highlight(self):
        response = self.client.get(reverse('quote:leads'))
        self.assertContains(response, 'class="app-subnav-link active">Leads</a>')


@override_settings(REQUIRE_LOGIN=True)
class HideRestoreTests(TestCase):
    def setUp(self):
        self.rep = quote_user('rep', first_name='Rita', last_name='Rep')
        self.client = Client()
        self.client.force_login(self.rep)

    def test_hide_repeat_and_restore(self):
        url = reverse('quote:nsn_hide_cage')
        self.assertEqual(self.client.post(url, {'cage': 'abc12', 'reason': ' '}).status_code, 400)
        self.assertEqual(self.client.post(url, {'cage': 'AB-12', 'reason': 'x'}).status_code, 400)
        self.assertEqual(self.client.post(url, {'cage': 'abc12', 'reason': 'r' * 256}).status_code, 400)
        r = self.client.post(url, {'cage': 'abc12', 'reason': 'Distributor only'})
        self.assertEqual(r.json(), {'ok': True, 'cage': 'ABC12', 'reason': 'Distributor only', 'hidden_by': 'Rita Rep'})
        other = quote_user('other')
        c2 = Client()
        c2.force_login(other)
        r = c2.post(url, {'cage': 'ABC12', 'reason': 'Different'})
        ex = QuoteCageExclusion.objects.get(cage='ABC12')
        self.assertEqual((ex.reason, ex.created_by), ('Distributor only', self.rep))

        restore = reverse('quote:nsn_restore_cage', args=[ex.pk])
        self.assertEqual(self.client.post(restore).status_code, 403)
        ex.refresh_from_db()
        self.assertTrue(ex.is_active)

        boss = User.objects.create_superuser('boss', password='pw')
        admin = Client()
        admin.force_login(boss)
        page = admin.get(reverse('quote:nsn_hidden_cages'))
        self.assertContains(page, 'Restore')
        self.assertContains(page, 'System')  # seeded exclusions
        self.assertRedirects(admin.post(restore), reverse('quote:nsn_hidden_cages'))
        ex.refresh_from_db()
        self.assertFalse(ex.is_active)
        self.assertEqual(ex.deactivated_by, boss)
        self.assertIsNotNone(ex.deactivated_at)

        # Hiding a restored CAGE reactivates it under the new rep and reason.
        c2.post(url, {'cage': 'ABC12', 'reason': 'Again'})
        ex.refresh_from_db()
        self.assertEqual((ex.is_active, ex.reason, ex.created_by, ex.deactivated_by), (True, 'Again', other, None))

        self.assertNotContains(self.client.get(reverse('quote:nsn_hidden_cages')), '>Restore<')

    def test_seeded_exclusions(self):
        seeded = dict(QuoteCageExclusion.objects.filter(created_by__isnull=True).values_list('cage', 'reason'))
        self.assertEqual(seeded, {
            '80205': 'Standards body', '0U583': 'Standards body',
            '19200': 'Government activity', '98752': 'Government activity',
        })


@override_settings(REQUIRE_LOGIN=True)
class SupplierCreatePrefillTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.client.force_login(User.objects.create_superuser('boss', password='pw'))

    def test_get_prefills_only_the_five_fields(self):
        url = reverse('suppliers:supplier_create')
        response = self.client.get(url, {
            'name': '  ' + 'N' * 120 + '  ', 'cage_code': 'abc12', 'website_url': 'https://acme.example',
            'business_phone': '555-0100', 'business_email': 'sales@acme.example',
            'notes': 'ignored', 'archived': 'on', 'probation': 'on',
        })
        self.assertEqual(response.status_code, 200)
        initial = response.context['form'].initial
        self.assertEqual(initial['name'], 'N' * 100)
        self.assertEqual(initial['cage_code'], 'abc12')
        self.assertEqual(initial['website_url'], 'https://acme.example')
        self.assertEqual(initial['business_phone'], '555-0100')
        self.assertEqual(initial['business_email'], 'sales@acme.example')
        for ignored in ('notes', 'archived', 'probation'):
            self.assertNotIn(ignored, initial)
        self.assertContains(response, 'value="sales@acme.example"')

    def test_contracts_alias_prefills_too(self):
        response = self.client.get(reverse('contracts:supplier_create'), {'name': 'Acme'})
        self.assertEqual(response.context['form'].initial.get('name'), 'Acme')

    def test_post_ignores_the_query_string(self):
        url = reverse('suppliers:supplier_create') + '?name=FromQuery&cage_code=QQQ11'
        response = self.client.post(url, {'name': 'Posted Name', 'cage_code': 'pst01'})
        supplier = Supplier.objects.get(name='Posted Name')
        self.assertRedirects(response, reverse('suppliers:supplier_detail', args=[supplier.pk]), fetch_redirect_response=False)
        self.assertEqual(supplier.cage_code, 'PST01')
        self.assertFalse(Supplier.objects.filter(name='FromQuery').exists())

    def test_drawer_link_uses_lead_values_and_sales_contact_email(self):
        lead = QuoteSupplierLead.objects.create(cage='ABC12', company_name='Acme & Sons', phone='555-0100', website='https://acme.example', notes='secret')
        lead.contacts.create(name='Not sales', email='first@acme.example')
        lead.contacts.create(name='Gone', email='gone@acme.example', is_sales=True, is_active=False)
        lead.contacts.create(name='Sales A', email='sales-a@acme.example', is_sales=True)
        lead.contacts.create(name='Sales B', email='sales-b@acme.example', is_sales=True)
        url = lead_service.supplier_create_url(lead)
        parsed = urlparse(url)
        self.assertEqual(parsed.path, reverse('suppliers:supplier_create'))
        self.assertEqual(parse_qs(parsed.query), {
            'name': ['Acme & Sons'], 'cage_code': ['ABC12'], 'website_url': ['https://acme.example'],
            'business_phone': ['555-0100'], 'business_email': ['sales-a@acme.example'],
        })
        lead.general_email = 'info@acme.example'
        self.assertEqual(parse_qs(urlparse(lead_service.supplier_create_url(lead)).query)['business_email'], ['info@acme.example'])
