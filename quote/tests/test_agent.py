"""Quote Agent, Shadow mode (services/agent.py, views/agent.py, the scan spend cap). Design: quote/docs/Agent.md."""
import json
import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from core.models import APIUsageLog, ScheduledTask
from dibbs.models import ApprovedSource, ImportBatch, Solicitation, SolicitationLine
from quote.models import (
    QuoteAgentProposal,
    QuoteAgentRun,
    QuoteEmailScan,
    QuoteEmailSolLink,
    QuotePackhouseRFQ,
    QuoteRFQ,
    QuoteSettingChange,
    QuoteSolicitation,
    QuoteSupplierQuote,
)
from quote.services import agent, app_settings, email_scan
from quote.services import email_scan_schema as schema
from quote.services.matching import seed_solicitation_states
from quote.tests.pipeline_fixtures import CALL, GET_CLIENT, PipelineBase
from quote.tests.test_email_scan import echelon, reply
from users.models import AppPermission, AppRegistry

SOL = 'SPE7M227T0455'
NSN = '5935-01-234-5678'


def no_sol(**over):
    """The Echelon quote with every SOL reference removed (the "do their own thing" minority)."""
    item = dict({'solicitation_number': None}, **over.pop('item', {}))
    return echelon(quote_reference=None, item=item, **over)


class AgentBase(PipelineBase):
    """Echelon (CAGE 61125) + open one-line SOL SPE7M227T0455 (NSN 5935-01-234-5678, qty 3729, 180 days)."""

    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()
        self.batch = ImportBatch.objects.create(import_date=self.today, imported_at=timezone.now())
        self.sol, self.line = self.make_sol(SOL, NSN, quantity=3729)

    def make_sol(self, number, nsn, quantity=10, due_in=20, delivery_days=180):
        sol = Solicitation.objects.create(solicitation_number=number, import_batch=self.batch,
                                          return_by_date=self.today + timedelta(days=due_in))
        line = SolicitationLine.objects.create(
            solicitation=sol, nsn=nsn, fsc=nsn[:4], quantity=quantity, unit_of_issue='EA', line_number='0001',
            nomenclature='CONNECTOR', delivery_days=delivery_days,
        )
        seed_solicitation_states([sol.pk])
        return sol, line

    def scanned(self, data=None, email=None, **email_kwargs):
        """An email with one completed deep scan whose extraction is ``data``."""
        email = email or self.make_email(**email_kwargs)
        extraction = schema.validate_extraction(data or echelon())
        listing = {'attachments': ['quote.pdf'], 'skipped_attachments': []}
        QuoteEmailScan.objects.create(
            email=email, level='deep', trigger='auto', status='completed',
            result_json=json.dumps(email_scan.build_result(extraction, listing)),
            flags_json=json.dumps(email_scan.scan_flags(extraction, '61125')),
            finished_at=timezone.now(),
        )
        return email

    def turn_on(self):
        app_settings.set_value('agent_enabled', True, self.user)

    def proposal(self, email):
        return QuoteAgentProposal.objects.get(email=email)

    def payload(self, email):
        return json.loads(self.proposal(email).payload_json)


