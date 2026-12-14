"""Quote Agent Phase 1, Shadow mode: the RFQs it would send (services/agent_rfq.py, views/agent.py)."""
import json
import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from dibbs.models import (
    ApprovedSource,
    DibbsAward,
    ImportBatch,
    NsnProcurementHistory,
    Solicitation,
    SolicitationLine,
)
from quote.models import (
    QuoteAgentBaseline,
    QuoteAgentRfqPlan,
    QuoteAgentRun,
    QuoteRFQ,
    QuoteSettingChange,
    QuoteSolicitation,
    QuoteSolicitationMatch,
    QuoteTestSend,
)
from quote.services import agent_rfq, app_settings
from quote.services.matching import seed_solicitation_states
from quote.tests.pipeline_fixtures import CALL, GET_CLIENT
from suppliers.models import Supplier
from users.models import AppPermission, AppRegistry

NSN = '5935-01-234-5678'
NSN13 = '5935012345678'


class RfqBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('boss', 'boss@example.com', 'x')
        self.today = timezone.localdate()
        self.batch = ImportBatch.objects.create(import_date=self.today, imported_at=timezone.now())
        self.sol, self.line = self.make_sol('SPE7M227T0455')
        self.capable = Supplier.objects.create(name='Capable Co', cage_code='11111', rfq_email='rfq@capable.example')
        self.maker = Supplier.objects.create(name='Maker Inc', cage_code='22222', business_email='sales@maker.example')
        self.winner = Supplier.objects.create(name='Winner LLC', cage_code='33333', primary_email='hi@winner.example')

    def make_sol(self, number, nsn=NSN, quantity=100, due_in=20, imported=None, set_aside='R'):
        sol = Solicitation.objects.create(solicitation_number=number, import_batch=self.batch,
                                          small_business_set_aside=set_aside,
                                          import_date=imported or self.today,
                                          return_by_date=self.today + timedelta(days=due_in))
        line = SolicitationLine.objects.create(solicitation=sol, nsn=nsn, fsc=nsn[:4], quantity=quantity,
                                               unit_of_issue='EA', line_number='0001', nomenclature='CONNECTOR',
                                               delivery_days=120)
        seed_solicitation_states([sol.pk])
        return sol, line

    def award(self, cage, n=1):
        for i in range(n):
            DibbsAward.objects.create(sol_number=f'X{cage}{i}', notice_id=f'N-{cage}-{i}', nsn=NSN13,
                                      award_date=self.today - timedelta(days=30 * (i + 1)), awardee_cage=cage)

    def turn_on(self):
        app_settings.set_value('agent_rfq_enabled', True, self.user)

    def plan(self, sol=None):
        return QuoteAgentRfqPlan.objects.get(solicitation_number=(sol or self.sol).solicitation_number)

    def payload(self, sol=None):
        return json.loads(self.plan(sol).payload_json)


