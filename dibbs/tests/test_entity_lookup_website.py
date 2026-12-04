"""Website link on the SAM CAGE lookup page (/dibbs/entity/cage/<cage>/)."""
import re
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

URL = reverse('dibbs:entity_cage_lookup', args=['52497'])
WEBSITE_ROW_RE = re.compile(
    r'<div class="field-label">Website</div>\s*<div class="field-value">(.*?)</div>', re.S,
)
ANCHOR_RE = re.compile(r'<a href="([^"]*)" target="_blank" rel="noopener noreferrer"[^>]*>(.*?)</a>', re.S)


def _record(entity_url):
    return SimpleNamespace(
        fetch_error=False,
        days_since_fetch=0,
        cage_code='52497',
        raw_json={'found': True, 'cage_code': '52497', 'legal_name': 'Acme', 'entity_url': entity_url},
    )


@patch('dibbs.views.entity_lookup.get_or_fetch_cage')
class EntityLookupWebsiteTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user('rep'))

    def _website_row(self, fetch, entity_url):
        fetch.return_value = _record(entity_url)
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        match = WEBSITE_ROW_RE.search(resp.content.decode())
        return match.group(1) if match else None

    def _link(self, fetch, entity_url):
        """Return (href, text) of the Website anchor, or None when not linked."""
        row = self._website_row(fetch, entity_url)
        self.assertIsNotNone(row, 'Website row missing')
        m = ANCHOR_RE.search(row)
        return (m.group(1), m.group(2).strip()) if m else None

    def _plain_text(self, fetch, entity_url):
        row = self._website_row(fetch, entity_url)
        self.assertIsNotNone(row, 'Website row missing')
        self.assertNotIn('<a ', row)
        return row.strip()

    # ── linked ──

    def test_full_https_url_is_not_double_prefixed(self, fetch):
        # The reported bug: href rendered as http://https://supplier.example
        self.assertEqual(
            self._link(fetch, 'https://supplier.example'),
            ('https://supplier.example', 'https://supplier.example'),
        )

    def test_full_http_url_kept(self, fetch):
        self.assertEqual(
            self._link(fetch, 'http://supplier.example'),
            ('http://supplier.example', 'http://supplier.example'),
        )

    def test_mixed_case_scheme_normalized(self, fetch):
        self.assertEqual(
            self._link(fetch, 'HTTPS://Supplier.example'),
            ('https://Supplier.example', 'HTTPS://Supplier.example'),
        )

    def test_bare_hostname_gets_https(self, fetch):
        self.assertEqual(
            self._link(fetch, 'www.supplier.example'),
            ('https://www.supplier.example', 'www.supplier.example'),
        )

    def test_bare_hostname_with_port(self, fetch):
        self.assertEqual(
            self._link(fetch, 'supplier.example:8443/x'),
            ('https://supplier.example:8443/x', 'supplier.example:8443/x'),
        )

    def test_protocol_relative(self, fetch):
        self.assertEqual(
            self._link(fetch, '//supplier.example/home'),
            ('https://supplier.example/home', '//supplier.example/home'),
        )

    def test_surrounding_whitespace_trimmed(self, fetch):
        self.assertEqual(
            self._link(fetch, '  https://supplier.example  '),
            ('https://supplier.example', 'https://supplier.example'),
        )

    def test_path_query_fragment_preserved_and_escaped(self, fetch):
        self.assertEqual(
            self._link(fetch, 'https://supplier.example/a/b?x=1&y=2#top'),
            ('https://supplier.example/a/b?x=1&amp;y=2#top', 'https://supplier.example/a/b?x=1&amp;y=2#top'),
        )

    # ── shown as text only ──

    def test_unsafe_or_malformed_values_not_linked(self, fetch):
        for value in [
            'javascript:alert(1)',
            'data:text/html,hi',
            'https//supplier.example',
            'https:/supplier.example',
            'https://',
            'https://supplier .example',
            'https://supplier.example\\@evil.example',
            'https://user:pass@supplier.example',
            'supplier',
        ]:
            with self.subTest(value=value):
                self.assertIsNone(self._link(fetch, value))

    def test_unsafe_value_is_escaped_text(self, fetch):
        self.assertEqual(
            self._plain_text(fetch, 'javascript:alert("x")'), 'javascript:alert(&quot;x&quot;)',
        )

    # ── omitted ──

    def test_blank_and_non_string_omit_row(self, fetch):
        for value in [None, '', '   ', 123, ['https://supplier.example']]:
            with self.subTest(value=value):
                self.assertIsNone(self._website_row(fetch, value))

    # ── JSON contract unchanged ──

    def test_json_website_stays_raw(self, fetch):
        fetch.return_value = _record(' www.supplier.example ')
        resp = self.client.get(URL, {'fmt': 'json'})
        self.assertEqual(resp.json()['website'], 'www.supplier.example')