class MatchingTests(AgentBase):
    def test_sol_in_the_email_gives_a_ready_quote(self):
        email = self.scanned()
        self.turn_on()
        agent.run_once()
        p = self.proposal(email)
        self.assertEqual((p.status, p.match_method, p.supplier, p.sol_numbers), ('ready', 'sol_in_email',
                                                                                   self.supplier, SOL))
        (line,) = self.payload(email)['lines']
        self.assertEqual((line['line_id'], line['unit_cost'], line['lead_days']), (self.line.pk, '9.20000', 167))
        self.assertEqual(line['extended'], '34306.80')
        self.assertIn('Lead time 167 days meets the SOL (180).', [c['text'] for c in line['checks']])

    def test_no_sol_anywhere_matches_the_open_sol_by_nsn(self):
        email = self.scanned(no_sol(), subject='Your request', body='<p>Price attached.</p>')
        self.turn_on()
        agent.run_once()
        p = self.proposal(email)
        self.assertEqual((p.status, p.match_method), ('ready', 'no_sol'))
        self.assertEqual(self.payload(email)['lines'][0]['matched_by'], 'nsn')

    def test_a_reps_manual_link_does_not_count_as_sol_in_email(self):
        email = self.scanned(no_sol(), subject='Your request', body='<p>Price attached.</p>')
        QuoteEmailSolLink.objects.create(email=email, line=self.line, detected_automatically=False)
        self.turn_on()
        agent.run_once()
        self.assertEqual(self.proposal(email).match_method, 'no_sol')

    def test_nsn_on_two_open_sols_needs_a_human_unless_the_quantity_decides(self):
        self.make_sol('SPE7M227T0999', NSN, quantity=50)
        email = self.scanned(no_sol(item={'quantity': None}), subject='Quote', body='<p>x</p>')
        self.turn_on()
        agent.run_once()
        p = self.proposal(email)
        self.assertEqual((p.status, p.match_method, p.matched_count), ('needs_human', 'none', 0))
        self.assertEqual(len(self.payload(email)['candidates']['0']), 2)

        tie_broken = self.scanned(no_sol(), subject='Quote 2', body='<p>y</p>')   # quantity 3,729
        agent.run_once()
        self.assertEqual(self.payload(tie_broken)['lines'][0]['sol'], SOL)

    def test_part_number_finds_the_sol_through_the_approved_source_list(self):
        ApprovedSource.objects.create(nsn='5935012345678', approved_cage='29907', part_number='OSTW-T-M')
        email = self.scanned(no_sol(item={'nsn': None}), subject='Quote', body='<p>x</p>')
        self.turn_on()
        agent.run_once()
        p = self.proposal(email)
        self.assertEqual((p.status, p.match_method), ('ready', 'no_sol'))
        (line,) = self.payload(email)['lines']
        self.assertEqual((line['matched_by'], line['approved_source']), ('part_number', 'yes'))

    def test_a_sol_that_closed_before_the_reply_is_not_matched_by_nsn(self):
        Solicitation.objects.filter(pk=self.sol.pk).update(return_by_date=self.today - timedelta(days=3))
        email = self.scanned(no_sol(), subject='Quote', body='<p>x</p>')
        self.turn_on()
        agent.run_once()
        self.assertEqual(self.proposal(email).status, 'needs_human')

    def test_unknown_sender_needs_a_human_but_the_quote_cage_can_name_the_supplier(self):
        stranger = self.scanned(echelon(quoter_cage='ZZZZZ'), sender='bob@unknown.example', supplier=None)
        known_cage = self.scanned(echelon(), sender='bob@unknown.example', supplier=None)
        self.turn_on()
        agent.run_once()
        p = self.proposal(stranger)
        self.assertEqual(p.status, 'needs_human')
        self.assertIn('ZZZZZ', ' '.join(json.loads(p.reasons_json)))
        self.assertEqual(self.proposal(known_cage).supplier, self.supplier)
        self.assertEqual(self.payload(known_cage)['supplier']['via'], 'quote_cage')

    def test_a_no_bid_is_not_a_quote(self):
        email = self.scanned(echelon(document_type='no_bid'))
        self.turn_on()
        agent.run_once()
        p = self.proposal(email)
        self.assertEqual((p.status, p.document_type), ('not_quote', 'no_bid'))

    def test_missing_price_needs_a_human_and_long_lead_is_flagged(self):
        email = self.scanned(echelon(item={'unit_price': None, 'line_amount': None, 'lead_time': '200 days'}))
        self.turn_on()
        agent.run_once()
        p = self.proposal(email)
        self.assertEqual(p.status, 'needs_human')
        self.assertIn('Line item 1: no unit price.', json.loads(p.reasons_json))
        checks = [c['text'] for c in self.payload(email)['lines'][0]['checks']]
        self.assertIn('Lead time 200 days is longer than the 180 the SOL asks for.', checks)


