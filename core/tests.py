# core/tests.py
from datetime import timedelta
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone
from django.core.exceptions import ValidationError

from economy.models import Wallet
from core.models import UserProfile, UserRole, KingdomSetting, AdminAuditLog
from idols.models import IdolProfile, Review, Post, PostUnlock, PostLike, CustomRequest, PostComment
from pets.models import Pet
from pets.species_registry import PET_SPECIES_REGISTRY, get_evolution_stage
from core.utils import grant_user_xp


class KingdomMasterTestSuite(TestCase):
    def setUp(self):
        self.client = Client()
        self.admin_id = 7474444797
        self.user_id = 123456789
        self.other_user_id = 987654321

        self.admin_role = UserRole.objects.create(telegram_id=self.admin_id, role='admin')
        self.user_role = UserRole.objects.create(telegram_id=self.user_id, role='cliente')
        self.other_role = UserRole.objects.create(telegram_id=self.other_user_id, role='cliente')

        self.user_wallet = Wallet.objects.create(telegram_user_id=self.user_id, balance=300)
        self.admin_wallet = Wallet.objects.create(telegram_user_id=self.admin_id, balance=1000)
        self.user_profile = UserProfile.objects.create(telegram_user_id=self.user_id, username="NobleAlexander")

    # --- BLOQUE 1: ECONOMÍA Y BONOS ---
    def test_wallet_initial_and_funds(self):
        w = Wallet.objects.create(telegram_user_id=111001)
        self.assertEqual(w.balance, 150)
        self.user_wallet.add_funds(50)
        self.assertEqual(self.user_wallet.balance, 350)
        self.assertTrue(self.user_wallet.remove_funds(100))
        self.assertEqual(self.user_wallet.balance, 250)
        self.assertFalse(self.user_wallet.remove_funds(500))

    def test_bonus_cooldowns_fox_stages(self):
        # Base sin zorro: 24h
        self.assertEqual(self.user_wallet.get_cooldown_hours(), 24)
        
        # Zorro Fase 1: 22h
        p = Pet.objects.create(telegram_user_id=self.user_id, name="K", species="fox", level=1)
        self.assertEqual(self.user_wallet.get_cooldown_hours(), 22)

        # Zorro Fase 2 (Lvl 10): 20h
        p.level = 10
        p.save()
        self.assertEqual(self.user_wallet.get_cooldown_hours(), 20)

        # Zorro Fase 3 (Lvl 25): 18h
        p.level = 25
        p.save()
        self.assertEqual(self.user_wallet.get_cooldown_hours(), 18)

    def test_claim_bonus_view(self):
        self.client.post(reverse('economy:claim_bonus'), {'tg_id': self.user_id})
        self.user_wallet.refresh_from_db()
        self.assertGreater(self.user_wallet.balance, 300)
        self.assertFalse(self.user_wallet.can_claim_bonus())

    # --- BLOQUE 2: PROGRESIÓN RPG Y NIVELES ---
    def test_xp_curve_and_ranks(self):
        # Lvl 1 requiere 235 EXP
        self.assertEqual(self.user_profile.xp_needed_for_next_level, 235)
        self.assertEqual(self.user_profile.get_daily_bonus_amount(), 26)
        self.assertIn("Curioso", self.user_profile.get_rank_name())

        # Escalafón de rangos
        self.user_profile.level = 12
        self.assertIn("Caballero", self.user_profile.get_rank_name())
        self.user_profile.level = 22
        self.assertIn("Conde", self.user_profile.get_rank_name())
        self.user_profile.level = 50
        self.assertIn("Duque", self.user_profile.get_rank_name())
        self.user_profile.level = 70
        self.assertIn("Soberano", self.user_profile.get_rank_name())

    def test_add_xp_and_level_up(self):
        leveled_up, new_lvl, reward = self.user_profile.add_xp(240)
        self.assertTrue(leveled_up)
        self.assertEqual(new_lvl, 2)
        self.assertEqual(reward, 15)

    def test_grant_user_xp_with_owl_buff(self):
        # Búho Cronos Fase 1 da +15% EXP extra
        Pet.objects.create(telegram_user_id=self.user_id, name="Stryx", species="owl", level=1)
        grant_user_xp(None, self.user_id, 100)
        self.user_profile.refresh_from_db()
        # 100 * 1.15 = 115 EXP
        self.assertEqual(self.user_profile.current_xp, 115)

    def test_max_bet_scaling(self):
        self.assertEqual(self.user_profile.max_bet_allowed, 150)
        self.user_profile.level = 16
        self.assertEqual(self.user_profile.max_bet_allowed, 1500)
        self.user_profile.level = 35
        self.assertEqual(self.user_profile.max_bet_allowed, 4000)

    # --- BLOQUE 3: LAS 10 MASCOTAS Y 3 EVOLUCIONES ---
    def test_all_10_species_registered(self):
        self.assertEqual(len(PET_SPECIES_REGISTRY), 10)
        expected = ['fox', 'panther', 'viper', 'raven', 'wolf', 'dragon', 'owl', 'deer', 'scorpion', 'rabbit']
        for sp in expected:
            self.assertIn(sp, PET_SPECIES_REGISTRY)

    def test_evolution_stages_and_sprites(self):
        # Fase 1 (Lvl 1)
        p = Pet.objects.create(telegram_user_id=self.user_id, name="Panth", species="panther", level=1)
        self.assertEqual(p.evolution_stage_number, 1)
        self.assertEqual(p.evolved_name, "Nocx")
        self.assertEqual(p.get_image_url(), "/media/pets/Nocx.png")

        # Fase 2 (Lvl 10)
        p.level = 10
        p.save()
        self.assertEqual(p.evolution_stage_number, 2)
        self.assertEqual(p.evolved_name, "Umbrather")
        self.assertEqual(p.get_image_url(), "/media/pets/Umbrather.png")

        # Fase 3 (Lvl 25)
        p.level = 25
        p.save()
        self.assertEqual(p.evolution_stage_number, 3)
        self.assertEqual(p.evolved_name, "Nyxador Soberano")
        self.assertEqual(p.get_image_url(), "/media/pets/Nyxador Soberano.png")

    def test_pet_feed_and_pet_actions(self):
        p = Pet.objects.create(telegram_user_id=self.user_id, name="P", species="panther", energy=50, xp=0)
        p.feed()       # 50 + 25 = 75 energía | felicidad: 70 + 10 = 80
        self.assertEqual(p.energy, 75)
        self.assertEqual(p.xp, 20)
        p.pet_action() # felicidad: 80 + 20 = 100
        self.assertEqual(p.happiness, 100)
        self.assertEqual(p.xp, 35)

    def test_pet_interact_views_ajax(self):
        Pet.objects.create(telegram_user_id=self.user_id, name="P", species="panther")
        res1 = self.client.post('/pets/interact/', {'tg_id': self.user_id, 'action': 'feed', 'ajax': '1'})
        self.assertEqual(res1.status_code, 200)
        self.assertTrue(res1.json()['success'])

        res2 = self.client.post('/pets/interact/', {'tg_id': self.user_id, 'action': 'pet', 'ajax': '1'})
        self.assertEqual(res2.status_code, 200)
        self.assertTrue(res2.json()['success'])

    def test_pet_transmutation(self):
        Pet.objects.create(telegram_user_id=self.user_id, name="Old", species="panther")
        self.client.post('/pets/change/', {'tg_id': self.user_id, 'new_species': 'dragon', 'new_name': 'Draco'})
        self.user_wallet.refresh_from_db()
        self.assertEqual(self.user_wallet.balance, 0)
        pet = Pet.objects.get(telegram_user_id=self.user_id)
        self.assertEqual(pet.species, 'dragon')
        self.assertEqual(pet.evolved_name, 'Drakito')

    # --- BLOQUE 4: IDOLS, FANS Y PHOTOCARDS ---
    def test_idol_max_2_validation(self):
        IdolProfile.objects.create(telegram_user_id=self.user_id, stage_name="I1", bio="B")
        IdolProfile.objects.create(telegram_user_id=self.user_id, stage_name="I2", bio="B")
        third = IdolProfile(telegram_user_id=self.user_id, stage_name="I3", bio="B")
        with self.assertRaises(ValidationError):
            third.clean()

    def test_vip_post_unlock_with_viper_discount(self):
        # Víbora Fase 1: 15% descuento (paga 85 🪙 de 100 🪙)
        Pet.objects.create(telegram_user_id=self.user_id, name="S", species="viper", level=1)
        idol = IdolProfile.objects.create(telegram_user_id=888, stage_name="Elena", bio="B")
        post = Post.objects.create(idol=idol, network='fans', price=100, caption="VIP")
        
        self.client.post(reverse('idols:unlock_post', args=[post.id]), {'tg_id': self.user_id})
        self.user_wallet.refresh_from_db()
        # 300 - 85 = 215
        self.assertEqual(self.user_wallet.balance, 215)
        self.assertTrue(PostUnlock.objects.filter(post=post, client_telegram_id=self.user_id).exists())

    def test_post_like_toggle(self):
        idol = IdolProfile.objects.create(telegram_user_id=888, stage_name="Elena", bio="B")
        post = Post.objects.create(idol=idol, network='gram', caption="Foto")
        r1 = self.client.post(reverse('idols:toggle_like', args=[post.id]), {'tg_id': self.user_id})
        self.assertTrue(r1.json()['liked'])
        r2 = self.client.post(reverse('idols:toggle_like', args=[post.id]), {'tg_id': self.user_id})
        self.assertFalse(r2.json()['liked'])

    # --- BLOQUE 5: CASINO Y JUEGOS (RESPETANDO MAX_BET = 20 A LVL 1) ---
    def test_casino_roulette_bet_cap_at_level1(self):
        # A nivel 1 el max_bet es 150. Una apuesta de 500 debe ser rechazada
        self.client.post(reverse('economy:casino'), {'tg_id': self.user_id, 'bet_amount': 500, 'bet_choice': 'red'})
        self.user_wallet.refresh_from_db()
        self.assertEqual(self.user_wallet.balance, 300)

    def test_casino_roulette_valid_bet_ajax(self):
        # Apuesta válida de 10 🪙 (dentro de max_bet = 20)
        res = self.client.post(reverse('economy:casino'), {'tg_id': self.user_id, 'bet_amount': 10, 'bet_choice': 'red', 'ajax': '1'})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()['success'])

    def test_slots_spin_valid_ajax(self):
        # Apuesta válida de 10 🪙
        res = self.client.post(reverse('economy:slots'), {'tg_id': self.user_id, 'bet_amount': 10, 'ajax': '1'})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()['success'])

    def test_blackjack_deal_within_max_bet(self):
        # Apuesta válida de 20 🪙 (tope a nivel 1)
        res = self.client.post(reverse('economy:blackjack'), {'tg_id': self.user_id, 'action': 'deal', 'bet_amount': 20, 'ajax': '1'})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()['success'])
        self.user_wallet.refresh_from_db()
        # Saldo descontado o ganado con blackjack natural
        self.assertTrue(self.user_wallet.balance <= 280 or self.user_wallet.balance == 350)

    def test_mines_start_game_ajax(self):
        res = self.client.post(reverse('economy:mines'), {
            'tg_id': self.user_id,
            'action': 'start',
            'bet_amount': 20,
            'mines_count': 3,
            'ajax': '1'
        })
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()['success'])
        self.assertEqual(res.json()['bet'], 20)

    # --- BLOQUE 6: SALA DEL TRONO Y ADMIN ---
    def test_admin_panel_access_and_adjust_gold(self):
        res_forbidden = self.client.get(f'/admin-panel/?tg_id={self.user_id}')
        self.assertEqual(res_forbidden.status_code, 302)

        res_ok = self.client.get(f'/admin-panel/?tg_id={self.admin_id}')
        self.assertEqual(res_ok.status_code, 200)

        self.client.post(f'/admin-panel/?tg_id={self.admin_id}', {
            'accion': 'adjust_gold',
            'mode': 'add',
            'amount': 100,
            'target_id': self.user_id
        })
        self.user_wallet.refresh_from_db()
        self.assertEqual(self.user_wallet.balance, 400)
        self.assertTrue(AdminAuditLog.objects.filter(target_tg_id=self.user_id).exists())

    def test_feed_theme_publish_hide_delete(self):
        # 1. Publicar temática incluso sin marcar manualmente el checkbox (botón Publicar)
        res = self.client.post(f"/admin-panel/?tg_id={self.admin_id}", {
            "accion": "save_feed_theme",
            "publish_now": "1",
            "theme_title": "Noche de Gala",
            "theme_message": "Sube tu mejor outfit dorado.",
        })
        self.assertEqual(res.status_code, 302)
        self.assertIn("tab=decretos", res["Location"])

        feed_res = self.client.get(f"/idols/feed/?tg_id={self.user_id}")
        self.assertEqual(feed_res.status_code, 200)
        self.assertContains(feed_res, "Noche de Gala")
        self.assertContains(feed_res, "Sube tu mejor outfit dorado.")

        # 2. Ocultar sin borrar
        self.client.post(f"/admin-panel/?tg_id={self.admin_id}", {"accion": "hide_feed_theme"})
        feed_hidden = self.client.get(f"/idols/feed/?tg_id={self.user_id}")
        self.assertNotContains(feed_hidden, "Sube tu mejor outfit dorado.")

        # 3. Retirar y borrar
        self.client.post(f"/admin-panel/?tg_id={self.admin_id}", {"accion": "delete_feed_theme"})
        self.assertEqual(KingdomSetting.get_val("feed_theme_active", "false"), "false")
        self.assertEqual(KingdomSetting.get_val("feed_theme_message", ""), "")

    def test_upcoming_box_publish_hide_delete(self):
        res = self.client.post(f"/idols/photocards/admin/?tg_id={self.admin_id}", {
            "action": "save_upcoming_box",
            "publish_now": "1",
            "upcoming_title": "Colección Celestial 2026",
            "upcoming_date": "Viernes 21:00 hs",
            "upcoming_desc": "Edición limitada con hologramas.",
        })
        self.assertEqual(res.status_code, 302)
        self.assertIn("tab=proxima", res["Location"])

        boxes_res = self.client.get(f"/idols/photocards/?tg_id={self.user_id}")
        self.assertEqual(boxes_res.status_code, 200)
        self.assertContains(boxes_res, "Colección Celestial 2026")
        self.assertContains(boxes_res, "Viernes 21:00 hs")

        self.client.post(f"/idols/photocards/admin/?tg_id={self.admin_id}", {"action": "hide_upcoming_box"})
        boxes_hidden = self.client.get(f"/idols/photocards/?tg_id={self.user_id}")
        self.assertNotContains(boxes_hidden, "Colección Celestial 2026")

        self.client.post(f"/idols/photocards/admin/?tg_id={self.admin_id}", {"action": "delete_upcoming_box"})
        self.assertEqual(KingdomSetting.get_val("upcoming_box_title", ""), "")

    def test_popmart_batch_index_locked_names_and_edit_figure(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from economy.models import CollectibleSeries, BazarCollectible
        f1 = SimpleUploadedFile("alpha.png", b"\x89PNG\r\n\x1a\n", content_type="image/png")
        f2 = SimpleUploadedFile("beta.png", b"\x89PNG\r\n\x1a\n", content_type="image/png")
        res = self.client.post(f"/economy/bazar/series/create-batch/?tg_id={self.admin_id}", {
            "series_name": "Test Series",
            "blind_box_price": 160,
            "single_price": 260,
            "figures": [f1, f2],
            "figure_name_0": "Alpha Correct",
            "figure_name_1": "Beta Correct",
            "is_secret_index": ["1"],
        })
        self.assertEqual(res.status_code, 302)
        items = list(BazarCollectible.objects.filter(series__name="Test Series").order_by("id"))
        self.assertEqual([it.name for it in items], ["Alpha Correct", "Beta Correct"])
        self.assertFalse(items[0].is_secret)
        self.assertTrue(items[1].is_secret)

        # Renombrar figura existente
        self.client.post(f"/economy/bazar/figure/edit/{items[0].id}/?tg_id={self.admin_id}", {
            "name": "Alpha Renamed",
            "is_secret": "1",
        })
        items[0].refresh_from_db()
        self.assertEqual(items[0].name, "Alpha Renamed")
        self.assertTrue(items[0].is_secret)

    def test_photocard_market_cancel_and_reciprocal_trade(self):
        from idols.models import PhotocardBox, Photocard, UserPhotocard, PhotocardTrade
        box = PhotocardBox.objects.create(name="Caja Test", price=100)
        c1 = Photocard.objects.create(box=box, idol_name="Jennie", name="Carta A", rarity="common")
        c2 = Photocard.objects.create(box=box, idol_name="Karina", name="Carta B", rarity="rare")
        uc1 = UserPhotocard.objects.create(telegram_user_id=self.user_id, photocard=c1)
        uc2 = UserPhotocard.objects.create(telegram_user_id=self.idol_id, photocard=c2)
        Wallet.objects.get_or_create(telegram_user_id=self.idol_id, defaults={'balance': 200})

        # Poner en venta y cancelar con mode=cancel
        self.client.post(f"/idols/photocards/sell/{uc1.id}/", {'tg_id': self.user_id, 'price': 50})
        uc1.refresh_from_db()
        self.assertTrue(uc1.is_for_sale)
        res_cancel = self.client.post(f"/idols/photocards/sell/{uc1.id}/", {'tg_id': self.user_id, 'mode': 'cancel', 'next': 'market'})
        self.assertEqual(res_cancel.status_code, 302)
        self.assertIn(f"tg_id={self.user_id}", res_cancel["Location"])
        uc1.refresh_from_db()
        self.assertFalse(uc1.is_for_sale)

        # Crear oferta de trueque y aceptarla con return_card_id
        res_trade = self.client.post(f"/idols/photocards/trade/create/{uc1.id}/", {'tg_id': self.user_id, 'target_user': str(self.idol_id)})
        self.assertEqual(res_trade.status_code, 302)
        trade = PhotocardTrade.objects.get(sender_card=uc1, status='pending')
        res_accept = self.client.post(f"/idols/photocards/trade/{trade.id}/accept/", {'tg_id': self.idol_id, 'return_card_id': uc2.id})
        self.assertEqual(res_accept.status_code, 302)
        uc1.refresh_from_db()
        uc2.refresh_from_db()
        self.assertEqual(uc1.telegram_user_id, self.idol_id)
        self.assertEqual(uc2.telegram_user_id, self.user_id)

    def test_claim_patron_vault_and_custom_title_ajax(self):
        self.user_wallet.patron_vault = 45
        self.user_wallet.balance = 1500
        self.user_wallet.save()
        res_vault = self.client.post("/economy/claim-vault/", {'tg_id': self.user_id, 'ajax': '1'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(res_vault.status_code, 200)
        data = res_vault.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['claimed'], 45)
        self.assertEqual(data['nuevo_saldo'], 1545)

        res_title = self.client.post("/economy/bazar/buy/", {
            'tg_id': self.user_id,
            'item_code': 'custom_title',
            'custom_title_text': 'Duque Dorado',
            'ajax': '1'
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(res_title.status_code, 200)
        self.assertTrue(res_title.json()['success'])
        self.user_profile.refresh_from_db()
        self.assertEqual(self.user_profile.custom_title_text, 'Duque Dorado')

    def test_roleplay_complete_idempotent(self):
        from idols.models import IdolProfile, RoleSessionRequest
        idol = IdolProfile.objects.create(telegram_user_id=self.idol_id, stage_name="Yuna", bio="B", is_roleplay_open=True, roleplay_price=100)
        req = RoleSessionRequest.objects.create(idol=idol, client_telegram_id=self.user_id, client_username="u", theme="Gala", bounty=100, status='pending')
        self.client.get(f"/idols/roleplay-request/{req.id}/accept/?tg_id={self.idol_id}")
        self.client.get(f"/idols/roleplay-request/{req.id}/complete/?tg_id={self.idol_id}")
        self.client.get(f"/idols/roleplay-request/{req.id}/complete/?tg_id={self.idol_id}")
        idol_wallet = Wallet.objects.get(telegram_user_id=self.idol_id)
        self.assertEqual(idol_wallet.balance, 100)

    def test_double_claim_job_and_recycle_idempotent(self):
        from django.utils import timezone
        from datetime import timedelta
        from economy.models import CourtJob, CollectibleSeries, BazarCollectible, UserCollectible
        job = CourtJob.objects.create(
            telegram_user_id=self.user_id,
            job_key='test_job',
            title='Auditoria Real',
            role_type='cliente',
            gold_reward=80,
            xp_reward=10,
            duration_minutes=15,
            finishes_at=timezone.now() - timedelta(minutes=1),
            is_claimed=False
        )
        self.user_wallet.balance = 100
        self.user_wallet.save()
        self.client.post("/economy/jobs/claim/", {'tg_id': self.user_id})
        self.client.post("/economy/jobs/claim/", {'tg_id': self.user_id})
        self.user_wallet.refresh_from_db()
        self.assertEqual(self.user_wallet.balance, 180)

        series = CollectibleSeries.objects.create(name="Set R2", single_price=200, blind_box_price=150)
        fig = BazarCollectible.objects.create(series=series, name="Fig R2", price=200, stock=-1, is_active=True)
        uc = UserCollectible.objects.create(telegram_user_id=self.user_id, item=fig, quantity=2)
        self.client.post(f"/economy/bazar/recycle/{fig.id}/", {'tg_id': self.user_id, 'ajax': '1'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        res2 = self.client.post(f"/economy/bazar/recycle/{fig.id}/", {'tg_id': self.user_id, 'ajax': '1'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(res2.status_code, 400)
        uc.refresh_from_db()
        self.assertEqual(uc.quantity, 1)

    def test_unlock_post_idempotent_and_imageless_photocard_pages(self):
        from idols.models import IdolProfile, Post, PhotocardBox, Photocard, UserPhotocard
        idol = IdolProfile.objects.create(telegram_user_id=self.idol_id, stage_name="Sana'Rose", bio="B")
        post = Post.objects.create(idol=idol, network='fans', caption="VIP", price=100)
        self.user_wallet.balance = 500
        self.user_wallet.save()
        r1 = self.client.post(f"/idols/post/{post.id}/unlock/", {'tg_id': self.user_id, 'ajax': '1'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        r2 = self.client.post(f"/idols/post/{post.id}/unlock/", {'tg_id': self.user_id, 'ajax': '1'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.json().get('already_unlocked'))
        self.user_wallet.refresh_from_db()
        self.assertEqual(self.user_wallet.balance, 400)

        box = PhotocardBox.objects.create(name="Box 'Test'", price=50, is_active=True)
        pc = Photocard.objects.create(box=box, idol_name="Momo", name="Card 'One'", rarity="common")
        UserPhotocard.objects.create(telegram_user_id=self.user_id, photocard=pc, is_for_sale=True, sale_price=30)
        UserPhotocard.objects.create(telegram_user_id=self.user_id, photocard=pc, is_for_sale=False)
        self.assertEqual(self.client.get(f"/idols/photocards/fusion/?tg_id={self.user_id}").status_code, 200)
        self.assertEqual(self.client.get(f"/idols/photocards/market/?tg_id={self.user_id}").status_code, 200)

    def test_custom_request_full_lifecycle(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from idols.models import IdolProfile, CustomRequest
        idol = IdolProfile.objects.create(telegram_user_id=self.idol_id, stage_name="Yuna <3", bio="B")
        self.user_wallet.balance = 500
        self.user_wallet.save()
        self.idol_wallet.balance = 0
        self.idol_wallet.save()
        # 1. Min < 100 rejected
        self.client.post(f"/idols/{idol.id}/custom-request/", {'tg_id': self.user_id, 'bounty': '50', 'description': 'Test'})
        self.assertEqual(CustomRequest.objects.count(), 0)
        # 2. Valid create deducts 150
        self.client.post(f"/idols/{idol.id}/custom-request/", {'tg_id': self.user_id, 'bounty': '150', 'description': 'Foto <3'})
        self.user_wallet.refresh_from_db()
        self.assertEqual(self.user_wallet.balance, 350)
        req1 = CustomRequest.objects.first()
        # 3. Reject without file refunds 150
        self.client.post(f"/idols/?tg_id={self.idol_id}", {'tg_id': self.idol_id, 'request_id': str(req1.id), 'action': 'reject_request'})
        req1.refresh_from_db()
        self.user_wallet.refresh_from_db()
        self.assertEqual(req1.status, 'rejected')
        self.assertEqual(self.user_wallet.balance, 500)
        # 4. Accept requires valid non-empty file, credits Idol once
        self.client.post(f"/idols/{idol.id}/custom-request/", {'tg_id': self.user_id, 'bounty': '200', 'description': 'Video VIP'})
        req2 = CustomRequest.objects.filter(status='pending').first()
        vid = SimpleUploadedFile("clip.mp4", b"fake-mp4-bytes", content_type="video/mp4")
        self.client.post(f"/idols/?tg_id={self.idol_id}", {'tg_id': self.idol_id, 'request_id': str(req2.id), 'action': 'accept_request', 'delivered_photo': vid, 'delivery_note': 'Con carino <3'})
        # Duplicate accept ignored
        vid2 = SimpleUploadedFile("clip2.mp4", b"fake-mp4-bytes", content_type="video/mp4")
        self.client.post(f"/idols/?tg_id={self.idol_id}", {'tg_id': self.idol_id, 'request_id': str(req2.id), 'action': 'accept_request', 'delivered_photo': vid2})
        req2.refresh_from_db()
        self.idol_wallet.refresh_from_db()
        self.assertEqual(req2.status, 'accepted')
        self.assertEqual(self.idol_wallet.balance, 200)

    def test_final_system_integrity(self):
        self.assertEqual(UserRole.objects.count(), 3)
        self.assertEqual(Wallet.objects.count(), 2)
        self.assertEqual(UserProfile.objects.count(), 1)

    # --- BLOQUE CELESTIA: SUITE DE GESTIÓN DEL GRUPO ---
    def test_celestia_group_management_suite(self):
        import json
        from unittest.mock import patch
        from core import celestia_store as store

        # 1. Portal del miembro: GET + activar hiatus + crear ticket
        with patch('core.views.is_user_in_group', return_value=True), \
             patch('core.celestia_views.is_user_in_group', return_value=True), \
             patch('core.celestia_views.send_telegram_msg', return_value={'ok': True}):
            res_home = self.client.get(f"/?tg_id={self.user_id}")
            self.assertEqual(res_home.status_code, 200)
            self.assertContains(res_home, "Celestia")

            res_portal = self.client.get(f"/celestia/portal/?tg_id={self.user_id}")
            self.assertEqual(res_portal.status_code, 200)

            res_hiatus = self.client.post(f"/celestia/portal/?tg_id={self.user_id}", {
                'tg_id': self.user_id,
                'action': 'set_hiatus',
                'days': '7',
                'reason': 'Exámenes finales'
            })
            self.assertEqual(res_hiatus.status_code, 302)
            act = store.get_member_activity(self.user_id)
            self.assertTrue(act.get('in_hiatus'))

            res_ticket = self.client.post(f"/celestia/portal/?tg_id={self.user_id}", {
                'tg_id': self.user_id,
                'action': 'create_ticket',
                'category': 'sugerencia',
                'message': 'Hacer dinámica nocturna los viernes',
                'is_anonymous': '1'
            })
            self.assertEqual(res_ticket.status_code, 302)
            tickets = store.list_tickets()
            self.assertEqual(len(tickets), 1)
            self.assertTrue(tickets[0]['is_anonymous'])
            ticket_id = tickets[0]['id']

            # 2. Lista de Idols: registrar, bloquear duplicado y liberar
            res_dir = self.client.get(f"/celestia/idols/?tg_id={self.user_id}")
            self.assertEqual(res_dir.status_code, 200)

            self.client.post(f"/celestia/idols/?tg_id={self.user_id}", {
                'tg_id': self.user_id,
                'action': 'register_idol',
                'stage_name': 'Karina',
                'group': 'aespa'
            })
            self.assertEqual(IdolProfile.objects.filter(stage_name__iexact='Karina').count(), 1)

            # Duplicado por otro usuario bloqueado
            self.client.post(f"/celestia/idols/?tg_id={self.other_user_id}", {
                'tg_id': self.other_user_id,
                'action': 'register_idol',
                'stage_name': 'karina',
                'group': 'aespa'
            })
            self.assertEqual(IdolProfile.objects.filter(stage_name__iexact='Karina').count(), 1)

            idol_obj = IdolProfile.objects.get(stage_name__iexact='Karina')
            self.client.post(f"/celestia/idols/?tg_id={self.user_id}", {
                'tg_id': self.user_id,
                'action': 'release_idol',
                'idol_id': str(idol_obj.id)
            })
            self.assertEqual(IdolProfile.objects.filter(stage_name__iexact='Karina').count(), 0)

            # 3. Panel Staff: responder ticket, advertencias, notas y configuración
            res_staff_denied = self.client.get(f"/celestia/staff/?tg_id={self.user_id}")
            self.assertEqual(res_staff_denied.status_code, 302)

            res_staff = self.client.get(f"/celestia/staff/?tg_id={self.admin_id}")
            self.assertEqual(res_staff.status_code, 200)

            self.client.post(f"/celestia/staff/?tg_id={self.admin_id}", {
                'tg_id': self.admin_id,
                'action': 'reply_ticket',
                'ticket_id': ticket_id,
                'reply_text': 'Excelente idea, lo anunciaremos hoy.',
                'new_status': 'resolved'
            })
            updated_ticket = [t for t in store.list_tickets() if t['id'] == ticket_id][0]
            self.assertEqual(updated_ticket['status'], 'resolved')
            self.assertIn('Excelente idea', updated_ticket['staff_reply'])

            self.client.post(f"/celestia/staff/?tg_id={self.admin_id}", {
                'tg_id': self.admin_id,
                'action': 'warn_member',
                'target_tg_id': str(self.other_user_id),
                'reason': 'Spam de enlaces'
            })
            dossier = store.get_dossier(self.other_user_id)
            self.assertEqual(len(dossier.get('warnings', [])), 1)

            self.client.post(f"/celestia/staff/?tg_id={self.admin_id}", {
                'tg_id': self.admin_id,
                'action': 'save_mod_config',
                'anti_links': '1',
                'delete_service_msgs': '1',
                'night_mode_enabled': '1',
                'night_start_hour': '2',
                'night_end_hour': '8',
                'auto_mute_at_3_warns': '1',
                'auto_mute_minutes': '120',
                'inactive_warn_days': '4',
                'inactive_critical_days': '8'
            })
            mod_cfg = store.get_mod_config()
            self.assertTrue(mod_cfg['anti_links'])
            self.assertTrue(mod_cfg['night_mode_enabled'])

            # 4. Webhook Celestia: comandos /libre, /hiatus, /reglas
            with patch('core.views.send_telegram_msg', return_value={'ok': True}) as mock_send:
                payload = {
                    'update_id': 9001,
                    'message': {
                        'message_id': 55,
                        'chat': {'id': -100123456, 'type': 'supergroup'},
                        'from': {'id': self.user_id, 'username': 'alex_celestia', 'first_name': 'Alex'},
                        'text': '/libre Wonyoung'
                    }
                }
                res_wh = self.client.post('/telegram-webhook/', data=json.dumps(payload), content_type='application/json')
                self.assertEqual(res_wh.status_code, 200)
                self.assertTrue(mock_send.called)

    def test_celestia_interview_idol_and_staff_approval(self):
        from unittest.mock import patch
        from core import celestia_store as store

        applicant_id = 555999111
        IdolProfile.objects.create(telegram_user_id=self.user_id, stage_name="Karina", group="aespa", bio="B")

        with patch('core.celestia_views.is_user_in_group', return_value=False), \
             patch('core.celestia_views.send_telegram_msg', return_value={'ok': True}), \
             patch('core.telegram_notify.send_telegram_msg', return_value={'ok': True}), \
             patch('core.telegram_notify.approve_chat_join_request', return_value={'ok': True}), \
             patch('core.telegram_notify.create_chat_invite_link', return_value={'ok': True, 'result': {'invite_link': 'https://t.me/+CelestiaPase1'}}):
            res_get = self.client.get(f"/celestia/entrevista/?tg_id={applicant_id}&tg_username=nueva_idol")
            self.assertEqual(res_get.status_code, 200)
            self.assertContains(res_get, "Karina")

            # Bloquea idol ya ocupada
            self.client.post(f"/celestia/entrevista/?tg_id={applicant_id}", {
                'tg_id': applicant_id,
                'role_choice': 'idol',
                'idol_name': 'karina',
                'idol_group': 'aespa',
                'age': '21',
                'experience': 'Sí',
                'source_where': 'TikTok',
                'presentation': 'Quiero entrar',
                'accept_requirements': '1',
            })
            self.assertIsNone(store.get_interview(applicant_id))

            # Idol disponible se guarda y notifica al Staff
            self.client.post(f"/celestia/entrevista/?tg_id={applicant_id}", {
                'tg_id': applicant_id,
                'role_choice': 'idol',
                'idol_name': 'Wonyoung',
                'idol_group': 'IVE',
                'age': '21',
                'experience': 'Sí',
                'source_where': 'TikTok',
                'presentation': 'Me encanta el rol organizado',
                'accept_requirements': '1',
            })
            iv = store.get_interview(applicant_id)
            self.assertIsNotNone(iv)
            self.assertEqual(iv['status'], 'pending')
            self.assertEqual(iv['idol_name'], 'Wonyoung')

            # Staff aprueba -> asigna rol Idol + reserva Wonyoung automáticamente
            self.client.post(f"/celestia/staff/?tg_id={self.admin_id}", {
                'tg_id': self.admin_id,
                'action': 'approve_interview',
                'target_tg_id': str(applicant_id),
                'back_tab': 'tickets',
            })
            iv_after = store.get_interview(applicant_id)
            self.assertEqual(iv_after['status'], 'approved')
            self.assertTrue(IdolProfile.objects.filter(stage_name='Wonyoung', telegram_user_id=applicant_id).exists())
            self.assertEqual(UserRole.objects.get(telegram_id=applicant_id).role, 'idol')

