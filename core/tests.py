from unittest.mock import patch
from django.test import TestCase, Client
from core.models import UserRole, UserProfile, KingdomSetting
from idols.models import IdolProfile
from core import celestia_store as store


class CelestiaCoreTestSuite(TestCase):
    def setUp(self):
        self.client = Client()
        self.admin_id = 7474444797
        self.user_id = 900111222
        self.other_user_id = 900333444
        self.external_id = 900999888

        UserRole.objects.create(telegram_id=self.admin_id, role='admin', staff_role='admin')
        UserProfile.objects.create(telegram_user_id=self.admin_id, username='@AdminCelestia')

        UserRole.objects.create(telegram_id=self.user_id, role='idol', staff_role='none')
        UserProfile.objects.create(telegram_user_id=self.user_id, username='@MiembroUno')

        UserRole.objects.create(telegram_id=self.other_user_id, role='cliente', staff_role='none')
        UserProfile.objects.create(telegram_user_id=self.other_user_id, username='@MiembroDos')

    def test_idols_directory_register_duplicate_and_release(self):
        with patch('core.middleware.is_user_in_group', return_value=True), \
             patch('core.celestia_views.is_user_in_group', return_value=True):
            res = self.client.get(f"/celestia/idols/?tg_id={self.user_id}")
            self.assertEqual(res.status_code, 200)

            self.client.post(f"/celestia/idols/?tg_id={self.user_id}", {
                'action': 'register_idol',
                'stage_name': 'Karina',
                'group': 'aespa',
            })
            self.assertTrue(IdolProfile.objects.filter(stage_name__iexact='Karina').exists())

            # Duplicado bloqueado para otro usuario
            self.client.post(f"/celestia/idols/?tg_id={self.other_user_id}", {
                'action': 'register_idol',
                'stage_name': 'Karina',
                'group': 'aespa',
            })
            self.assertEqual(IdolProfile.objects.filter(stage_name__iexact='Karina').count(), 1)

            idol = IdolProfile.objects.get(stage_name__iexact='Karina')
            self.client.post(f"/celestia/idols/?tg_id={self.user_id}", {
                'action': 'release_idol',
                'idol_id': str(idol.id),
            })
            self.assertFalse(IdolProfile.objects.filter(stage_name__iexact='Karina').exists())

    def test_external_user_blocked_from_portal_and_sent_to_interview(self):
        with patch('core.middleware.is_user_in_group', return_value=False), \
             patch('core.views.is_user_in_group', return_value=False), \
             patch('core.celestia_views.is_user_in_group', return_value=False):
            res_home = self.client.get(f"/?tg_id={self.external_id}")
            self.assertEqual(res_home.status_code, 403)

            res_iv = self.client.get(f"/celestia/entrevista/?tg_id={self.external_id}")
            self.assertEqual(res_iv.status_code, 200)

    def test_existing_member_instant_registration_without_approval(self):
        new_member = 900777666
        with patch('core.middleware.is_user_in_group', return_value=True), \
             patch('core.celestia_views.is_user_in_group', return_value=True):
            res = self.client.post(f"/celestia/entrevista/?tg_id={new_member}", {
                'action': 'quick_register_member',
                'role_choice': 'idol',
                'desired_idol': 'Wonyoung',
                'desired_group': 'IVE',
            })
            self.assertEqual(res.status_code, 302)
            self.assertTrue(UserRole.objects.filter(telegram_id=new_member, role='idol').exists())
            self.assertTrue(IdolProfile.objects.filter(telegram_user_id=new_member, stage_name='Wonyoung').exists())

    def test_birthdays_and_staff_templates_and_full_reset(self):
        store.save_birthday(self.user_id, '@MiembroUno', member_day=14, member_month=2, idol_name='Karina', idol_day=11, idol_month=4)
        self.assertIsNotNone(store.get_birthday(self.user_id))

        tpl = store.save_quick_template('Bienvenida', 'Hola Celestia', topic_id='123')
        self.assertTrue(any(t['id'] == tpl['id'] for t in store.list_quick_templates()))

        store.full_reset_from_zero(self.admin_id)
        self.assertEqual(UserRole.objects.count(), 1)
        self.assertTrue(UserRole.objects.filter(telegram_id=self.admin_id).exists())
        self.assertEqual(IdolProfile.objects.count(), 0)
        self.assertIsNone(store.get_birthday(self.user_id))
        # Las plantillas del staff se conservan tras el reinicio desde 0
        self.assertTrue(any(t['id'] == tpl['id'] for t in store.list_quick_templates()))