class RunTests(AgentBase):
    def test_switched_off_it_does_nothing(self):
        self.scanned()
        self.assertIsNone(agent.run_once())
        self.assertFalse(QuoteAgentProposal.objects.exists())
        self.assertFalse(QuoteAgentRun.objects.exists())

    def test_reruns_are_idempotent_and_a_new_scan_rebuilds_and_clears_the_rating(self):
        email = self.scanned()
        self.turn_on()
        self.assertEqual(agent.run_once()['created'], 1)
        self.assertEqual(agent.run_once(), {'seen': 0, 'created': 0, 'updated': 0, 'errors': 0})
        agent.rate(self.proposal(email), 'correct', 'looks right', self.user)

        self.scanned(echelon(item={'unit_price': '$8.75'}), email=email)
        self.assertEqual(agent.run_once()['updated'], 1)
        p = self.proposal(email)
        self.assertEqual((p.rating, p.rated_by), ('', None))
        self.assertEqual(self.payload(email)['lines'][0]['unit_cost'], '8.75000')
        self.assertEqual(QuoteAgentProposal.objects.count(), 1)

    def test_it_writes_only_its_own_tables_and_calls_no_ai(self):
        QuoteRFQ.objects.create(line=self.line, supplier=self.supplier, status=QuoteRFQ.STATUS_SENT)
        emails = [self.scanned(), self.scanned(no_sol(), subject='Quote', body='<p>x</p>')]
        links_before = list(QuoteEmailSolLink.objects.values_list('id', flat=True))
        states_before = list(QuoteSolicitation.objects.values_list('id', 'status'))
        self.turn_on()
        with patch(CALL, side_effect=AssertionError('no Claude')), \
                patch(GET_CLIENT, side_effect=AssertionError('no TypeSafe')):
            agent.run_once()
        self.assertEqual(QuoteAgentProposal.objects.filter(email__in=emails).count(), 2)
        self.assertFalse(QuoteSupplierQuote.objects.exists())
        self.assertEqual(list(QuoteEmailSolLink.objects.values_list('id', flat=True)), links_before)
        self.assertEqual(list(QuoteSolicitation.objects.values_list('id', 'status')), states_before)
        self.assertEqual(QuoteRFQ.objects.get().status, QuoteRFQ.STATUS_SENT)
        for email in emails:
            email.refresh_from_db()
            self.assertIsNone(email.claimed_by_id)

    def test_turning_it_off_mid_run_stops_the_run(self):
        for n in range(3):
            self.scanned(subject=f'RE: {SOL} #{n}')
        self.turn_on()
        real_get = app_settings.get
        calls = {'n': 0}

        def flips_off(key):
            if key == 'agent_enabled':
                calls['n'] += 1
                return calls['n'] <= 2   # the top check + the first email, then off
            return real_get(key)

        with patch.object(agent.app_settings, 'get', side_effect=flips_off):
            counts = agent.run_once()
        self.assertEqual(counts['seen'], 1)
        self.assertEqual(QuoteAgentProposal.objects.count(), 1)

    def test_one_bad_email_does_not_stop_the_rest(self):
        good = self.scanned()
        bad = self.scanned(subject='RE: broken')
        real = agent.save_proposal

        def flaky(email, scan):
            if email.pk == bad.pk:
                raise ValueError('boom')
            return real(email, scan)

        self.turn_on()
        with patch.object(agent, 'save_proposal', side_effect=flaky):
            counts = agent.run_once()
        self.assertEqual((counts['created'], counts['errors']), (1, 1))
        self.assertTrue(QuoteAgentProposal.objects.filter(email=good).exists())
        self.assertIn(f'email {bad.pk}: ValueError', QuoteAgentRun.objects.get().error_text)

    def test_grouped_query_clears_meta_ordering_for_sql_server(self):
        """mssql-django keeps Meta ordering on GROUP BY queries (error 8127 in production); SQLite hides it."""
        qs = agent.latest_completed_scans(timezone.now() - timedelta(days=30))
        self.assertTrue(QuoteEmailScan._meta.ordering)
        self.assertFalse(qs.query.default_ordering)
        self.assertEqual(qs.query.order_by, ())
        email = self.scanned()
        self.assertEqual(dict(qs.all()), {email.pk: QuoteEmailScan.objects.get(email=email).pk})

    def test_the_task_is_registered_and_seeded(self):
        from core.management.commands.run_background_tasks import TASK_FUNCTIONS
        self.assertIn('run_quote_agent', TASK_FUNCTIONS)
        self.assertTrue(ScheduledTask.objects.filter(name='run_quote_agent', interval_minutes=5).exists())

    def test_the_agent_module_has_no_write_send_or_ai_path(self):
        source = Path(agent.__file__).read_text(encoding='utf-8')
        code = re.sub(r'"""[\s\S]*?"""', '', source)
        for name in ('save_supplier_quote', 'update_supplier_quote', 'link_lines', 'link_solicitation',
                     'auto_link', 'send_supplier_mail', 'send_mail_via_graph', 'call_anthropic', 'get_client',
                     'queue_rfqs', 'set_status', 'try_claim', 'claim_for', 'add_manual_match', 'get_or_draft'):
            self.assertNotIn(name, code, name)