class PickingTests(RfqBase):
    def test_capability_approved_source_and_awards_are_ranked_and_reachable(self):
        QuoteSolicitationMatch.objects.create(solicitation=self.sol, supplier=self.capable, source='NSN')
        ApprovedSource.objects.create(nsn=NSN13, approved_cage='22222', part_number='P-1')
        self.award('33333', n=2)
        NsnProcurementHistory.objects.create(nsn=NSN13, fsc='5935', cage_code='33333', contract_number='C1',
                                             quantity=Decimal('5'), unit_cost=Decimal('12.50'),
                                             award_date=self.today - timedelta(days=60))
        self.turn_on()
        agent_rfq.run_once()
        p = self.plan()
        self.assertEqual((p.status, p.supplier_count, p.had_capability_match), ('would_rfq', 3, True))
        self.assertEqual(p.est_value, Decimal('1250.00'))
        names = [s['name'] for s in self.payload()['suppliers']]
        self.assertEqual(names, ['Capable Co', 'Maker Inc', 'Winner LLC'])
        self.assertEqual(self.payload()['suppliers'][0]['recipients'], ['rfq@capable.example'])
        self.assertIn('Won this NSN 2× from DLA', ' '.join(self.payload()['suppliers'][2]['reasons']))

    def test_found_without_a_capability_list_counts_as_rescued(self):
        ApprovedSource.objects.create(nsn=NSN, approved_cage='22222', part_number='P-1')
        self.turn_on()
        agent_rfq.run_once()
        p = self.plan()
        self.assertEqual((p.status, p.had_capability_match), ('would_rfq', False))
        self.assertEqual(agent_rfq.report(7)['rescued'], 1)

    def test_skips_no_supplier_no_email_and_due_too_soon(self):
        lonely, _ = self.make_sol('SPE7M227T0001', nsn='1111-01-111-1111')
        Supplier.objects.create(name='Silent', cage_code='44444')
        quiet, _ = self.make_sol('SPE7M227T0002', nsn='2222-01-222-2222')
        ApprovedSource.objects.create(nsn='2222012222222', approved_cage='44444')
        rushed, _ = self.make_sol('SPE7M227T0003', due_in=1)
        self.turn_on()
        agent_rfq.run_once()
        self.assertEqual(self.plan(lonely).skip_reason, 'no_supplier')
        self.assertEqual(self.plan(quiet).skip_reason, 'unreachable')
        self.assertEqual(self.payload(quiet)['unreachable'][0]['name'], 'Silent')
        self.assertEqual(self.plan(rushed).skip_reason, 'due_soon')

    def test_never_our_own_cage_archived_or_probation_and_at_most_five(self):
        ApprovedSource.objects.create(nsn=NSN13, approved_cage='OURS1')
        Supplier.objects.create(name='Us', cage_code='OURS1', rfq_email='us@statz.example')
        Supplier.objects.create(name='Gone', cage_code='55555', rfq_email='g@x.example', archived=True)
        Supplier.objects.create(name='Shaky', cage_code='66666', rfq_email='s@x.example', probation=True)
        for cage in ('55555', '66666'):
            ApprovedSource.objects.create(nsn=NSN13, approved_cage=cage)
        for i in range(7):
            s = Supplier.objects.create(name=f'Bulk {i}', cage_code=f'7000{i}', rfq_email=f'b{i}@x.example')
            QuoteSolicitationMatch.objects.create(solicitation=self.sol, supplier=s, source='FSC')
        self.turn_on()
        with patch('quote.services.agent_rfq.our_cages', return_value={'OURS1'}):
            agent_rfq.run_once()
        payload = self.payload()
        names = [s['name'] for s in payload['suppliers']]
        self.assertEqual(len(names), 5)
        self.assertNotIn('Us', names)
        self.assertNotIn('Gone', names)
        self.assertEqual(payload['probation'], [{'name': 'Shaky', 'cage': '66666'}])
        self.assertEqual(payload['more'], 2)


