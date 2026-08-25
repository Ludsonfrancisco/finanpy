"""The probe reports the shape of a response, never its contents.

Guessing an API's field names is how you ship code that silently reads the
wrong number. Observing them is cheap — but the observation must be safe to
paste into a conversation, so values never leave the machine.
"""

from django.test import SimpleTestCase

from openfinance.shape import describe


class DescribeShapeTest(SimpleTestCase):
    def test_reports_names_and_types_instead_of_values(self):
        lines = describe(
            {'id': 'acc-9f3', 'balance': 1234.56, 'name': 'Conta Corrente'}
        )

        report = '\n'.join(lines)
        self.assertIn('id: str', report)
        self.assertIn('balance: float', report)
        self.assertIn('name: str', report)
        self.assertNotIn('acc-9f3', report)
        self.assertNotIn('1234.56', report)
        self.assertNotIn('Conta Corrente', report)

    def test_walks_into_nested_objects(self):
        lines = describe({'creditData': {'limit': 500.0, 'level': 'GOLD'}})

        report = '\n'.join(lines)
        self.assertIn('creditData: object', report)
        self.assertIn('limit: float', report)
        self.assertNotIn('GOLD', report)

    def test_describes_a_list_by_its_first_item_and_its_length(self):
        lines = describe({'results': [{'id': 'tx-1'}, {'id': 'tx-2'}]})

        report = '\n'.join(lines)
        self.assertIn('results: list[2]', report)
        self.assertIn('id: str', report)
        self.assertNotIn('tx-1', report)

    def test_says_so_when_a_field_is_null_or_empty(self):
        lines = describe({'category': None, 'tags': []})

        report = '\n'.join(lines)
        self.assertIn('category: null', report)
        self.assertIn('tags: list[0]', report)

    def test_never_recurses_past_a_safe_depth(self):
        payload = current = {}
        for _ in range(12):
            current['child'] = {}
            current = current['child']

        lines = describe(payload)

        self.assertIn('…', '\n'.join(lines))