class PackhouseTests(AgentBase):
    """A packhouse pricing the packaging: its own result, never a supplier unit cost."""

    def quality_support(self, **email_kwargs):
        item = {'nsn': None, 'part_number_offered': None, 'mfr_cage': None, 'quantity': '164 pcs',
                'unit_price': '$693.72', 'line_amount': None, 'lead_time': '2-3 weeks'}
        skids = dict(item, quantity='1-2', uom='HT skids', unit_price='40.00', lead_time=None)
        return self.scanned(echelon(item=item, line_items=None) | {'line_items': [
            dict(echelon()['line_items'][0], **item), dict(echelon()['line_items'][0], **skids)]}, **email_kwargs)

    def test_pack_ship_reply_is_a_packhouse_entry(self):
        email = self.quality_support(subject=f'Re: Request for Pack/Ship Quote (NSN 5935012345678, Solicitation {SOL} )')
        self.turn_on()
        agent.run_once()
        p = self.proposal(email)
        self.assertEqual((p.status, p.sol_numbers, p.get_status_display()), ('packhouse', SOL, 'Packhouse reply'))
        self.assertEqual(json.loads(p.reasons_json), [])
        payload = self.payload(email)
        self.assertNotIn('lines', payload)
        (pack,) = payload['packaging']
        self.assertEqual((pack['total'], pack['per_unit'], pack['lead_days']), ('693.72', '0.18603', 21))
        self.assertEqual([x['total'] for x in payload['pack_prices']], ['693.72', '40.00'])

    def test_answered_packhouse_request_counts_without_the_subject(self):
        email = self.quality_support(subject=f'RE: {SOL}')
        QuotePackhouseRFQ.objects.create(solicitation=self.sol, packhouse=self.supplier, quantity=3729,
                                         sent_at=timezone.now() - timedelta(days=1))
        self.turn_on()
        agent.run_once()
        self.assertEqual(self.proposal(email).status, 'packhouse')

    def test_a_packhouse_flag_alone_is_not_enough(self):
        self.supplier.is_packhouse = True
        self.supplier.save(update_fields=['is_packhouse'])
        email = self.scanned()
        self.turn_on()
        agent.run_once()
        self.assertEqual(self.proposal(email).status, 'ready')

    def test_packhouse_replies_stay_out_of_the_quote_numbers(self):
        self.turn_on()
        self.scanned()
        self.quality_support(subject='Re: Request for Pack/Ship Quote')
        agent.run_once()
        r = agent.report(7)
        self.assertEqual((r['analyzed'], r['quotes'], r['ready'], r['packhouse'], r['not_quote']), (2, 1, 1, 1, 0))
        self.assertEqual((r['per_day'][0]['quotes'], r['per_day'][0]['packhouse']), (1, 1))


class ReportTests(AgentBase):
    def test_numbers_accuracy_and_time_to_draft(self):
        self.turn_on()
        ready = self.scanned()
        no_sol_email = self.scanned(no_sol(), subject='Quote', body='<p>x</p>')
        self.scanned(echelon(document_type='no_bid'), subject='No thanks')
        agent.run_once()
        agent.rate(self.proposal(ready), 'correct', '', self.user)
        agent.rate(self.proposal(no_sol_email), 'wrong', 'wrong SOL', self.user)
        r = agent.report(7)
        self.assertEqual((r['emails_received'], r['analyzed'], r['quotes'], r['not_quote']), (3, 3, 2, 1))
        self.assertEqual((r['ready'], r['sol_in_email'], r['no_sol'], r['needs_human']), (2, 1, 1, 0))
        self.assertEqual((r['rated'], r['correct'], r['wrong'], r['accuracy']), (2, 1, 1, 50))
        self.assertEqual(r['median_minutes'], 0)
        self.assertEqual(r['per_day'][0]['quotes'], 2)
        self.assertEqual(len(r['per_day']), 7)

    def test_rating_must_be_one_of_the_choices(self):
        email = self.scanned()
        self.turn_on()
        agent.run_once()
        with self.assertRaises(agent.RatingInvalid):
            agent.rate(self.proposal(email), 'great', '', self.user)