class RunTests(RfqBase):
    def test_switched_off_it_does_nothing(self):
        self.assertIsNone(agent_rfq.run_once())
        self.assertFalse(QuoteAgentRfqPlan.objects.exists())

    def test_only_new_open_solicitations_and_only_once(self):
        old, _ = self.make_sol('SPE7M227T0100', imported=self.today - timedelta(days=5))
        yesterday, _ = self.make_sol('SPE7M227T0101', imported=self.today - timedelta(days=1))
        self.turn_on()
        self.assertEqual(agent_rfq.run_once()['created'], 2)
        self.assertFalse(QuoteAgentRfqPlan.objects.filter(solicitation_number=old.solicitation_number).exists())
        self.assertTrue(QuoteAgentRfqPlan.objects.filter(solicitation_number=yesterday.solicitation_number).exists())
        self.assertEqual(agent_rfq.run_once(), {'seen': 0, 'created': 0, 'errors': 0})

    def test_it_sends_nothing_queues_nothing_and_calls_no_ai(self):
        QuoteSolicitationMatch.objects.create(solicitation=self.sol, supplier=self.capable, source='NSN')
        states = list(QuoteSolicitation.objects.values_list('id', 'status'))
        self.turn_on()
        with patch(CALL, side_effect=AssertionError('no Claude')), \
                patch(GET_CLIENT, side_effect=AssertionError('no TypeSafe')), \
                patch('quote.services.outbound.send_mail_via_graph', side_effect=AssertionError('no mail')):
            agent_rfq.run_once()
            agent_rfq.detail(self.plan())
        self.assertEqual(self.plan().status, 'would_rfq')
        self.assertFalse(QuoteRFQ.objects.exists())
        self.assertFalse(QuoteTestSend.objects.exists())
        self.assertEqual(list(QuoteSolicitation.objects.values_list('id', 'status')), states)

    def test_turning_it_off_mid_run_stops(self):
        for n in range(3):
            self.make_sol(f'SPE7M227T020{n}')
        self.turn_on()
        real_get = app_settings.get
        calls = {'n': 0}

        def flips_off(key):
            if key == 'agent_rfq_enabled':
                calls['n'] += 1
                return calls['n'] <= 2
            return real_get(key)

        with patch.object(agent_rfq.app_settings, 'get', side_effect=flips_off):
            counts = agent_rfq.run_once()
        self.assertEqual(counts['created'], 1)
        self.assertEqual(QuoteAgentRun.objects.get(job='rfq').proposals_created, 1)

    def test_grouped_award_query_clears_ordering_for_sql_server(self):
        """mssql-django keeps Meta ordering on GROUP BY (SQL Server 8127); SQLite hides it, so check the query."""
        self.award('33333')
        qs = agent_rfq.award_wins_query([NSN13], self.today - timedelta(days=365))
        self.assertFalse(qs.query.default_ordering)
        self.assertEqual(qs.query.order_by, ())
        self.assertEqual([(r['awardee_cage'], r['n']) for r in qs], [('33333', 1)])

    def test_the_module_has_no_write_send_or_ai_path(self):
        code = re.sub(r'"""[\s\S]*?"""', '', Path(agent_rfq.__file__).read_text(encoding='utf-8'))
        for name in ('queue_rfqs', 'send_supplier_rfqs', 'send_supplier_mail', 'send_mail_via_graph',
                     'send_requests', 'call_anthropic', 'get_client', 'set_status', 'try_claim',
                     'add_manual_match', 'QuoteRFQ.objects', 'QuoteSolicitation.objects', 'Supplier.objects.create',
                     'QuoteSolicitationMatch.objects.create'):
            self.assertFalse(name in code, name)


class SetAsideTests(RfqBase):
    def test_unrestricted_is_skipped_by_default_and_ticking_it_picks_it_up(self):
        open_market, _ = self.make_sol('SPE7M227T0400', set_aside='N')
        small_biz, _ = self.make_sol('SPE7M227T0401', set_aside='Y')
        blank, _ = self.make_sol('SPE7M227T0402', set_aside=None)
        self.turn_on()
        agent_rfq.run_once()
        planned = set(QuoteAgentRfqPlan.objects.values_list('solicitation_number', 'set_aside'))
        self.assertEqual(planned, {(self.sol.solicitation_number, 'R'), (small_biz.solicitation_number, 'Y')})

        app_settings.set_value('agent_rfq_set_asides', ['N', 'R', 'Y'], self.user)
        agent_rfq.run_once()
        self.assertTrue(QuoteAgentRfqPlan.objects.filter(solicitation_number=open_market.solicitation_number,
                                                         set_aside='N').exists())
        self.assertFalse(QuoteAgentRfqPlan.objects.filter(solicitation_number=blank.solicitation_number).exists())

    def test_unticking_hides_plans_from_the_numbers_without_deleting_them(self):
        self.make_sol('SPE7M227T0410', set_aside='Y')
        self.turn_on()
        agent_rfq.run_once()
        self.assertEqual(agent_rfq.report(7)['sols'], 2)
        app_settings.set_value('agent_rfq_set_asides', ['R'], self.user)
        self.assertEqual(agent_rfq.report(7)['sols'], 1)
        self.assertEqual([r['solicitation_number'] for r in agent_rfq.plan_rows(7)], [self.sol.solicitation_number])
        self.assertEqual(sum(1 for _ in agent_rfq.export_rows(7)), 2)   # header + the SDVOSB one
        self.assertEqual(QuoteAgentRfqPlan.objects.count(), 2)

    def test_the_setting_is_canonical_and_needs_at_least_one_known_code(self):
        app_settings.set_value('agent_rfq_set_asides', ['y', 'R', 'Y'], self.user)
        self.assertEqual(app_settings.get('agent_rfq_set_asides'), ('R', 'Y'))
        for bad in ([], ['Q']):
            with self.assertRaises(app_settings.SettingInvalid):
                app_settings.set_value('agent_rfq_set_asides', bad, self.user)
        self.assertEqual(app_settings.get('agent_rfq_set_asides'), ('R', 'Y'))


