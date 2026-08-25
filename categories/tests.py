from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError
from django.test import SimpleTestCase, TestCase

from categories.defaults import ensure_default_categories
from categories.forms import CategoryForm
from categories.models import Category, CategoryRule
from categories.normalization import normalize_description
from categories.rules import match_category
from households.services import ensure_household_for_user

User = get_user_model()


class CategoryModelTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='test@example.com',
            password='password123'
        )
        self.household = ensure_household_for_user(self.user)

    def test_category_creation(self):
        category = Category.objects.create(
            user=self.user,
            household=self.household,
            name='Alimentação',
            type=Category.EXPENSE,
            color='#FF0000',
            budget=1500.00,
        )
        self.assertEqual(category.name, 'Alimentação')
        self.assertEqual(category.type, Category.EXPENSE)
        self.assertEqual(category.budget, 1500.00)
        self.assertEqual(str(category), 'Alimentação (Despesa)')

    def test_category_default_budget(self):
        category = Category.objects.create(
            user=self.user,
            household=self.household,
            name='Farmácia',
            type=Category.EXPENSE,
        )
        self.assertEqual(category.budget, 0.00)

    def test_unique_household_constraint(self):
        Category.objects.create(
            user=self.user,
            household=self.household,
            name='Alimentação',
            type=Category.EXPENSE
        )
        with self.assertRaises(IntegrityError):
            Category.objects.create(
                user=self.user,
                household=self.household,
                name='Alimentação',
                type=Category.EXPENSE
            )

    def test_different_types_same_name_allowed(self):
        Category.objects.create(
            user=self.user,
            household=self.household,
            name='Salário',
            type=Category.INCOME
        )
        # Should NOT raise IntegrityError
        Category.objects.create(
            user=self.user,
            household=self.household,
            name='Salário',
            type=Category.EXPENSE
        )
        self.assertEqual(Category.objects.filter(name='Salário').count(), 2)


class CategoryFormTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='hank@example.com',
            password='pass123',
        )
        self.household = ensure_household_for_user(self.user)

    def _valid_data(self, name='Transporte', tx_type=Category.EXPENSE):
        return {'name': name, 'type': tx_type, 'color': '#10b981', 'icon': ''}

    def test_valid_data_passes(self):
        form = CategoryForm(data=self._valid_data())
        self.assertTrue(form.is_valid(), form.errors)

    def test_name_required(self):
        data = self._valid_data()
        data['name'] = ''
        form = CategoryForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertIn('name', form.errors)

    def test_type_required(self):
        data = self._valid_data()
        data['type'] = ''
        form = CategoryForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertIn('type', form.errors)

    def test_household_constraint_raises_validation_error_via_model(self):
        # First save is fine
        Category.objects.create(
            user=self.user,
            household=self.household,
            name='Lazer',
            type=Category.EXPENSE,
        )
        duplicate = Category(
            user=self.user,
            household=self.household,
            name='Lazer',
            type=Category.EXPENSE,
        )
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            duplicate.full_clean()