@override_settings(REQUIRE_LOGIN=True)
class ViewTests(AgentBase):
    def setUp(self):
        super().setUp()
        self.rep = User.objects.create_user('rep', password='x')
        AppPermission.objects.create(user=self.rep, app_name=AppRegistry.objects.get(app_name='quote'),
                                     has_access=True)
        self.email = self.scanned(subject=f'RE: {SOL} <script>alert(1)</script>')
        self.turn_on()
        agent.run_once()
        self.p = self.proposal(self.email)

    def test_quotes_users_see_the_agent_tab_but_not_settings(self):
        self.client.force_login(self.rep)
        page = self.client.get(reverse('quote:dashboard'))
        self.assertContains(page, f'href="{reverse("quote:agent")}"')
        self.assertNotContains(page, f'href="{reverse("quote:settings")}"')

    def test_quotes_users_can_review_rate_and_export(self):
        self.client.force_login(self.rep)
        page = self.client.get(reverse('quote:agent') + '?days=30')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'The agent is working')
        self.assertNotContains(page, reverse('quote:agent_toggle'))
        self.assertNotContains(page, 'Turn the agent off')
        self.assertNotContains(page, '<script>alert(1)</script>')
        drawer = self.client.get(reverse('quote:agent_proposal', args=[self.p.pk]))
        self.assertEqual(drawer.status_code, 200)
        self.assertNotContains(drawer, '<script>alert(1)</script>')
        resp = self.client.post(reverse('quote:agent_rate', args=[self.p.pk]), {'rating': 'correct', 'note': '=1+1'})
        self.assertEqual(resp.json(), {'ok': True, 'rating': 'correct', 'label': 'Correct'})
        self.p.refresh_from_db()
        self.assertEqual(self.p.rated_by, self.rep)
        export = self.client.get(reverse('quote:agent_export') + '?days=7')
        self.assertEqual(export.status_code, 200)
        self.assertIn("'=1+1", export.content.decode('utf-8-sig'))

    def test_quotes_users_cannot_turn_it_on_or_off(self):
        self.client.force_login(self.rep)
        changes = QuoteSettingChange.objects.filter(key='agent_enabled').count()
        enabled_at = app_settings.get('agent_enabled_at')
        self.assertEqual(self.client.post(reverse('quote:agent_toggle'), {'on': '0'}).status_code, 403)
        self.assertTrue(app_settings.get('agent_enabled'))
        app_settings.set_value('agent_enabled', False, self.user)
        changes += 1
        self.assertEqual(self.client.post(reverse('quote:agent_toggle'), {'on': '1'}).status_code, 403)
        self.assertEqual(self.client.post(reverse('quote:settings_save'),
                                          {'section': 'agent', 'agent_enabled': 'on'}).status_code, 403)
        self.assertFalse(app_settings.get('agent_enabled'))
        self.assertEqual(app_settings.get('agent_enabled_at'), enabled_at)
        self.assertEqual(QuoteSettingChange.objects.filter(key='agent_enabled').count(), changes)
        self.assertEqual(self.client.get(reverse('quote:settings')).status_code, 403)

    def test_users_without_the_quotes_grant_are_turned_away(self):
        outsider = User.objects.create_user('outsider', password='x')
        AppPermission.objects.create(user=outsider, app_name=AppRegistry.objects.get(app_name='quote'),
                                     has_access=False)
        for who in (outsider, User.objects.create_user('nogrant', password='x')):
            self.client.force_login(who)
            for resp in (
                self.client.get(reverse('quote:agent')),
                self.client.get(reverse('quote:agent_proposal', args=[self.p.pk])),
                self.client.get(reverse('quote:agent_export')),
                self.client.post(reverse('quote:agent_rate', args=[self.p.pk]), {'rating': 'wrong'}),
            ):
                self.assertEqual(resp.status_code, 302)
                self.assertIn(reverse('permission_denied'), resp['Location'])
        self.p.refresh_from_db()
        self.assertEqual(self.p.rating, '')

    def test_anonymous_users_go_to_login(self):
        for resp in (self.client.get(reverse('quote:agent')),
                     self.client.post(reverse('quote:agent_toggle'), {'on': '0'})):
            self.assertEqual(resp.status_code, 302)
            self.assertIn(reverse('users:login'), resp['Location'])
        self.assertTrue(app_settings.get('agent_enabled'))

    def test_toggle_is_post_only_and_needs_csrf(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('quote:agent_toggle')).status_code, 405)
        strict = self.client_class(enforce_csrf_checks=True)
        strict.force_login(self.user)
        self.assertEqual(strict.post(reverse('quote:agent_toggle'), {'on': '0'}).status_code, 403)
        self.assertTrue(app_settings.get('agent_enabled'))

    def test_page_list_and_drawer_escape_supplier_text(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse('quote:agent') + '?days=30')
        self.assertContains(page, 'Quote Agent')
        self.assertContains(page, 'Turn the agent off')
        self.assertNotContains(page, '<script>alert(1)</script>')
        drawer = self.client.get(reverse('quote:agent_proposal', args=[self.p.pk]))
        self.assertContains(drawer, '9.20000')
        self.assertContains(drawer, '&lt;script&gt;')
        self.assertNotContains(drawer, '<script>alert(1)</script>')

    def test_packhouse_drawer_and_list(self):
        email = PackhouseTests.quality_support(self, subject='Re: Request for Pack/Ship Quote <b>x</b>')
        agent.run_once()
        self.client.force_login(self.user)
        page = self.client.get(reverse('quote:agent') + '?days=30')
        self.assertContains(page, 'data-filter="packhouse"')
        self.assertContains(page, 'Packaging price')
        drawer = self.client.get(reverse('quote:agent_proposal', args=[self.proposal(email).pk]))
        self.assertContains(drawer, 'Pack price (lot)')
        self.assertContains(drawer, '$693.72')
        self.assertContains(drawer, 'Every price in the reply')
        self.assertNotContains(drawer, 'Unit cost')

    def test_toggle_is_audited_and_stamps_the_start(self):
        self.client.force_login(self.user)
        resp = self.client.post(reverse('quote:agent_toggle'), {'on': '0', 'days': '30'})
        self.assertRedirects(resp, reverse('quote:agent') + '?days=30', fetch_redirect_response=False)
        self.assertFalse(app_settings.get('agent_enabled'))
        self.client.post(reverse('quote:agent_toggle'), {'on': '1'})
        self.assertTrue(app_settings.get('agent_enabled'))
        self.assertIsNotNone(app_settings.get('agent_enabled_at'))
        self.assertEqual(QuoteSettingChange.objects.filter(key='agent_enabled').count(), 3)

    def test_rate_and_export(self):
        self.client.force_login(self.user)
        resp = self.client.post(reverse('quote:agent_rate', args=[self.p.pk]), {'rating': 'partly', 'note': '=1+1'})
        self.assertEqual(resp.json(), {'ok': True, 'rating': 'partly', 'label': 'Partly right'})
        self.assertEqual(self.client.post(reverse('quote:agent_rate', args=[self.p.pk]),
                                          {'rating': 'nope'}).status_code, 400)
        csv_text = self.client.get(reverse('quote:agent_export') + '?days=7').content.decode('utf-8-sig')
        self.assertIn('Received,From,Subject', csv_text)
        self.assertIn("'=1+1", csv_text)
        self.assertIn('9.20000', csv_text)


