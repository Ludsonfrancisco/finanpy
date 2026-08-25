"""What the panel must keep saying, and in what order.

This contract replaced the R3.2 one deliberately. That version encoded a panel
of eight competing modules with a category donut; direction A answers three
questions in sequence — how much left, where it went, whether it is improving —
and everything else sits below them.
"""

import re
from pathlib import Path

from django.test import SimpleTestCase

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = PROJECT_ROOT / 'templates' / 'dashboard' / 'index.html'


class DashboardHierarchyTest(SimpleTestCase):
    def setUp(self):
        self.template = DASHBOARD.read_text(encoding='utf-8')

    def test_the_three_questions_come_before_everything_else(self):
        sections = (
            'context',
            'owner',
            'spending',
            'where',
            'trend',
            'commitments',
            'recent',
        )
        positions = [
            self.template.index(f'data-dashboard-section="{section}"')
            for section in sections
        ]

        self.assertEqual(positions, sorted(positions))

    def test_the_headline_is_what_was_spent_against_what_came_in(self):
        self.assertIn('Vocês gastaram', self.template)
        self.assertIn('{{ monthly_expenses|floatformat:"2g" }}', self.template)
        self.assertIn('que entraram', self.template)
        self.assertIn('Sobrou', self.template)

    def test_where_the_money_went_is_a_ranked_list_not_a_donut(self):
        self.assertIn('Onde foi', self.template)
        self.assertIn('{% for item in expenses_by_category %}', self.template)
        self.assertNotIn('categoryDonutChart', self.template)

    def test_what_is_unclassified_is_confronted_not_hidden(self):
        self.assertIn('{% if pending_count %}', self.template)
        self.assertIn('sem categoria', self.template)
        self.assertIn("{% url 'transactions:classify' %}", self.template)

    def test_transfers_are_named_as_money_that_only_changed_accounts(self):
        self.assertIn('Entre suas contas', self.template)
        self.assertIn('{{ transfers_total|floatformat:"2g" }}', self.template)

    def test_one_month_of_data_shows_an_empty_state_rather_than_a_trend(self):
        self.assertIn('{% if months_with_data > 1 %}', self.template)
        self.assertIn('Um mês não vira tendência', self.template)

    def test_the_ways_out_of_the_panel_stay_available(self):
        for value in (
            "{% url 'transactions:import_ofx' %}",
            "{% url 'transactions:list' %}",
            "{% url 'transactions:classify' %}",
            'daily_burn_rate',
        ):
            with self.subTest(value=value):
                self.assertIn(value, self.template)

    def test_uses_design_tokens_without_structural_hex_or_glow(self):
        self.assertNotRegex(self.template, r'#[0-9A-Fa-f]{3,8}\b')
        self.assertNotIn('bg-gradient-', self.template)
        self.assertNotIn('shadow-glow-', self.template)
        self.assertNotRegex(self.template, r'(?i)\b(?:purple|violet)\b')
        for utility in (
            'bg-lar-surface',
            'bg-lar-card',
            'border-lar-border',
            'text-lar-textPrimary',
            'text-lar-textSecondary',
        ):
            with self.subTest(utility=utility):
                self.assertIn(utility, self.template)

    def test_negative_free_cash_balance_uses_danger_token(self):
        conditional = (
            "{% if free_cash_balance >= 0 %}text-lar-textPrimary"
            "{% else %}text-danger-light{% endif %}"
        )
        self.assertIn(conditional, self.template)

    def test_visible_monetary_values_require_grouped_pt_br_format(self):
        monetary_values = re.findall(r'R\$&nbsp;{{[^}\r\n]+}}', self.template)

        self.assertGreater(len(monetary_values), 0)
        for monetary_value in monetary_values:
            with self.subTest(monetary_value=monetary_value):
                self.assertRegex(monetary_value, r'\|floatformat:"2g"\s*}}$')
