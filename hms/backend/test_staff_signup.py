"""Staff may sign themselves up, but cannot sign in until an admin approves them."""

from django.core.cache import cache
from rest_framework.test import APITestCase

from .models import Notification, User
from .tests import make_user

PASSWORD = 'Str0ngPassw0rd!x'


class StaffSignupTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.admin = make_user('signupadmin', User.Role.ADMIN)

    def sign_up(self, username, role):
        return self.client.post('/api/v1/register/', {
            'username': username, 'email': f'{username}@example.com', 'password': PASSWORD,
            'first_name': 'Nadia', 'last_name': 'Karim', 'role': role,
        }, format='json')

    def log_in(self, username, password=PASSWORD):
        self.client.force_authenticate(None)
        return self.client.post('/api/v1/login/', {'username': username, 'password': password}, format='json')

    def test_each_staff_role_waits_for_approval(self):
        for role in ('doctor', 'receptionist', 'pharmacist'):
            response = self.sign_up(f'new{role}', role)
            self.assertEqual(response.status_code, 201, response.data)
            self.assertTrue(response.data['awaiting_approval'])
            user = User.objects.get(username=f'new{role}')
            self.assertEqual(user.role, role)
            self.assertFalse(user.is_active)
            self.assertFalse(user.is_staff)

    def test_admins_are_told(self):
        self.sign_up('newdesk', 'receptionist')
        message = Notification.objects.get(recipient=self.admin).message
        self.assertIn('newdesk', message)
        self.assertIn('receptionist', message)

    def test_pending_account_is_told_why_it_cannot_sign_in(self):
        self.sign_up('newpharm', 'pharmacist')
        response = self.log_in('newpharm')
        self.assertEqual(response.status_code, 401)
        self.assertIn('waiting for an administrator', str(response.data['detail']))

        # A wrong password gets the usual reply, so the status is not given away.
        response = self.log_in('newpharm', 'wrong-password')
        self.assertEqual(response.status_code, 401)
        self.assertNotIn('waiting', str(response.data['detail']))

    def test_admin_approves_then_they_sign_in(self):
        self.sign_up('newpharm', 'pharmacist')
        user = User.objects.get(username='newpharm')

        self.client.force_authenticate(self.admin)
        pending = self.client.get('/api/v1/admin/users/', {'awaiting_approval': 'true'}).data['results']
        self.assertEqual([row['username'] for row in pending], ['newpharm'])

        response = self.client.post(f'/api/v1/admin/users/{user.id}/approve/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['is_active'])
        self.assertFalse(response.data['awaiting_approval'])

        self.assertEqual(self.log_in('newpharm').status_code, 200)

    def test_doctor_needs_a_profile_before_approval(self):
        self.sign_up('newdoc', 'doctor')
        user = User.objects.get(username='newdoc')
        self.client.force_authenticate(self.admin)

        self.assertEqual(self.client.post(f'/api/v1/admin/users/{user.id}/approve/').status_code, 400)

        # Edit adds the profile and activates in one step, which also clears the flag.
        response = self.client.patch(f'/api/v1/admin/users/{user.id}/', {
            'role': 'doctor', 'is_active': True,
            'doctor_profile': {'specialization': 'Cardiology', 'phone': '01700000000', 'experience': 4},
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data['awaiting_approval'])
        self.assertTrue(response.data['has_doctor_profile'])
        self.assertEqual(self.log_in('newdoc').status_code, 200)

    def test_reject_keeps_the_account_closed(self):
        self.sign_up('newdesk', 'receptionist')
        user = User.objects.get(username='newdesk')
        self.client.force_authenticate(self.admin)

        response = self.client.post(f'/api/v1/admin/users/{user.id}/reject/')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data['is_active'])
        self.assertFalse(response.data['awaiting_approval'])
        self.assertEqual(self.client.post(f'/api/v1/admin/users/{user.id}/approve/').status_code, 400)
        self.assertNotIn('waiting', str(self.log_in('newdesk').data['detail']))

    def test_only_admins_approve(self):
        self.sign_up('newdesk', 'receptionist')
        user = User.objects.get(username='newdesk')
        self.client.force_authenticate(make_user('otherdesk', User.Role.RECEPTIONIST))
        self.assertEqual(self.client.post(f'/api/v1/admin/users/{user.id}/approve/').status_code, 403)

    def test_admin_dashboard_counts_them(self):
        self.sign_up('newdoc', 'doctor')
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get('/api/v1/dashboard/').data['accounts_awaiting_approval'], 1)