class DraftAndReportTests(RfqBase):
    def test_draft_email_is_the_real_template_and_report_counts_one_email_per_supplier(self):
        second, _ = self.make_sol('SPE7M227T0300')
        for sol in (self.sol, second):
            QuoteSolicitationMatch.objects.create(solicitation=sol, supplier=self.capable, source='NSN')
        self.turn_on()
        agent_rfq.run_once()
        (draft,) = agent_rfq.detail(self.plan())['drafts']
        self.assertEqual(draft['subject'], 'RFQ SPE7M227T0455 - STATZ Corporation')
        self.assertIn('NSN: 5935-01-234-5678', draft['body'])
        r = agent_rfq.report(7)
        self.assertEqual((r['sols'], r['would_rfq'], r['requests'], r['emails']), (2, 2, 2, 1))

    def test_baseline_upserts_and_validates(self):
        agent_rfq.save_baseline(self.today.isoformat(), '40', '', 'two reps out', self.user)
        agent_rfq.save_baseline(self.today.isoformat(), '42', '30', '', self.user)
        row = QuoteAgentBaseline.objects.get()
        self.assertEqual((row.team_rfqs, row.team_sols), (42, 30))
        for bad in (('', '3'), ((self.today + timedelta(days=1)).isoformat(), '3'),
                    (self.today.isoformat(), 'lots'), (self.today.isoformat(), '-1')):
            with self.assertRaises(agent_rfq.BaselineInvalid):
                agent_rfq.save_baseline(bad[0], bad[1], '', '', self.user)
        self.assertEqual(agent_rfq.report(7)['team_rfqs'], 42)


