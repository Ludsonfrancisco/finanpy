from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from households.services import ensure_household_for_user

User = get_user_model()


class UserManagerTest(TestCase):
    def test_create_user_sets_email(self):
        user = User.objects.create_user(email='alice@example.com', password='pass123')
        self.assertEqual(user.email, 'alice@example.com')
        self.assertTrue(user.check_password('pass123'))
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)

    def test_create_user_normalises_email(self):
        user = User.objects.create_user(email='alice@EXAMPLE.COM', password='pass123')
        self.assertEqual(user.email, 'alice@example.com')

    def test_create_user_without_email_raises_value_error(self):
        with self.assertRaises(ValueError):
            User.objects.create_user(email='', password='pass123')

    def test_create_user_with_none_email_raises_value_error(self):
        with self.assertRaises(ValueError):
            User.objects.create_user(email=None, password='pass123')

    def test_create_superuser_sets_staff_and_superuser(self):
        user = User.objects.create_superuser(email='admin@example.com', password='admin123')
        self.assertTrue(user.is_staff)
        self.assertTrue(user.is_superuser)

    def test_create_superuser_is_saved_to_db(self):
        User.objects.create_superuser(email='admin@example.com', password='admin123')
        self.assertEqual(User.objects.filter(email='admin@example.com').count(), 1)

    def test_str_returns_email(self):
        user = User.objects.create_user(email='bob@example.com', password='pass')
        self.assertEqual(str(user), 'bob@example.com')


class LoginPageBrandingTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='casal.login@example.com',
            password='strong-password-123',
        )
        ensure_household_for_user(self.user)

    def test_login_page_uses_planner_visual_brand_and_favicon(self):
        response = self.client.get(reverse('users:login'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')
        self.assertIn('Lar Finance', html)
        self.assertIn('Entrar', html)
        self.assertIn('planner.css', html)
        self.assertIn('planner-fonts.css', html)
        self.assertIn('favicon.svg', html)
        self.assertIn('favicon.ico', html)
        self.assertIn('apple-touch-icon.png', html)
        self.assertIn('p-auth-shell', html)
        self.assertIn('A conta do mês, sem planilhas soltas.', html)
        self.assertNotIn('cdn.tailwindcss.com', html)
        self.assertNotRegex(html, r'(?i)\b(?:purple|violet)\b')

    def test_login_form_authenticates_and_redirects_to_planner(self):
        login_url = reverse('users:login')
        ok_resp = self.client.post(
            login_url,
            {'username': 'casal.login@example.com', 'password': 'strong-password-123'},
        )
        self.assertRedirects(ok_resp, '/plano/')

        self.client.logout()
        bad_resp = self.client.post(
            login_url,
            {'username': 'casal.login@example.com', 'password': 'wrong-password'},
        )
        self.assertEqual(bad_resp.status_code, 200)
        self.assertIn('p-auth-error', bad_resp.content.decode('utf-8'))

    def test_favicon_route_and_authenticated_topbar_logo(self):
        fav_resp = self.client.get('/favicon.ico')
        self.assertEqual(fav_resp.status_code, 301)
        self.assertEqual(fav_resp['Location'], '/static/img/favicon.ico')

        self.client.force_login(self.user)
        planner_resp = self.client.get(reverse('planner:month'))
        self.assertEqual(planner_resp.status_code, 200)
        html = planner_resp.content.decode('utf-8')
        self.assertIn('favicon.svg', html)
        self.assertIn('p-brand-mark', html)
