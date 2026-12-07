import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

User = get_user_model()


class ProfileAndAuthTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="testuser",
            password="oldpassword123",
            first_name="Test",
            last_name="User",
            email="testuser@example.com",
            role="employee",
            gender="male",
        )
        self.other_user = User.objects.create_user(
            username="otheruser",
            password="password123",
            first_name="Other",
            last_name="Person",
            email="other@example.com",
            role="employee",
        )

    def test_unauthenticated_profile_redirects_to_login(self):
        response = self.client.get(reverse("profile"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)

    def test_user_can_view_profile(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("profile"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "accounts/profile.html")
        self.assertContains(response, "Test User")
        self.assertContains(response, "testuser@example.com")

    def test_user_can_update_profile(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse("profile"), {
            "first_name": "UpdatedName",
            "last_name": "NewSurname",
            "email": "updated.email@example.com",
            "gender": "female",
        })
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse("profile"))

        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "UpdatedName")
        self.assertEqual(self.user.last_name, "NewSurname")
        self.assertEqual(self.user.email, "updated.email@example.com")
        self.assertEqual(self.user.gender, "female")

    def test_profile_update_duplicate_email_fails(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse("profile"), {
            "first_name": "Test",
            "last_name": "User",
            "email": "other@example.com",  # Already belongs to other_user
            "gender": "male",
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already in use")
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "testuser@example.com")

    def test_password_reset_by_email_sends_email(self):
        mail.outbox.clear()
        response = self.client.post(reverse("password_reset"), {
            "email": "testuser@example.com",
        })
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse("password_reset_done"))

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, ["testuser@example.com"])
        self.assertIn("Reset", email.subject)
        self.assertIn("password-reset-confirm", email.body)

    def test_password_reset_by_username_sends_email(self):
        mail.outbox.clear()
        response = self.client.post(reverse("password_reset"), {
            "email": "testuser",  # Username lookup
        })
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse("password_reset_done"))

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, ["testuser@example.com"])

    def test_password_reset_confirm_and_complete(self):
        uid = urlsafe_base64_encode(force_bytes(self.user.pk))
        token = default_token_generator.make_token(self.user)

        confirm_url = reverse("password_reset_confirm", kwargs={"uidb64": uid, "token": token})

        # GET confirm page (follows Django session token redirect to .../set-password/)
        response = self.client.get(confirm_url, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "accounts/password_reset_confirm.html")

        # POST new password to the active session form URL
        post_url = response.redirect_chain[0][0]
        response = self.client.post(post_url, {
            "new_password1": "brandnewpassword456",
            "new_password2": "brandnewpassword456",
        })
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse("password_reset_complete"))

        # Verify password updated
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("brandnewpassword456"))


class MaintenanceModeTests(TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.flag_path = Path(self.tmp_dir.name) / "maintenance.flag"
        self.manager = User.objects.create_user(
            username="maint_mgr",
            password="password123",
            role="manager",
            first_name="Manager",
            last_name="Admin",
        )
        self.employee = User.objects.create_user(
            username="maint_emp",
            password="password123",
            role="employee",
            first_name="Regular",
            last_name="Staff",
        )

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_maintenance_mode_toggle_and_bypass(self):
        with override_settings(MAINTENANCE_FLAG_FILE=self.flag_path):
            # 1. Regular employee cannot access maintenance settings
            self.client.force_login(self.employee)
            self.assertEqual(self.client.get(reverse("maintenance_settings")).status_code, 403)

            # 2. Manager enables maintenance mode with custom message and ETA
            self.client.force_login(self.manager)
            resp = self.client.post(reverse("maintenance_settings"), {
                "action": "enable",
                "message": "Upgrading database tables now.",
                "eta": "15 minutes",
            })
            self.assertEqual(resp.status_code, 302)
            self.assertTrue(self.flag_path.exists())

            # 3. Manager still accesses site normally and sees active warning banner
            mgr_dash = self.client.get(reverse("manager_dashboard"))
            self.assertEqual(mgr_dash.status_code, 200)
            self.assertContains(mgr_dash, "Maintenance Mode is ON")

            # 4. Regular employee sees 503 Maintenance page and 503 JSON on API
            self.client.force_login(self.employee)
            emp_dash = self.client.get(reverse("dashboard"))
            self.assertEqual(emp_dash.status_code, 503)
            self.assertContains(emp_dash, "System Under Maintenance", status_code=503)
            self.assertContains(emp_dash, "Human Resource Management", status_code=503)
            self.assertContains(emp_dash, "Upgrading database tables now.", status_code=503)
            self.assertContains(emp_dash, "15 minutes", status_code=503)

            api_resp = self.client.get(reverse("ad_to_bs_api"))
            self.assertEqual(api_resp.status_code, 503)
            self.assertTrue(api_resp.json()["maintenance"])

            # 5. Exempt paths: login and iClock biometric endpoint stay accessible
            self.client.logout()
            login_resp = self.client.get(reverse("login"))
            self.assertEqual(login_resp.status_code, 200)

            iclock_resp = self.client.get(reverse("iclock_getrequest"))
            self.assertNotEqual(iclock_resp.status_code, 503)

            # 6. Manager turns OFF maintenance mode
            self.client.force_login(self.manager)
            disable_resp = self.client.post(reverse("maintenance_settings"), {"action": "disable"})
            self.assertEqual(disable_resp.status_code, 302)
            self.assertFalse(self.flag_path.exists())

            # 7. Employee regains normal access
            self.client.force_login(self.employee)
            self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_manual_empty_or_plain_text_flag_file(self):
        with override_settings(MAINTENANCE_FLAG_FILE=self.flag_path):
            # Empty file (`touch maintenance.flag`)
            self.flag_path.write_text("", encoding="utf-8")
            self.client.force_login(self.employee)
            resp = self.client.get(reverse("dashboard"))
            self.assertEqual(resp.status_code, 503)
            self.assertContains(resp, "System Under Maintenance", status_code=503)

            # Plain text file
            self.flag_path.write_text("Back at 4:30 PM!", encoding="utf-8")
            resp2 = self.client.get(reverse("dashboard"))
            self.assertEqual(resp2.status_code, 503)
            self.assertContains(resp2, "Back at 4:30 PM!", status_code=503)