@override_settings(REQUIRE_LOGIN=True)
class ViewTests(RfqBase):
    def setUp(self):
        super().setUp()
        self.rep = User.objects.create_user('rep', password='x')
        AppPermission.objects.create(user=self.rep, app_name=AppRegistry.objects.get(app_name='quote'),
                                     has_access=True)
        QuoteSolicitationMatch.objects.create(solicitation=self.sol, supplier=self.capable, source='NSN')
        self.turn_on()
        agent_rfq.run_once()
        self.p = self.plan()

    def test_quotes_users_can_review_rate_export_and_enter_the_baseline(self):
        self.client.force_login(self.rep)
        page = self.client.get(reverse('quote:agent_rfqs'))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Working new solicitations')
        self.assertContains(page, 'Set-asides it works')
        self.assertNotContains(page, reverse('quote:agent_rfq_toggle'))
        self.assertNotContains(page, reverse('quote:agent_rfq_set_asides'))
        self.assertContains(page, reverse('quote:agent_rfq_baseline'))
        drawer = self.client.get(reverse('quote:agent_rfq_plan', args=[self.p.pk]))
        self.assertContains(drawer, 'rfq@capable.example')
        resp = self.client.post(reverse('quote:agent_rfq_rate', args=[self.p.pk]), {'rating': 'correct'})
        self.assertEqual(resp.json()['label'], 'Correct')
        self.p.refresh_from_db()
        self.assertEqual(self.p.rated_by, self.rep)
        resp = self.client.post(reverse('quote:agent_rfq_baseline'),
                                {'day': self.today.isoformat(), 'team_rfqs': '5', 'days': '30'})
        self.assertRedirects(resp, reverse('quote:agent_rfqs') + '?days=30', fetch_redirect_response=False)
        baseline = QuoteAgentBaseline.objects.get()
        self.assertEqual((baseline.team_rfqs, baseline.entered_by), (5, self.rep))
        export = self.client.get(reverse('quote:agent_rfq_export'))
        self.assertEqual(export.status_code, 200)
        self.assertIn('SPE7M227T0455', export.content.decode('utf-8-sig'))

    def test_quotes_users_cannot_switch_it_or_change_its_scope(self):
        self.client.force_login(self.rep)
        toggle = reverse('quote:agent_rfq_toggle')
        scope = app_settings.get('agent_rfq_set_asides')
        enabled_at = app_settings.get('agent_rfq_enabled_at')
        changes = QuoteSettingChange.objects.count()
        # on -> off is refused
        self.assertEqual(self.client.post(toggle, {'on': '0'}).status_code, 403)
        self.assertTrue(app_settings.get('agent_rfq_enabled'))
        self.assertEqual(app_settings.get('agent_rfq_enabled_at'), enabled_at)
        self.assertEqual(QuoteSettingChange.objects.count(), changes)
        # off -> on is refused too
        app_settings.set_value('agent_rfq_enabled', False, self.user)
        changes = QuoteSettingChange.objects.count()
        self.assertEqual(self.client.post(toggle, {'on': '1'}).status_code, 403)
        self.assertFalse(app_settings.get('agent_rfq_enabled'))
        self.assertEqual(app_settings.get('agent_rfq_enabled_at'), enabled_at)
        self.assertEqual(QuoteSettingChange.objects.count(), changes)
        # and so is the set-aside scope
        self.assertNotEqual(scope, ('A', 'R'))
        self.assertEqual(self.client.post(reverse('quote:agent_rfq_set_asides'),
                                          {'set_aside': ['R', 'A']}).status_code, 403)
        self.assertEqual(app_settings.get('agent_rfq_set_asides'), scope)
        self.assertEqual(QuoteSettingChange.objects.count(), changes)

    def test_users_without_the_quotes_grant_are_turned_away(self):
        outsider = User.objects.create_user('outsider', password='x')
        AppPermission.objects.create(user=outsider, app_name=AppRegistry.objects.get(app_name='quote'),
                                     has_access=False)
        for who in (outsider, User.objects.create_user('nogrant', password='x')):
            self.client.force_login(who)
            for method, url, data in (
                ('get', reverse('quote:agent_rfqs'), None),
                ('get', reverse('quote:agent_rfq_plan', args=[self.p.pk]), None),
                ('get', reverse('quote:agent_rfq_export'), None),
                ('post', reverse('quote:agent_rfq_rate', args=[self.p.pk]), {'rating': 'correct'}),
                ('post', reverse('quote:agent_rfq_baseline'), {'day': self.today.isoformat(), 'team_rfqs': '5'}),
            ):
                resp = getattr(self.client, method)(url, data)
                self.assertEqual(resp.status_code, 302, (who.username, url))
                self.assertIn(reverse('permission_denied'), resp['Location'])
        self.p.refresh_from_db()
        self.assertEqual(self.p.rating, '')
        self.assertFalse(QuoteAgentBaseline.objects.exists())

    def test_toggle_is_post_only_and_needs_csrf(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('quote:agent_rfq_toggle')).status_code, 405)
        strict = self.client_class(enforce_csrf_checks=True)
        strict.force_login(self.user)
        self.assertEqual(strict.post(reverse('quote:agent_rfq_toggle'), {'on': '0'}).status_code, 403)
        self.assertTrue(app_settings.get('agent_rfq_enabled'))

    def test_empty_range_tells_quotes_users_who_can_turn_it_on(self):
        app_settings.set_value('agent_rfq_set_asides', ['A'], self.user)   # filters out the fixture's R plan
        self.client.force_login(self.rep)
        page = self.client.get(reverse('quote:agent_rfqs'))
        self.assertContains(page, 'Nothing yet for this range. A superuser can turn it on;')
        self.assertNotContains(page, reverse('quote:agent_rfq_toggle'))
        self.client.force_login(self.user)
        page = self.client.get(reverse('quote:agent_rfqs'))
        self.assertContains(page, 'Nothing yet for this range. Turn it on;')
        self.assertNotContains(page, 'A superuser can turn it on')
        self.assertContains(page, reverse('quote:agent_rfq_toggle'))

    def test_page_drawer_toggle_baseline_rate_export(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse('quote:agent_rfqs'))
        self.assertContains(page, 'RFQs it would send')
        self.assertContains(page, 'Capable Co')
        self.assertContains(self.client.get(reverse('quote:agent')), 'Phase 1')
        drawer = self.client.get(reverse('quote:agent_rfq_plan', args=[self.p.pk]))
        self.assertContains(drawer, 'RFQ SPE7M227T0455 - STATZ Corporation')
        self.assertContains(drawer, 'rfq@capable.example')

        self.client.post(reverse('quote:agent_rfq_baseline'), {'day': self.today.isoformat(), 'team_rfqs': '12'})
        self.assertEqual(QuoteAgentBaseline.objects.get().team_rfqs, 12)
        resp = self.client.post(reverse('quote:agent_rfq_rate', args=[self.p.pk]), {'rating': 'correct'})
        self.assertEqual(resp.json()['label'], 'Correct')
        csv_text = self.client.get(reverse('quote:agent_rfq_export')).content.decode('utf-8-sig')
        self.assertIn('SPE7M227T0455', csv_text)
        self.assertIn('Capable Co', csv_text)

        self.client.post(reverse('quote:agent_rfq_set_asides'), {'set_aside': ['R', 'A']})
        self.assertEqual(app_settings.get('agent_rfq_set_asides'), ('A', 'R'))
        self.client.post(reverse('quote:agent_rfq_set_asides'), {})
        self.assertEqual(app_settings.get('agent_rfq_set_asides'), ('A', 'R'))   # nothing ticked is refused
        self.assertContains(self.client.get(reverse('quote:agent_rfqs')), 'Set-asides it works')

        toggle, back = reverse('quote:agent_rfq_toggle'), reverse('quote:agent_rfqs') + '?days=30'
        first_on = app_settings.get('agent_rfq_enabled_at')
        self.assertIsNotNone(first_on)

        resp = self.client.post(toggle, {'on': '0', 'days': '30'})
        self.assertRedirects(resp, back, fetch_redirect_response=False)
        self.assertFalse(app_settings.get('agent_rfq_enabled'))
        self.assertEqual(app_settings.get('agent_rfq_enabled_at'), first_on)   # off keeps the old cutoff
        off = QuoteSettingChange.objects.filter(key='agent_rfq_enabled').latest('pk')
        self.assertEqual((off.old_value, off.new_value, off.changed_by), ('true', 'false', self.user))

        later = timezone.now() + timedelta(hours=1)
        # Only app_settings' clock moves; the session/auth middleware keeps the real one.
        with patch.object(app_settings, 'timezone') as clock:
            clock.now.return_value = later
            resp = self.client.post(toggle, {'on': '1', 'days': '30'})
        self.assertRedirects(resp, back, fetch_redirect_response=False)
        self.assertTrue(app_settings.get('agent_rfq_enabled'))
        on = QuoteSettingChange.objects.filter(key='agent_rfq_enabled').latest('pk')
        self.assertEqual((on.old_value, on.new_value, on.changed_by), ('false', 'true', self.user))
        self.assertEqual(on.changed_at, later)
        self.assertEqual(app_settings.get('agent_rfq_enabled_at'), later)       # on moves the cutoff
        self.assertGreater(later, first_on)