class ScanSpendCapTests(PipelineBase):
    def queued(self, trigger):
        email = self.make_email(body=f'<p>Quote {self.count + 1}</p>')
        return email_scan.queue_scan(email, trigger, self.user if trigger == 'manual' else None)

    def test_automatic_scans_stop_at_the_daily_spend_cap_manual_ones_do_not(self):
        app_settings.save_section('email_scan', {'email_scan_enabled': 'on', 'scan_daily_spend_usd': '2.50'},
                                  self.user)
        APIUsageLog.objects.create(call_site='quote_email_scan', model='m', input_tokens=1, output_tokens=1,
                                   cost_usd=Decimal('2.50'))
        auto, manual = self.queued('auto'), self.queued('manual')
        with patch(CALL, return_value=reply(echelon())):
            email_scan.process_scan_queue(90)
        self.assertEqual(QuoteEmailScan.objects.get(pk=auto.pk).status, 'queued')
        self.assertEqual(QuoteEmailScan.objects.get(pk=manual.pk).status, 'completed')
        self.assertEqual(email_scan.spend_today(), Decimal('2.50'))

    def test_under_the_cap_they_run_and_the_cap_is_validated(self):
        auto = self.queued('auto')
        with patch(CALL, return_value=reply(echelon())):
            email_scan.process_scan_queue(90)
        self.assertEqual(QuoteEmailScan.objects.get(pk=auto.pk).status, 'completed')
        result = app_settings.save_section('email_scan', {'email_scan_enabled': 'on',
                                                          'scan_daily_spend_usd': '500'}, self.user)
        self.assertFalse(result.ok)
        self.assertIn('scan_daily_spend_usd', result.errors)