class CategoryViewTest(TestCase):
    """8.2.2 + 8.2.3 — list filtering and CRUD for categories."""

    def setUp(self):
        self.user = User.objects.create_user(email='carol@example.com', password='pass123')
        self.other_user = User.objects.create_user(email='dave@example.com', password='pass123')
        self.household = ensure_household_for_user(self.user)
        self.other_household = ensure_household_for_user(self.other_user)
        self.client.login(username='carol@example.com', password='pass123')

        self.category = Category.objects.create(
            user=self.user,
            household=self.household,
            name='Lazer',
            type=Category.EXPENSE,
        )
        self.other_category = Category.objects.create(
            user=self.user,
            household=self.other_household,
            name='Salário',
            type=Category.INCOME,
        )

    def test_category_list_is_scoped_by_household(self):
        response = self.client.get('/categories/')
        self.assertEqual(response.status_code, 200)
        categories = list(response.context['categories'])
        self.assertIn(self.category, categories)
        self.assertNotIn(self.other_category, categories)

    def test_create_category(self):
        response = self.client.post('/categories/novo/', {
            'name': 'Transporte',
            'type': Category.EXPENSE,
            'color': '#10b981',
            'icon': '',
        })
        self.assertRedirects(response, '/categories/')
        category = Category.objects.get(user=self.user, name='Transporte')
        self.assertEqual(category.household, self.household)

    def test_update_category(self):
        response = self.client.post(f'/categories/{self.category.pk}/editar/', {
            'name': 'Lazer Atualizado',
            'type': Category.EXPENSE,
            'color': '#10b981',
            'icon': '',
        })
        self.assertRedirects(response, '/categories/')
        self.category.refresh_from_db()
        self.assertEqual(self.category.name, 'Lazer Atualizado')

    def test_create_category_with_revoked_membership_shows_form_error(self):
        with patch(
            'households.validators.has_active_household_membership',
            return_value=False,
        ):
            response = self.client.post('/categories/novo/', {
                'name': 'Categoria bloqueada',
                'type': Category.EXPENSE,
                'color': '#10b981',
                'icon': '',
            })

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].non_field_errors())
        self.assertFalse(Category.objects.filter(name='Categoria bloqueada').exists())

    def test_update_category_with_revoked_membership_preserves_data(self):
        with patch(
            'households.validators.has_active_household_membership',
            return_value=False,
        ):
            response = self.client.post(f'/categories/{self.category.pk}/editar/', {
                'name': 'Categoria bloqueada',
                'type': Category.EXPENSE,
                'color': '#10b981',
                'icon': '',
            })

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].non_field_errors())
        self.category.refresh_from_db()
        self.assertEqual(self.category.name, 'Lazer')

    def test_delete_category(self):
        response = self.client.post(f'/categories/{self.category.pk}/excluir/')
        self.assertRedirects(response, '/categories/')
        self.assertFalse(Category.objects.filter(pk=self.category.pk).exists())

    def test_cannot_update_category_from_other_household(self):
        response = self.client.post(f'/categories/{self.other_category.pk}/editar/', {
            'name': 'Hackeada',
            'type': Category.INCOME,
            'color': '#10b981',
            'icon': '',
        })
        self.assertEqual(response.status_code, 404)

    def test_cannot_delete_category_from_other_household(self):
        response = self.client.post(f'/categories/{self.other_category.pk}/excluir/')
        self.assertEqual(response.status_code, 404)


class NormalizeDescriptionTest(SimpleTestCase):
    """The bank writes a sentence; a rule needs the merchant inside it."""

    def test_drops_the_debit_purchase_prefix(self):
        self.assertEqual(
            normalize_description('Compra no débito - EXTRABOM  GLORIA'),
            'EXTRABOM GLORIA',
        )

    def test_keeps_only_the_counterpart_name_of_a_pix_transfer(self):
        description = (
            'Transferência enviada pelo Pix - MARIANA PONTINI CORREA '
            '- •••.957.047-•• - BCO BRADESCO S.A. (0237) '
            'Agência: 3899 Conta: 331718-8'
        )

        self.assertEqual(
            normalize_description(description), 'MARIANA PONTINI CORREA'
        )

    def test_keeps_only_the_company_name_of_an_incoming_pix(self):
        description = (
            'Transferência recebida pelo Pix - DMAIS SOLUCOES LTDA '
            '- 45.747.859/0001-05 - SICOOB COOPERMAIS Agência: 3008'
        )

        self.assertEqual(
            normalize_description(description), 'DMAIS SOLUCOES LTDA'
        )

    def test_drops_a_trailing_parenthetical_note(self):
        description = (
            'Transferência enviada pelo Pix - LUDSON FRANCISCO DUTRA CORREA '
            '(Transferência enviada)'
        )

        self.assertEqual(
            normalize_description(description), 'LUDSON FRANCISCO DUTRA CORREA'
        )

    def test_drops_the_settled_invoice_prefix(self):
        self.assertEqual(
            normalize_description('Pagamento de boleto efetuado - QUALISAUDE'),
            'QUALISAUDE',
        )

    def test_keeps_a_description_that_carries_no_known_prefix(self):
        self.assertEqual(
            normalize_description('Pagamento de fatura'), 'PAGAMENTO DE FATURA'
        )

    def test_normalizes_case_accents_and_repeated_spaces(self):
        self.assertEqual(
            normalize_description('  Açougue   Mix  '), 'ACOUGUE MIX'
        )

    def test_cuts_a_prefix_separated_by_a_pipe(self):
        """Open Finance brings four banks, and they do not agree on a separator."""
        self.assertEqual(
            normalize_description('Transferência enviada|LUDSON FRANCISCO'),
            'LUDSON FRANCISCO',
        )
        self.assertEqual(
            normalize_description('Compra no débito|EXTRABOM GLORIA'),
            'EXTRABOM GLORIA',
        )
        self.assertEqual(
            normalize_description('Transferência Recebida|ERICKA FERREIRA'),
            'ERICKA FERREIRA',
        )

    def test_cuts_a_prefix_that_carries_no_separator_at_all(self):
        self.assertEqual(
            normalize_description('Pix recebido MARIANA PONTINI'), 'MARIANA PONTINI'
        )
        self.assertEqual(
            normalize_description('Pix enviado JOAO ANTONIO'), 'JOAO ANTONIO'
        )

    def test_keeps_the_first_meaningful_part_of_a_doubled_prefix(self):
        self.assertEqual(
            normalize_description(
                'Pagamento efetuado - Pagamento Fatura - BANCO ALGUM'
            ),
            'PAGAMENTO FATURA',
        )

    def test_drops_a_document_number_that_leads_the_counterpart(self):
        self.assertEqual(
            normalize_description('Transferência enviada|04.193.879/0001-96 MULTIDISPLAY LTDA'),
            'MULTIDISPLAY LTDA',
        )

    def test_still_reads_the_nubank_shapes_it_already_knew(self):
        self.assertEqual(
            normalize_description('Compra no débito - EXTRABOM  GLORIA'),
            'EXTRABOM GLORIA',
        )
        self.assertEqual(
            normalize_description(
                'Transferência enviada pelo Pix - MARIANA PONTINI CORREA '
                '- •••.957.047-•• - BCO BRADESCO S.A. (0237)'
            ),
            'MARIANA PONTINI CORREA',
        )

    def test_returns_empty_for_content_that_carries_no_name(self):
        for value in ('', '   ', 'Compra no débito - '):
            with self.subTest(value=value):
                self.assertEqual(normalize_description(value), '')


class CategoryRuleModelTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='rules@example.com', password='password123'
        )
        self.household = ensure_household_for_user(self.user)
        self.market = Category.objects.create(
            user=self.user,
            household=self.household,
            name='Mercado',
            type=Category.EXPENSE,
        )

    def test_stores_the_pattern_already_normalized(self):
        rule = CategoryRule.objects.create(
            user=self.user,
            household=self.household,
            category=self.market,
            pattern='Compra no débito - Extrabom  Gloria',
        )
        rule.refresh_from_db()

        self.assertEqual(rule.pattern, 'EXTRABOM GLORIA')

    def test_refuses_a_second_rule_for_the_same_pattern_in_one_household(self):
        CategoryRule.objects.create(
            user=self.user,
            household=self.household,
            category=self.market,
            pattern='EXTRABOM GLORIA',
        )

        with self.assertRaises(IntegrityError):
            CategoryRule.objects.create(
                user=self.user,
                household=self.household,
                category=self.market,
                pattern='EXTRABOM GLORIA',
            )

    def test_refuses_a_category_that_belongs_to_another_household(self):
        stranger = User.objects.create_user(
            email='stranger@example.com', password='password123'
        )
        other_household = ensure_household_for_user(stranger)
        foreign = Category.objects.create(
            user=stranger,
            household=other_household,
            name='Mercado',
            type=Category.EXPENSE,
        )

        rule = CategoryRule(
            user=self.user,
            household=self.household,
            category=foreign,
            pattern='EXTRABOM GLORIA',
        )

        with self.assertRaises(ValidationError):
            rule.full_clean()

    def test_refuses_an_empty_pattern(self):
        rule = CategoryRule(
            user=self.user,
            household=self.household,
            category=self.market,
            pattern='Compra no débito - ',
        )

        with self.assertRaises(ValidationError):
            rule.full_clean()


class MatchCategoryTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='match@example.com', password='password123'
        )
        self.household = ensure_household_for_user(self.user)
        self.market = self._category('Mercado', Category.EXPENSE)
        self.restaurant = self._category('Restaurante', Category.EXPENSE)
        self.salary = self._category('Salário', Category.INCOME)

    def test_matches_a_merchant_written_inside_a_longer_description(self):
        self._rule('RESTAURANTE PERFIL', self.restaurant)

        matched = match_category(
            household=self.household,
            description='Compra no débito - RESTAURANTE PERFIL CE',
            transaction_type=Category.EXPENSE,
        )

        self.assertEqual(matched, self.restaurant)

    def test_prefers_the_most_specific_pattern_when_two_rules_match(self):
        self._rule('SAO CAMILO', self.market)
        self._rule('SAO CAMILO COMERCIO', self.restaurant)

        matched = match_category(
            household=self.household,
            description='Compra no débito - SAO CAMILO COMERCIO DE',
            transaction_type=Category.EXPENSE,
        )

        self.assertEqual(matched, self.restaurant)

    def test_ignores_a_rule_whose_category_has_the_other_type(self):
        self._rule('DMAIS SOLUCOES LTDA', self.market)

        matched = match_category(
            household=self.household,
            description='Transferência recebida pelo Pix - DMAIS SOLUCOES LTDA',
            transaction_type=Category.INCOME,
        )

        self.assertIsNone(matched)

    def test_never_matches_a_rule_from_another_household(self):
        stranger = User.objects.create_user(
            email='stranger-match@example.com', password='password123'
        )
        other_household = ensure_household_for_user(stranger)
        foreign_category = Category.objects.create(
            user=stranger,
            household=other_household,
            name='Mercado',
            type=Category.EXPENSE,
        )
        CategoryRule.objects.create(
            user=stranger,
            household=other_household,
            category=foreign_category,
            pattern='EXTRABOM GLORIA',
        )

        matched = match_category(
            household=self.household,
            description='Compra no débito - EXTRABOM GLORIA',
            transaction_type=Category.EXPENSE,
        )

        self.assertIsNone(matched)

    def test_returns_none_when_nothing_was_ever_taught(self):
        matched = match_category(
            household=self.household,
            description='Compra no débito - LUGAR NUNCA VISTO',
            transaction_type=Category.EXPENSE,
        )

        self.assertIsNone(matched)

    def _category(self, name, type_):
        return Category.objects.create(
            user=self.user, household=self.household, name=name, type=type_
        )

    def _rule(self, pattern, category):
        return CategoryRule.objects.create(
            user=self.user,
            household=self.household,
            category=category,
            pattern=pattern,
        )


class DefaultCategoriesTest(TestCase):
    """Seeding is an explicit act, never a side effect of resolving a Lar.

    Matching by name is only safe because nothing re-runs it behind the user:
    a category they later rename must not reappear beside its new name. It also
    keeps fourteen writes and fourteen sync receipts out of the locked bootstrap
    path that every authenticated request goes through.
    """

    def setUp(self):
        self.user = User.objects.create_user(
            email='defaults@example.com', password='password123'
        )
        self.household = ensure_household_for_user(self.user)

    def test_resolving_a_household_seeds_nothing_on_its_own(self):
        self.assertFalse(
            Category.objects.filter(household=self.household).exists()
        )

    def test_seeding_leaves_a_household_ready_to_classify(self):
        ensure_default_categories(household=self.household, user=self.user)

        names = set(
            Category.objects.filter(household=self.household).values_list(
                'name', flat=True
            )
        )
        self.assertIn('Mercado', names)
        self.assertIn('Salário', names)
        self.assertIn('Transferência entre contas', names)

    def test_the_transfer_category_is_the_only_one_marked_as_transfer(self):
        ensure_default_categories(household=self.household, user=self.user)

        marked = list(
            Category.objects.filter(
                household=self.household, is_transfer=True
            ).values_list('name', flat=True)
        )

        self.assertEqual(marked, ['Transferência entre contas'])

    def test_seeding_again_creates_nothing_and_touches_nothing(self):
        ensure_default_categories(household=self.household, user=self.user)
        before = list(
            Category.objects.filter(household=self.household)
            .order_by('pk')
            .values_list('pk', 'name', 'sync_version')
        )

        created = ensure_default_categories(household=self.household, user=self.user)

        after = list(
            Category.objects.filter(household=self.household)
            .order_by('pk')
            .values_list('pk', 'name', 'sync_version')
        )
        self.assertEqual(created, [])
        self.assertEqual(before, after)

    def test_seeding_leaves_a_name_the_household_already_uses_alone(self):
        Category.objects.create(
            user=self.user,
            household=self.household,
            name='Mercado',
            type=Category.EXPENSE,
        )

        created = ensure_default_categories(household=self.household, user=self.user)

        self.assertNotIn('Mercado', created)
        self.assertIn('Transferência entre contas', created)
        self.assertEqual(
            Category.objects.filter(
                household=self.household, name='Mercado'
            ).count(),
            1,
        )

    def test_the_command_seeds_every_active_household(self):
        call_command('seed_default_categories', verbosity=0)

        self.assertTrue(
            Category.objects.filter(
                household=self.household, name='Transferência entre contas'
            ).exists()
        )
