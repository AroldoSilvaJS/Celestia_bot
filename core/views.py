from django.http import JsonResponse
from django.views.decorators.http import require_POST
import json
from urllib.parse import quote as encode_param
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.db.models import F, Sum, Count
from django.utils import timezone
from datetime import timedelta
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.conf import settings

from core.models import UserRole, UserProfile, KingdomSetting, AdminAuditLog
from idols.models import IdolProfile, Post, PostUnlock, CustomRequest, Review, PostComment
from core.telegram_auth import is_user_in_group
from core.telegram_notify import send_telegram_msg, send_telegram_animation
import threading

ADMIN_TG_ID = '7474444797'
_MAX_PG_BIGINT = 9223372036854775807


def _safe_tg_int(val, default=None):
    if val is None or isinstance(val, bool):
        return default
    s_val = str(val).strip()
    if not s_val.isdigit():
        return default
    try:
        n = int(s_val)
    except (ValueError, TypeError):
        return default
    return n if 1 <= n <= _MAX_PG_BIGINT else default


def resolve_secure_tg_id(request):
    verified_val = _safe_tg_int(request.session.get('tg_verified_id'))
    if verified_val is not None:
        request.session['tg_id'] = verified_val
        return verified_val
    for cand in (
        request.GET.get('tg_id'),
        request.POST.get('tg_id'),
        request.COOKIES.get('tg_id'),
        request.session.get('tg_id'),
    ):
        val = _safe_tg_int(cand)
        if val is not None:
            request.session['tg_id'] = val
            return val
    return 123456789


def admin_required(view_func):
    def _wrapped_view(request, *args, **kwargs):
        tg_id = resolve_secure_tg_id(request)
        role_obj = UserRole.objects.filter(telegram_id=tg_id).first()
        is_admin = (str(tg_id) == ADMIN_TG_ID) or (
            role_obj and (
                getattr(role_obj, 'staff_role', 'none') == 'admin' or 
                role_obj.role == 'admin' or 
                getattr(role_obj, 'is_admin', False)
            )
        )
        if not is_admin:
            messages.error(request, "Alto ahí, forastero. Esta sala está reservada a la Corona.")
            return redirect(f'/?tg_id={tg_id}')
        return view_func(request, tg_id, *args, **kwargs)
    return _wrapped_view


@csrf_exempt
def main_menu(request):
    from core import celestia_store as store

    tg_id = resolve_secure_tg_id(request)
    if str(tg_id) != ADMIN_TG_ID and not is_user_in_group(tg_id):
        return render(request, 'core/access_denied.html', store.get_access_denied_context(tg_id))

    raw_u = (request.GET.get('tg_username') or '').strip()
    role_obj = UserRole.objects.filter(telegram_id=tg_id).first()
    if not role_obj or role_obj.role in ('none', ''):
        role_obj = store.ensure_group_member_registered(tg_id, username=raw_u)
    if not role_obj:
        role_obj, _ = UserRole.objects.get_or_create(
            telegram_id=tg_id,
            defaults={
                'role': 'admin' if str(tg_id) == ADMIN_TG_ID else 'cliente',
                'staff_role': 'admin' if str(tg_id) == ADMIN_TG_ID else 'none',
            },
        )
    role = role_obj.role
    is_admin = (str(tg_id) == ADMIN_TG_ID) or (getattr(role_obj, 'staff_role', 'none') == 'admin') or (role == 'admin')
    is_mod = is_admin or (getattr(role_obj, 'staff_role', 'none') == 'moderador') or (role == 'moderador')

    user_profile, _ = UserProfile.objects.get_or_create(telegram_user_id=tg_id)
    raw_user = request.GET.get('tg_username') or ''
    if raw_user and str(raw_user).strip() not in ['', 'None', 'undefined', 'null']:
        clean_handle = str(raw_user).strip()
        if not clean_handle.startswith('@') and not clean_handle.startswith('Noble_') and not clean_handle.startswith('Miembro_'):
            clean_handle = f"@{clean_handle}"
        clean_handle = clean_handle[:100]
        if user_profile.username != clean_handle:
            user_profile.username = clean_handle
            user_profile.save(update_fields=['username'])
        IdolProfile.objects.filter(telegram_user_id=tg_id).update(owner_username=clean_handle)

    total_idols = IdolProfile.objects.count()
    my_idols_qs = IdolProfile.objects.filter(telegram_user_id=tg_id)
    my_idols_count = my_idols_qs.count()
    try:
        my_idol_names = list(my_idols_qs.values_list('stage_name', flat=True)[:4])
    except Exception:
        my_idol_names = []
    my_activity = store.get_member_activity(tg_id)
    guide = store.get_guide_config()

    open_tickets_count = 0
    pending_joins_count = 0
    stars_pending_orders_count = 0
    if is_mod:
        try:
            open_tickets_count = sum(1 for t in store.list_tickets() if t.get('status') != 'resolved')
            pending_joins_count = len(store.list_join_requests(only_pending=True)) + len(store.list_interviews(only_pending=True))
        except Exception:
            open_tickets_count = 0
            pending_joins_count = 0
        try:
            from core import stars_store as _st_menu
            stars_pending_orders_count = sum(
                1 for o in (_st_menu.list_orders() or []) if o.get('status') == 'pending'
            )
        except Exception:
            stars_pending_orders_count = 0

    casino_chips = 0
    try:
        c_wallet = store.get_casino_wallet(tg_id, display_name=user_profile.username or '')
        casino_chips = int((c_wallet or {}).get('chips', 0) or 0)
    except Exception:
        casino_chips = 0

    available_idols_count = 0
    try:
        active_rps = store.list_active_rp_sessions()
        available_idols_count = sum(1 for s in active_rps if s.get('status') == 'available')
    except Exception:
        available_idols_count = 0

    is_idol_eligible = False
    stars_balance = 0
    stars_rank_label = 'Trainee'
    stars_claimable = 0
    try:
        from core import stars_store
        is_idol_eligible = bool(stars_store.is_eligible_idol(tg_id))
        if is_idol_eligible:
            sp = stars_store.get_idol_stars_profile(tg_id) or {}
            stars_balance = int(sp.get('balance', 0) or 0)
            stars_rank_label = str((sp.get('rank') or {}).get('label') or 'Trainee')
            stars_claimable = int(sp.get('claimable_count', 0) or 0)
    except Exception:
        pass

    idol_quota = None
    if role == 'idol' or my_idols_count > 0 or is_idol_eligible:
        try:
            idol_quota = store.get_idol_retention_status(tg_id)
        except Exception:
            idol_quota = None

    is_hiatus_active = bool(getattr(user_profile, 'is_shield_active', False))

    raw_disp = (user_profile.username or '').strip()
    if not raw_disp or raw_disp.lower().startswith(('noble_', 'none', 'undefined', 'null')):
        display_name = f"Miembro #{str(tg_id)[-4:]}"
    else:
        display_name = raw_disp

    return render(request, 'core/menu.html', {
        'tg_id': tg_id,
        'tg_username': display_name,
        'display_name': display_name,
        'role': role,
        'is_admin': is_admin,
        'is_mod': is_mod,
        'user_profile': user_profile,
        'total_idols': total_idols,
        'my_idols_count': my_idols_count,
        'my_idol_names': my_idol_names,
        'my_activity': my_activity,
        'guide': guide,
        'open_tickets_count': open_tickets_count,
        'pending_joins_count': pending_joins_count,
        'stars_pending_orders_count': stars_pending_orders_count,
        'casino_chips': casino_chips,
        'available_idols_count': available_idols_count,
        'is_idol_eligible': is_idol_eligible,
        'stars_balance': stars_balance,
        'stars_rank_label': stars_rank_label,
        'stars_claimable': stars_claimable,
        'idol_quota': idol_quota,
        'is_hiatus_active': is_hiatus_active,
    })


def choose_role(request):
    tg_id = resolve_secure_tg_id(request)
    from core import celestia_store as store

    if str(tg_id) != ADMIN_TG_ID and not is_user_in_group(tg_id):
        return render(request, 'core/access_denied.html', store.get_access_denied_context(tg_id))    
    
    force_choose = request.GET.get('force') == '1'
    existing_role = UserRole.objects.filter(telegram_id=tg_id).first()
    if existing_role and not force_choose and request.method != 'POST':
        return redirect(f'/?tg_id={tg_id}')

    if request.method == 'POST':
        selected_role = (request.POST.get('role') or 'cliente').strip().lower()
        if selected_role not in ('idol', 'cliente'):
            selected_role = 'cliente'
        clean_id = _safe_tg_int(request.POST.get('tg_id')) or tg_id

        request.session['tg_id'] = clean_id

        user_role_obj, created_ur = UserRole.objects.get_or_create(
            telegram_id=clean_id,
            defaults={'role': selected_role, 'staff_role': 'admin' if str(clean_id) == ADMIN_TG_ID else 'none'},
        )
        if not created_ur and user_role_obj.role != selected_role:
            user_role_obj.role = selected_role
            user_role_obj.save(update_fields=['role'])
        
        UserProfile.objects.get_or_create(telegram_user_id=clean_id, defaults={'level': 1, 'current_xp': 0})
        
        tipo_nombre = "Idol Real 🌹" if selected_role == 'idol' else "Cliente VIP 🥂"
        messages.success(request, f"✨ ¡Bienvenido al Reino como {tipo_nombre}!")
        return redirect(f'/?tg_id={clean_id}')

    return redirect(f'/celestia/idols/?tg_id={tg_id}&debut=1')


def my_profile(request):
    has_id = (
        request.GET.get('tg_id') or 
        request.POST.get('tg_id') or 
        request.COOKIES.get('tg_id') or 
        request.session.get('tg_id')
    )
    if not has_id or str(has_id).strip() in ['', 'None', 'undefined', 'null']:
        return redirect('/')

    tg_id = resolve_secure_tg_id(request)
    tg_username = (request.GET.get('tg_username') or request.POST.get('tg_username') or f'Noble_{tg_id}').strip()[:100]
    active_tab = request.GET.get('tab', 'logros')

    profile, _ = UserProfile.objects.get_or_create(
        telegram_user_id=tg_id,
        defaults={'username': tg_username}
    )
    
    from core import celestia_store as store
    role_obj = UserRole.objects.filter(telegram_id=tg_id).first()
    if not role_obj:
        if str(tg_id) == ADMIN_TG_ID or is_user_in_group(tg_id):
            role_obj = store.ensure_group_member_registered(tg_id, username=tg_username)
        if not role_obj:
            return redirect(f'/celestia/entrevista/?tg_id={tg_id}')

    has_idols_created = IdolProfile.objects.filter(telegram_user_id=tg_id).exists()
    is_idol = (role_obj.role == 'idol') or has_idols_created or (str(tg_id) == ADMIN_TG_ID and has_idols_created)
    
    wallet = None
    pet = None
    all_idols = IdolProfile.objects.all().order_by('stage_name')
    mis_idols = IdolProfile.objects.filter(telegram_user_id=tg_id)

    if request.method == 'POST':
        raw_uname = request.POST.get('username')
        profile.username = (raw_uname if raw_uname is not None else (profile.username or '')).strip()[:100]
        raw_title = request.POST.get('title')
        if raw_title is not None:
            profile.title = str(raw_title).strip()[:50] or profile.title
        profile.bio = (request.POST.get('bio') or '').strip()[:250]

        # 1. Marco cosmético de avatar (Protección de Marcos Imperiales)
        desired_frame = (request.POST.get('avatar_frame') or profile.avatar_frame or 'gold').strip()[:20]
        if desired_frame in ['flame', 'diamond', 'neon'] and not profile.has_custom_avatar_frame:
            messages.error(request, "⚠️ Los Marcos Imperiales (Carmesí, Diamante y Neón) requieren la compra del marco en el Bazar.")
        else:
            profile.avatar_frame = desired_frame

        raw_motto = request.POST.get('motto')
        profile.motto = (raw_motto if raw_motto is not None else (profile.motto or '')).strip()[:120]
        raw_theme = request.POST.get('profile_theme')
        if raw_theme is not None:
            profile.profile_theme = str(raw_theme).strip()[:30] or profile.profile_theme

        # 2. Insignia VIP
        new_vip_badge = request.POST.get('vip_badge')
        if new_vip_badge:
            profile.vip_badge = str(new_vip_badge).strip()[:30]

        # 3. Título personalizado (Solo editable si compró el ítem en el Bazar o tiene el permiso activo)
        if profile.has_vip_badge or profile.custom_title_text:
            new_custom_title = (request.POST.get('custom_title_text') or '').strip()
            if new_custom_title:
                profile.custom_title_text = new_custom_title[:60]

        # 4. Musa devota
        if not is_idol:
            fav_id = _safe_tg_int(request.POST.get('favorite_idol'))
            profile.favorite_idol = IdolProfile.objects.filter(id=fav_id).first() if fav_id else None
            
        profile.save()
        mensaje = "✨ ¡Camerino de Musa actualizado con éxito!" if is_idol else "✨ ¡Pasaporte Noble actualizado con éxito!"
        messages.success(request, mensaje)
        
        # 👈 Redirige manteniendo la pestaña de 'ajustes' abierta para ver los cambios de inmediato
        return redirect(f'/profile/?tg_id={tg_id}&tg_username={encode_param(profile.username)}&tab=ajustes')

    total_servicios = sum(i.services_done for i in mis_idols)
    idol_posts = Post.objects.filter(idol__in=mis_idols)
    ventas_vip = PostUnlock.objects.filter(post__in=idol_posts).count()
    likes_totales = sum(p.likes for p in idol_posts)

    user_rank = profile.get_rank_name(is_idol=is_idol)
    unlocks_count = 0

    if is_idol:
        achievements = [
            {'id': 'idol_born', 'name': 'Primera Huella', 'desc': 'Registrar tu primer perfil de Idol en Celestia', 'icon': '🎤', 'unlocked': mis_idols.count() >= 1, 'progress': f"{mis_idols.count()}/1 Idol"},
            {'id': 'idol_double_trouble', 'name': 'Doble Identidad', 'desc': 'Mantener activas tus 2 fichas de Idols oficiales', 'icon': '👑', 'unlocked': mis_idols.count() >= 2, 'progress': f"{mis_idols.count()}/2 Idols"},
            {'id': 'idol_star_15', 'name': 'Estrella en Ascenso', 'desc': 'Alcanzar el Nivel 15 en Celestia', 'icon': '✨', 'unlocked': profile.level >= 15, 'progress': f"Lvl {profile.level}/15"},
            {'id': 'idol_legend_30', 'name': 'Leyenda de Celestia', 'desc': 'Alcanzar el Nivel 30 de reputación', 'icon': '⚜️', 'unlocked': profile.level >= 30, 'progress': f"Lvl {profile.level}/30"},
        ]
    else:
        achievements = [
            {'id': 'court_iniciado', 'name': 'Bienvenida a Celestia', 'desc': 'Alcanzar el Nivel 5 en Celestia', 'icon': '✨', 'unlocked': profile.level >= 5, 'progress': f"Lvl {profile.level}/5"},
            {'id': 'court_noble', 'name': 'Miembro Destacado', 'desc': 'Alcanzar el Nivel 15 en el grupo', 'icon': '🥂', 'unlocked': profile.level >= 15, 'progress': f"Lvl {profile.level}/15"},
            {'id': 'court_legend', 'name': 'Leyenda de Celestia', 'desc': 'Alcanzar el Nivel 30 en el grupo', 'icon': '👑', 'unlocked': profile.level >= 30, 'progress': f"Lvl {profile.level}/30"},
            {'id': 'devotion_mark', 'name': 'Idol Favorita', 'desc': 'Elegir a tu Idol favorita en tu perfil', 'icon': '⭐', 'unlocked': profile.favorite_idol is not None, 'progress': "Elegida" if profile.favorite_idol is not None else "Pendiente"},
        ]

    try:
        raw_pinned = profile.get_pinned_items() if hasattr(profile, 'get_pinned_items') else getattr(profile, 'pinned_items', [])
        if isinstance(raw_pinned, str):
            import json
            try:
                raw_pinned = json.loads(raw_pinned)
            except Exception:
                raw_pinned = []
        pinned_items = raw_pinned if isinstance(raw_pinned, list) else []
    except Exception:
        pinned_items = []

    return render(request, 'core/profile.html', {
        'tg_id': tg_id,
        'profile': profile,
        'wallet': wallet,
        'pet': pet,
        'all_idols': all_idols,
        'mis_idols': mis_idols,
        'is_idol': is_idol,
        'user_rank': user_rank,
        'total_servicios': total_servicios,
        'ventas_vip': ventas_vip,
        'likes_totales': likes_totales,
        'achievements': achievements,
        'unlocks_count': unlocks_count,
        'active_tab': active_tab,
        'pinned_items': pinned_items,
    })


def leaderboard(request):
    tg_id = resolve_secure_tg_id(request)

    top_idols = IdolProfile.objects.annotate(
        total_unlocks=Count('posts__unlocks', distinct=True),
        total_likes=Sum('posts__likes')
    ).order_by('-total_unlocks', '-rating')[:10]

    top_profiles = UserProfile.objects.order_by('-level', '-total_xp')[:10]
    user_ids = [p.telegram_user_id for p in top_profiles]

    idols_dict = {}
    for i in IdolProfile.objects.filter(telegram_user_id__in=user_ids):
        if i.owner_username and not i.owner_username.startswith('Noble_'):
            idols_dict[i.telegram_user_id] = i.owner_username

    magnates = []
    for prof in top_profiles:
        display_name = None
        if prof.username and not str(prof.username).lower().startswith('noble_'):
            display_name = prof.username
        elif prof.telegram_user_id in idols_dict:
            display_name = idols_dict[prof.telegram_user_id]

        if not display_name:
            display_name = f"Miembro #{str(prof.telegram_user_id)[-4:]}"

        titulo = prof.custom_title_text if prof.custom_title_text else prof.get_rank_name()
        magnates.append({
            'telegram_id': str(prof.telegram_user_id)[-4:],
            'full_id': prof.telegram_user_id,
            'name': display_name,
            'balance': prof.total_xp,
            'titulo': titulo,
            'nivel': prof.level,
            'avatar_frame': prof.avatar_frame or 'gold',
            'is_me': (str(prof.telegram_user_id) == str(tg_id)),
        })

    return render(request, 'core/leaderboard.html', {
        'tg_id': tg_id,
        'top_idols': top_idols,
        'magnates': magnates
    })


@admin_required
def admin_panel(request, admin_tg_id):
    if request.method == "POST":
        accion = request.POST.get('accion')
        is_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.POST.get('ajax') == '1'

        if accion == 'add_user_role':
            identifier = (request.POST.get('identifier') or '').strip()
            username_label = (request.POST.get('username_label') or '').strip()
            new_role = (request.POST.get('new_role') or 'cliente').strip().lower()
            new_staff = (request.POST.get('new_staff') or 'none').strip().lower()
            idol_stage = (request.POST.get('idol_stage_name') or '').strip()[:60]
            idol_group = (request.POST.get('idol_group') or '').strip()[:60]

            if new_role not in ('idol', 'cliente', 'none'):
                new_role = 'cliente'
            if new_staff not in ('none', 'moderador', 'admin'):
                new_staff = 'none'

            target_id = _safe_tg_int(identifier)
            if target_id:
                pass
            elif identifier:
                clean_u = identifier.lstrip('@')
                found_p = (
                    UserProfile.objects.filter(username__iexact=f"@{clean_u}").first()
                    or UserProfile.objects.filter(username__iexact=clean_u).first()
                )
                if found_p:
                    target_id = int(found_p.telegram_user_id)

            if not target_id:
                messages.error(request, "No se encontró ese usuario. Ingresa su Telegram ID numérico (puede obtenerlo con /id) o un @usuario ya registrado.")
                return redirect(f"{request.path}?tg_id={admin_tg_id}")

            if str(target_id) == str(ADMIN_TG_ID):
                new_staff = 'admin'
            if idol_stage:
                new_role = 'idol'

            r_obj, _ = UserRole.objects.update_or_create(
                telegram_id=target_id,
                defaults={'role': new_role, 'staff_role': new_staff},
            )
            prof, _ = UserProfile.objects.get_or_create(
                telegram_user_id=target_id,
                defaults={'username': f"Miembro_{str(target_id)[-4:]}"},
            )
            if username_label:
                clean_lbl = username_label if username_label.startswith('@') else f"@{username_label}"
                prof.username = clean_lbl
                prof.save(update_fields=['username'])
                IdolProfile.objects.filter(telegram_user_id=target_id).update(owner_username=clean_lbl)

            idol_note = ""
            if idol_stage:
                dup = IdolProfile.objects.filter(stage_name__iexact=idol_stage).exclude(telegram_user_id=target_id).first()
                if dup:
                    messages.warning(request, f"Rol guardado, pero la Idol «{dup.stage_name}» ya pertenece a {dup.get_display_owner()}.")
                else:
                    exists_same = IdolProfile.objects.filter(telegram_user_id=target_id, stage_name__iexact=idol_stage).exists()
                    if (not exists_same) and IdolProfile.objects.filter(telegram_user_id=target_id).count() >= 2:
                        messages.warning(request, f"Rol guardado, pero el usuario {target_id} ya alcanzó el máximo de 2 Idols.")
                    else:
                        try:
                            IdolProfile.objects.update_or_create(
                                telegram_user_id=target_id,
                                stage_name=idol_stage,
                                defaults={
                                    'group': idol_group,
                                    'owner_username': (prof.username or f"Miembro_{str(target_id)[-4:]}")[:100],
                                    'bio': f"Idol asignada en Celestia ({idol_group or 'K-Pop'}).",
                                },
                            )
                            idol_note = f" + Idol {idol_stage}"
                        except Exception as _ve:
                            messages.warning(request, f"Rol guardado, pero no se pudo asignar «{idol_stage}»: {_ve}")

            AdminAuditLog.objects.create(
                admin_tg_id=admin_tg_id,
                action='add_user_role',
                target_tg_id=target_id,
                details=f"Asignado rol={new_role}, staff={new_staff}{idol_note}",
            )
            messages.success(request, f"✦ Roles guardados para {prof.username or target_id}: Rol={new_role.upper()} · Staff={new_staff.upper()}{idol_note}.")
            return redirect(f"{request.path}?tg_id={admin_tg_id}")

        elif accion == 'change_game_role':
            target_id = _safe_tg_int(request.POST.get('target_id'))
            if not target_id:
                err = "ID de usuario inválido."
                if is_ajax:
                    return JsonResponse({'success': False, 'error': err})
                messages.error(request, err)
                return redirect(f"{request.path}?tg_id={admin_tg_id}")
            new_role = (request.POST.get('new_role') or 'none').strip().lower()
            if new_role not in ('idol', 'cliente', 'none'):
                new_role = 'none'
            r_obj, _ = UserRole.objects.get_or_create(telegram_id=target_id, defaults={'role': new_role, 'staff_role': 'none'})
            r_obj.role = new_role
            r_obj.save(update_fields=['role'])
            AdminAuditLog.objects.create(admin_tg_id=admin_tg_id, action='game_role_change', target_tg_id=target_id, details=f"Rol de juego cambiado a {new_role}")

            lbl = {'idol': '🎀 IDOL', 'cliente': '💎 CLIENTE', 'none': '⚪ SIN ROL'}[new_role]
            if is_ajax:
                return JsonResponse({'success': True, 'message': f"Rol actualizado a {lbl}", 'role': new_role})

            messages.success(request, f"🎭 Rol de juego de {target_id} actualizado a {lbl}.")
            return redirect(f"{request.path}?tg_id={admin_tg_id}")

        elif accion == 'change_staff_role':
            target_id = _safe_tg_int(request.POST.get('target_id'))
            if not target_id:
                err = "ID de usuario inválido."
                if is_ajax:
                    return JsonResponse({'success': False, 'error': err})
                messages.error(request, err)
                return redirect(f"{request.path}?tg_id={admin_tg_id}")
            new_staff = (request.POST.get('new_staff') or 'none').strip().lower()
            if new_staff not in ('none', 'moderador', 'admin'):
                new_staff = 'none'
            if str(target_id) == str(ADMIN_TG_ID) and new_staff != 'admin':
                err = "No puedes quitar el cargo de Admin a la cuenta principal."
                if is_ajax:
                    return JsonResponse({'success': False, 'error': err})
                messages.error(request, err)
                return redirect(f"{request.path}?tg_id={admin_tg_id}")

            r_obj, _ = UserRole.objects.get_or_create(telegram_id=target_id, defaults={'role': 'cliente', 'staff_role': new_staff})
            r_obj.staff_role = new_staff
            if r_obj.role in ('admin', 'moderador'):
                r_obj.role = 'idol' if IdolProfile.objects.filter(telegram_user_id=target_id).exists() else 'cliente'
            r_obj.save(update_fields=['staff_role', 'role'])
            AdminAuditLog.objects.create(admin_tg_id=admin_tg_id, action='staff_role_change', target_tg_id=target_id, details=f"Cargo de staff: {new_staff}")

            lbl = {'admin': '👑 ADMIN', 'moderador': '🛡️ MOD', 'none': '👤 SIN CARGO'}[new_staff]
            if is_ajax:
                return JsonResponse({'success': True, 'message': f"Cargo actualizado a {lbl}", 'staff_role': new_staff})

            messages.success(request, f"🛡️ Cargo de Staff de {target_id} actualizado a {lbl}.")
            return redirect(f"{request.path}?tg_id={admin_tg_id}")

        elif accion == 'clear_user_roles':
            target_id = _safe_tg_int(request.POST.get('target_id'))
            if not target_id:
                err = "ID de usuario inválido."
                if is_ajax:
                    return JsonResponse({'success': False, 'error': err})
                messages.error(request, err)
                return redirect(f"{request.path}?tg_id={admin_tg_id}")
            r_obj, _ = UserRole.objects.get_or_create(telegram_id=target_id, defaults={'role': 'none', 'staff_role': 'none'})
            r_obj.role = 'none'
            r_obj.staff_role = 'admin' if str(target_id) == str(ADMIN_TG_ID) else 'none'
            r_obj.save(update_fields=['role', 'staff_role'])
            AdminAuditLog.objects.create(admin_tg_id=admin_tg_id, action='clear_user_roles', target_tg_id=target_id, details="Roles retirados")
            msg = "🚫 Roles retirados (se conserva Admin principal)." if str(target_id) == str(ADMIN_TG_ID) else "🚫 Todos los roles retirados del usuario."
            if is_ajax:
                return JsonResponse({'success': True, 'message': msg, 'role': r_obj.role, 'staff_role': r_obj.staff_role})
            messages.success(request, msg)
            return redirect(f"{request.path}?tg_id={admin_tg_id}")

        elif accion == 'assign_idol_to_user':
            target_id = _safe_tg_int(request.POST.get('target_id'))
            if not target_id:
                messages.error(request, "ID de usuario inválido.")
                return redirect(f"{request.path}?tg_id={admin_tg_id}")
            stage_name = (request.POST.get('stage_name') or '').strip()[:60]
            group_name = (request.POST.get('group_name') or '').strip()[:60]
            if not stage_name:
                messages.error(request, "Escribe el nombre artístico de la Idol.")
                return redirect(f"{request.path}?tg_id={admin_tg_id}")
            dup = IdolProfile.objects.filter(stage_name__iexact=stage_name).exclude(telegram_user_id=target_id).first()
            if dup:
                messages.error(request, f"«{dup.stage_name}» ya pertenece a {dup.get_display_owner()}.")
                return redirect(f"{request.path}?tg_id={admin_tg_id}")
            exists_same = IdolProfile.objects.filter(telegram_user_id=target_id, stage_name__iexact=stage_name).exists()
            if (not exists_same) and IdolProfile.objects.filter(telegram_user_id=target_id).count() >= 2:
                messages.error(request, "Este usuario ya tiene el máximo de 2 Idols registradas. Retira una antes de asignar otra.")
                return redirect(f"{request.path}?tg_id={admin_tg_id}")
            prof, _ = UserProfile.objects.get_or_create(telegram_user_id=target_id)
            try:
                IdolProfile.objects.update_or_create(
                    telegram_user_id=target_id,
                    stage_name=stage_name,
                    defaults={
                        'group': group_name,
                        'owner_username': (prof.username or f"Miembro_{str(target_id)[-4:]}")[:100],
                        'bio': f"Idol asignada por Staff ({group_name or 'K-Pop'}).",
                    },
                )
            except Exception as _ve:
                messages.error(request, f"No se pudo asignar la Idol: {_ve}")
                return redirect(f"{request.path}?tg_id={admin_tg_id}")
            try:
                from core import celestia_store as _cstore
                _cnt = IdolProfile.objects.filter(telegram_user_id=target_id).count()
                _cstore.clear_pending_release_for_slot(target_id, _cnt)
            except Exception:
                pass
            r_obj, _ = UserRole.objects.get_or_create(telegram_id=target_id, defaults={'role': 'idol', 'staff_role': 'none'})
            r_obj.role = 'idol'
            if str(target_id) == str(ADMIN_TG_ID):
                r_obj.staff_role = 'admin'
            r_obj.save(update_fields=['role', 'staff_role'])
            AdminAuditLog.objects.create(admin_tg_id=admin_tg_id, action='assign_idol', target_tg_id=target_id, details=f"Idol asignada: {stage_name} ({group_name})")
            messages.success(request, f"🎀 Idol «{stage_name}» asignada a {prof.username or target_id}.")
            return redirect(f"{request.path}?tg_id={admin_tg_id}")

        elif accion == 'remove_idol_from_user':
            idol_id_int = _safe_tg_int(request.POST.get('idol_id', '').strip())
            if idol_id_int:
                idol_obj = IdolProfile.objects.filter(id=idol_id_int).first()
                if idol_obj:
                    t_uid = idol_obj.telegram_user_id
                    s_name = idol_obj.stage_name
                    idol_obj.delete()
                    AdminAuditLog.objects.create(admin_tg_id=admin_tg_id, action='remove_idol', target_tg_id=t_uid, details=f"Idol retirada: {s_name}")
                    messages.success(request, f"✕ Idol «{s_name}» retirada del usuario.")
            return redirect(f"{request.path}?tg_id={admin_tg_id}")

        elif accion == 'delete_user':
            from core import celestia_store as store
            target_id_int = _safe_tg_int(request.POST.get('target_id', '').strip())
            if not target_id_int:
                err = "ID de usuario inválido."
                if is_ajax:
                    return JsonResponse({'success': False, 'error': err})
                messages.error(request, err)
                return redirect(f"{request.path}?tg_id={admin_tg_id}")
            if str(target_id_int) in (str(ADMIN_TG_ID), str(admin_tg_id)):
                err = "No puedes eliminar la cuenta principal de Administrador."
                if is_ajax:
                    return JsonResponse({'success': False, 'error': err})
                messages.error(request, err)
                return redirect(f"{request.path}?tg_id={admin_tg_id}")
            store.delete_user_completely(target_id_int, actor_tg_id=admin_tg_id)
            msg = f"🗑️ Usuario {target_id_int} eliminado completamente del sistema."
            if is_ajax:
                return JsonResponse({'success': True, 'message': msg, 'deleted_id': target_id_int})
            messages.success(request, msg)
            return redirect(f"{request.path}?tg_id={admin_tg_id}")

        elif accion == 'toggle_ban':
            target_id = _safe_tg_int(request.POST.get('target_id'))
            user = UserRole.objects.filter(telegram_id=target_id).first() if target_id else None
            if not user:
                err = "Usuario no encontrado."
                if is_ajax:
                    return JsonResponse({'success': False, 'error': err})
                messages.error(request, err)
                return redirect(f"{request.path}?tg_id={admin_tg_id}")
            user.is_banned = not user.is_banned
            user.ban_reason = request.POST.get('ban_reason', 'Sanción de la Corona') if user.is_banned else None
            user.save()
            
            estado_txt = "BANEADO (Mazmorra)" if user.is_banned else "LIBERADO"
            AdminAuditLog.objects.create(admin_tg_id=admin_tg_id, action='ban_toggle', target_tg_id=target_id, details=estado_txt)

            if is_ajax:
                return JsonResponse({'success': True, 'message': f"Usuario {estado_txt}", 'is_banned': user.is_banned})

            messages.warning(request, f"⚖️ Usuario {target_id}: {estado_txt}.")
            return redirect(f"{request.path}?tg_id={admin_tg_id}")

        elif accion == 'grant_shield':
            target_id = _safe_tg_int(request.POST.get('target_id'))
            if not target_id:
                err = "ID de usuario inválido."
                if is_ajax:
                    return JsonResponse({'success': False, 'error': err})
                messages.error(request, err)
                return redirect(f"{request.path}?tg_id={admin_tg_id}")
            try:
                days = max(1, min(3650, int(request.POST.get('shield_days', 15) or 15)))
            except (ValueError, TypeError):
                days = 15
            prof, _ = UserProfile.objects.get_or_create(telegram_user_id=target_id)
            curr = prof.inactivity_shield_until if prof.is_shield_active else timezone.now()
            prof.inactivity_shield_until = curr + timedelta(days=days)
            prof.save()
            msg = f"🛡️ Salvoconducto concedido a {target_id} por +{days} días."
            AdminAuditLog.objects.create(admin_tg_id=admin_tg_id, action='grant_shield', target_tg_id=target_id, details=msg)

            if is_ajax:
                return JsonResponse({'success': True, 'message': msg, 'days': prof.days_of_shield_remaining})

            messages.success(request, msg)
            return redirect(f"{request.path}?tg_id={admin_tg_id}")



        elif accion == 'sync_group_members':
            from core import celestia_store as store
            try:
                res_sync = store.sync_unregistered_group_members(force=True)
                messages.success(
                    request,
                    f"🔄 Sincronización completada: {res_sync.get('registered_count', 0)} miembro(s) del grupo auto-registrados como Clientes ({res_sync.get('bots_removed', 0)} bots excluidos)."
                )
            except Exception as _sync_err:
                messages.error(request, f"⚠️ Error durante la sincronización: {_sync_err}")
            return redirect(f"{request.path}?tg_id={admin_tg_id}")

        elif accion == 'purge_test_data':
            from core import celestia_store as store
            store.full_reset_from_zero(admin_tg_id)
            request.session.flush()
            request.session['tg_id'] = int(admin_tg_id)
            messages.success(request, "🔄 Reinicio total desde 0 completado. Todos los usuarios, idols, entrevistas y datos fueron borrados; todos deberán registrarse desde 0 (incluidos quienes ya están en el grupo).")
            return redirect(f"{request.path}?tg_id={admin_tg_id}")

    # Auto-registrar miembros humanos del grupo oficial como Clientes (excluyendo bots) antes de limpiar huérfanos
    from core import celestia_store as store
    try:
        store.sync_unregistered_group_members(force=False)
    except Exception:
        pass
    existing_role_ids = set(UserRole.objects.values_list('telegram_id', flat=True))
    idol_owner_ids = set(IdolProfile.objects.values_list('telegram_user_id', flat=True))
    for m_id in (idol_owner_ids - existing_role_ids):
        store.ensure_group_member_registered(m_id)
        existing_role_ids.add(m_id)
    UserProfile.objects.exclude(telegram_user_id__in=existing_role_ids).exclude(telegram_user_id=int(ADMIN_TG_ID)).delete()

    usuarios_roles = list(UserRole.objects.all().order_by('-id'))
    user_ids = [u.telegram_id for u in usuarios_roles]

    profiles_map = {p.telegram_user_id: p for p in UserProfile.objects.filter(telegram_user_id__in=user_ids)}
    idols_map = {}
    idols_objs_map = {}
    for i in IdolProfile.objects.filter(telegram_user_id__in=user_ids).order_by('stage_name'):
        idols_map.setdefault(i.telegram_user_id, []).append(i.stage_name)
        idols_objs_map.setdefault(i.telegram_user_id, []).append({'id': i.id, 'stage_name': i.stage_name, 'group': i.group or ''})

    total_oro = 0
    total_bans = 0
    total_inmunes = 0
    total_staff = 0
    total_idols_users = 0
    total_clientes = 0

    for u in usuarios_roles:
        prof = profiles_map.get(u.telegram_id)
        u.balance = 0
        u.profile = prof
        u.display_name = prof.username if (prof and prof.username) else f"Miembro_{str(u.telegram_id)[-4:]}"
        u.display_username = f"@{prof.username.replace('@','')}" if (prof and prof.username and not str(prof.username).isdigit()) else "Sin @"
        u.user_level = prof.level if prof else 1
        u.idol_names = idols_map.get(u.telegram_id, [])
        u.idol_objs = idols_objs_map.get(u.telegram_id, [])

        staff = getattr(u, 'staff_role', 'none') or 'none'
        u.is_user_admin = (str(u.telegram_id) == ADMIN_TG_ID) or (staff == 'admin') or (u.role == 'admin')
        u.is_user_mod = (not u.is_user_admin) and ((staff == 'moderador') or (u.role == 'moderador'))
        u.is_user_idol = (u.role == 'idol') or (len(u.idol_names) > 0)
        u.is_user_client = (u.role in ('cliente', 'client', 'vip')) and not u.is_user_idol
        u.effective_game_role = 'idol' if u.role == 'idol' else ('cliente' if u.role in ('cliente', 'client', 'vip') else 'none')
        u.effective_staff_role = 'admin' if u.is_user_admin else ('moderador' if u.is_user_mod else 'none')

        if u.is_user_admin or u.is_user_mod:
            total_staff += 1
        if u.is_user_idol:
            total_idols_users += 1
        elif u.is_user_client:
            total_clientes += 1

        u.user_rank = prof.get_rank_name(is_idol=u.is_user_idol) if prof else "Miembro"

        u.is_shield_active = prof.is_shield_active if prof else False
        u.shield_days = prof.days_of_shield_remaining if prof else 0
        if u.is_shield_active:
            total_inmunes += 1

        if u.is_banned:
            total_bans += 1

    idols = IdolProfile.objects.all()
    broadcast_msg = KingdomSetting.get_val('broadcast_message', '')
    broadcast_active = KingdomSetting.get_val('broadcast_active', 'false') == 'true'
    audit_logs = AdminAuditLog.objects.all().order_by('-created_at')[:20]
    total_cards = 0

    feed_theme_title = KingdomSetting.get_val('feed_theme_title', '').strip()
    feed_theme_msg = KingdomSetting.get_val('feed_theme_message', '').strip()
    feed_theme_banner = KingdomSetting.get_val('feed_theme_banner', '').strip()
    feed_theme_active = KingdomSetting.get_val('feed_theme_active', 'false').strip().lower() in ('true', '1', 'yes', 'si')

    feed_theme = {
        'is_active': feed_theme_active,
        'title': feed_theme_title,
        'message': feed_theme_msg,
        'banner_url': feed_theme_banner,
        'has_content': bool(feed_theme_title or feed_theme_msg or feed_theme_banner),
    }

    active_tab = request.GET.get('tab', 'censo')
    if active_tab not in ('censo', 'decretos', 'purgas', 'auditoria'):
        active_tab = 'censo'

    return render(request, 'core/admin_panel.html', {
        'admin_tg_id': admin_tg_id,
        'usuarios': usuarios_roles,
        'idols': idols,
        'total_usuarios': len(usuarios_roles),
        'total_staff': total_staff,
        'total_idols_users': total_idols_users,
        'total_clientes': total_clientes,
        'total_oro': total_oro,
        'total_baneados': total_bans,
        'total_inmunes': total_inmunes,
        'total_cards': total_cards,
        'broadcast_msg': broadcast_msg,
        'broadcast_active': broadcast_active,
        'audit_logs': audit_logs,
        'feed_theme': feed_theme,
        'active_tab': active_tab,
    })


def _process_telegram_update(data):
    from django.db import close_old_connections
    close_old_connections()
    import html as py_html
    import re
    from collections import defaultdict
    from core import celestia_store as store
    from core.telegram_notify import (
        delete_telegram_message,
        schedule_delete_telegram_message,
        send_telegram_msg_ephemeral,
        sync_bot_commands,
        trigger_sync_bot_commands_bg,
        restrict_chat_member,
        ban_chat_member,
        approve_chat_join_request,
        decline_chat_join_request,
        answer_callback_query,
        edit_message_text,
        edit_message_reply_markup,
        send_telegram_msg_result,
    )
    trigger_sync_bot_commands_bg()

    def _close_btn(owner_uid=0):
        return {'text': '🗑️ Cerrar', 'callback_data': f'msg_close:{int(owner_uid or 0)}'}

    def _send_ephemeral_if_group(
        target_chat_id,
        text_html,
        in_group_flag=False,
        delay_sec=60,
        owner_uid=0,
        inline_keyboard=None,
        button_text=None,
        button_url=None,
        thread_id=None,
        add_close=True,
    ):
        kb = [list(r) for r in inline_keyboard] if inline_keyboard else []
        if not kb and button_text and button_url:
            kb.append([{'text': button_text, 'url': button_url}])
        if in_group_flag and add_close:
            has_close = any(
                str(btn.get('callback_data', '')).startswith('msg_close:')
                for row in kb for btn in row if isinstance(btn, dict)
            )
            if not has_close:
                kb.append([_close_btn(owner_uid)])
        if in_group_flag:
            return send_telegram_msg_ephemeral(
                chat_id=target_chat_id,
                text=text_html,
                delay_sec=delay_sec,
                inline_keyboard=(kb or None),
                message_thread_id=thread_id,
            )
        return send_telegram_msg_result(
            chat_id=target_chat_id,
            text=text_html,
            inline_keyboard=(kb or None),
            message_thread_id=thread_id,
        )

    def _is_staff_id(uid):
        if not uid:
            return False
        if str(uid) == ADMIN_TG_ID:
            return True
        r = UserRole.objects.filter(telegram_id=uid).first()
        return bool(r and (r.is_admin or r.is_moderator))

    def _notify_staff_tg(text, inline_keyboard=None, button_text=None, button_url=None):
        staff_ids = {int(ADMIN_TG_ID)}
        for r in UserRole.objects.all():
            if r.is_admin or r.is_moderator:
                staff_ids.add(int(r.telegram_id))
        for sid in staff_ids:
            send_telegram_msg(
                chat_id=sid,
                text=text,
                inline_keyboard=inline_keyboard,
                button_text=button_text,
                button_url=button_url.format(tg_id=sid) if (button_url and '{tg_id}' in button_url) else button_url,
            )

    try:
        def _build_help_menu(cat='main', is_staff_flag=False, in_group=True, uid_for_link=0):
            portal_link = _bot_url("entrar") if in_group else f"{_app_url()}/?tg_id={uid_for_link}"
            if cat == 'idols':
                txt = (
                    "🎀 <b>IDOLS Y CITAS DE ROL</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    "• <code>/idols</code> — Lista oficial de Idols\n"
                    "• <code>/libre Nombre</code> — Ver si una Idol está libre\n"
                    "• <code>/seridol</code> — Debutar como Idol en 1 paso\n"
                    "• <code>/disponible [nota]</code> — Abrir rol (Idols) · <code>/midisponible</code> edita tarjeta\n"
                    "• <code>/buscorol [trama]</code> — Buscar rol (Clientes) · <code>/buscotrama</code> (Idols)\n"
                    "• <code>/citas</code> · <code>/finrol</code> · <code>/duo @idol</code> — Citas activas y Dúos"
                )
            elif cat == 'progreso':
                txt = (
                    "⭐ <b>PERFIL, TOPS Y ESTRELLAS</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    "• <code>/perfil</code> — Tus posts, roles, meta y música\n"
                    "• <code>/top</code> — Ranking semanal, mensual y de posts\n"
                    "• <code>/estrellas</code> — Balance, rango VIP y tienda\n"
                    "• <code>/misiones</code> — Reclamar misiones diarias/semanales\n"
                    "• <code>/topestrellas</code> · <code>/toprol</code> — Mejores del mes\n"
                    "💡 <i>Tus posts con <code>#Ig #Of #Hot #Antojo #Colab</code> cuentan solos.</i>"
                )
            elif cat == 'juegos':
                txt = (
                    "🎲 <b>JUEGOS Y DINÁMICAS</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    "• <code>/parejadeldia</code> — Pareja Oficial del Día\n"
                    "• <code>/dispatch</code> — Exclusiva o rumor estilo Dispatch\n"
                    "• <code>/match</code> · <code>/kmb</code> — Cita sorpresa y Beso/Boda/Bloqueo\n"
                    "• <code>/botella</code> · <code>/boda</code> — Botella y boda relámpago\n"
                    "• <code>/duelo</code> · <code>/ship</code> — Duelos y compatibilidad\n"
                    "• <code>/casino</code> · <code>/reto</code> · <code>/verdad</code> · <code>/oraculo</code>"
                )
            elif cat == 'rp':
                txt = (
                    "💋 <b>ACCIONES DE ROL (GIF + CONTADOR)</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    "<i>Responde al mensaje de alguien o menciona @usuario:</i>\n"
                    "• <code>/besar</code> · <code>/abrazar</code>\n"
                    "• <code>/acariciar</code> · <code>/morder</code>\n"
                    "• <code>/acorralar</code> · <code>/seducir</code>\n"
                    "• <code>/susurrar</code> · <code>/nalgada</code>"
                )
            elif cat == 'util':
                txt = (
                    "🛠️ <b>UTILIDADES Y COMUNIDAD</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    "• <code>/hiatus 7 motivo</code> — Proteger cupo · <code>/volvi</code> quita Hiatus\n"
                    "• <code>/hiatus lista</code> — Ver ausencias activas\n"
                    "• <code>/preguntar @user texto</code> — Buzón Ask anónimo\n"
                    "• <code>/confesar texto</code> — Confesión anónima al grupo\n"
                    "• <code>/cumples</code> · <code>/reglas</code> — Fechas y normas\n"
                    "• <code>/ticket mensaje</code> — Mensaje privado al Staff (en DM)"
                )
            elif cat == 'staff':
                txt = (
                    "🛡️ <b>GUÍA RÁPIDA DE STAFF</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    "• <code>/staff</code> — <b>Centro de Control</b> (todo en botones por DM)\n"
                    "• <code>/actividad [@user]</code> — Silenciosos del mes o ficha individual\n"
                    "• <code>/avisoposts</code> — Idols sin meta semanal + aviso DM\n"
                    "• <code>/resumensemanal [todos]</code> — Resumen semanal de actividad e Idols sin posts al DM\n"
                    "• <code>/aviso</code> — Aviso rápido DM (nombre, foto o planilla)\n"
                    "• <code>/contarpost</code> — Sumar post retroactivo (en reply o @user)\n"
                    "• <code>/warn · /mute · /ban · /expediente</code> — Moderación (en reply)"
                )
            else:
                txt = (
                    "✨ <b>GUÍA RÁPIDA — CELESTIA</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    "Elige una categoría para ver solo lo que necesitas:\n\n"
                    "🎀 <b>Idols y Rol</b> · ⭐ <b>Perfil y Tops</b>\n"
                    "🎲 <b>Juegos</b> · 💋 <b>Acciones RP</b> · 🛠️ <b>Utilidades</b>"
                )

            def _lbl(key, label):
                return f"• {label} •" if cat == key else label

            kb = [
                [
                    {'text': _lbl('idols', '🎀 Idols y Rol'), 'callback_data': 'help_cat:idols'},
                    {'text': _lbl('progreso', '⭐ Perfil y Tops'), 'callback_data': 'help_cat:progreso'},
                ],
                [
                    {'text': _lbl('juegos', '🎲 Juegos'), 'callback_data': 'help_cat:juegos'},
                    {'text': _lbl('rp', '💋 Acciones RP'), 'callback_data': 'help_cat:rp'},
                ],
            ]
            row3 = [{'text': _lbl('util', '🛠️ Utilidades'), 'callback_data': 'help_cat:util'}]
            if is_staff_flag:
                row3.append({'text': _lbl('staff', '🛡️ Staff'), 'callback_data': 'help_cat:staff'})
            kb.append(row3)

            # Botones de navegación y cierre limpio
            nav_row = []
            if not in_group:
                if cat == 'staff' and is_staff_flag:
                    nav_row.append({'text': '🛡️ Abrir /staff', 'callback_data': 'staff_hub:home'})
                nav_row.append({'text': '🏠 Menú Principal', 'callback_data': 'menu_home'})
            else:
                if cat != 'main':
                    nav_row.append({'text': '⬅️ Inicio Ayuda', 'callback_data': 'help_cat:main'})
                nav_row.append({'text': '🌐 Portal', 'url': portal_link})
            nav_row.append(_close_btn(uid_for_link))
            kb.append(nav_row)
            return txt, kb

        def _build_main_menu(uid, first_name='', handle_real='', is_staff_flag=False):
            """Construye el Menú Principal en DM adaptado al rol (Idol vs Cliente + botón Staff)."""
            my_idols = list(IdolProfile.objects.filter(telegram_user_id=uid).order_by('stage_name'))
            ur = UserRole.objects.filter(telegram_id=uid).first()
            prof = UserProfile.objects.filter(telegram_user_id=uid).first()
            is_idol_u = bool(my_idols) or bool(ur and ur.role == 'idol')
            is_hiatus_u = bool(prof and getattr(prof, 'is_shield_active', False))

            stars_bal = 0
            try:
                from core import stars_store
                st_sum = stars_store.get_member_stars_summary(uid)
                stars_bal = int((st_sum or {}).get('balance', 0) or 0)
            except Exception:
                stars_bal = 0

            disp_name = py_html.escape(first_name or handle_real or 'Miembro')
            portal_url = f"{_app_url()}/?tg_id={uid}&tg_username={encode_param(handle_real or first_name or '')}"

            if is_idol_u:
                idols_str = ", ".join(
                    f"{i.stage_name} ({i.group})" if i.group else i.stage_name
                    for i in my_idols
                ) or "Idol Celestia"
                ret_q = store.get_idol_retention_status(uid)
                hiatus_line = "\n🌙 <b>Estado:</b> En Hiatus (cupo protegido)" if is_hiatus_u else ""
                txt = (
                    f"✨ <b>MENÚ PRINCIPAL — CELESTIA</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"Hola, <b>{disp_name}</b> 🎀\n"
                    f"🌟 <b>Idol(s):</b> <b>{py_html.escape(idols_str)}</b>\n"
                    f"📌 <b>Meta:</b> <code>{py_html.escape(ret_q['progress_text'])}</code> · {py_html.escape(ret_q['status_badge'])}\n"
                    f"⭐ <b>Estrellas:</b> <b>{stars_bal}</b>{hiatus_line}\n\n"
                    f"<i>Elige qué quieres hacer ahora:</i>"
                )
                kb = [
                    [
                        {'text': '🟢 Ponerme Disponible', 'callback_data': 'menu_act:disp'},
                        {'text': '🎨 Editar mi Tarjeta', 'callback_data': 'menu_act:card'},
                    ],
                    [
                        {'text': '📸 Mi Perfil y Meta', 'callback_data': 'menu_act:perfil'},
                        {'text': '⭐ Mis Estrellas', 'callback_data': 'menu_act:estrellas'},
                    ],
                    [
                        {'text': '🌙 Mi Hiatus', 'callback_data': 'menu_act:hiatus'},
                        {'text': '🎀 Ver Idols', 'callback_data': 'menu_act:idols'},
                    ],
                    [
                        {'text': '🎲 Juegos y Casino', 'callback_data': 'menu_act:juegos'},
                        {'text': '❓ Guía Rápida', 'callback_data': 'help_cat:main'},
                    ],
                ]
            else:
                hiatus_line = "\n🌙 <b>Estado:</b> En Hiatus activo" if is_hiatus_u else ""
                txt = (
                    f"✨ <b>MENÚ PRINCIPAL — CELESTIA</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"Hola, <b>{disp_name}</b> 🥂\n"
                    f"🏷️ <b>Rol:</b> Cliente Celestia\n"
                    f"⭐ <b>Estrellas:</b> <b>{stars_bal}</b>{hiatus_line}\n\n"
                    f"<i>Elige qué quieres hacer ahora:</i>"
                )
                kb = [
                    [
                        {'text': '🔍 Buscar Rol', 'callback_data': 'menu_act:buscorol'},
                        {'text': '🎀 Ver Idols', 'callback_data': 'menu_act:idols'},
                    ],
                    [
                        {'text': '👤 Mi Perfil', 'callback_data': 'menu_act:perfil'},
                        {'text': '⭐ Estrellas y Tienda', 'callback_data': 'menu_act:estrellas'},
                    ],
                    [
                        {'text': '🎲 Juegos y Casino', 'callback_data': 'menu_act:juegos'},
                        {'text': '🌙 Mi Hiatus', 'callback_data': 'menu_act:hiatus'},
                    ],
                    [
                        {'text': '✨ Debutar como Idol', 'callback_data': 'menu_act:seridol'},
                        {'text': '❓ Guía Rápida', 'callback_data': 'help_cat:main'},
                    ],
                ]

            if is_staff_flag:
                kb.append([{'text': '🛡️ Centro de Control Staff', 'callback_data': 'staff_hub:home'}])
            kb.append([
                {'text': '🌐 Abrir Portal Web', 'url': portal_url},
                _close_btn(uid),
            ])
            return txt, kb

        def _build_staff_hub(uid):
            """Centro unificado de Staff (/staff) en DM con resumen en vivo y botones en 2 columnas."""
            try:
                wdata = store.build_weekly_posts_warning_list(skip_staff=False, cooldown_hours=24)
                urgent_cnt = len(wdata.get('urgent') or [])
                ok_cnt = int(wdata.get('compliant_count', 0) or 0) + len(wdata.get('roles_ok') or [])
            except Exception:
                urgent_cnt = 0
                ok_cnt = 0
            try:
                hiatus_cnt = len(store.list_active_hiatus_members())
            except Exception:
                hiatus_cnt = 0
            try:
                analytics = store.get_group_analytics()
                today_msgs = int(analytics.get('today_count', 0) or 0)
                week_msgs = int(analytics.get('total_7d', 0) or 0)
            except Exception:
                today_msgs = 0
                week_msgs = 0

            txt = (
                f"🛡️ <b>CENTRO DE CONTROL STAFF — CELESTIA</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"⚠️ <b>Idols sin meta semanal:</b> <b>{urgent_cnt}</b> <i>(✅ {ok_cnt} al día)</i>\n"
                f"🌙 <b>En Hiatus activo:</b> <b>{hiatus_cnt}</b>\n"
                f"💬 <b>Actividad chat:</b> <b>{today_msgs}</b> hoy · <b>{week_msgs}</b> últimos 7d\n\n"
                f"<i>Todo el monitoreo y gestión sin memorizar comandos:</i>"
            )
            staff_web_url = f"{_app_url()}/celestia/staff/?tg_id={int(uid)}"
            kb = [
                [
                    {'text': '📊 Actividad', 'callback_data': 'act_rpt:silent:1'},
                    {'text': f'📸 Faltan Posts ({urgent_cnt})', 'callback_data': 'post_warn_rpt:urgent:1'},
                ],
                [
                    {'text': f'🌙 En Hiatus ({hiatus_cnt})', 'callback_data': 'staff_hub:hiatus'},
                    {'text': '👥 Miembros A→Z', 'callback_data': 'staff_hub:miembros'},
                ],
                [
                    {'text': '📈 Cierre Semanal', 'callback_data': 'staff_hub:digest'},
                    {'text': '🛡️ Comandos Mod', 'callback_data': 'staff_hub:modhelp'},
                ],
                [
                    {'text': '🔄 Sincronizar Comandos', 'callback_data': 'staff_hub:sync_cmds'},
                    {'text': '🌐 Panel Web Staff', 'url': staff_web_url},
                ],
                [
                    {'text': '⬅️ Menú Principal', 'callback_data': 'menu_home'},
                    _close_btn(uid),
                ],
            ]
            return txt, kb

        def _render_rp_card(session, idol_stats_override=None):
            return store.render_rp_card_payload(session, idol_stats_override=idol_stats_override)

        def _update_rp_msg(session, card_txt, card_kb, fallback_chat_id=None, fallback_msg_id=None):
            s_ref = dict(session) if isinstance(session, dict) else {}
            if fallback_chat_id and not s_ref.get('chat_id'):
                s_ref['chat_id'] = fallback_chat_id
            if fallback_msg_id and not s_ref.get('message_id'):
                s_ref['message_id'] = fallback_msg_id
            return store.update_rp_card_message(s_ref, text=card_txt, inline_keyboard=card_kb)

        def _build_staff_notice_panel_ui(p_ctx):
            t_uid_p = int(p_ctx.get('target_uid') or 0)
            t_lbl_p = (p_ctx.get('target_label') or '').strip() or f"Miembro_{str(t_uid_p)[-4:]}"
            pid_p = p_ctx.get('id') or ''
            if t_lbl_p.startswith('@'):
                mention_p = py_html.escape(t_lbl_p)
            else:
                mention_p = f'<a href="tg://user?id={t_uid_p}">{py_html.escape(t_lbl_p)}</a>'
            mode_line = "🔒 <b>Canal:</b> Solo mensaje privado (DM)"
            sent_items = list(p_ctx.get('sent_log') or [])
            log_block = ""
            if sent_items:
                log_block = "\n\n📋 <b>Enviados en este panel:</b>\n" + "\n".join(sent_items[-6:])
            panel_txt = (
                f"🛡️ <b>PANEL RÁPIDO DE AVISOS — STAFF</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 <b>Usuario:</b> {mention_p} (<code>{t_uid_p}</code>)\n"
                f"{mode_line}\n\n"
                f"Toca qué le falta completar para que el <b>bot le envíe el aviso por privado</b>:{log_block}"
            )
            panel_kb = [
                [
                    {'text': '🪪 Falta nombre', 'callback_data': f'snot:{pid_p}:name'},
                    {'text': '📷 Falta foto', 'callback_data': f'snot:{pid_p}:photo'},
                    {'text': '📝 Falta planilla', 'callback_data': f'snot:{pid_p}:sheet'},
                ],
                [
                    {'text': '⚠️ Faltan los 3', 'callback_data': f'snot:{pid_p}:all'},
                ],
                [
                    {'text': '✖️ Cerrar panel', 'callback_data': f'snot:{pid_p}:close'},
                ],
            ]
            return panel_txt, panel_kb

        # 1. CALLBACK QUERIES (Botones Aprobar/Rechazar solicitudes de ingreso)
        cb = data.get('callback_query')
        if cb:
            cb_id = cb.get('id')
            cb_from = cb.get('from', {})
            cb_uid = cb_from.get('id')
            cb_data = cb.get('data', '')
            cb_msg = cb.get('message', {})
            cb_chat_id = cb_msg.get('chat', {}).get('id')
            cb_msg_id = cb_msg.get('message_id')

            _official_gid_cb = str(getattr(settings, 'TELEGRAM_GROUP_ID', '') or '').strip()
            if cb_uid and cb_chat_id and _official_gid_cb and str(cb_chat_id) == _official_gid_cb and cb_data != 'auto_reg_click':
                _cb_un = cb_from.get('username') or ''
                _cb_fn = cb_from.get('first_name') or ''
                if not store.is_bot_account(cb_uid, _cb_un, _cb_fn, cb_from.get('is_bot', False)):
                    store.ensure_group_member_registered(cb_uid, username=_cb_un, first_name=_cb_fn, is_bot=False)
                    store.record_group_activity(cb_uid, username=_cb_un, first_name=_cb_fn, is_group_msg=False)

            if cb_data == 'auto_reg_click':
                cb_uname = cb_from.get('username') or ''
                cb_fname = cb_from.get('first_name') or 'Miembro'
                if store.is_bot_account(cb_uid, cb_uname, cb_fname, cb_from.get('is_bot', False)):
                    answer_callback_query(cb_id, "Los bots están excluidos del censo.")
                    return
                store.ensure_group_member_registered(cb_uid, username=cb_uname, first_name=cb_fname, is_bot=False)
                store.record_group_activity(cb_uid, username=cb_uname, first_name=cb_fname, is_group_msg=False)
                answer_callback_query(cb_id, "✅ ¡Listo! Ya quedaste registrado/a automáticamente en Celestia.")
                return

            if cb_data.startswith('msg_close:'):
                raw_own = cb_data.split(':', 1)[1].strip()
                owner_uid_cb = int(raw_own) if raw_own.isdigit() else 0
                if owner_uid_cb > 0 and cb_uid != owner_uid_cb and not _is_staff_id(cb_uid):
                    answer_callback_query(cb_id, "Solo quien lo pidió o el Staff puede cerrar este mensaje.", show_alert=True)
                    return
                answer_callback_query(cb_id, "Mensaje cerrado.")
                if cb_chat_id and cb_msg_id:
                    del_res = delete_telegram_message(cb_chat_id, cb_msg_id)
                    if not (isinstance(del_res, dict) and del_res.get('ok')):
                        edit_message_text(cb_chat_id, cb_msg_id, "✖️ <i>Cerrado.</i>", inline_keyboard=[])
                return

            if cb_data == 'menu_home':
                cb_fn = cb_from.get('first_name') or 'Miembro'
                cb_un = cb_from.get('username')
                cb_hdl = f"@{cb_un}" if cb_un else cb_fn
                m_txt, m_kb = _build_main_menu(
                    cb_uid,
                    first_name=cb_fn,
                    handle_real=cb_hdl,
                    is_staff_flag=_is_staff_id(cb_uid),
                )
                if cb_chat_id and cb_msg_id:
                    edit_message_text(cb_chat_id, cb_msg_id, m_txt, inline_keyboard=m_kb)
                answer_callback_query(cb_id, "")
                return

            if cb_data.startswith('menu_act:'):
                act_m = cb_data.split(':', 1)[1].strip().lower()
                cb_fn = cb_from.get('first_name') or 'Miembro'
                cb_un = cb_from.get('username')
                cb_hdl = f"@{cb_un}" if cb_un else cb_fn
                back_row = [{'text': '⬅️ Menú Principal', 'callback_data': 'menu_home'}, _close_btn(cb_uid)]

                if act_m == 'disp':
                    rp_cfg_m = store.get_rp_topic_config()
                    topic_note = f" (Tema ID <code>{rp_cfg_m['topic_id']}</code>)" if rp_cfg_m.get('topic_id') else ""
                    txt_m = (
                        "🟢 <b>PONERTE DISPONIBLE PARA ROL</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"Ve al <b>Tema oficial de Citas/Rol</b> del grupo{topic_note} y escribe:\n"
                        "• <code>/disponible</code> — Abre tu tarjeta personalizada\n"
                        "• <code>/disponible texto corto</code> — Con nota rápida\n"
                        "• <code>/disponible duo</code> — Con tu Sub-unidad activa\n\n"
                        "💡 <i>¿Quieres cambiar foto, GIF o frase fija antes de publicar?</i>"
                    )
                    kb_m = [
                        [{'text': '🎨 Editar mi Tarjeta /disponible', 'callback_data': 'menu_act:card'}],
                        back_row,
                    ]
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, txt_m, inline_keyboard=kb_m)
                    answer_callback_query(cb_id, "")
                    return

                if act_m == 'card':
                    my_idols_m = list(IdolProfile.objects.filter(telegram_user_id=cb_uid).order_by('stage_name'))
                    ur_m = UserRole.objects.filter(telegram_id=cb_uid).first()
                    if not my_idols_m and not (ur_m and ur_m.role == 'idol'):
                        answer_callback_query(cb_id, "Solo las Idols pueden personalizar su tarjeta /disponible.", show_alert=True)
                        return
                    store.clear_rp_ad_wizard(cb_uid)
                    c_txt, c_kb, _ = store.build_rp_ad_menu_payload(cb_uid, idols_list=my_idols_m)
                    c_kb = list(c_kb or []) + [back_row]
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, c_txt, inline_keyboard=c_kb)
                    answer_callback_query(cb_id, "")
                    return

                if act_m == 'perfil':
                    summ_m = store.get_member_profile_summary(cb_uid)
                    act_m_d = store.get_member_activity(cb_uid)
                    rp_m_d = store.get_rp_user_stats(cb_uid)
                    my_idols_m = list(IdolProfile.objects.filter(telegram_user_id=cb_uid).order_by('stage_name'))
                    pt_m = summ_m['posts_total']
                    pw_m = summ_m['posts_week']
                    lines_p = [
                        f"✨ <b>MI PERFIL — {py_html.escape(cb_hdl)}</b>",
                        "━━━━━━━━━━━━━━━━━━━━",
                        f"💬 <b>Mensajes:</b> <b>{act_m_d.get('msg_week', 0)}</b> sem · <b>{act_m_d.get('msg_month', 0)}</b> mes · <b>{act_m_d.get('msg_total', 0)}</b> total",
                        f"📸 <b>Posts (sem / total):</b> #Ig {pw_m['ig']}/{pt_m['ig']} · #Of {pw_m['of']}/{pt_m['of']} · #Hot {pw_m['hot']}/{pt_m['hot']} · #Antojo {pw_m['antojo']}/{pt_m['antojo']}",
                    ]
                    if my_idols_m:
                        ret_m = store.get_idol_retention_status(cb_uid)
                        lines_p.append(f"📌 <b>Meta Idol:</b> <code>{py_html.escape(ret_m['progress_text'])}</code> · {py_html.escape(ret_m['status_badge'])}")
                        lines_p.append(f"🎬 <b>Roles Idol:</b> {rp_m_d['idol_month_sessions']} mes / {rp_m_d['idol_sessions']} total · ⭐ {rp_m_d['avg_rating_str']}")
                    else:
                        lines_p.append(f"🥂 <b>Roles Cliente:</b> {rp_m_d['client_sessions']} total · ⏱️ {rp_m_d['client_hours_str']}")
                    prof_url_m = f"{_app_url()}/celestia/portal/?tg_id={cb_uid}&tg_username={encode_param(cb_hdl)}&tab=perfil"
                    kb_m = [
                        [{'text': '🌐 Ver Perfil Completo y Música', 'url': prof_url_m}],
                        back_row,
                    ]
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, "\n".join(lines_p), inline_keyboard=kb_m)
                    answer_callback_query(cb_id, "")
                    return

                if act_m == 'estrellas':
                    from core import stars_store
                    st_url_m = f"{_app_url()}/celestia/estrellas/?tg_id={cb_uid}&tg_username={encode_param(cb_hdl)}"
                    st_txt, st_kb = stars_store.build_missions_telegram_payload(cb_uid, app_url=st_url_m)
                    st_kb = list(st_kb or []) + [back_row]
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, st_txt, inline_keyboard=st_kb)
                    answer_callback_query(cb_id, "")
                    return

                if act_m == 'hiatus':
                    prof_h_m = UserProfile.objects.filter(telegram_user_id=cb_uid).first()
                    is_h_act = bool(prof_h_m and getattr(prof_h_m, 'is_shield_active', False))
                    if is_h_act:
                        days_rem = getattr(prof_h_m, 'days_of_shield_remaining', 0)
                        txt_h = (
                            "🌙 <b>MI PERMISO DE HIATUS</b>\n"
                            "━━━━━━━━━━━━━━━━━━━━\n"
                            f"✅ Tienes un <b>Hiatus activo</b> ({days_rem} días restantes).\n"
                            "🛡️ Tu cupo está protegido mientras descansas."
                        )
                        kb_h = [
                            [{'text': '☀️ Ya volví (Quitar Hiatus)', 'callback_data': f'hiatus_end:{cb_uid}'}],
                            back_row,
                        ]
                    else:
                        txt_h = (
                            "🌙 <b>PERMISO DE HIATUS</b>\n"
                            "━━━━━━━━━━━━━━━━━━━━\n"
                            "¿Necesitas ausentarte unos días? Activa tu Hiatus en 1 toque para proteger tu cupo:\n"
                            "<i>(También puedes escribir <code>/hiatus 5 exámenes</code> con motivo personalizado)</i>"
                        )
                        kb_h = [
                            [
                                {'text': '🌙 3 días', 'callback_data': 'menu_act:hiatus_set:3'},
                                {'text': '🌙 7 días', 'callback_data': 'menu_act:hiatus_set:7'},
                                {'text': '🌙 14 días', 'callback_data': 'menu_act:hiatus_set:14'},
                            ],
                            back_row,
                        ]
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, txt_h, inline_keyboard=kb_h)
                    answer_callback_query(cb_id, "")
                    return

                if act_m.startswith('hiatus_set:'):
                    raw_d = act_m.split(':', 1)[1].strip()
                    days_h = max(1, min(30, int(raw_d))) if raw_d.isdigit() else 7
                    until_dt = store.set_member_hiatus(cb_uid, days_h, 'Activado desde el Menú')
                    until_str = timezone.localtime(until_dt).strftime('%d/%m/%Y') if until_dt else ''
                    txt_h = (
                        f"🌙 <b>Hiatus activado por {days_h} días</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"📅 <b>Válido hasta:</b> {until_str}\n"
                        "🛡️ Tu cupo queda protegido. Si regresas antes, toca el botón inferior o escribe <code>/volvi</code>."
                    )
                    kb_h = [
                        [{'text': '☀️ Ya volví (Quitar Hiatus)', 'callback_data': f'hiatus_end:{cb_uid}'}],
                        back_row,
                    ]
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, txt_h, inline_keyboard=kb_h)
                    answer_callback_query(cb_id, f"🌙 Hiatus activado ({days_h} días)")
                    return

                if act_m == 'idols':
                    all_idols_m = list(IdolProfile.objects.all().order_by('group', 'stage_name'))
                    idols_url_m = f"{_app_url()}/celestia/idols/?tg_id={cb_uid}&tg_username={encode_param(cb_hdl)}"
                    if not all_idols_m:
                        txt_i = "🎀 <b>IDOLS REGISTRADAS</b>\n━━━━━━━━━━━━━━━━━━━━\n<i>Todavía no hay Idols registradas.</i>"
                    else:
                        grp_map = defaultdict(list)
                        for idl_o in all_idols_m:
                            g_lbl = (idl_o.group or '').strip().upper() or 'SOLISTAS'
                            grp_map[g_lbl].append(idl_o)
                        item_lines = []
                        for g_k in sorted(grp_map.keys(), key=lambda g: ('ZZZ_' if g == 'SOLISTAS' else g)):
                            names_g = ", ".join(py_html.escape(x.stage_name) for x in grp_map[g_k])
                            item_lines.append(f"• <b>{py_html.escape(g_k)}</b> ({len(grp_map[g_k])}): {names_g}")
                        body_i = (
                            "<blockquote expandable>" + "\n".join(item_lines) + "</blockquote>"
                            if len(item_lines) > 5 else "\n".join(item_lines)
                        )
                        txt_i = (
                            f"🎀 <b>DIRECTORIO DE IDOLS ({len(all_idols_m)})</b>\n"
                            f"━━━━━━━━━━━━━━━━━━━━\n"
                            f"{body_i}\n\n"
                            f"💡 <i>Usa <code>/libre Nombre</code> para comprobar disponibilidad al instante.</i>"
                        )
                    kb_i = [
                        [{'text': '🌐 Abrir Directorio Web', 'url': idols_url_m}],
                        back_row,
                    ]
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, txt_i, inline_keyboard=kb_i)
                    answer_callback_query(cb_id, "")
                    return

                if act_m == 'buscorol':
                    rp_cfg_m = store.get_rp_topic_config()
                    topic_note = f" (Tema ID <code>{rp_cfg_m['topic_id']}</code>)" if rp_cfg_m.get('topic_id') else ""
                    txt_b = (
                        "🔍 <b>BUSCAR ROL EN CELESTIA</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"En el <b>Tema oficial de Citas/Rol</b> del grupo{topic_note} escribe:\n"
                        "• <code>/buscorol [tu idea o trama]</code>\n\n"
                        "✨ Las Idols podrán tomar tu solicitud con 1 toque, o también puedes pulsar <b>📩 Solicitar Rol</b> en cualquier tarjeta de Idol disponible."
                    )
                    kb_b = [
                        [{'text': '🎀 Ver Idols Registradas', 'callback_data': 'menu_act:idols'}],
                        back_row,
                    ]
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, txt_b, inline_keyboard=kb_b)
                    answer_callback_query(cb_id, "")
                    return

                if act_m == 'juegos':
                    cas_url_m = f"{_app_url()}/celestia/casino/?tg_id={cb_uid}&tg_username={encode_param(cb_hdl)}"
                    txt_j = (
                        "🎲 <b>JUEGOS Y CASINO — CELESTIA</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "<b>En cualquier tema del grupo:</b>\n"
                        "• <code>/parejadeldia</code> · <code>/dispatch</code> · <code>/match</code>\n"
                        "• <code>/kmb</code> · <code>/botella</code> · <code>/boda</code> · <code>/duelo</code>\n"
                        "• <code>/ship</code> · <code>/reto</code> · <code>/verdad</code> · <code>/oraculo</code>\n\n"
                        "🎰 <b>Casino Celestia:</b> Slots, 21, Ruleta, Dado y Buscaminas."
                    )
                    kb_j = [
                        [{'text': '🎰 Abrir Casino Celestia', 'url': cas_url_m}],
                        back_row,
                    ]
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, txt_j, inline_keyboard=kb_j)
                    answer_callback_query(cb_id, "")
                    return

                if act_m == 'seridol':
                    deb_url_m = f"{_app_url()}/celestia/idols/?tg_id={cb_uid}&tg_username={encode_param(cb_hdl)}&debut=1"
                    txt_s = (
                        "✨ <b>DEBUTAR COMO IDOL EN CELESTIA</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "Puedes pasar de <b>Cliente ➜ Idol</b> al instante eligiendo un personaje libre (hasta 2 cupos).\n"
                        "💡 <i>Prueba <code>/libre Nombre</code> primero para confirmar disponibilidad.</i>"
                    )
                    kb_s = [
                        [{'text': '🎀 Elegir mi Idol y Debutar', 'url': deb_url_m}],
                        back_row,
                    ]
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, txt_s, inline_keyboard=kb_s)
                    answer_callback_query(cb_id, "")
                    return

                answer_callback_query(cb_id, "")
                return

            if cb_data.startswith('staff_hub:'):
                if not _is_staff_id(cb_uid):
                    answer_callback_query(cb_id, "Solo el Staff de Celestia puede usar este panel.", show_alert=True)
                    return
                sub_sh = cb_data.split(':', 1)[1].strip().lower()
                staff_back_row = [{'text': '⬅️ Centro Staff', 'callback_data': 'staff_hub:home'}, _close_btn(cb_uid)]

                if sub_sh == 'home':
                    sh_txt, sh_kb = _build_staff_hub(cb_uid)
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, sh_txt, inline_keyboard=sh_kb)
                    answer_callback_query(cb_id, "")
                    return

                if sub_sh == 'hiatus':
                    active_h = store.list_active_hiatus_members()
                    if not active_h:
                        txt_sh = "🌙 <b>MIEMBROS EN HIATUS ACTIVO (0)</b>\n━━━━━━━━━━━━━━━━━━━━\n<i>Actualmente no hay ningún miembro en Hiatus.</i>"
                    else:
                        h_items = []
                        for it in active_h[:35]:
                            idol_p = f" · 🎀 <i>{py_html.escape(it['idols_str'])}</i>" if it.get('idols_str') else ""
                            h_items.append(
                                f"• <b>{py_html.escape(it['handle'])}</b>{idol_p}\n"
                                f"   ⏳ {it['days_left']}d (hasta {it['until_str']}) — <i>{py_html.escape(it['reason'][:70])}</i>"
                            )
                        h_body = (
                            "<blockquote expandable>" + "\n".join(h_items) + "</blockquote>"
                            if len(h_items) > 5 else "\n".join(h_items)
                        )
                        txt_sh = f"🌙 <b>MIEMBROS EN HIATUS ACTIVO ({len(active_h)})</b>\n━━━━━━━━━━━━━━━━━━━━\n{h_body}"
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, txt_sh, inline_keyboard=[staff_back_row])
                    answer_callback_query(cb_id, "")
                    return

                if sub_sh in ('miembros', 'miembros_sync'):
                    if sub_sh == 'miembros_sync':
                        store.sync_unregistered_group_members(force=True)
                    idols_map_sh = defaultdict(list)
                    for _io in IdolProfile.objects.all().order_by('stage_name'):
                        idols_map_sh[_io.telegram_user_id].append({'id': _io.id, 'stage_name': _io.stage_name, 'group': _io.group or ''})
                    all_m_sh = store.get_all_member_activities(idols_by_tg=idols_map_sh)
                    all_m_sh.sort(key=lambda m: ((m.get('display_name') or '').lower(), int(m.get('tg_id') or 0)))
                    idols_c = sum(1 for m in all_m_sh if m.get('role_group') == 'idol')
                    clients_c = sum(1 for m in all_m_sh if m.get('role_group') == 'cliente')
                    staff_c = sum(1 for m in all_m_sh if m.get('role_group') == 'staff')
                    m_items = []
                    for i_m, m in enumerate(all_m_sh[:45], 1):
                        d_nm = py_html.escape(m.get('display_name') or f"Miembro_{m['tg_id']}")
                        h_s = f"@{py_html.escape(m['tg_handle'])}" if m.get('tg_handle') else "<i>sin @</i>"
                        rg = m.get('role_group')
                        rt = f"🎤 {py_html.escape(m.get('idol_names') or 'Idol')}" if rg == 'idol' else ("🛡️ Staff" if rg == 'staff' else "👤 Cliente")
                        m_items.append(f"{i_m}. <a href=\"tg://user?id={m['tg_id']}\"><b>{d_nm}</b></a> — {h_s} · {rt}")
                    m_body = (
                        "<blockquote expandable>" + "\n".join(m_items) + "</blockquote>"
                        if len(m_items) > 5 else ("\n".join(m_items) if m_items else "<i>Sin miembros registrados.</i>")
                    )
                    more_note = f"\n<i>Mostrando 45 de {len(all_m_sh)}. Usa <code>/miembros</code> para listado paginado completo.</i>" if len(all_m_sh) > 45 else ""
                    txt_sh = (
                        f"👥 <b>MIEMBROS REGISTRADOS ({len(all_m_sh)})</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"🎤 Idols: <b>{idols_c}</b> · 👤 Clientes: <b>{clients_c}</b> · 🛡️ Staff: <b>{staff_c}</b>\n\n"
                        f"{m_body}{more_note}"
                    )
                    kb_sh = [
                        [{'text': '🔄 Sincronizar Nombres', 'callback_data': 'staff_hub:miembros_sync'}],
                        staff_back_row,
                    ]
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, txt_sh, inline_keyboard=kb_sh)
                    answer_callback_query(cb_id, "✅ Nombres sincronizados." if sub_sh == 'miembros_sync' else "")
                    return

                if sub_sh == 'digest':
                    dig_txt, dig_kb = store.build_weekly_digest_payload(app_url=_app_url(), staff_uid=cb_uid)
                    kb_sh = [
                        [{'text': '📤 Enviar Resumen a todo el Staff', 'callback_data': 'staff_hub:digest_send'}],
                    ] + list(dig_kb or []) + [staff_back_row]
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, dig_txt, inline_keyboard=kb_sh)
                    answer_callback_query(cb_id, "")
                    return

                if sub_sh == 'digest_send':
                    d_res = store.run_scheduled_weekly_monitoring(force_digest=True, app_url=_app_url())
                    sent_d = int((d_res or {}).get('digest_sent', 0) or 0)
                    fail_d = int((d_res or {}).get('digest_failed', 0) or 0)
                    msg_d = f"📤 Resumen semanal enviado por DM a {sent_d} cuenta(s) Staff."
                    if fail_d > 0:
                        msg_d += f" ({fail_d} sin DM iniciado con el bot)"
                    answer_callback_query(cb_id, msg_d, show_alert=True)
                    return

                if sub_sh == 'modhelp':
                    txt_sh = (
                        "🛡️ <b>COMANDOS RÁPIDOS DE MODERACIÓN</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "<b>En respuesta (reply) a un mensaje:</b>\n"
                        "• <code>/aviso</code> — Aviso DM (falta nombre, foto o planilla)\n"
                        "• <code>/contarpost [+N] [#ig]</code> — Sumar post retroactivo\n"
                        "• <code>/warn [motivo]</code> · <code>/expediente</code> — Avisos\n"
                        "• <code>/mute [min]</code> · <code>/unmute</code> · <code>/ban</code>\n\n"
                        "<b>Utilidades de grupo:</b>\n"
                        "• <code>/temacitas</code> · <code>/forzarcierre #ID</code> · <code>/anularrol #ID</code> — Citas\n"
                        "• <code>/censo</code> · <code>/testbienvenida [idol|cliente]</code>\n"
                        "• <code>/actividad @user</code> · <code>/avisoposts</code> — Monitor de actividad\n"
                        "• <code>/resumensemanal [todos]</code> — Resumen semanal al DM del Staff"
                    )
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, txt_sh, inline_keyboard=[staff_back_row])
                    answer_callback_query(cb_id, "")
                    return

                if sub_sh == 'sync_cmds':
                    sync_r = sync_bot_commands()
                    txt_sh = (
                        "🔄 <b>COMANDOS DEL BOT SINCRONIZADOS</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"✅ <b>Grupo / General:</b> {sync_r.get('commands_count', 10)} comandos limpios\n"
                        f"✅ <b>Privado (DM):</b> {sync_r.get('private_commands_count', 11)} comandos\n"
                        f"🛡️ <b>Chats de Staff:</b> {sync_r.get('staff_synced', 0)}/{sync_r.get('staff_total', 0)} actualizados (incluye <code>/staff</code>)\n\n"
                        "💡 <i>El menú «/» de Telegram ahora muestra solo lo esencial. Todos los comandos antiguos siguen funcionando igual.</i>"
                    )
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, txt_sh, inline_keyboard=[staff_back_row])
                    answer_callback_query(cb_id, "✅ Menú de comandos actualizado.")
                    return

                answer_callback_query(cb_id, "")
                return

            if cb_data.startswith('help_cat:'):
                cat_key = cb_data.split(':', 1)[1].strip().lower()
                is_st_cb = _is_staff_id(cb_uid)
                if cat_key == 'staff' and not is_st_cb:
                    answer_callback_query(cb_id, "Esta sección es solo para el Staff de Celestia.")
                    return
                cb_chat_type = (cb_msg.get('chat') or {}).get('type', 'private')
                in_grp_cb = cb_chat_type in ('group', 'supergroup')
                h_txt, h_kb = _build_help_menu(cat=cat_key, is_staff_flag=is_st_cb, in_group=in_grp_cb, uid_for_link=cb_uid)
                if cb_chat_id and cb_msg_id:
                    edit_message_text(cb_chat_id, cb_msg_id, h_txt, inline_keyboard=h_kb)
                answer_callback_query(cb_id, "")
                return

            if cb_data.startswith('hiatus_end:'):
                parts_h = cb_data.split(':', 1)
                if len(parts_h) == 2 and parts_h[1].isdigit():
                    target_h_uid = int(parts_h[1])
                    if cb_uid != target_h_uid and not _is_staff_id(cb_uid):
                        answer_callback_query(cb_id, "Solo la persona dueña o el Staff puede quitar este Hiatus.")
                        return
                    store.set_member_hiatus(target_h_uid, 0)
                    cb_actor = f"@{cb_from.get('username')}" if cb_from.get('username') else (cb_from.get('first_name') or 'Miembro')
                    answer_callback_query(cb_id, "☀️ ¡Hiatus finalizado! Bienvenid@ de vuelta.")
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(
                            cb_chat_id,
                            cb_msg_id,
                            f"☀️ <b>Hiatus finalizado antes de tiempo</b> ({py_html.escape(cb_actor)})\n<i>¡Bienvenid@ de vuelta a Celestia! Tu estado ya figura como activo.</i>",
                        )
                return

            if cb_data.startswith('hiatus_ext:'):
                parts_hx = cb_data.split(':')
                if len(parts_hx) >= 2 and parts_hx[1].isdigit():
                    target_hx_uid = int(parts_hx[1])
                    add_d = int(parts_hx[2]) if (len(parts_hx) >= 3 and parts_hx[2].isdigit()) else 7
                    if cb_uid != target_hx_uid and not _is_staff_id(cb_uid):
                        answer_callback_query(cb_id, "Solo la persona dueña o el Staff puede extender este Hiatus.", show_alert=True)
                        return
                    new_until_dt, d_left = store.extend_member_hiatus(target_hx_uid, add_days=add_d)
                    until_hx_str = timezone.localtime(new_until_dt).strftime('%d/%m/%Y') if new_until_dt else ''
                    answer_callback_query(cb_id, f"⏳ ¡Hiatus extendido! Quedan {d_left} días.")
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(
                            cb_chat_id,
                            cb_msg_id,
                            (
                                f"⏳ <b>Hiatus extendido (+{add_d} días)</b>\n\n"
                                f"📅 <b>Nueva fecha de regreso:</b> <b>{until_hx_str}</b> (<b>{d_left}d</b> restantes)\n"
                                f"🛡️ <i>Tu cupo sigue protegido. Si regresas antes, toca el botón de abajo o escribe <code>/volvi</code>.</i>"
                            ),
                            inline_keyboard=[[{'text': '☀️ Ya volví (Quitar Hiatus)', 'callback_data': f'hiatus_end:{target_hx_uid}'}]],
                        )
                return

            if cb_data.startswith((
                'rp_req:', 'rp_acc:', 'rp_rej:', 'rp_start:', 'rp_ping:', 'rp_end:', 'rp_keep:', 'rp_void:', 'rp_rate:', 'rp_cancel:',
                'rp_pick_idol:', 'rp_pick_cancel:', 'rp_claim_seek:', 'rp_swap_idol:', 'rp_review_btn:',
            )):
                parts_rp = cb_data.split(':')
                act_rp = parts_rp[0]
                cb_actor_rp = f"@{cb_from.get('username')}" if cb_from.get('username') else (cb_from.get('first_name') or f"Usuario_{str(cb_uid)[-4:]}")
                is_st_rp = _is_staff_id(cb_uid)

                def _rp_mention(uid_v, handle_v):
                    lbl_v = (handle_v or '').strip() or f"Usuario_{str(uid_v)[-4:]}"
                    if uid_v:
                        return f'<a href="tg://user?id={int(uid_v)}">{py_html.escape(lbl_v)}</a>'
                    return py_html.escape(lbl_v)

                def _rp_dm_url(handle_v):
                    hv = (handle_v or '').strip()
                    if hv.startswith('@') and len(hv) > 3 and re.match(r'^@[A-Za-z0-9_]{3,40}$', hv):
                        return f"https://t.me/{hv.lstrip('@')}"
                    return None

                def _rp_dm_buttons(sess_obj):
                    row_b = []
                    iu = _rp_dm_url(sess_obj.get('idol_handle'))
                    cu = _rp_dm_url(sess_obj.get('client_handle'))
                    if iu:
                        row_b.append({'text': '💬 Chat con Idol', 'url': iu})
                    if cu:
                        row_b.append({'text': '💬 Chat con Cliente', 'url': cu})
                    return [row_b] if row_b else None

                if act_rp == 'rp_pick_cancel' and len(parts_rp) == 2 and parts_rp[1].isdigit():
                    draft, err = store.consume_rp_idol_draft(int(parts_rp[1]), cb_uid)
                    if err:
                        answer_callback_query(cb_id, err[:180])
                        return
                    answer_callback_query(cb_id, "Selección cancelada.")
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, "🔕 <i>Selección de Idol cancelada.</i>", inline_keyboard=[])
                    return

                if act_rp == 'rp_pick_idol' and len(parts_rp) == 3 and parts_rp[1].isdigit() and parts_rp[2].isdigit():
                    draft, err = store.consume_rp_idol_draft(int(parts_rp[1]), cb_uid)
                    if err:
                        answer_callback_query(cb_id, err[:180])
                        return
                    idols_d = draft.get('idols') or []
                    idx_pick = int(parts_rp[2])
                    if idx_pick < 0 or idx_pick >= len(idols_d):
                        answer_callback_query(cb_id, "Idol inválida.")
                        return
                    chosen = idols_d[idx_pick]
                    sess, status_code = store.create_rp_availability(
                        idol_tg_id=cb_uid,
                        idol_handle=draft.get('handle') or cb_actor_rp,
                        idol_name=chosen.get('label') or chosen.get('stage_name') or cb_actor_rp,
                        note=draft.get('note') or '',
                        chat_id=draft.get('chat_id') or cb_chat_id,
                        topic_id=draft.get('topic_id'),
                        idol_stage_name=chosen.get('stage_name') or '',
                    )
                    if status_code == 'blocked':
                        err_b = sess.get('error', 'No puedes abrir disponibilidad ahora.')
                        answer_callback_query(cb_id, err_b[:190], show_alert=True)
                        if cb_chat_id and cb_msg_id:
                            edit_message_text(cb_chat_id, cb_msg_id, f"⚠️ {py_html.escape(err_b)}", inline_keyboard=[])
                        return
                    if status_code == 'already_open':
                        answer_callback_query(cb_id, f"Ya tienes una tarjeta abierta (#{sess['id']}).", show_alert=True)
                        if cb_chat_id and cb_msg_id:
                            edit_message_text(cb_chat_id, cb_msg_id, f"ℹ️ Ya tienes una tarjeta de rol activa (#{sess['id']}).", inline_keyboard=[])
                        return
                    answer_callback_query(cb_id, f"🟢 ¡Disponible como {chosen.get('stage_name')}!")
                    if sess.get('ad_media_type') in ('photo', 'animation') and sess.get('ad_media_ref'):
                        target_cid = sess.get('chat_id') or cb_chat_id
                        if cb_chat_id and cb_msg_id:
                            delete_telegram_message(cb_chat_id, cb_msg_id)
                        res_card, used_media = store.send_rp_availability_card(
                            target_cid,
                            sess,
                            message_thread_id=sess.get('topic_id'),
                        )
                        if isinstance(res_card, dict) and res_card.get('ok'):
                            mid_c = (res_card.get('result') or {}).get('message_id')
                            if mid_c:
                                store.attach_rp_session_message(sess['id'], mid_c, has_media=used_media)
                    else:
                        if cb_msg_id:
                            store.attach_rp_session_message(sess['id'], cb_msg_id, has_media=False)
                        card_txt, card_kb = _render_rp_card(sess)
                        if cb_chat_id and cb_msg_id:
                            edit_message_text(cb_chat_id, cb_msg_id, card_txt, inline_keyboard=card_kb)
                    return

                if act_rp == 'rp_claim_seek' and len(parts_rp) == 2 and parts_rp[1].isdigit():
                    my_idols_cl = list(IdolProfile.objects.filter(telegram_user_id=cb_uid).order_by('stage_name'))
                    idol_choices = [
                        {
                            'stage_name': idl.stage_name,
                            'group': idl.group or '',
                            'label': f"{idl.stage_name} ({idl.group})" if idl.group else idl.stage_name,
                        }
                        for idl in my_idols_cl
                    ]
                    if not idol_choices:
                        ur_cl = UserRole.objects.filter(telegram_id=cb_uid).first()
                        if ur_cl and ur_cl.role == 'idol':
                            idol_choices = [{'stage_name': cb_actor_rp, 'group': '', 'label': cb_actor_rp}]
                    sess, err = store.claim_rp_seek_session(int(parts_rp[1]), cb_uid, cb_actor_rp, idol_choices)
                    if err:
                        answer_callback_query(cb_id, err[:180])
                        return
                    answer_callback_query(cb_id, f"✨ ¡Cita confirmada como {sess['idol_name']}! Pulsen Iniciar Rol cuando estén listos.")
                    card_txt, card_kb = _render_rp_card(sess)
                    if cb_chat_id and cb_msg_id:
                        _update_rp_msg(sess, card_txt, card_kb, fallback_chat_id=cb_chat_id, fallback_msg_id=cb_msg_id)
                    if sess.get('client_tg_id'):
                        idol_dm_u = _rp_dm_url(sess.get('idol_handle'))
                        send_telegram_msg(
                            chat_id=sess['client_tg_id'],
                            text=(
                                f"✨ <b>¡Una Idol tomó tu búsqueda de rol (#{sess['id']})!</b>\n\n"
                                f"🎀 <b>Idol:</b> {py_html.escape(sess['idol_name'])} ({py_html.escape(sess['idol_handle'])})\n\n"
                                f"💬 Escríbanse primero por privado y pulsen <b>▶️ Iniciar Rol</b> en la tarjeta solo cuando ambos ya estén hablando."
                            ),
                            button_text=(f"💬 Escribir a {sess['idol_name'][:24]}" if idol_dm_u else None),
                            button_url=idol_dm_u,
                        )
                    target_grp_cid = sess.get('chat_id') or cb_chat_id
                    if target_grp_cid and int(target_grp_cid) < 0:
                        cli_m = _rp_mention(sess.get('client_tg_id'), sess.get('client_handle'))
                        idl_m = _rp_mention(sess.get('idol_tg_id'), sess.get('idol_handle') or sess.get('idol_name'))
                        _send_ephemeral_if_group(
                            target_grp_cid,
                            (
                                f"✨ <b>¡Cita #{sess['id']} confirmada!</b> {cli_m} × {idl_m}\n"
                                f"💬 <i>Escríbanse por privado primero y pulsen <b>▶️ Iniciar Rol</b> en la tarjeta solo cuando ambos ya estén listos.</i>"
                            ),
                            in_group_flag=True,
                            delay_sec=90,
                            owner_uid=cb_uid,
                            inline_keyboard=_rp_dm_buttons(sess),
                            thread_id=sess.get('topic_id'),
                            add_close=True,
                        )
                    return

                if act_rp == 'rp_swap_idol' and len(parts_rp) == 3 and parts_rp[1].isdigit() and parts_rp[2].isdigit():
                    sess, err = store.switch_rp_session_idol(int(parts_rp[1]), cb_uid, int(parts_rp[2]))
                    if err:
                        answer_callback_query(cb_id, err[:180])
                        return
                    answer_callback_query(cb_id, f"🔄 Personaje cambiado a {sess['idol_name']}.")
                    card_txt, card_kb = _render_rp_card(sess)
                    if cb_chat_id and cb_msg_id:
                        _update_rp_msg(sess, card_txt, card_kb, fallback_chat_id=cb_chat_id, fallback_msg_id=cb_msg_id)
                    return

                if act_rp == 'rp_review_btn' and len(parts_rp) == 2 and parts_rp[1].isdigit():
                    sess = store.get_rp_session(int(parts_rp[1]))
                    if not sess or sess.get('status') != 'rated':
                        answer_callback_query(cb_id, "Esta cita ya no admite reseña.")
                        return
                    if int(sess.get('client_tg_id') or 0) != cb_uid:
                        answer_callback_query(cb_id, "Solo el Cliente que calificó este rol puede dejar reseña.")
                        return
                    if (sess.get('review_text') or '').strip():
                        answer_callback_query(cb_id, "Ya escribiste una reseña para esta cita.")
                        return
                    store.set_pending_rp_review(cb_uid, sess['id'])
                    answer_callback_query(cb_id, "✍️ Revisa tu chat privado con el bot o usa /resena tu comentario.")
                    send_telegram_msg(
                        chat_id=cb_uid,
                        text=(
                            f"✍️ <b>Reseña corta opcional — Rol #{sess['id']} con {py_html.escape(sess.get('idol_name') or 'Idol')}</b>\n\n"
                            f"Escríbeme aquí mismo una frase corta (máx. 160 caracteres) o usa <code>/resena #{sess['id']} Tu opinión</code>.\n"
                            f"<i>(Si no deseas escribir nada, simplemente ignora este mensaje).</i>"
                        ),
                    )
                    return

                if act_rp == 'rp_req' and len(parts_rp) == 2 and parts_rp[1].isdigit():
                    sess, err = store.request_rp_session(int(parts_rp[1]), cb_uid, cb_actor_rp)
                    if err:
                        answer_callback_query(cb_id, err[:190], show_alert=True)
                        return
                    answer_callback_query(cb_id, "📩 ¡Solicitud enviada! Espera a que la Idol acepte.")
                    card_txt, card_kb = _render_rp_card(sess)
                    if cb_chat_id and cb_msg_id:
                        _update_rp_msg(sess, card_txt, card_kb, fallback_chat_id=cb_chat_id, fallback_msg_id=cb_msg_id)
                    send_telegram_msg(
                        chat_id=sess['idol_tg_id'],
                        text=(
                            f"📩 <b>¡Nueva solicitud de rol en Celestia!</b>\n\n"
                            f"🥂 <b>Cliente:</b> {py_html.escape(cb_actor_rp)}\n"
                            f"🎀 <b>Para tu tarjeta:</b> {py_html.escape(sess['idol_name'])}\n\n"
                            f"Ve al tema de Citas en el grupo para pulsar <b>✅ Aceptar</b> o <b>❌ Rechazar</b>."
                        ),
                    )
                    return

                if act_rp in ('rp_acc', 'rp_rej') and len(parts_rp) == 2 and parts_rp[1].isdigit():
                    accept_flag = (act_rp == 'rp_acc')
                    sess, prev_cli, err = store.respond_rp_request(int(parts_rp[1]), cb_uid, accept=accept_flag, is_staff=is_st_rp)
                    if err:
                        answer_callback_query(cb_id, err[:190], show_alert=True)
                        return
                    if accept_flag:
                        answer_callback_query(cb_id, "✅ ¡Cita aceptada! Escríbanse por privado antes de tocar Iniciar Rol.")
                        idol_dm_u = _rp_dm_url(sess.get('idol_handle'))
                        if prev_cli and prev_cli.get('tg_id'):
                            send_telegram_msg(
                                chat_id=prev_cli['tg_id'],
                                text=(
                                    f"✅ <b>¡{py_html.escape(sess['idol_name'])} aceptó tu solicitud de rol (#{sess['id']})!</b>\n\n"
                                    f"🎀 <b>Idol:</b> {py_html.escape(sess['idol_name'])} ({py_html.escape(sess.get('idol_handle') or '')})\n\n"
                                    f"💬 Escríbanse primero por privado. Pulsen <b>▶️ Iniciar Rol</b> en la tarjeta solo cuando ambos ya estén hablando."
                                ),
                                button_text=(f"💬 Escribir a {sess['idol_name'][:24]}" if idol_dm_u else None),
                                button_url=idol_dm_u,
                            )
                        target_grp_cid = sess.get('chat_id') or cb_chat_id
                        if target_grp_cid and int(target_grp_cid) < 0:
                            cli_m = _rp_mention(sess.get('client_tg_id'), sess.get('client_handle'))
                            idl_m = _rp_mention(sess.get('idol_tg_id'), sess.get('idol_handle') or sess.get('idol_name'))
                            _send_ephemeral_if_group(
                                target_grp_cid,
                                (
                                    f"✅ <b>¡Cita #{sess['id']} aceptada!</b> {cli_m} × {idl_m}\n"
                                    f"💬 <i>Escríbanse por privado primero y pulsen <b>▶️ Iniciar Rol</b> en la tarjeta solo cuando ambos ya estén listos.</i>"
                                ),
                                in_group_flag=True,
                                delay_sec=90,
                                owner_uid=cb_uid,
                                inline_keyboard=_rp_dm_buttons(sess),
                                thread_id=sess.get('topic_id'),
                                add_close=True,
                            )
                    else:
                        answer_callback_query(cb_id, "❌ Solicitud rechazada. Tu tarjeta vuelve a estar Disponible.")
                        if prev_cli and prev_cli.get('tg_id'):
                            send_telegram_msg(
                                chat_id=prev_cli['tg_id'],
                                text=f"ℹ️ <b>{py_html.escape(sess['idol_name'])}</b> no puede tomar tu solicitud de rol en este momento.",
                            )
                    card_txt, card_kb = _render_rp_card(sess)
                    if cb_chat_id and cb_msg_id:
                        _update_rp_msg(sess, card_txt, card_kb, fallback_chat_id=cb_chat_id, fallback_msg_id=cb_msg_id)
                    return

                if act_rp == 'rp_start' and len(parts_rp) == 2 and parts_rp[1].isdigit():
                    sess, err = store.start_rp_session(int(parts_rp[1]), cb_uid, is_staff=is_st_rp)
                    if err:
                        answer_callback_query(cb_id, err[:190], show_alert=True)
                        return
                    answer_callback_query(cb_id, "🔴 ¡Rol iniciado! Se avisó al otro participante.")
                    card_txt, card_kb = _render_rp_card(sess)
                    if cb_chat_id and cb_msg_id:
                        _update_rp_msg(sess, card_txt, card_kb, fallback_chat_id=cb_chat_id, fallback_msg_id=cb_msg_id)
                    # Avisar al otro participante por DM y con mención efímera en el tema para evitar roles sin enterarse
                    idl_uid_s = int(sess.get('idol_tg_id') or 0)
                    cli_uid_s = int(sess.get('client_tg_id') or 0)
                    starter_m = _rp_mention(cb_uid, cb_actor_rp)
                    starter_dm_u = _rp_dm_url(cb_actor_rp)
                    notify_targets = []
                    if cb_uid == idl_uid_s and cli_uid_s:
                        notify_targets.append((cli_uid_s, sess.get('client_handle') or 'Cliente'))
                    elif cb_uid == cli_uid_s and idl_uid_s:
                        notify_targets.append((idl_uid_s, sess.get('idol_handle') or sess.get('idol_name') or 'Idol'))
                    else:
                        if cli_uid_s:
                            notify_targets.append((cli_uid_s, sess.get('client_handle') or 'Cliente'))
                        if idl_uid_s:
                            notify_targets.append((idl_uid_s, sess.get('idol_handle') or sess.get('idol_name') or 'Idol'))
                    for t_uid, _t_lbl in notify_targets:
                        send_telegram_msg(
                            chat_id=t_uid,
                            text=(
                                f"🔴 <b>¡Rol #{sess['id']} iniciado!</b>\n\n"
                                f"🎀 <b>Idol:</b> {py_html.escape(sess.get('idol_name') or 'Idol')} ({py_html.escape(sess.get('idol_handle') or '')})\n"
                                f"🥂 <b>Cliente:</b> {py_html.escape(sess.get('client_handle') or '')}\n\n"
                                f"⏱️ {py_html.escape(cb_actor_rp)} acaba de iniciar el contador del rol.\n"
                                f"<i>Si aún no han empezado o fue un error, toca <b>🚫 No ocurrió</b> en la tarjeta del tema.</i>"
                            ),
                            button_text=(f"💬 Escribir a {cb_actor_rp[:24]}" if starter_dm_u else None),
                            button_url=starter_dm_u,
                        )
                    target_grp_cid = sess.get('chat_id') or cb_chat_id
                    if target_grp_cid and int(target_grp_cid) < 0 and notify_targets:
                        mentions_str = " y ".join(_rp_mention(u, h) for u, h in notify_targets)
                        _send_ephemeral_if_group(
                            target_grp_cid,
                            (
                                f"🔴 <b>¡Rol #{sess['id']} iniciado!</b> {mentions_str}\n"
                                f"⏱️ {starter_m} puso el reloj en marcha.\n"
                                f"<i>Si aún no están hablando o fue por error, cualquiera puede pulsar <b>🚫 No ocurrió</b> en la tarjeta.</i>"
                            ),
                            in_group_flag=True,
                            delay_sec=60,
                            owner_uid=cb_uid,
                            inline_keyboard=_rp_dm_buttons(sess),
                            thread_id=sess.get('topic_id'),
                            add_close=True,
                        )
                    return

                if act_rp == 'rp_ping' and len(parts_rp) == 2 and parts_rp[1].isdigit():
                    sid_p = int(parts_rp[1])
                    sess_p = store.get_rp_session(sid_p)
                    if not sess_p:
                        answer_callback_query(cb_id, "🔕 Esta sesión de rol ya no existe.", show_alert=True)
                        return
                    st_p = sess_p.get('status')
                    if st_p == 'in_progress':
                        st_dt_p = store._parse_iso(sess_p.get('started_at'))
                        el_s_p = max(1, int((timezone.now() - st_dt_p).total_seconds())) if st_dt_p else 0
                        el_lbl_p = store.format_rp_duration(el_s_p) if el_s_p >= 60 else f"{el_s_p}s"
                        st_hm_p = timezone.localtime(st_dt_p).strftime('%H:%M') if st_dt_p else 'Ahora'
                        answer_callback_query(
                            cb_id,
                            f"⏱️ Rol #{sid_p} activo · Llevan {el_lbl_p} (iniciado a las {st_hm_p}).",
                            show_alert=True,
                        )
                    elif st_p in ('completed', 'rated'):
                        dur_p = store.format_rp_duration(sess_p.get('duration_seconds', 0))
                        answer_callback_query(cb_id, f"🏁 Este rol ya finalizó ({dur_p}).", show_alert=True)
                    else:
                        answer_callback_query(cb_id, "🔕 Esta cita ya fue cerrada.", show_alert=True)
                    card_txt, card_kb = _render_rp_card(sess_p)
                    if cb_chat_id and cb_msg_id:
                        _update_rp_msg(sess_p, card_txt, card_kb, fallback_chat_id=cb_chat_id, fallback_msg_id=cb_msg_id)
                    return

                if act_rp == 'rp_end' and len(parts_rp) == 2 and parts_rp[1].isdigit():
                    sess, err = store.finish_rp_session(int(parts_rp[1]), cb_uid, is_staff=is_st_rp)
                    if err:
                        answer_callback_query(cb_id, err[:190], show_alert=True)
                        return
                    dur_s = store.format_rp_duration(sess.get('duration_seconds', 0))
                    answer_callback_query(cb_id, f"🏁 ¡Rol finalizado ({dur_s})!")
                    card_txt, card_kb = _render_rp_card(sess)
                    if cb_chat_id and cb_msg_id:
                        _update_rp_msg(sess, card_txt, card_kb, fallback_chat_id=cb_chat_id, fallback_msg_id=cb_msg_id)
                        if sess.get('chat_id') and int(cb_chat_id) != int(sess.get('chat_id')):
                            edit_message_text(
                                cb_chat_id,
                                cb_msg_id,
                                f"🏁 <b>Rol #{sess['id']} finalizado</b> (duración: <b>{dur_s}</b>).\n<i>La tarjeta del grupo ya quedó actualizada.</i>",
                                inline_keyboard=[],
                            )
                    return

                if act_rp == 'rp_keep' and len(parts_rp) == 2 and parts_rp[1].isdigit():
                    sess_k, err_k = store.snooze_rp_session_reminder(int(parts_rp[1]), cb_uid, hours=3, is_staff=is_st_rp)
                    if err_k:
                        answer_callback_query(cb_id, err_k[:190], show_alert=True)
                        return
                    answer_callback_query(cb_id, "💬 ¡Genial! Seguimos sin interrumpir las próximas 3h.")
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(
                            cb_chat_id,
                            cb_msg_id,
                            f"💬 <b>¡Entendido!</b> El rol <b>#{sess_k['id']}</b> sigue en curso.\n<i>No volveremos a recordártelo durante las próximas 3 horas.</i>",
                            inline_keyboard=[],
                        )
                    return

                if act_rp == 'rp_void' and len(parts_rp) == 2 and parts_rp[1].isdigit():
                    sess_v, err_v = store.void_rp_session_not_held(int(parts_rp[1]), cb_uid, is_staff=is_st_rp)
                    if err_v:
                        answer_callback_query(cb_id, err_v[:195], show_alert=True)
                        return
                    answer_callback_query(cb_id, "🚫 Cita anulada (el rol no ocurrió). No sumó tiempo ni calificación.")
                    card_txt, card_kb = _render_rp_card(sess_v)
                    if cb_chat_id and cb_msg_id:
                        _update_rp_msg(sess_v, card_txt, card_kb, fallback_chat_id=cb_chat_id, fallback_msg_id=cb_msg_id)
                        if sess_v.get('chat_id') and int(cb_chat_id) != int(sess_v.get('chat_id')):
                            edit_message_text(
                                cb_chat_id,
                                cb_msg_id,
                                f"🚫 <b>Cita #{sess_v['id']} anulada (el rol no ocurrió).</b>\n<i>No sumó tiempo ni calificación.</i>",
                                inline_keyboard=[],
                            )
                    for other_u in {int(sess_v.get('idol_tg_id') or 0), int(sess_v.get('client_tg_id') or 0)}:
                        if other_u and other_u != cb_uid:
                            send_telegram_msg(
                                chat_id=other_u,
                                text=(
                                    f"🚫 <b>Cita #{sess_v['id']} anulada (el rol no ocurrió)</b>\n"
                                    f"Marcada por {py_html.escape(cb_actor_rp)}. No sumó tiempo ni calificación."
                                ),
                            )
                    return

                if act_rp == 'rp_rate' and len(parts_rp) == 3 and parts_rp[1].isdigit() and parts_rp[2].isdigit():
                    sid_r = int(parts_rp[1])
                    sc_r = int(parts_rp[2])
                    if 1 <= sc_r <= 4:
                        pre_s = store.get_rp_session(sid_r)
                        if (
                            isinstance(pre_s, dict)
                            and pre_s.get('status') == 'completed'
                            and pre_s.get('can_rate', False)
                            and int(pre_s.get('client_tg_id') or 0) == cb_uid
                        ):
                            if not store.check_rp_double_tap_confirm(f'lowrate_{sc_r}', sid_r, cb_uid, window_sec=20):
                                answer_callback_query(
                                    cb_id,
                                    f"⚠️ Vas a calificar con {sc_r}/10. Si el rol NO ocurrió o hubo un malentendido, usa «🚫 No ocurrió» en vez de poner nota baja. Toca {sc_r} otra vez en 20s para confirmar.",
                                    show_alert=True,
                                )
                                return
                    sess, updated_st, err = store.rate_rp_session(sid_r, cb_uid, sc_r)
                    if err:
                        answer_callback_query(cb_id, err[:190], show_alert=True)
                        return
                    answer_callback_query(cb_id, f"⭐ ¡Gracias! Calificaste con {sess['rating']}/10. Puedes dejar reseña corta en DM o con /resena.")
                    card_txt, card_kb = _render_rp_card(sess, idol_stats_override=updated_st)
                    if cb_chat_id and cb_msg_id:
                        _update_rp_msg(sess, card_txt, card_kb, fallback_chat_id=cb_chat_id, fallback_msg_id=cb_msg_id)
                    if int(sess.get('rating') or 10) <= 3:
                        dur_low = store.format_rp_duration(sess.get('duration_seconds', 0))
                        _notify_staff_tg(
                            text=(
                                f"⚠️ <b>Alerta de calificación baja ({sess['rating']}/10) — Rol #{sess['id']}</b>\n"
                                f"🎀 <b>Idol:</b> {py_html.escape(sess.get('idol_name') or 'Idol')} ({py_html.escape(sess.get('idol_handle') or '')})\n"
                                f"🥂 <b>Cliente:</b> {py_html.escape(sess.get('client_handle') or '')}\n"
                                f"⏱️ <b>Duración:</b> {dur_low}\n\n"
                                f"💡 <i>Si fue un error o el rol no ocurrió, puedes anularla al instante con:</i>\n"
                                f"<code>/anularrol #{sess['id']} motivo</code>"
                            ),
                            button_text="🛡️ Revisar en Panel Staff",
                            button_url=f"{_app_url()}/celestia/staff/?tg_id={{tg_id}}&tab=herramientas",
                        )
                    send_telegram_msg(
                        chat_id=cb_uid,
                        text=(
                            f"🌟 ¡Gracias por calificar con <b>{sess['rating']}/10</b> a <b>{py_html.escape(sess.get('idol_name') or 'Idol')}</b>!\n\n"
                            f"✍️ <i>(Opcional)</i> Si quieres añadir una <b>reseña corta</b> pública en su ficha, solo responde aquí mismo con una frase (máx. 160 caracteres) o usa <code>/resena Tu opinión</code>."
                        ),
                    )
                    return

                if act_rp == 'rp_cancel' and len(parts_rp) == 2 and parts_rp[1].isdigit():
                    sess, kind, err = store.cancel_rp_session(int(parts_rp[1]), cb_uid, is_staff=is_st_rp)
                    if err:
                        answer_callback_query(cb_id, err[:190], show_alert=True)
                        return
                    if kind == 'client_retracted':
                        answer_callback_query(cb_id, "↩️ Solicitud retirada. La Idol vuelve a estar disponible.")
                    elif kind == 'withdrawn':
                        answer_callback_query(cb_id, "🔕 Tarjeta cerrada.")
                    else:
                        answer_callback_query(cb_id, "🚫 Cita cancelada.")
                    card_txt, card_kb = _render_rp_card(sess)
                    if cb_chat_id and cb_msg_id:
                        _update_rp_msg(sess, card_txt, card_kb, fallback_chat_id=cb_chat_id, fallback_msg_id=cb_msg_id)
                    return

            if cb_data.startswith((
                'rpad_sel:', 'rpad_style:', 'rpad_edit:',
                'rpad_clear_media:', 'rpad_preview:', 'rpad_reset:', 'rpad_cancel_wiz',
            )):
                my_idols_ad = list(IdolProfile.objects.filter(telegram_user_id=cb_uid).order_by('stage_name'))
                ur_ad = UserRole.objects.filter(telegram_id=cb_uid).first()
                if not my_idols_ad and not (ur_ad and ur_ad.role == 'idol'):
                    answer_callback_query(cb_id, "Solo las Idols pueden personalizar el anuncio /disponible.")
                    return

                if cb_data == 'rpad_cancel_wiz':
                    store.clear_rp_ad_wizard(cb_uid)
                    answer_callback_query(cb_id, "Edición cancelada.")
                    m_txt, m_kb, _ = store.build_rp_ad_menu_payload(cb_uid, idols_list=my_idols_ad)
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, m_txt, inline_keyboard=m_kb)
                    return

                if cb_data.startswith('rpad_sel:'):
                    idx_s = cb_data.split(':', 1)[1].strip()
                    sel_sn = ''
                    if idx_s.isdigit() and int(idx_s) < len(my_idols_ad):
                        sel_sn = my_idols_ad[int(idx_s)].stage_name
                    answer_callback_query(cb_id, f"🎀 Editando a {sel_sn or 'tu perfil'}")
                    m_txt, m_kb, _ = store.build_rp_ad_menu_payload(cb_uid, idols_list=my_idols_ad, selected_stage=sel_sn)
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, m_txt, inline_keyboard=m_kb)
                    return

                if cb_data.startswith('rpad_style:'):
                    st_stage = cb_data.split(':', 1)[1].strip()
                    cur_c = store.get_rp_ad_config(cb_uid, stage_name=st_stage)
                    cur_st = cur_c.get('style', 'classic')
                    order_st = [k for k, _ in store.get_rp_ad_style_choices_for_user(cb_uid, is_staff=_is_staff_id(cb_uid))]
                    nxt_st = order_st[(order_st.index(cur_st) + 1) % len(order_st)] if cur_st in order_st else 'classic'
                    store.save_rp_ad_config(cb_uid, {'style': nxt_st}, stage_name=st_stage)
                    st_lbl = store.RP_AD_STYLES[nxt_st]['label']
                    answer_callback_query(cb_id, f"🎨 Estilo cambiado a {st_lbl}")
                    m_txt, m_kb, _ = store.build_rp_ad_menu_payload(cb_uid, idols_list=my_idols_ad, selected_stage=st_stage)
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, m_txt, inline_keyboard=m_kb)
                    return

                if cb_data.startswith('rpad_clear_media:'):
                    st_stage = cb_data.split(':', 1)[1].strip()
                    store.save_rp_ad_config(cb_uid, {'media_type': 'none', 'media_ref': ''}, stage_name=st_stage)
                    answer_callback_query(cb_id, "🗑️ Foto/GIF eliminada del anuncio.")
                    m_txt, m_kb, _ = store.build_rp_ad_menu_payload(cb_uid, idols_list=my_idols_ad, selected_stage=st_stage)
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, m_txt, inline_keyboard=m_kb)
                    return

                if cb_data.startswith('rpad_reset:'):
                    st_stage = cb_data.split(':', 1)[1].strip()
                    store.reset_rp_ad_config(cb_uid, stage_name=st_stage)
                    answer_callback_query(cb_id, "♻️ Anuncio restablecido al formato estándar.")
                    m_txt, m_kb, _ = store.build_rp_ad_menu_payload(cb_uid, idols_list=my_idols_ad, selected_stage=st_stage)
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, m_txt, inline_keyboard=m_kb)
                    return

                if cb_data.startswith('rpad_preview:'):
                    st_stage = cb_data.split(':', 1)[1].strip()
                    chosen_idl = None
                    for i_obj in my_idols_ad:
                        if i_obj.stage_name.lower() == st_stage.lower():
                            chosen_idl = i_obj
                            break
                    if not chosen_idl and my_idols_ad:
                        chosen_idl = my_idols_ad[0]
                    idl_disp = f"{chosen_idl.stage_name} ({chosen_idl.group})" if (chosen_idl and chosen_idl.group) else (chosen_idl.stage_name if chosen_idl else cb_actor_rp)
                    idl_st = chosen_idl.stage_name if chosen_idl else st_stage
                    ad_c = store.get_rp_ad_config(cb_uid, stage_name=idl_st)
                    fake_sess = {
                        'id': 0,
                        'status': 'available',
                        'idol_tg_id': cb_uid,
                        'idol_handle': cb_actor_rp,
                        'idol_name': idl_disp,
                        'idol_stage_name': idl_st,
                        'note': '',
                        'ad_style': ad_c['style'],
                        'ad_title': ad_c['title'],
                        'ad_phrase': ad_c['phrase'],
                        'ad_genres': ad_c['genres'],
                        'ad_schedule': ad_c['schedule'],
                        'ad_media_type': ad_c['media_type'],
                        'ad_media_ref': ad_c['media_ref'],
                    }
                    answer_callback_query(cb_id, "🧪 Enviando vista previa...")
                    store.send_rp_availability_card(cb_uid, fake_sess)
                    return

                if cb_data.startswith('rpad_edit:'):
                    p_ed = cb_data.split(':', 2)
                    fld = p_ed[1] if len(p_ed) > 1 else ''
                    st_stage = p_ed[2].strip() if len(p_ed) > 2 else ''
                    prompts_map = {
                        'title': "🏷️ <b>Envía el nuevo título</b> para tu anuncio <code>/disponible</code> (máx. 60 caracteres).\n<i>Ejemplo: Karina lista para rol nocturno</i>\n\nEscribe <code>borrar</code> para volver al título estándar.",
                        'phrase': "💬 <b>Envía tu frase fija</b> que aparecerá siempre en tu anuncio <code>/disponible</code> (máx. 220 caracteres).\n<i>Ejemplo: Abierta a tramas románticas o drama, ¡escríbeme!</i>\n\nEscribe <code>borrar</code> para quitarla.",
                        'genres': "🎭 <b>Envía tus temáticas o géneros favoritos</b> (máx. 100 caracteres).\n<i>Ejemplo: Romance, Drama, Slice of Life, +18</i>\n\nEscribe <code>borrar</code> para quitarlo.",
                        'schedule': "⏰ <b>Envía tu horario o duración habitual</b> (máx. 80 caracteres).\n<i>Ejemplo: Disponible 2 horas · Noches</i>\n\nEscribe <code>borrar</code> para quitarlo.",
                        'media': "🖼️ <b>Envía ahora una FOTO o un GIF</b> aquí mismo en este chat (o pega una URL HTTPS) para que salga como banner en tu anuncio <code>/disponible</code>.\n\nEscribe <code>borrar</code> para quitar la foto/GIF actual.",
                    }
                    if fld in prompts_map:
                        store.set_rp_ad_wizard(cb_uid, fld, stage_name=st_stage)
                        answer_callback_query(cb_id, "✍️ Esperando tu mensaje en el chat...")
                        send_telegram_msg_result(
                            chat_id=cb_uid,
                            text=prompts_map[fld],
                            inline_keyboard=[[{'text': '❌ Cancelar', 'callback_data': 'rpad_cancel_wiz'}]],
                        )
                    return

            if cb_data.startswith((
                'iv_approve:', 'iv_reject:', 'iv_rej_menu:', 'iv_rej_r:',
                'iv_chg_menu:', 'iv_chg_r:', 'iv_back:',
            )):
                if not _is_staff_id(cb_uid):
                    answer_callback_query(cb_id, "Solo el Staff de Celestia puede evaluar entrevistas.")
                    return
                parts = cb_data.split(':')
                act_iv = parts[0]
                target_uid = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
                if not target_uid:
                    answer_callback_query(cb_id, "Solicitud inválida.")
                    return
                sync_key = f"interview:{target_uid}"
                actor_disp = f"@{cb_from.get('username')}" if cb_from.get('username') else (cb_from.get('first_name') or str(cb_uid))
                prev_state = store.get_staff_alert_state(sync_key)
                if prev_state and prev_state.get('resolved'):
                    prev_actor = prev_state.get('actor_label') or 'otro Admin'
                    prev_status = prev_state.get('status_line') or 'Ya gestionada'
                    answer_callback_query(cb_id, f"ℹ️ Ya fue atendida por {prev_actor}.")
                    store.sync_resolve_staff_alerts(
                        sync_key,
                        status_line=prev_status,
                        actor_label=prev_actor,
                        fallback_text=cb_msg.get('text', ''),
                        current_chat_id=cb_chat_id,
                        current_message_id=cb_msg_id,
                    )
                    return

                # Submenú de motivos rápidos de RECHAZO (1 toque)
                if act_iv in ('iv_rej_menu', 'iv_reject'):
                    kb_rej = [
                        [{'text': '📷 Falta foto pública / nombre', 'callback_data': f'iv_rej_r:{target_uid}:foto'}],
                        [{'text': '🎀 Idol ocupada / reservada', 'callback_data': f'iv_rej_r:{target_uid}:idol'}],
                        [{'text': '📝 Respuestas muy cortas', 'callback_data': f'iv_rej_r:{target_uid}:corta'}],
                        [{'text': '🔞 No cumple requisitos / +18', 'callback_data': f'iv_rej_r:{target_uid}:req'}],
                        [{'text': '⬅️ Volver', 'callback_data': f'iv_back:{target_uid}'}],
                    ]
                    answer_callback_query(cb_id, "Elige el motivo de rechazo:")
                    if cb_chat_id and cb_msg_id:
                        base_t = (prev_state or {}).get('base_text') or cb_msg.get('text', '')
                        edit_message_text(cb_chat_id, cb_msg_id, base_t + "\n\n❌ <b>Selecciona el motivo del rechazo:</b>", inline_keyboard=kb_rej)
                    return

                # Submenú de motivos rápidos de PEDIR CORRECCIÓN (1 toque)
                if act_iv == 'iv_chg_menu':
                    kb_chg = [
                        [{'text': '🎀 Idol ocupada — elegir otra', 'callback_data': f'iv_chg_r:{target_uid}:idol'}],
                        [{'text': '📷 Activar foto pública / nombre', 'callback_data': f'iv_chg_r:{target_uid}:foto'}],
                        [{'text': '🏷️ Configurar @usuario público', 'callback_data': f'iv_chg_r:{target_uid}:user'}],
                        [{'text': '💬 Ampliar presentación', 'callback_data': f'iv_chg_r:{target_uid}:pres'}],
                        [{'text': '📎 Adjuntar comprobante / ref', 'callback_data': f'iv_chg_r:{target_uid}:comp'}],
                        [{'text': '⬅️ Volver', 'callback_data': f'iv_back:{target_uid}'}],
                    ]
                    answer_callback_query(cb_id, "Elige qué ajuste pedir:")
                    if cb_chat_id and cb_msg_id:
                        base_t = (prev_state or {}).get('base_text') or cb_msg.get('text', '')
                        edit_message_text(cb_chat_id, cb_msg_id, base_t + "\n\n💬 <b>Selecciona qué corrección pedir:</b>", inline_keyboard=kb_chg)
                    return

                # Botón Volver al teclado principal
                if act_iv == 'iv_back':
                    kb_main = [
                        [
                            {'text': '✅ Aprobar e Invitar', 'callback_data': f'iv_approve:{target_uid}'},
                            {'text': '💬 Pedir cambio', 'callback_data': f'iv_chg_menu:{target_uid}'},
                        ],
                        [{'text': '❌ Rechazar (elegir motivo)', 'callback_data': f'iv_rej_menu:{target_uid}'}],
                    ]
                    answer_callback_query(cb_id, "Volviendo...")
                    if cb_chat_id and cb_msg_id:
                        base_t = (prev_state or {}).get('base_text') or cb_msg.get('text', '')
                        edit_message_text(cb_chat_id, cb_msg_id, base_t, inline_keyboard=kb_main)
                    return

                gid_cfg = getattr(settings, 'TELEGRAM_GROUP_ID', None)
                try:
                    if act_iv == 'iv_approve':
                        _, ok, res_txt = store.approve_interview_and_provision(target_uid, reviewer=str(cb_uid), group_id=gid_cfg)
                        label = "✅ Entrevista APROBADA e invitación enviada" if ok else f"⚠️ {res_txt}"
                    elif act_iv == 'iv_chg_r':
                        r_code = parts[2] if len(parts) >= 3 else 'pres'
                        note_chg = store.INTERVIEW_CHANGE_REASONS.get(r_code, 'Revisa y corrige los datos indicados.')
                        _, ok, res_txt = store.request_interview_changes_and_notify(target_uid, reviewer=str(cb_uid), staff_note=note_chg)
                        label = f"💬 Corrección solicitada ({r_code})" if ok else f"⚠️ {res_txt}"
                    else:
                        r_code = parts[2] if len(parts) >= 3 else 'req'
                        note_rej = store.INTERVIEW_REJECT_REASONS.get(r_code, 'No cumple los requisitos de ingreso.')
                        _, ok, res_txt = store.reject_interview_and_notify(target_uid, reviewer=str(cb_uid), group_id=gid_cfg, staff_note=note_rej)
                        label = f"❌ Entrevista RECHAZADA ({r_code})" if ok else f"⚠️ {res_txt}"
                except Exception as _cbe:
                    label = f"⚠️ Error al procesar: {_cbe}"
                answer_callback_query(cb_id, label[:180])
                store.sync_resolve_staff_alerts(
                    sync_key,
                    status_line=label,
                    actor_label=py_html.escape(actor_disp),
                    fallback_text=cb_msg.get('text', ''),
                    current_chat_id=cb_chat_id,
                    current_message_id=cb_msg_id,
                )
                return

            # Callbacks de ENTREVISTA GUIADA POR CHAT DEL BOT (DM)
            if cb_data == 'iv_chat_start' or cb_data.startswith(('iv_chat_role:', 'iv_chat_exp:', 'iv_chat_skip_proof', 'iv_chat_cancel')):
                cb_actor_iv = f"@{cb_from.get('username')}" if cb_from.get('username') else f"Miembro_{str(cb_uid)[-4:]}"
                cb_full_iv = f"{cb_from.get('first_name') or ''} {cb_from.get('last_name') or ''}".strip() or cb_actor_iv

                if cb_data == 'iv_chat_cancel':
                    store.clear_iv_chat_session(cb_uid)
                    answer_callback_query(cb_id, "Entrevista en chat cancelada.")
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, "🔕 <i>Entrevista guiada cancelada. Puedes volver a iniciarla cuando quieras con /entrevista.</i>", inline_keyboard=[])
                    return

                if cb_data == 'iv_chat_start':
                    prev_iv = store.get_interview(cb_uid)
                    if prev_iv:
                        cd_i = store.get_interview_cooldown_info(prev_iv)
                        if cd_i.get('blocked'):
                            answer_callback_query(cb_id, f"⏳ Espera {cd_i['remaining_str']} para volver a postular.")
                            send_telegram_msg(
                                chat_id=cb_uid,
                                text=f"⏳ Tu entrevista anterior fue rechazada hace poco. Podrás volver a postular en <b>{cd_i['remaining_str']}</b>.",
                            )
                            return
                    pre_data = {}
                    if isinstance(prev_iv, dict) and prev_iv.get('status') in ('needs_changes', 'rejected', 'revoked'):
                        pre_data = {
                            'role_choice': prev_iv.get('role_choice', 'cliente'),
                            'idol_name': prev_iv.get('idol_name', ''),
                            'idol_group': prev_iv.get('idol_group', ''),
                            'age': prev_iv.get('age', ''),
                            'experience': prev_iv.get('experience', ''),
                            'source_where': prev_iv.get('source_where', ''),
                            'presentation': prev_iv.get('presentation', ''),
                            'proof_note': prev_iv.get('proof_note', ''),
                        }
                    store.save_iv_chat_session(cb_uid, {
                        'step': 'role',
                        'username': cb_actor_iv,
                        'full_name': cb_full_iv,
                        'language_code': (cb_from.get('language_code') or '').strip()[:24],
                        'data': pre_data,
                    })
                    answer_callback_query(cb_id, "✨ ¡Comenzamos tu entrevista en el chat!")
                    note_prev = ""
                    if isinstance(prev_iv, dict) and prev_iv.get('status') == 'needs_changes' and prev_iv.get('staff_note'):
                        note_prev = f"\n📝 <b>Indicación del Staff:</b> <i>{py_html.escape(prev_iv['staff_note'])}</i>\n"
                    kb_r = [
                        [
                            {'text': '✨ Idol (con personaje)', 'callback_data': 'iv_chat_role:idol'},
                            {'text': '🥂 Cliente (sin personaje)', 'callback_data': 'iv_chat_role:cliente'},
                        ],
                        [{'text': '❌ Cancelar', 'callback_data': 'iv_chat_cancel'}],
                    ]
                    send_telegram_msg_result(
                        chat_id=cb_uid,
                        text=(
                            f"📝 <b>Entrevista Guiada — Celestia (Paso 1/6)</b>{note_prev}\n"
                            f"¿Con qué rol deseas ingresar a Celestia?\n\n"
                            f"<i>(Puedes cancelar en cualquier momento escribiendo <code>/cancelar</code>).</i>"
                        ),
                        inline_keyboard=kb_r,
                    )
                    return

                sess_iv = store.get_iv_chat_session(cb_uid)
                if not sess_iv:
                    answer_callback_query(cb_id, "Tu sesión de entrevista expiró. Escribe /entrevista para reiniciar.")
                    return

                if cb_data.startswith('iv_chat_role:'):
                    rc = 'idol' if cb_data.endswith(':idol') else 'cliente'
                    sess_iv['data']['role_choice'] = rc
                    if rc == 'idol':
                        sess_iv['step'] = 'idol_name'
                        store.save_iv_chat_session(cb_uid, sess_iv)
                        answer_callback_query(cb_id, "Rol: Idol ✨")
                        prev_in = sess_iv['data'].get('idol_name') or ''
                        hint_p = f"\n<i>(Anterior: {py_html.escape(prev_in)})</i>" if prev_in else ""
                        if cb_chat_id and cb_msg_id:
                            edit_message_text(cb_chat_id, cb_msg_id, "✨ <b>Rol elegido: Idol</b>", inline_keyboard=[])
                        send_telegram_msg(
                            chat_id=cb_uid,
                            text=(
                                f"🎀 <b>Paso 2/6 — Personaje Idol</b>{hint_p}\n\n"
                                f"Escribe el <b>nombre artístico de la Idol</b> que deseas llevar (ej: <code>Karina</code>, <code>Wonyoung</code>).\n"
                                f"<i>Comprobaré automáticamente si está libre en Celestia.</i>"
                            ),
                        )
                    else:
                        sess_iv['data']['idol_name'] = ''
                        sess_iv['data']['idol_group'] = ''
                        sess_iv['step'] = 'age'
                        store.save_iv_chat_session(cb_uid, sess_iv)
                        answer_callback_query(cb_id, "Rol: Cliente 🥂")
                        if cb_chat_id and cb_msg_id:
                            edit_message_text(cb_chat_id, cb_msg_id, "🥂 <b>Rol elegido: Cliente</b>", inline_keyboard=[])
                        send_telegram_msg(
                            chat_id=cb_uid,
                            text="🎂 <b>Paso 2/5 — Edad</b>\n\n¿Cuántos años tienes? (Solo números, requisito +18).",
                        )
                    return

                if cb_data.startswith('iv_chat_exp:'):
                    exp_map = {
                        'exp_si': 'Sí, tengo experiencia',
                        'exp_mid': 'Un poco / intermedia',
                        'exp_new': 'Soy nuev@, quiero aprender',
                    }
                    exp_code = cb_data.split(':', 1)[1]
                    sess_iv['data']['experience'] = exp_map.get(exp_code, 'Un poco / intermedia')
                    sess_iv['step'] = 'source_where'
                    store.save_iv_chat_session(cb_uid, sess_iv)
                    answer_callback_query(cb_id, "Experiencia guardada ✅")
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, f"🎭 <b>Experiencia:</b> {sess_iv['data']['experience']}", inline_keyboard=[])
                    send_telegram_msg(
                        chat_id=cb_uid,
                        text="📍 <b>Siguiente paso — ¿Dónde encontraste Celestia?</b>\n\nEscribe cómo nos encontraste (ej: TikTok, recomendación de @usuario, enlace...).",
                    )
                    return

                if cb_data == 'iv_chat_skip_proof':
                    d_iv = sess_iv.get('data') or {}
                    iv_saved = store.submit_interview(
                        tg_id=cb_uid,
                        username=sess_iv.get('username') or cb_actor_iv,
                        full_name=sess_iv.get('full_name') or cb_full_iv,
                        age=d_iv.get('age', ''),
                        role_choice=d_iv.get('role_choice', 'cliente'),
                        experience=d_iv.get('experience', ''),
                        idol_name=d_iv.get('idol_name', ''),
                        idol_group=d_iv.get('idol_group', ''),
                        source_where=d_iv.get('source_where', ''),
                        presentation=d_iv.get('presentation', ''),
                        proof_note=d_iv.get('proof_note', ''),
                        source_channel='bot_chat',
                        language_code=(cb_from.get('language_code') or sess_iv.get('language_code') or ''),
                    )
                    staff_msg, staff_kb = store.build_interview_staff_alert_payload(
                        iv_saved,
                        already_member=False,
                        is_resubmission=iv_saved.get('was_resubmission', False),
                    )
                    store.notify_staff_synced(f'interview:{cb_uid}', staff_msg, inline_keyboard=staff_kb)
                    answer_callback_query(cb_id, "✅ ¡Entrevista enviada al Staff!")
                    if cb_chat_id and cb_msg_id:
                        chk_cb = iv_saved.get('tg_profile_check') if isinstance(iv_saved.get('tg_profile_check'), dict) else {}
                        photo_warn_cb = (
                            "\n\n⚠️ <i>Nota: no detectamos tu foto de perfil pública en Telegram. Actívala como visible para todos para evitar demoras.</i>"
                            if chk_cb.get('has_public_photo') is False else ""
                        )
                        edit_message_text(
                            cb_chat_id,
                            cb_msg_id,
                            "✅ <b>¡Entrevista enviada al Staff de Celestia!</b>\n\n"
                            "En cuanto la revisen, te llegará el resultado (y tu enlace personal de acceso) por este mismo chat."
                            + photo_warn_cb,
                            inline_keyboard=[],
                        )
                    return

            if cb_data.startswith(('join_approve:', 'join_decline:')):
                if not _is_staff_id(cb_uid):
                    answer_callback_query(cb_id, "Solo el Staff de Celestia puede usar este botón.")
                    return
                parts = cb_data.split(':')
                if len(parts) == 3 and parts[1].isdigit():
                    target_uid = int(parts[1])
                    target_chat = parts[2]
                    sync_key = f"join:{target_uid}:{target_chat}"
                    actor_disp = f"@{cb_from.get('username')}" if cb_from.get('username') else (cb_from.get('first_name') or str(cb_uid))
                    prev_state = store.get_staff_alert_state(sync_key)
                    if prev_state and prev_state.get('resolved'):
                        prev_actor = prev_state.get('actor_label') or 'otro Admin'
                        prev_status = prev_state.get('status_line') or 'Ya gestionada'
                        answer_callback_query(cb_id, f"ℹ️ Ya fue atendida por {prev_actor}.")
                        store.sync_resolve_staff_alerts(
                            sync_key,
                            status_line=prev_status,
                            actor_label=prev_actor,
                            fallback_text=cb_msg.get('text', ''),
                            current_chat_id=cb_chat_id,
                            current_message_id=cb_msg_id,
                        )
                        return
                    if parts[0] == 'join_approve':
                        res = approve_chat_join_request(target_chat, target_uid)
                        store.resolve_join_request(target_uid, 'approved')
                        label = "✅ Solicitud APROBADA" if res.get('ok') else "⚠️ Marcada aprobada (ya procesada o sin permisos)"
                    else:
                        res = decline_chat_join_request(target_chat, target_uid)
                        store.resolve_join_request(target_uid, 'declined')
                        label = "❌ Solicitud RECHAZADA" if res.get('ok') else "⚠️ Marcada rechazada"
                    answer_callback_query(cb_id, label[:180])
                    store.sync_resolve_staff_alerts(
                        sync_key,
                        status_line=label,
                        actor_label=py_html.escape(actor_disp),
                        fallback_text=cb_msg.get('text', ''),
                        current_chat_id=cb_chat_id,
                        current_message_id=cb_msg_id,
                    )
                return

            if cb_data == 'wlc_preview_noop':
                answer_callback_query(cb_id, "🧪 Vista previa: en el grupo los miembros pulsan aquí para saludar.")
                return

            if cb_data.startswith('wlc_greet:'):
                w_token = cb_data.split(':', 1)[1].strip()
                bot_uname = getattr(settings, 'TELEGRAM_BOT_USERNAME', 'CelestiaKpop_bot')
                ok_g, toast_g, new_kb = store.record_welcome_greet(
                    w_token,
                    cb_uid,
                    greeter_name=(cb_from.get('first_name') or ''),
                    bot_username=bot_uname,
                )
                answer_callback_query(cb_id, toast_g[:180])
                if ok_g and new_kb and cb_chat_id and cb_msg_id:
                    edit_message_reply_markup(cb_chat_id, cb_msg_id, new_kb)
                return

            if cb_data.startswith('top_tab:'):
                tab_p = cb_data.split(':', 1)[1].strip().lower()
                if tab_p not in ('week', 'month', 'total', 'posts'):
                    tab_p = 'week'
                is_grp_cb = str(cb_chat_id or '').startswith('-')
                app_u_cb = (
                    _bot_url("perfil")
                    if is_grp_cb
                    else f"{_app_url()}/celestia/portal/?tg_id={cb_uid}&tg_username={encode_param(cb_from.get('username') or cb_from.get('first_name') or '')}&tab=perfil"
                )
                txt_top, kb_top = store.build_ranking_message_payload(period=tab_p, limit=10, app_btn_url=app_u_cb)
                lbl_map = {'week': '📅 Top Semanal', 'month': '🗓️ Top Mensual', 'total': '🏆 Top General', 'posts': '📸 Top Posts'}
                answer_callback_query(cb_id, lbl_map.get(tab_p, '🏆 Ranking'))
                if cb_chat_id and cb_msg_id:
                    edit_message_text(cb_chat_id, cb_msg_id, txt_top, inline_keyboard=kb_top)
                return

            if cb_data.startswith('star_claim:'):
                m_id_c = cb_data.split(':', 1)[1].strip()
                from core import stars_store
                ok_cl, msg_cl, _rw = stars_store.claim_mission(cb_uid, m_id_c)
                answer_callback_query(cb_id, msg_cl[:180], show_alert=not ok_cl)
                if ok_cl and cb_chat_id and cb_msg_id:
                    is_grp_sc = str(cb_chat_id or '').startswith('-')
                    app_u_sc = (
                        _bot_url("estrellas")
                        if is_grp_sc
                        else f"{_app_url()}/celestia/estrellas/?tg_id={cb_uid}&tg_username={encode_param(cb_from.get('username') or cb_from.get('first_name') or '')}"
                    )
                    txt_m, kb_m = stars_store.build_missions_telegram_payload(cb_uid, app_url=app_u_sc)
                    edit_message_text(cb_chat_id, cb_msg_id, txt_m, inline_keyboard=kb_m)
                return

            if cb_data.startswith('stars_top:'):
                st_per = cb_data.split(':', 1)[1].strip().lower()
                from core import stars_store
                is_grp_st = str(cb_chat_id or '').startswith('-')
                app_u_st = (
                    _bot_url("estrellas")
                    if is_grp_st
                    else f"{_app_url()}/celestia/estrellas/?tg_id={cb_uid}&tg_username={encode_param(cb_from.get('username') or cb_from.get('first_name') or '')}&tab=top"
                )
                txt_st, kb_st = stars_store.build_stars_top_telegram_payload(period=st_per, app_url=app_u_st)
                answer_callback_query(cb_id, "🏆 Top Histórico" if st_per == 'total' else "⭐ Top del Mes")
                if cb_chat_id and cb_msg_id:
                    edit_message_text(cb_chat_id, cb_msg_id, txt_st, inline_keyboard=kb_st)
                return

            if cb_data.startswith('sg:'):
                sg_parts = cb_data.split(':')
                sg_game = sg_parts[1] if len(sg_parts) > 1 else ''
                sg_act = sg_parts[2] if len(sg_parts) > 2 else ''
                sg_id = sg_parts[3] if len(sg_parts) > 3 else ''
                sg_arg = sg_parts[4] if len(sg_parts) > 4 else ''
                cb_thread_id = cb_msg.get('message_thread_id') if isinstance(cb_msg, dict) else None
                cb_un_sg = cb_from.get('username') or ''
                cb_fn_sg = cb_from.get('first_name') or 'Miembro'
                cb_actor_sg = f"@{cb_un_sg}" if cb_un_sg else cb_fn_sg
                cb_is_grp_sg = str(cb_chat_id or '').startswith('-')

                # 1. Pareja del Día — ❤️ Bendecir
                if sg_game == 'dc' and sg_act == 'bless':
                    couple_u, _added_dc, msg_dc = store.bless_daily_couple(cb_uid, target_date=sg_id or None)
                    answer_callback_query(cb_id, msg_dc[:180])
                    if couple_u and cb_chat_id and cb_msg_id:
                        txt_dc, kb_dc = store.build_daily_couple_payload(couple_u, is_auto=False)
                        edit_message_text(cb_chat_id, cb_msg_id, txt_dc, inline_keyboard=kb_dc)
                    return

                # 2. /ship interactivo + /topships + Sacar Dispatch
                if sg_game == 'ship':
                    if sg_act == 'v':
                        g_s, _add_s, msg_s = store.vote_ship_game(sg_id, cb_uid)
                        answer_callback_query(cb_id, msg_s[:180], show_alert=(g_s is None))
                        if g_s and cb_chat_id and cb_msg_id:
                            txt_s, kb_s = store.render_ship_game_payload(g_s)
                            edit_message_text(cb_chat_id, cb_msg_id, txt_s, inline_keyboard=kb_s)
                        return
                    if sg_act == 'dp':
                        ok_cd, wait_s = store.check_social_game_cooldown('ship_dp', cb_uid, cooldown_sec=6)
                        if not ok_cd:
                            answer_callback_query(cb_id, f"⏳ Espera {wait_s}s antes de sacar otra exclusiva.", show_alert=False)
                            return
                        g_s = store.get_social_game(sg_id)
                        if not g_s:
                            answer_callback_query(cb_id, "Este ship ya expiró. Lanza /ship de nuevo.", show_alert=True)
                            return
                        dp_g = store.create_dispatch_game(name_a=g_s.get('name_a'), name_b=g_s.get('name_b'))
                        txt_dp, kb_dp = store.render_dispatch_game_payload(dp_g)
                        answer_callback_query(cb_id, "📰 ¡Exclusiva de Dispatch publicada!")
                        if cb_chat_id:
                            send_telegram_msg(
                                chat_id=cb_chat_id,
                                text=txt_dp,
                                inline_keyboard=kb_dp,
                                message_thread_id=cb_thread_id,
                            )
                        return
                    if sg_act == 'top':
                        txt_ts, _ = store.build_top_ships_payload(limit=10)
                        answer_callback_query(cb_id, "🏆 Top Ships de la semana")
                        if cb_chat_id:
                            _send_ephemeral_if_group(
                                cb_chat_id,
                                txt_ts,
                                in_group_flag=cb_is_grp_sg,
                                delay_sec=60,
                                owner_uid=cb_uid,
                                thread_id=cb_thread_id,
                            )
                        return

                # 3. /dispatch interactivo (reacciones + confirmar/desmentir + otra exclusiva)
                if sg_game == 'dp':
                    if sg_act == 'r':
                        g_d, msg_d = store.react_dispatch_game(sg_id, cb_uid, sg_arg)
                        answer_callback_query(cb_id, msg_d[:180], show_alert=(g_d is None))
                        if g_d and cb_chat_id and cb_msg_id:
                            txt_d, kb_d = store.render_dispatch_game_payload(g_d)
                            edit_message_text(cb_chat_id, cb_msg_id, txt_d, inline_keyboard=kb_d)
                        return
                    if sg_act == 'st':
                        g_d, err_d = store.set_dispatch_game_status(
                            sg_id, cb_uid, cb_actor_sg, sg_arg, is_staff=_is_staff_id(cb_uid)
                        )
                        if err_d:
                            answer_callback_query(cb_id, err_d[:180], show_alert=True)
                            return
                        answer_callback_query(cb_id, "💘 ¡Romance confirmado!" if sg_arg == 'confirmed' else "🙅 ¡Rumor desmentido!")
                        if g_d and cb_chat_id and cb_msg_id:
                            txt_d, kb_d = store.render_dispatch_game_payload(g_d)
                            edit_message_text(cb_chat_id, cb_msg_id, txt_d, inline_keyboard=kb_d)
                        return
                    if sg_act == 'new':
                        ok_cd, wait_s = store.check_social_game_cooldown('dp_new', cb_uid, cooldown_sec=6)
                        if not ok_cd:
                            answer_callback_query(cb_id, f"⏳ Espera {wait_s}s para la siguiente exclusiva.", show_alert=False)
                            return
                        dp_g = store.create_dispatch_game()
                        txt_dp, kb_dp = store.render_dispatch_game_payload(dp_g)
                        answer_callback_query(cb_id, "📰 ¡Nueva exclusiva en camino!")
                        if cb_chat_id:
                            send_telegram_msg(
                                chat_id=cb_chat_id,
                                text=txt_dp,
                                inline_keyboard=kb_dp,
                                message_thread_id=cb_thread_id,
                            )
                        return

                # 4. /kmb interactivo (2 toques + nuevo turno)
                if sg_game == 'kmb':
                    if sg_act == 'p':
                        g_k, err_k = store.pick_kmb_game(sg_id, cb_uid, sg_arg)
                        if err_k:
                            answer_callback_query(cb_id, err_k[:180], show_alert=True)
                            return
                        answer_callback_query(cb_id, "✅ Elección registrada")
                        if g_k and cb_chat_id and cb_msg_id:
                            txt_k, kb_k = store.render_kmb_game_payload(g_k)
                            edit_message_text(cb_chat_id, cb_msg_id, txt_k, inline_keyboard=kb_k)
                        return
                    if sg_act == 'new':
                        ok_cd, wait_s = store.check_social_game_cooldown('kmb_new', cb_uid, cooldown_sec=6)
                        if not ok_cd:
                            answer_callback_query(cb_id, f"⏳ Espera {wait_s}s para un nuevo turno.", show_alert=False)
                            return
                        g_k = store.create_kmb_game(cb_uid, cb_actor_sg)
                        txt_k, kb_k = store.render_kmb_game_payload(g_k)
                        answer_callback_query(cb_id, "💋 ¡Tu turno de Beso · Boda · Bloqueo!")
                        if cb_chat_id:
                            send_telegram_msg(
                                chat_id=cb_chat_id,
                                text=txt_k,
                                inline_keyboard=kb_k,
                                message_thread_id=cb_thread_id,
                            )
                        return

                # 5. /boda interactiva (aceptar / huir / felicitar)
                if sg_game == 'wed':
                    if sg_act in ('acc', 'rej'):
                        g_w, err_w = store.respond_wedding_game(sg_id, cb_uid, accept=(sg_act == 'acc'))
                        if err_w:
                            answer_callback_query(cb_id, err_w[:180], show_alert=True)
                            return
                        answer_callback_query(cb_id, "💍 ¡Vivan los recién casados!" if sg_act == 'acc' else "🏃💨 ¡Escándalo en el altar!")
                        if g_w and cb_chat_id and cb_msg_id:
                            txt_w, kb_w = store.render_wedding_game_payload(g_w)
                            edit_message_text(cb_chat_id, cb_msg_id, txt_w, inline_keyboard=kb_w)
                        return
                    if sg_act == 'ch':
                        g_w, msg_w = store.cheer_wedding_game(sg_id, cb_uid)
                        answer_callback_query(cb_id, msg_w[:180], show_alert=(g_w is None))
                        if g_w and cb_chat_id and cb_msg_id:
                            txt_w, kb_w = store.render_wedding_game_payload(g_w)
                            edit_message_text(cb_chat_id, cb_msg_id, txt_w, inline_keyboard=kb_w)
                        return

                # 6. /duelo interactivo (votar en vivo / cerrar / revancha)
                if sg_game == 'duel':
                    if sg_act == 'v':
                        g_dl, msg_dl = store.vote_duel_game(sg_id, cb_uid, sg_arg)
                        answer_callback_query(cb_id, msg_dl[:180], show_alert=(g_dl is None))
                        if g_dl and cb_chat_id and cb_msg_id:
                            txt_dl, kb_dl = store.render_duel_game_payload(g_dl)
                            edit_message_text(cb_chat_id, cb_msg_id, txt_dl, inline_keyboard=kb_dl)
                        return
                    if sg_act == 'end':
                        g_dl, err_dl = store.finish_duel_game(sg_id, cb_uid, is_staff=_is_staff_id(cb_uid))
                        if err_dl:
                            answer_callback_query(cb_id, err_dl[:180], show_alert=True)
                            return
                        answer_callback_query(cb_id, f"👑 ¡Ganó {g_dl.get('winner', '')}!"[:180])
                        if g_dl and cb_chat_id and cb_msg_id:
                            txt_dl, kb_dl = store.render_duel_game_payload(g_dl)
                            edit_message_text(cb_chat_id, cb_msg_id, txt_dl, inline_keyboard=kb_dl)
                        return
                    if sg_act == 're':
                        ok_cd, wait_s = store.check_social_game_cooldown('duel_re', cb_uid, cooldown_sec=6)
                        if not ok_cd:
                            answer_callback_query(cb_id, f"⏳ Espera {wait_s}s para pedir revancha.", show_alert=False)
                            return
                        old_dl = store.get_social_game(sg_id)
                        if not old_dl:
                            answer_callback_query(cb_id, "Este duelo ya expiró. Usa /duelo de nuevo.", show_alert=True)
                            return
                        new_dl = store.create_duel_game(
                            name_a=old_dl.get('name_a'),
                            name_b=old_dl.get('name_b'),
                            uid_a=old_dl.get('uid_a', 0),
                            uid_b=old_dl.get('uid_b', 0),
                            creator_uid=cb_uid,
                        )
                        txt_dl, kb_dl = store.render_duel_game_payload(new_dl)
                        answer_callback_query(cb_id, "🔥 ¡Revancha en marcha!")
                        if cb_chat_id:
                            send_telegram_msg(
                                chat_id=cb_chat_id,
                                text=txt_dl,
                                inline_keyboard=kb_dl,
                                message_thread_id=cb_thread_id,
                            )
                        return

                # 7. /reto y /verdad (niveles + cumplido + otro)
                if sg_game == 'rv':
                    if sg_act == 'l':
                        ok_cd, wait_s = store.check_social_game_cooldown('rv', cb_uid, cooldown_sec=4)
                        if not ok_cd:
                            answer_callback_query(cb_id, f"⏳ Espera {wait_s}s antes de cambiar.", show_alert=False)
                            return
                        g_rv, err_rv = store.roll_rv_game(sg_id, new_level=sg_arg)
                        if err_rv:
                            answer_callback_query(cb_id, err_rv[:180], show_alert=True)
                            return
                        answer_callback_query(cb_id, f"Nivel: {sg_arg.capitalize()}")
                        if g_rv and cb_chat_id and cb_msg_id:
                            txt_rv, kb_rv = store.render_rv_game_payload(g_rv)
                            edit_message_text(cb_chat_id, cb_msg_id, txt_rv, inline_keyboard=kb_rv)
                        return
                    if sg_act == 'nx':
                        ok_cd, wait_s = store.check_social_game_cooldown('rv', cb_uid, cooldown_sec=4)
                        if not ok_cd:
                            answer_callback_query(cb_id, f"⏳ Espera {wait_s}s para sacar otro.", show_alert=False)
                            return
                        g_rv, err_rv = store.roll_rv_game(sg_id)
                        if err_rv:
                            answer_callback_query(cb_id, err_rv[:180], show_alert=True)
                            return
                        answer_callback_query(cb_id, "🔁 ¡Nuevo turno listo!")
                        if g_rv and cb_chat_id and cb_msg_id:
                            txt_rv, kb_rv = store.render_rv_game_payload(g_rv)
                            edit_message_text(cb_chat_id, cb_msg_id, txt_rv, inline_keyboard=kb_rv)
                        return
                    if sg_act == 'ok':
                        g_rv, err_rv = store.mark_rv_game_done(sg_id, cb_actor_sg)
                        if err_rv:
                            answer_callback_query(cb_id, err_rv[:180], show_alert=True)
                            return
                        answer_callback_query(cb_id, "✅ ¡Marcado como cumplido!")
                        if g_rv and cb_chat_id and cb_msg_id:
                            txt_rv, kb_rv = store.render_rv_game_payload(g_rv)
                            edit_message_text(cb_chat_id, cb_msg_id, txt_rv, inline_keyboard=kb_rv)
                        return

                # 8. /botella en cadena
                if sg_game == 'bot':
                    if sg_act == 'ok':
                        g_b, err_b = store.mark_bottle_done(sg_id, cb_actor_sg)
                        if err_b:
                            answer_callback_query(cb_id, err_b[:180], show_alert=True)
                            return
                        answer_callback_query(cb_id, "✅ ¡Penitencia cumplida!")
                        if g_b and cb_chat_id and cb_msg_id:
                            txt_b, kb_b = store.render_bottle_game_payload(g_b)
                            edit_message_text(cb_chat_id, cb_msg_id, txt_b, inline_keyboard=kb_b)
                        return
                    if sg_act == 'sp':
                        ok_cd, wait_s = store.check_social_game_cooldown('bot_sp', cb_uid, cooldown_sec=6)
                        if not ok_cd:
                            answer_callback_query(cb_id, f"⏳ Espera {wait_s}s para volver a girar.", show_alert=False)
                            return
                        g_b = store.create_bottle_game(cb_actor_sg, from_uid=cb_uid)
                        txt_b, kb_b = store.render_bottle_game_payload(g_b)
                        answer_callback_query(cb_id, "🍾 ¡La botella gira de nuevo!")
                        if cb_chat_id:
                            send_telegram_msg(
                                chat_id=cb_chat_id,
                                text=txt_b,
                                inline_keyboard=kb_b,
                                message_thread_id=cb_thread_id,
                            )
                        return

                # 9. /match interactivo
                if sg_game == 'mat':
                    if sg_act == 'lk':
                        g_m, msg_m = store.like_match_game(sg_id, cb_uid)
                        answer_callback_query(cb_id, msg_m[:180], show_alert=(g_m is None))
                        if g_m and cb_chat_id and cb_msg_id:
                            txt_m, kb_m = store.render_match_game_payload(g_m)
                            edit_message_text(cb_chat_id, cb_msg_id, txt_m, inline_keyboard=kb_m)
                        return
                    if sg_act == 'new':
                        ok_cd, wait_s = store.check_social_game_cooldown('mat_new', cb_uid, cooldown_sec=6)
                        if not ok_cd:
                            answer_callback_query(cb_id, f"⏳ Espera {wait_s}s para otro Match.", show_alert=False)
                            return
                        cb_idols_m = list(IdolProfile.objects.filter(telegram_user_id=cb_uid).values_list('stage_name', flat=True))
                        req_disp_m = f"{cb_idols_m[0]} ({cb_actor_sg})" if cb_idols_m else cb_actor_sg
                        g_m = store.create_match_game(
                            requester_label=req_disp_m,
                            requester_tg_id=cb_uid,
                            random_pair=False,
                        )
                        txt_m, kb_m = store.render_match_game_payload(g_m)
                        answer_callback_query(cb_id, "🥂 ¡Nuevo Match sorpresa!")
                        if cb_chat_id:
                            send_telegram_msg(
                                chat_id=cb_chat_id,
                                text=txt_m,
                                inline_keyboard=kb_m,
                                message_thread_id=cb_thread_id,
                            )
                        return

                # 10. /oraculo interactivo
                if sg_game == 'ora' and sg_act == 'ag':
                    ok_cd, wait_s = store.check_social_game_cooldown('ora_ag', cb_uid, cooldown_sec=5)
                    if not ok_cd:
                        answer_callback_query(cb_id, f"⏳ Espera {wait_s}s antes de consultar otra señal.", show_alert=False)
                        return
                    g_o, err_o = store.reroll_oracle_game(sg_id, new_asker_label=cb_actor_sg)
                    if err_o:
                        answer_callback_query(cb_id, err_o[:180], show_alert=True)
                        return
                    answer_callback_query(cb_id, "🔮 El Oráculo revela otra señal...")
                    if g_o and cb_chat_id and cb_msg_id:
                        txt_o, kb_o = store.render_oracle_game_payload(g_o)
                        edit_message_text(cb_chat_id, cb_msg_id, txt_o, inline_keyboard=kb_o)
                    return

                answer_callback_query(cb_id, "Acción no disponible.")
                return

            if cb_data.startswith('bday_cheer:'):
                b_dkey = cb_data.split(':', 1)[1].strip()
                entries_b, cnt_b, _added_b, toast_b = store.toggle_birthday_cheer(b_dkey, cb_uid)
                answer_callback_query(cb_id, toast_b[:180], show_alert=(entries_b is None))
                if entries_b is not None and cb_chat_id and cb_msg_id:
                    txt_bc, kb_bc = store.build_birthday_greeting_payload(entries_b, date_str=b_dkey, cheers_count=cnt_b)
                    edit_message_text(cb_chat_id, cb_msg_id, txt_bc, inline_keyboard=kb_bc)
                return

            if cb_data.startswith('prof_nav:'):
                p_parts = cb_data.split(':')
                p_tab = p_parts[1] if len(p_parts) > 1 else ''
                cb_thread_id = cb_msg.get('message_thread_id') if isinstance(cb_msg, dict) else None
                cb_is_grp_pn = str(cb_chat_id or '').startswith('-')
                cb_un_pn = cb_from.get('username') or ''
                cb_fn_pn = cb_from.get('first_name') or 'Miembro'
                cb_hdl_pn = f"@{cb_un_pn}" if cb_un_pn else cb_fn_pn

                if p_tab == 'stars':
                    from core import stars_store
                    st_u = (
                        _bot_url("estrellas")
                        if cb_is_grp_pn
                        else f"{_app_url()}/celestia/estrellas/?tg_id={cb_uid}&tg_username={encode_param(cb_hdl_pn)}"
                    )
                    txt_st_p, kb_st_p = stars_store.build_missions_telegram_payload(cb_uid, app_url=st_u)
                    answer_callback_query(cb_id, "⭐ Tus Estrellas y Misiones")
                    if cb_chat_id:
                        _send_ephemeral_if_group(
                            cb_chat_id,
                            txt_st_p,
                            in_group_flag=cb_is_grp_pn,
                            delay_sec=75,
                            owner_uid=cb_uid,
                            inline_keyboard=kb_st_p,
                            thread_id=cb_thread_id,
                        )
                    return

                if p_tab == 'top':
                    btn_r_u = (
                        _bot_url("perfil")
                        if cb_is_grp_pn
                        else f"{_app_url()}/celestia/portal/?tg_id={cb_uid}&tg_username={encode_param(cb_hdl_pn)}&tab=perfil"
                    )
                    txt_rk, kb_rk = store.build_ranking_message_payload(period='week', limit=10, app_btn_url=btn_r_u)
                    answer_callback_query(cb_id, "🏆 Top Actividad Semanal")
                    if cb_chat_id:
                        send_telegram_msg_result(
                            chat_id=cb_chat_id,
                            text=txt_rk,
                            inline_keyboard=kb_rk,
                            message_thread_id=cb_thread_id,
                        )
                    return

                if p_tab == 'mar':
                    mar_l = store.list_all_marriages(limit=25)
                    lns_m = [
                        "💍 <b>PAREJAS CASADAS OFICIALES — CELESTIA</b> ✨",
                        "────────────",
                    ]
                    if mar_l:
                        for i_m, m_r in enumerate(mar_l, 1):
                            dt_m = f" · <i>{py_html.escape(m_r.get('date_pretty', ''))}</i>" if m_r.get('date_pretty') else ""
                            lns_m.append(
                                f"{i_m}. ❤️ <b>{py_html.escape(m_r.get('name_a', ''))}</b> × <b>{py_html.escape(m_r.get('name_b', ''))}</b>{dt_m}"
                            )
                    else:
                        lns_m.append("<i>Todavía no hay matrimonios registrados. ¡Usa <code>/boda @usuario</code>!</i>")
                    answer_callback_query(cb_id, "💍 Parejas de Celestia")
                    if cb_chat_id:
                        _send_ephemeral_if_group(
                            cb_chat_id,
                            "\n".join(lns_m),
                            in_group_flag=cb_is_grp_pn,
                            delay_sec=75,
                            owner_uid=cb_uid,
                            thread_id=cb_thread_id,
                        )
                    return

                answer_callback_query(cb_id, "Opción no disponible.")
                return

            if cb_data.startswith(('star_ord_ok:', 'star_ord_ref:')):
                if not _is_staff_id(cb_uid):
                    answer_callback_query(cb_id, "Solo el Staff puede gestionar canjes.", show_alert=True)
                    return
                from core import stars_store
                act_o = 'deliver' if cb_data.startswith('star_ord_ok:') else 'refund'
                ord_id = cb_data.split(':', 1)[1].strip()
                actor_disp = f"@{cb_from.get('username')}" if cb_from.get('username') else (cb_from.get('first_name') or 'Staff')
                ok_o, msg_o, _ord_obj = stars_store.resolve_staff_order(
                    ord_id, act_o, actor_label=actor_disp, actor_tg_id=cb_uid
                )
                answer_callback_query(cb_id, msg_o[:180], show_alert=not ok_o)
                if ok_o:
                    status_lbl = "✅ ENTREGADO" if act_o == 'deliver' else "↩️ REEMBOLSADO"
                    store.sync_resolve_staff_alerts(
                        f"star_order:{ord_id}",
                        status_line=status_lbl,
                        actor_label=py_html.escape(actor_disp),
                        fallback_text=cb_msg.get('text', ''),
                        current_chat_id=cb_chat_id,
                        current_message_id=cb_msg_id,
                    )
                return

            if cb_data.startswith(('subunit_acc:', 'subunit_rej:')):
                inv_id = cb_data.split(':', 1)[1].strip()
                accept_f = cb_data.startswith('subunit_acc:')
                res_obj, res_code = store.respond_subunit_invite(inv_id, cb_uid, accept=accept_f)
                if not res_obj:
                    answer_callback_query(cb_id, res_code[:180], show_alert=True)
                    return
                if accept_f:
                    answer_callback_query(cb_id, f"👯‍♀️ ¡Dúo «{res_obj['name']}» activado!")
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(
                            cb_chat_id,
                            cb_msg_id,
                            f"👯‍♀️ <b>¡Sub-unidad activada!</b>\n\n"
                            f"✨ <b>{py_html.escape(res_obj['name'])}</b>\n"
                            f"Ahora ambas aparecen enlazadas en el Catálogo y pueden usar <code>/disponible duo</code>.",
                            inline_keyboard=[],
                        )
                    other_u = res_obj['idol_a_uid'] if int(res_obj['idol_b_uid']) == cb_uid else res_obj['idol_b_uid']
                    send_telegram_msg(
                        chat_id=other_u,
                        text=(
                            f"👯‍♀️ <b>¡Tu invitación de Sub-unidad fue aceptada!</b>\n"
                            f"✨ Unidad activa: <b>{py_html.escape(res_obj['name'])}</b>\n"
                            f"Ya pueden abrir rol juntas con <code>/disponible duo</code>."
                        ),
                    )
                else:
                    answer_callback_query(cb_id, "Invitación rechazada.")
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, "❌ Invitación de Sub-unidad rechazada.", inline_keyboard=[])
                return
            if cb_data.startswith('plot_apply:'):
                pid = cb_data.split(':', 1)[1].strip()
                cb_actor = f"@{cb_from.get('username')}" if cb_from.get('username') else (cb_from.get('first_name') or f"Miembro_{str(cb_uid)[-4:]}")
                plot_obj, err_p = store.apply_to_idol_plot(pid, cb_uid, cb_actor)
                if err_p:
                    answer_callback_query(cb_id, err_p[:180], show_alert=True)
                    return
                answer_callback_query(cb_id, "🙋 ¡Postulación enviada a la Idol por privado!")
                send_telegram_msg(
                    chat_id=plot_obj['idol_tg_id'],
                    text=(
                        f"🙋 <b>¡Nueva postulación a tu trama #{plot_obj['id']}!</b>\n\n"
                        f"🎬 <b>Trama:</b> {py_html.escape(plot_obj['title'])}\n"
                        f"🥂 <b>Postulante:</b> {py_html.escape(cb_actor)}\n\n"
                        f"Si te interesa rolearla, toca aceptar para abrir su cita al instante:"
                    ),
                    inline_keyboard=[[
                        {'text': '✅ Aceptar y Abrir Cita', 'callback_data': f"plot_accept:{plot_obj['id']}:{cb_uid}"},
                    ]],
                )
                return
            if cb_data.startswith('plot_accept:'):
                parts_pa = cb_data.split(':')
                if len(parts_pa) != 3 or not parts_pa[2].isdigit():
                    answer_callback_query(cb_id, "Datos inválidos.", show_alert=True)
                    return
                pid_a, cli_uid = parts_pa[1], int(parts_pa[2])
                sess_pa, plot_pa, err_pa = store.accept_idol_plot_applicant(pid_a, cb_uid, cli_uid)
                if err_pa:
                    answer_callback_query(cb_id, err_pa[:180], show_alert=True)
                    return
                answer_callback_query(cb_id, f"✅ ¡Cita #{sess_pa['id']} abierta para la trama!")
                if cb_chat_id and cb_msg_id:
                    edit_message_text(
                        cb_chat_id,
                        cb_msg_id,
                        f"✅ <b>¡Postulación aceptada!</b> Cita <code>#{sess_pa['id']}</code> abierta para <i>{py_html.escape(plot_pa['title'])}</i>.",
                        inline_keyboard=[],
                    )
                card_txt, card_kb = _render_rp_card(sess_pa)
                target_cid = sess_pa.get('chat_id')
                if target_cid:
                    res_pc = send_telegram_msg_result(
                        chat_id=target_cid,
                        text=card_txt,
                        inline_keyboard=card_kb,
                        message_thread_id=sess_pa.get('topic_id'),
                    )
                    pm_id = (res_pc.get('result') or {}).get('message_id') if isinstance(res_pc, dict) and res_pc.get('ok') else None
                    if pm_id:
                        store.attach_rp_session_message(sess_pa['id'], pm_id, has_media=False)
                send_telegram_msg(
                    chat_id=cli_uid,
                    text=(
                        f"🎉 <b>¡Te aceptaron en la trama #{plot_pa['id']}!</b>\n"
                        f"🎀 <b>Idol:</b> {py_html.escape(plot_pa['stage_name'])} ({py_html.escape(plot_pa['idol_handle'])})\n"
                        f"🎬 <b>Trama:</b> {py_html.escape(plot_pa['title'])}\n"
                        f"Tu cita <code>#{sess_pa['id']}</code> ya está confirmada y lista para iniciar."
                    ),
                )
                return
            if cb_data.startswith('plot_close:'):
                pid_c = cb_data.split(':', 1)[1].strip()
                ok_c, msg_c = store.close_idol_plot(pid_c, cb_uid, is_staff=_is_staff_id(cb_uid))
                answer_callback_query(cb_id, msg_c[:180], show_alert=not ok_c)
                if ok_c and cb_chat_id and cb_msg_id:
                    edit_message_text(cb_chat_id, cb_msg_id, "🔕 Búsqueda de trama cerrada.", inline_keyboard=[])
                return

            if cb_data.startswith('snot:'):
                if not _is_staff_id(cb_uid):
                    answer_callback_query(cb_id, "Solo el Staff de Celestia puede usar este panel.", show_alert=True)
                    return
                parts_sn = cb_data.split(':')
                if len(parts_sn) < 3:
                    answer_callback_query(cb_id, "Botón inválido.")
                    return
                pid_sn = parts_sn[1].strip()
                cmd_sn = parts_sn[2].strip()
                p_ctx = store.get_staff_notice_panel_ctx(pid_sn)
                if not p_ctx:
                    answer_callback_query(cb_id, "Este panel ya expiró. Usa /aviso de nuevo.", show_alert=True)
                    return
                if cmd_sn == 'close':
                    answer_callback_query(cb_id, "Panel cerrado.")
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, "✖️ <i>Panel rápido de avisos cerrado.</i>", inline_keyboard=[])
                    return
                if cmd_sn == 'mode_toggle':
                    upd_ctx = store.update_staff_notice_panel_ctx(
                        pid_sn, lambda c: {**c, 'also_group': False}
                    )
                    if upd_ctx and cb_chat_id and cb_msg_id:
                        pt_sn, pk_sn = _build_staff_notice_panel_ui(upd_ctx)
                        edit_message_text(cb_chat_id, cb_msg_id, pt_sn, inline_keyboard=pk_sn)
                    answer_callback_query(cb_id, "🔒 Los avisos individuales siempre se envían por privado (DM).")
                    return
                if cmd_sn in ('name', 'photo', 'sheet', 'all'):
                    staff_lbl_cb = (
                        f"@{cb_from.get('username')}"
                        if cb_from.get('username')
                        else (cb_from.get('first_name') or 'Staff')
                    )
                    ok_any, dm_ok, grp_ok, kind_lbl = store.dispatch_staff_quick_notice(
                        kind=cmd_sn,
                        target_uid=p_ctx.get('target_uid'),
                        target_label=p_ctx.get('target_label', ''),
                        staff_uid=cb_uid,
                        staff_label=staff_lbl_cb,
                        group_chat_id=None,
                        thread_id=None,
                        reply_to_message_id=None,
                        also_group=False,
                        app_url=_app_url(),
                    )
                    if not ok_any:
                        answer_callback_query(
                            cb_id,
                            "⚠️ No se pudo enviar por privado: este usuario aún no inicia el bot por DM.",
                            show_alert=True,
                        )
                        return
                    via_parts = []
                    if grp_ok:
                        via_parts.append('Grupo ✅')
                    if dm_ok:
                        via_parts.append('DM ✅')
                    via_str = ' · '.join(via_parts) or 'Enviado'
                    answer_callback_query(cb_id, f"✅ {kind_lbl} enviado ({via_str})")
                    in_grp_panel = False
                    try:
                        in_grp_panel = int(cb_chat_id or 0) < 0
                    except (ValueError, TypeError):
                        in_grp_panel = False
                    if in_grp_panel and cb_chat_id and cb_msg_id:
                        t_disp_sn = p_ctx.get('target_label') or str(p_ctx.get('target_uid'))
                        edit_message_text(
                            cb_chat_id,
                            cb_msg_id,
                            f"✅ <b>Aviso enviado ({py_html.escape(kind_lbl)})</b> para <b>{py_html.escape(t_disp_sn)}</b> ({via_str}).",
                            inline_keyboard=[],
                        )
                    else:
                        log_line = f"• {py_html.escape(kind_lbl)} ({via_str})"
                        upd_ctx = store.update_staff_notice_panel_ctx(
                            pid_sn, lambda c: {**c, 'sent_log': (list(c.get('sent_log') or []) + [log_line])[-6:]}
                        )
                        if upd_ctx and cb_chat_id and cb_msg_id:
                            pt_sn, pk_sn = _build_staff_notice_panel_ui(upd_ctx)
                            edit_message_text(cb_chat_id, cb_msg_id, pt_sn, inline_keyboard=pk_sn)
                    return

            if cb_data.startswith('act_rpt:'):
                if not _is_staff_id(cb_uid):
                    answer_callback_query(cb_id, "Solo el Staff de Celestia puede consultar este monitor.", show_alert=True)
                    return
                parts_ar = cb_data.split(':')
                f_mode = parts_ar[1].strip() if len(parts_ar) > 1 else 'silent'
                if f_mode == 'close':
                    answer_callback_query(cb_id, "Monitor cerrado.")
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, "✖️ <i>Monitor de actividad cerrado.</i>", inline_keyboard=[])
                    return
                p_num = int(parts_ar[2]) if (len(parts_ar) > 2 and parts_ar[2].isdigit()) else 1
                ar_txt, ar_kb = store.build_staff_activity_report_payload(
                    filter_mode=f_mode, page=p_num, app_url=_app_url(), staff_uid=cb_uid
                )
                if cb_chat_id and cb_msg_id:
                    edit_message_text(cb_chat_id, cb_msg_id, ar_txt, inline_keyboard=ar_kb)
                answer_callback_query(cb_id, "")
                return

            if cb_data.startswith('post_warn_rpt:'):
                if not _is_staff_id(cb_uid):
                    answer_callback_query(cb_id, "Solo el Staff de Celestia puede consultar esta lista.", show_alert=True)
                    return
                parts_pw = cb_data.split(':')
                f_mode_pw = parts_pw[1].strip() if len(parts_pw) > 1 else 'urgent'
                if f_mode_pw == 'close':
                    answer_callback_query(cb_id, "Lista cerrada.")
                    if cb_chat_id and cb_msg_id:
                        edit_message_text(cb_chat_id, cb_msg_id, "✖️ <i>Lista rápida de aviso cerrada.</i>", inline_keyboard=[])
                    return
                if f_mode_pw == 'copy':
                    pw_data = store.build_weekly_posts_warning_list(skip_staff=False, cooldown_hours=24)
                    copy_msg = pw_data.get('mention_text_urgent') or ''
                    if not pw_data.get('urgent') and pw_data.get('all_missing'):
                        copy_msg = pw_data.get('mention_text_all') or copy_msg
                    send_telegram_msg(
                        chat_id=cb_uid,
                        text=f"📋 <b>Texto listo para copiar y pegar:</b>\n\n<pre>{py_html.escape(copy_msg[:3500])}</pre>",
                    )
                    answer_callback_query(cb_id, "📋 Te envié el texto listo para copiar.")
                    return
                p_num_pw = int(parts_pw[2]) if (len(parts_pw) > 2 and parts_pw[2].isdigit()) else 1
                pw_txt, pw_kb = store.build_weekly_posts_warning_report_payload(
                    filter_mode=f_mode_pw, page=p_num_pw, app_url=_app_url(), staff_uid=cb_uid
                )
                if cb_chat_id and cb_msg_id:
                    edit_message_text(cb_chat_id, cb_msg_id, pw_txt, inline_keyboard=pw_kb)
                answer_callback_query(cb_id, "")
                return

            if cb_data.startswith('post_warn_send:'):
                if not _is_staff_id(cb_uid):
                    answer_callback_query(cb_id, "Solo el Staff puede enviar avisos.", show_alert=True)
                    return
                t_mode_pw = cb_data.split(':', 1)[1].strip() if ':' in cb_data else 'urgent'
                actor_pw = f"@{cb_from.get('username')}" if cb_from.get('username') else (cb_from.get('first_name') or f"Staff_{cb_uid}")
                res_pw = store.send_weekly_posts_dm_warnings(
                    target_mode=t_mode_pw,
                    sent_by=actor_pw,
                    respect_cooldown_hours=24,
                    app_url=_app_url(),
                )
                AdminAuditLog.objects.create(
                    admin_tg_id=cb_uid,
                    action='WARN_WEEKLY_POSTS_BULK',
                    details=(
                        f"Aviso rápido posts semanales ({t_mode_pw}): "
                        f"{res_pw['sent']} entregados, {res_pw['failed']} fallidos, "
                        f"{res_pw['skipped_cooldown']} omitidos (cooldown 24h)"
                    ),
                )
                if cb_chat_id and cb_msg_id:
                    pw_txt, pw_kb = store.build_weekly_posts_warning_report_payload(
                        filter_mode='urgent', page=1, app_url=_app_url(), staff_uid=cb_uid
                    )
                    edit_message_text(cb_chat_id, cb_msg_id, pw_txt, inline_keyboard=pw_kb)
                if res_pw['targets'] == 0:
                    answer_callback_query(cb_id, "No hay Idols pendientes sin meta.", show_alert=True)
                elif res_pw['sent'] == 0 and res_pw['skipped_cooldown'] == res_pw['targets']:
                    answer_callback_query(cb_id, "Todas ya fueron avisadas en las últimas 24h.", show_alert=True)
                else:
                    answer_callback_query(
                        cb_id,
                        f"📩 Enviados: {res_pw['sent']} · Sin DM: {res_pw['failed']} · Ya avisadas: {res_pw['skipped_cooldown']}",
                        show_alert=True,
                    )
                return

            if cb_data.startswith('act_ping:'):
                if not _is_staff_id(cb_uid):
                    answer_callback_query(cb_id, "Solo el Staff puede enviar este aviso.", show_alert=True)
                    return
                t_p_str = cb_data.split(':', 1)[1].strip()
                if not t_p_str.isdigit():
                    answer_callback_query(cb_id, "ID inválido.")
                    return
                t_p_uid = int(t_p_str)
                ok_ap = send_telegram_msg(
                    chat_id=t_p_uid,
                    text=(
                        "✨ <b>Recordatorio de Actividad — Celestia</b>\n\n"
                        "Notamos que llevas días sin mensajes en el grupo oficial este mes. "
                        "Si estás ocupada/o, recuerda participar un poquito o activar un <b>Permiso de Ausencia (Hiatus)</b> "
                        "desde el Portal para proteger tu cupo."
                    ),
                    button_text="🌙 Activar Hiatus / Entrar",
                    button_url=f"{_app_url()}/celestia/portal/?tg_id={t_p_uid}&tab=hiatus",
                    sync=True,
                )
                if ok_ap:
                    answer_callback_query(cb_id, "✅ Recordatorio de actividad enviado por DM.")
                else:
                    answer_callback_query(cb_id, "⚠️ No se pudo enviar DM (el usuario aún no inició el bot).", show_alert=True)
                return

        official_gid_str = str(getattr(settings, 'TELEGRAM_GROUP_ID', '') or '').strip()

        # 1a-bis. EVENTO message_reaction en el Grupo Oficial: auto-registrar y sumar reacción real (#3/#4)
        mr = data.get('message_reaction')
        if mr:
            mr_chat_id = (mr.get('chat') or {}).get('id')
            if not official_gid_str or str(mr_chat_id) == official_gid_str:
                mr_user = mr.get('user') or {}
                mr_uid = mr_user.get('id')
                mr_uname = mr_user.get('username') or ''
                mr_fname = mr_user.get('first_name') or 'Miembro'
                if mr_uid and not store.is_bot_account(mr_uid, mr_uname, mr_fname, mr_user.get('is_bot', False)):
                    store.ensure_group_member_registered(mr_uid, username=mr_uname, first_name=mr_fname, is_bot=False)
                    new_reacts = mr.get('new_reaction') or []
                    store.record_group_activity(mr_uid, username=mr_uname, first_name=mr_fname, is_group_msg=False, is_reaction=bool(new_reacts))
            return

        # 1b. EVENTO chat_member (solo para el Grupo Oficial de Celestia, nunca para el Grupo de Entrevistas)
        cm = data.get('chat_member')
        if cm:
            cm_chat = cm.get('chat', {})
            cm_chat_id = cm_chat.get('id')
            if official_gid_str and str(cm_chat_id) != official_gid_str:
                return
            old_st = (cm.get('old_chat_member') or {}).get('status', 'left')
            new_member_obj = cm.get('new_chat_member') or {}
            new_st = new_member_obj.get('status', '')
            nm_user = new_member_obj.get('user') or {}
            if (new_st in ('left', 'kicked') or (new_st == 'restricted' and not new_member_obj.get('is_member', False))) and nm_user.get('id'):
                left_uid = nm_user.get('id')
                from django.core.cache import cache as _lcache
                l_key = f"celestia_left_{cm_chat_id}_{left_uid}"
                first_leave_ev = not _lcache.get(l_key)
                if first_leave_ev:
                    _lcache.set(l_key, True, timeout=60)
                    store.record_membership_event('leave')
                if str(left_uid) != ADMIN_TG_ID:
                    from core.telegram_auth import invalidate_member_cache
                    invalidate_member_cache(left_uid)
                    try:
                        store.close_rp_sessions_on_member_leave(left_uid)
                    except Exception:
                        pass
                    UserRole.objects.filter(telegram_id=left_uid, is_banned=False).delete()
                    UserProfile.objects.filter(telegram_user_id=left_uid).delete()
                    IdolProfile.objects.filter(telegram_user_id=left_uid).delete()
                    KingdomSetting.objects.filter(key=f"activity:{left_uid}").delete()
                    store.invalidate_member_reg_cache(left_uid)
                return
            if old_st in ('left', 'kicked') and new_st in ('member', 'restricted') and not nm_user.get('is_bot'):
                nm_id = nm_user.get('id')
                nm_fname = nm_user.get('first_name') or 'Miembro'
                nm_uname = nm_user.get('username') or ''
                if not store.is_bot_account(nm_id, nm_uname, nm_fname, nm_user.get('is_bot', False)):
                    store.ensure_group_member_registered(nm_id, username=nm_uname, first_name=nm_fname, is_bot=False)
                from django.core.cache import cache as _wcache
                w_key = f"celestia_welcomed_{cm_chat_id}_{nm_id}"
                if not _wcache.get(w_key):
                    _wcache.set(w_key, True, timeout=120)
                    from core.telegram_auth import invalidate_member_cache
                    invalidate_member_cache(nm_id)
                    store.record_membership_event('join')
                    if not store.is_bot_account(nm_id, nm_uname, nm_fname, nm_user.get('is_bot', False)):
                        store.record_group_activity(nm_id, username=nm_uname, first_name=nm_fname, is_group_msg=False)
                        store.mark_interview_joined_group(nm_id)
                    store.send_member_welcome(
                        chat_id=cm_chat_id,
                        telegram_id=nm_id,
                        first_name=nm_fname,
                        username=nm_uname,
                        message_thread_id=None,
                        bot_username=getattr(settings, 'TELEGRAM_BOT_USERNAME', 'CelestiaKpop_bot'),
                    )
            return

        # 2. SOLICITUDES DE UNIÓN AL GRUPO (chat_join_request)
        jr = data.get('chat_join_request')
        if jr:
            j_chat = jr.get('chat', {})
            j_chat_id = j_chat.get('id')
            j_user = jr.get('from', {})
            j_uid = j_user.get('id')
            j_uname = j_user.get('username') or ''
            j_fname = j_user.get('first_name') or f"Usuario_{j_uid}"
            j_bio = jr.get('bio') or ''
            j_inv = (jr.get('invite_link') or {}).get('invite_link', '')
            if j_inv:
                store.increment_invite_join(j_inv)
            store.save_join_request(j_uid, j_chat_id, username=j_uname, first_name=j_fname, bio=j_bio, invite_link=j_inv)
            handle_disp = f"@{j_uname}" if j_uname else j_fname
            j_chat_title = (j_chat.get('title') or 'Celestia').strip()
            jr_age = store.estimate_telegram_account_age(j_uid)
            store.notify_staff_synced(
                sync_key=f"join:{j_uid}:{j_chat_id}",
                text=(
                    f"🚪 <b>Nueva Solicitud de Ingreso — {py_html.escape(j_chat_title)}</b>\n\n"
                    f"👤 <b>Usuario:</b> {py_html.escape(handle_disp)} (<code>{j_uid}</code>)\n"
                    f"📅 <b>Antigüedad de cuenta:</b> {py_html.escape(jr_age['badge_text'])}\n"
                    + (f"📝 <b>Bio:</b> {py_html.escape(j_bio)}\n" if j_bio else "")
                    + "\nPuedes aprobar o rechazar directo aquí o desde el Panel Staff:"
                ),
                inline_keyboard=[[
                    {'text': '✅ Aprobar', 'callback_data': f'join_approve:{j_uid}:{j_chat_id}'},
                    {'text': '❌ Rechazar', 'callback_data': f'join_decline:{j_uid}:{j_chat_id}'},
                ]],
            )
            return

        # 3. MENSAJES (Grupo o Privado)
        is_edited_msg = bool(data.get('edited_message') and not data.get('message') and not data.get('channel_post'))
        msg = data.get('message') or data.get('channel_post') or data.get('edited_message')
        if not msg:
            return

        chat = msg.get('chat', {})
        chat_id = chat.get('id')
        message_id = msg.get('message_id')
        raw_thread_id = msg.get('message_thread_id')
        is_topic_msg = bool(msg.get('is_topic_message'))
        # En supergrupos con topics: si is_topic_message es True, usar su message_thread_id;
        # si se escribe en #General (donde is_topic_message es False), dejar None para que responda en #General.
        if is_topic_msg:
            message_thread_id = raw_thread_id
        elif raw_thread_id and not msg.get('reply_to_message'):
            message_thread_id = raw_thread_id
        else:
            message_thread_id = None
        user = msg.get('from', {})
        user_id = user.get('id')
        first_name = user.get('first_name', 'Miembro')
        username = user.get('username')
        handle_real = f"@{username}" if username else first_name

        try:
            is_group = int(chat_id) < 0
        except (ValueError, TypeError):
            is_group = str(chat_id).startswith('-')

        # Distinguir el Grupo Oficial de Celestia (TELEGRAM_GROUP_ID) de otros grupos como el Grupo de Entrevistas
        is_official_group = bool(is_group and (not official_gid_str or str(chat_id) == official_gid_str))

        mod_cfg = store.get_mod_config()
        guide_cfg = store.get_guide_config()

        # 3a. Altas y bajas SOLO en el Grupo Oficial de Celestia (nunca registrar gente que entra al Grupo de Entrevistas)
        new_members = msg.get('new_chat_members') or []
        if is_group and new_members:
            if not is_official_group:
                return
            if mod_cfg.get('delete_service_msgs') and message_id:
                def _delayed_del_service(cid, mid):
                    import time as _t
                    _t.sleep(4)
                    delete_telegram_message(cid, mid)
                threading.Thread(target=_delayed_del_service, args=(chat_id, message_id), daemon=True).start()
            from django.core.cache import cache as _wcache
            from core.telegram_auth import invalidate_member_cache
            for nm in new_members:
                if nm.get('is_bot'):
                    continue
                nm_id = nm.get('id')
                nm_fname = nm.get('first_name') or 'Miembro'
                nm_uname = nm.get('username') or ''
                invalidate_member_cache(nm_id)
                w_key = f"celestia_welcomed_{chat_id}_{nm_id}"
                if _wcache.get(w_key):
                    continue
                _wcache.set(w_key, True, timeout=120)
                store.record_membership_event('join')
                if not store.is_bot_account(nm_id, nm_uname, nm_fname, nm.get('is_bot', False)):
                    store.ensure_group_member_registered(nm_id, username=nm_uname, first_name=nm_fname, is_bot=False)
                    store.record_group_activity(nm_id, username=nm_uname, first_name=nm_fname, is_group_msg=False)
                    store.mark_interview_joined_group(nm_id)
                store.send_member_welcome(
                    chat_id=chat_id,
                    telegram_id=nm_id,
                    first_name=nm_fname,
                    username=nm_uname,
                    message_thread_id=message_thread_id,
                    bot_username=getattr(settings, 'TELEGRAM_BOT_USERNAME', 'CelestiaKpop_bot'),
                )
            return

        if is_group and msg.get('left_chat_member'):
            if is_official_group:
                left_u = msg.get('left_chat_member') or {}
                left_uid = left_u.get('id')
                from django.core.cache import cache as _lcache
                l_key = f"celestia_left_{chat_id}_{left_uid}" if left_uid else ''
                if not l_key or not _lcache.get(l_key):
                    if l_key:
                        _lcache.set(l_key, True, timeout=60)
                    store.record_membership_event('leave')
                if left_uid and str(left_uid) != ADMIN_TG_ID:
                    from core.telegram_auth import invalidate_member_cache
                    invalidate_member_cache(left_uid)
                    try:
                        store.close_rp_sessions_on_member_leave(left_uid)
                    except Exception:
                        pass
                    UserRole.objects.filter(telegram_id=left_uid, is_banned=False).delete()
                    UserProfile.objects.filter(telegram_user_id=left_uid).delete()
                    IdolProfile.objects.filter(telegram_user_id=left_uid).delete()
                    KingdomSetting.objects.filter(key=f"activity:{left_uid}").delete()
                if mod_cfg.get('delete_service_msgs') and message_id:
                    delete_telegram_message(chat_id, message_id)
            return

        # En el Grupo Oficial de Celestia: cualquier miembro humano que no esté registrado se registra
        # automáticamente como Cliente ('cliente'), excluyendo los bots.
        if user_id and not store.is_bot_account(user_id, username or '', first_name, user.get('is_bot', False)):
            if is_official_group:
                full_user_name = f"{(first_name or '').strip()} {(user.get('last_name') or '').strip()}".strip()
                store.ensure_group_member_registered(
                    user_id,
                    username=username or '',
                    first_name=first_name,
                    last_name=user.get('last_name') or '',
                    is_bot=False,
                )
                if not is_edited_msg:
                    store.record_group_activity(user_id, username=username or '', first_name=full_user_name or first_name, is_group_msg=True)
                # Si responde al mensaje de otro miembro humano en el grupo oficial, asegurar también su registro como Cliente
                rep_obj = msg.get('reply_to_message')
                if rep_obj and rep_obj.get('from'):
                    rf_u = rep_obj['from']
                    rf_id = rf_u.get('id')
                    rf_uname = rf_u.get('username') or ''
                    rf_fname = rf_u.get('first_name') or ''
                    rf_lname = rf_u.get('last_name') or ''
                    if rf_id and not store.is_bot_account(rf_id, rf_uname, rf_fname, rf_u.get('is_bot', False)):
                        store.ensure_group_member_registered(rf_id, username=rf_uname, first_name=rf_fname, last_name=rf_lname, is_bot=False)
                try:
                    store.sync_unregistered_group_members(force=False)
                    store.auto_check_and_celebrate_birthdays(chat_id)
                    store.auto_check_and_announce_daily_couple(chat_id)
                    store.auto_check_and_publish_dispatch(chat_id)
                    store.trigger_hiatus_expiry_check_bg()
                    store.trigger_rp_long_session_check_bg()
                    store.trigger_weekly_staff_digest_bg()
                except Exception:
                    pass
            else:
                has_existing_role = (
                    (str(user_id) == ADMIN_TG_ID)
                    or UserRole.objects.filter(telegram_id=user_id).exists()
                    or IdolProfile.objects.filter(telegram_user_id=user_id).exists()
                )
                if has_existing_role:
                    user_prof, _ = UserProfile.objects.get_or_create(telegram_user_id=user_id)
                    if user_prof.username != handle_real:
                        user_prof.username = handle_real
                        user_prof.save(update_fields=['username'])
                    if handle_real.startswith('@'):
                        UserProfile.objects.filter(username__iexact=handle_real).exclude(telegram_user_id=user_id).update(username='')
                        IdolProfile.objects.filter(owner_username__iexact=handle_real).exclude(telegram_user_id=user_id).update(owner_username='')
                    IdolProfile.objects.filter(telegram_user_id=user_id).update(owner_username=handle_real)

        raw_text = (msg.get('text') or msg.get('caption') or '').strip()
        text = raw_text.lower()

        # 3a-bis. Auto-detección de Temas (#Ig, #Of, #Hot, #Antojo) y contador de posts — solo en el Grupo Oficial
        if is_official_group and message_thread_id:
            try:
                _topic_name_seen = ''
                _ftc = msg.get('forum_topic_created') or {}
                _fte = msg.get('forum_topic_edited') or {}
                if isinstance(_ftc, dict) and _ftc.get('name'):
                    _topic_name_seen = str(_ftc['name'])
                elif isinstance(_fte, dict) and _fte.get('name'):
                    _topic_name_seen = str(_fte['name'])
                else:
                    _rep_t = msg.get('reply_to_message') or {}
                    _r_ftc = _rep_t.get('forum_topic_created') or {}
                    _r_fte = _rep_t.get('forum_topic_edited') or {}
                    if isinstance(_r_ftc, dict) and _r_ftc.get('name'):
                        _topic_name_seen = str(_r_ftc['name'])
                    elif isinstance(_r_fte, dict) and _r_fte.get('name'):
                        _topic_name_seen = str(_r_fte['name'])
                if _topic_name_seen:
                    store.remember_forum_topic_tag(chat_id, message_thread_id, topic_name=_topic_name_seen)
            except Exception:
                pass

        # Cuenta posts por hashtag (#Ig/#Instagram/#Insta, #Of/#OnlyFans, #Hot/#CuartoRojo, #Antojo/#Antojito),
        # media sin caption dentro de un Tema reconocido, foto seguida de #Ig en reply/5 min, o texto/enlace largo.
        if is_official_group and user_id and not user.get('is_bot'):
            has_media_attachment = bool(
                msg.get('photo') or msg.get('video') or msg.get('animation') or msg.get('document') or msg.get('video_note')
            )
            rep_msg_obj = msg.get('reply_to_message') or {}
            rep_has_media = bool(
                isinstance(rep_msg_obj, dict) and (
                    rep_msg_obj.get('photo') or rep_msg_obj.get('video') or rep_msg_obj.get('animation')
                    or rep_msg_obj.get('document') or rep_msg_obj.get('video_note')
                )
            )
            rep_from_obj = rep_msg_obj.get('from') if isinstance(rep_msg_obj, dict) else {}
            rep_is_own_media = bool(rep_has_media and int((rep_from_obj or {}).get('id') or 0) == int(user_id))

            detected_tags = store.extract_post_hashtags(raw_text) if raw_text else []
            has_colab_tag = store.extract_colab_hashtag_flag(raw_text) if raw_text else False
            is_rule_or_announcement = bool(
                raw_text and (
                    (not has_media_attachment and len(detected_tags) >= 3)
                    or ('COMUNICADO OFICIAL' in raw_text.upper())
                )
            )

            topic_post_tag = ''
            if message_thread_id:
                try:
                    topic_post_tag = store.get_forum_topic_tag(chat_id, message_thread_id)
                except Exception:
                    topic_post_tag = ''

            from django.core.cache import cache as _pm_cache
            _last_media_key = f"celestia_last_media_{chat_id}_{user_id}"
            recent_media_info = None
            try:
                recent_media_info = _pm_cache.get(_last_media_key)
            except Exception:
                recent_media_info = None

            fallback_tags = []
            if not detected_tags and has_media_attachment and topic_post_tag:
                fallback_tags = [topic_post_tag]

            # Recordar media reciente sin hashtag para asociarla si envía "#Ig" en un segundo mensaje (5 min)
            if has_media_attachment and not detected_tags and not fallback_tags:
                try:
                    _pm_cache.set(
                        _last_media_key,
                        {
                            'msg_id': message_id,
                            'media_group_id': str(msg.get('media_group_id') or '').strip(),
                        },
                        timeout=300,
                    )
                except Exception:
                    pass

            if (detected_tags or fallback_tags or has_colab_tag) and not is_rule_or_announcement:
                effective_has_media = bool(has_media_attachment or rep_is_own_media or recent_media_info)
                eff_mg_id = str(msg.get('media_group_id') or '').strip()
                eff_msg_id = message_id
                used_recent_media = False
                if not has_media_attachment:
                    if rep_is_own_media:
                        eff_mg_id = str(rep_msg_obj.get('media_group_id') or '').strip() or eff_mg_id
                        eff_msg_id = rep_msg_obj.get('message_id') or eff_msg_id
                    elif isinstance(recent_media_info, dict):
                        eff_mg_id = str(recent_media_info.get('media_group_id') or '').strip() or eff_mg_id
                        eff_msg_id = recent_media_info.get('msg_id') or eff_msg_id
                        used_recent_media = True

                colab_handled = False
                if has_colab_tag:
                    try:
                        colab_partners = store.resolve_colab_partners_from_message(msg, user_id)
                        if colab_partners:
                            from core import stars_store
                            colab_handled, _sa, _sb = stars_store.award_colab_post_stars(
                                user_id,
                                partners=colab_partners,
                                raw_text=raw_text,
                                has_media=effective_has_media,
                                media_group_id=eff_mg_id,
                                msg_id=eff_msg_id,
                                author_label=handle_real,
                                colab_tags=(detected_tags or fallback_tags),
                            )
                    except Exception as _ce:
                        print(f"⚠️ Error procesando #Colab: {_ce}")

                stripped_post_txt = re.sub(r'#[A-Za-z0-9_áéíóúñÁÉÍÓÚÑ]+', '', raw_text or '').strip()
                has_post_link = bool(raw_text and re.search(r'(https?://|t\.me/|www\.)', raw_text, re.IGNORECASE))
                is_substantive_text = bool(len(stripped_post_txt) >= 12 or has_post_link)

                valid_tags_for_msg = [
                    t for t in detected_tags
                    if effective_has_media or t == 'antojo' or is_substantive_text
                ]
                if not valid_tags_for_msg and fallback_tags and has_media_attachment:
                    valid_tags_for_msg = list(fallback_tags)

                if valid_tags_for_msg:
                    filtered_text = ' '.join(f'#{t}' for t in valid_tags_for_msg)
                    try:
                        _counted_tags = store.record_hashtag_posts(
                            user_id,
                            filtered_text,
                            media_group_id=eff_mg_id,
                            msg_id=eff_msg_id,
                            username=username or '',
                            first_name=first_name,
                            fallback_tags=fallback_tags,
                        )
                        if _counted_tags:
                            if used_recent_media:
                                try:
                                    _pm_cache.delete(_last_media_key)
                                except Exception:
                                    pass
                            try:
                                store.record_group_activity(user_id, username=username or '', first_name=first_name, is_group_msg=False)
                            except Exception:
                                pass
                            if not colab_handled:
                                from core import stars_store
                                stars_store.award_hashtag_post_stars(
                                    user_id,
                                    raw_text=raw_text,
                                    counted_tags=_counted_tags,
                                    has_media=effective_has_media,
                                    media_group_id=eff_mg_id,
                                    msg_id=eff_msg_id,
                                )
                    except Exception as _he:
                        print(f"⚠️ Error contando hashtags: {_he}")

        # 3a-ter. Detección automática de música (@DeezerMusicBot, @VoiceShazamBot y audio) — solo en Grupo Oficial
        if is_official_group:
            try:
                music_ev = store.extract_music_event_from_message(msg)
                if music_ev:
                    store.record_music_play(
                        music_ev['tg_id'],
                        music_ev['artist'],
                        music_ev['title'],
                        source=music_ev.get('source', 'deezer'),
                        msg_id=message_id,
                        username=music_ev.get('username', ''),
                        first_name=music_ev.get('first_name', ''),
                    )
            except Exception as _me:
                print(f"⚠️ Error registrando música: {_me}")

        # 3b. Filtros automáticos en grupo oficial para no-staff (Modo Nocturno y Anti-enlaces)
        if is_official_group and user_id and not user.get('is_bot') and not _is_staff_id(user_id):
            if store.is_night_mode_active(mod_cfg) and message_id:
                delete_telegram_message(chat_id, message_id)
                return
            if mod_cfg.get('anti_links'):
                has_hidden_link = False
                for ent in (msg.get('entities') or []) + (msg.get('caption_entities') or []):
                    if isinstance(ent, dict) and ent.get('type') in ('url', 'text_link'):
                        has_hidden_link = True
                        break
                if has_hidden_link or re.search(r'(https?://|t\.me/|www\.)', text):
                    if message_id:
                        delete_telegram_message(chat_id, message_id)
                    warn_res = send_telegram_msg_result(
                        chat_id=chat_id,
                        text=f"⚠️ {py_html.escape(first_name)}, los enlaces externos están desactivados en <b>Celestia</b>.",
                        message_thread_id=message_thread_id,
                    )
                    warn_mid = (warn_res.get('result') or {}).get('message_id') if isinstance(warn_res, dict) and warn_res.get('ok') else None
                    if warn_mid:
                        def _del_link_warn(cid, mid):
                            import time as _t
                            _t.sleep(10)
                            delete_telegram_message(cid, mid)
                        threading.Thread(target=_del_link_warn, args=(chat_id, warn_mid), daemon=True).start()
                    return

        # En mensajes editados no se re-ejecutan comandos ni dinámicas (ya pasaron hashtags y filtros arriba)
        if is_edited_msg:
            return
        if is_official_group:
            store.trigger_rp_auto_cleanup_bg()

        if not raw_text:
            return

        # ==============================================================
        # COMANDO: /staff (/panelstaff, /admin, /mod) — Centro Unificado Staff
        # ==============================================================
        cmd_tok_act = text.split()[0].split('@')[0] if text.split() else ''
        if cmd_tok_act in ('/staff', '/panelstaff', '/admin', '/mod'):
            if not _is_staff_id(user_id):
                if not is_group:
                    send_telegram_msg(chat_id=chat_id, text="🛡️ Este centro de control es exclusivo para el Staff de Celestia.")
                return
            sh_txt, sh_kb = _build_staff_hub(user_id)
            dm_res_sh = send_telegram_msg_result(chat_id=user_id, text=sh_txt, inline_keyboard=sh_kb)
            dm_ok_sh = bool(isinstance(dm_res_sh, dict) and dm_res_sh.get('ok'))
            if is_group:
                if dm_ok_sh and message_id:
                    try:
                        delete_telegram_message(chat_id, message_id)
                    except Exception:
                        pass
                elif not dm_ok_sh:
                    _send_ephemeral_if_group(
                        chat_id,
                        "📩 Para abrir el Centro de Staff en privado, inicia primero una conversación con el bot.",
                        in_group_flag=True,
                        delay_sec=35,
                        owner_uid=user_id,
                        button_text="📩 Abrir Bot en Privado",
                        button_url=_bot_url("staff"),
                        thread_id=message_thread_id,
                    )
            return

        if cmd_tok_act in ('/synccomandos', '/synccommands'):
            if not _is_staff_id(user_id):
                return
            sync_r = sync_bot_commands()
            _send_ephemeral_if_group(
                chat_id,
                (
                    f"🔄 <b>Comandos sincronizados en Telegram</b>\n"
                    f"• General/Grupo: <b>{sync_r.get('commands_count', 10)}</b> comandos\n"
                    f"• Privado: <b>{sync_r.get('private_commands_count', 11)}</b> comandos\n"
                    f"• Staff: <b>{sync_r.get('staff_synced', 0)}/{sync_r.get('staff_total', 0)}</b> chats actualizados"
                ),
                in_group_flag=is_group,
                delay_sec=35,
                owner_uid=user_id,
                thread_id=message_thread_id,
            )
            return

        # ==============================================================
        # COMANDO: /actividad — Monitor mensual, silenciosos (0 msgs) e individual
        # ==============================================================
        if cmd_tok_act in ('/actividad', '/silenciosos', '/inactivos', '/monitoreo', '/sinactividad'):
            if not _is_staff_id(user_id):
                if not is_group:
                    send_telegram_msg(chat_id=chat_id, text="🛡️ Este comando es exclusivo para el Staff de Celestia.")
                return

            ind_uid_act = 0
            rep_act = msg.get('reply_to_message')
            if isinstance(rep_act, dict) and isinstance(rep_act.get('from'), dict):
                rf_a = rep_act['from']
                if rf_a.get('id') and not rf_a.get('is_bot'):
                    ind_uid_act = int(rf_a['id'])

            if not ind_uid_act:
                for ent_a in (msg.get('entities') or []) + (msg.get('caption_entities') or []):
                    if isinstance(ent_a, dict) and ent_a.get('type') == 'text_mention' and isinstance(ent_a.get('user'), dict):
                        eu_a = ent_a['user']
                        if eu_a.get('id') and not eu_a.get('is_bot'):
                            ind_uid_act = int(eu_a['id'])
                            break

            parts_act = raw_text.split(None, 1)
            arg_act = parts_act[1].strip() if len(parts_act) > 1 else ''
            arg_low = arg_act.lower()

            filter_map_act = {
                '': 'silent',
                'mes': 'silent',
                '0': 'silent',
                'silenciosos': 'silent',
                'inactivos': 'silent',
                'idols': 'silent_idols',
                'idol': 'silent_idols',
                'clientes': 'silent_clients',
                'cliente': 'silent_clients',
                'todos': 'all',
                'all': 'all',
            }

            if not ind_uid_act and arg_act and (arg_low not in filter_map_act):
                card_act = store.find_member_identity_by_query(arg_act)
                if card_act and card_act.get('tg_id'):
                    ind_uid_act = int(card_act['tg_id'])
                else:
                    send_telegram_msg(
                        chat_id=chat_id,
                        text=f"🔎 No encontré ningún miembro registrado con «<code>{py_html.escape(arg_act)}</code>».\nUsa <code>/actividad</code> sin argumentos para ver la lista de silenciosos del mes.",
                        message_thread_id=message_thread_id,
                    )
                    return

            if ind_uid_act:
                rep_txt, rep_kb = store.build_staff_individual_activity_payload(
                    ind_uid_act, app_url=_app_url(), staff_uid=user_id
                )
            else:
                f_mode_act = filter_map_act.get(arg_low, 'silent')
                rep_txt, rep_kb = store.build_staff_activity_report_payload(
                    filter_mode=f_mode_act, page=1, app_url=_app_url(), staff_uid=user_id
                )

            dm_res_act = send_telegram_msg_result(chat_id=user_id, text=rep_txt, inline_keyboard=rep_kb)
            dm_ok_act = bool(isinstance(dm_res_act, dict) and dm_res_act.get('ok'))
            if is_group:
                if dm_ok_act and message_id:
                    try:
                        delete_telegram_message(chat_id, message_id)
                    except Exception:
                        pass
                elif not dm_ok_act:
                    send_telegram_msg(
                        chat_id=chat_id,
                        text="📩 Para enviarte este reporte en privado, inicia primero una conversación con el bot.",
                        button_text="📩 Abrir Bot en Privado",
                        button_url=_bot_url(),
                        message_thread_id=message_thread_id,
                    )
            return

        # ==============================================================
        # COMANDO: /avisoposts — Lista rápida de aviso (posts semanales)
        # ==============================================================
        if cmd_tok_act in ('/avisoposts', '/faltanposts', '/listaposts', '/sinposts'):
            if not _is_staff_id(user_id):
                if not is_group:
                    send_telegram_msg(chat_id=chat_id, text="🛡️ Este comando es exclusivo para el Staff de Celestia.")
                return

            parts_pw = raw_text.split(None, 1)
            arg_pw = parts_pw[1].strip().lower() if len(parts_pw) > 1 else ''
            if arg_pw in ('texto', 'lista', 'copiar', 'copy', 'txt'):
                pw_data = store.build_weekly_posts_warning_list(skip_staff=False, cooldown_hours=24)
                copy_msg = pw_data.get('mention_text_urgent') or ''
                if not pw_data.get('urgent') and pw_data.get('all_missing'):
                    copy_msg = pw_data.get('mention_text_all') or copy_msg
                pw_txt = f"📋 <b>Texto listo para copiar y pegar:</b>\n\n<pre>{py_html.escape(copy_msg[:3500])}</pre>"
                pw_kb = [[{'text': '📊 Ver lista interactiva', 'callback_data': 'post_warn_rpt:urgent:1'}]]
            else:
                mode_map_pw = {
                    '': 'urgent',
                    'sinmeta': 'urgent',
                    'urgente': 'urgent',
                    'todos': 'all_missing',
                    'todas': 'all_missing',
                    'all': 'all_missing',
                    'roles': 'roles_ok',
                    'cubiertas': 'roles_ok',
                    'hiatus': 'hiatus',
                }
                f_mode_pw = mode_map_pw.get(arg_pw, 'urgent')
                pw_txt, pw_kb = store.build_weekly_posts_warning_report_payload(
                    filter_mode=f_mode_pw, page=1, app_url=_app_url(), staff_uid=user_id
                )

            dm_res_pw = send_telegram_msg_result(chat_id=user_id, text=pw_txt, inline_keyboard=pw_kb)
            dm_ok_pw = bool(isinstance(dm_res_pw, dict) and dm_res_pw.get('ok'))
            if is_group:
                if dm_ok_pw and message_id:
                    try:
                        delete_telegram_message(chat_id, message_id)
                    except Exception:
                        pass
                elif not dm_ok_pw:
                    send_telegram_msg(
                        chat_id=chat_id,
                        text="📩 Para enviarte la lista rápida de aviso en privado, inicia primero una conversación con el bot.",
                        button_text="📩 Abrir Bot en Privado",
                        button_url=_bot_url(),
                        message_thread_id=message_thread_id,
                    )
            return

        # ==============================================================
        # COMANDO: /resumensemanal [todos] — Resumen semanal de actividad e Idols sin posts al DM del Staff
        # ==============================================================
        if cmd_tok_act in ('/resumensemanal', '/resumenactividad', '/resumenstaff', '/resumenposts', '/cierre_semanal'):
            if not _is_staff_id(user_id):
                if not is_group:
                    send_telegram_msg(chat_id=chat_id, text="🛡️ Este comando es exclusivo para Admins y Staff de Celestia.")
                return

            parts_rs = raw_text.split(None, 1)
            arg_rs = parts_rs[1].strip().lower() if len(parts_rs) > 1 else ''
            if arg_rs in ('todos', 'all', 'enviar', 'staff', 'broadcast', 'difundir'):
                d_res_rs = store.run_scheduled_weekly_monitoring(force_digest=True, app_url=_app_url())
                sent_rs = int((d_res_rs or {}).get('digest_sent', 0) or 0)
                fail_rs = int((d_res_rs or {}).get('digest_failed', 0) or 0)
                tot_rs = int((d_res_rs or {}).get('staff_total', sent_rs + fail_rs) or 0)
                wk_rs = py_html.escape(str((d_res_rs or {}).get('week_key') or ''))
                conf_txt = (
                    f"📤 <b>Resumen semanal ({wk_rs}) enviado al DM del Staff</b>\n"
                    f"• ✅ Entregado: <b>{sent_rs}/{tot_rs}</b> cuenta(s) Admin/Staff"
                )
                if fail_rs > 0:
                    conf_txt += f"\n• ⚠️ Sin entregar: <b>{fail_rs}</b> (deben iniciar <code>/start</code> en privado con el bot)"
                dm_res_rs = send_telegram_msg_result(chat_id=user_id, text=conf_txt)
                dm_ok_rs = bool(isinstance(dm_res_rs, dict) and dm_res_rs.get('ok'))
                if is_group:
                    if dm_ok_rs and message_id:
                        try:
                            delete_telegram_message(chat_id, message_id)
                        except Exception:
                            pass
                    elif not dm_ok_rs:
                        send_telegram_msg(
                            chat_id=chat_id,
                            text=f"📤 Resumen semanal enviado a {sent_rs}/{tot_rs} Staff por DM. Inicia el bot en privado para recibirlo tú también.",
                            button_text="📩 Abrir Bot en Privado",
                            button_url=_bot_url(),
                            message_thread_id=message_thread_id,
                        )
                return

            dig_txt_rs, dig_kb_rs = store.build_weekly_digest_payload(app_url=_app_url(), staff_uid=user_id)
            kb_rs = list(dig_kb_rs or [])
            kb_rs.append([{'text': '📤 Enviar este resumen a todo el Staff', 'callback_data': 'staff_hub:digest_send'}])
            dm_res_rs = send_telegram_msg_result(chat_id=user_id, text=dig_txt_rs, inline_keyboard=kb_rs)
            dm_ok_rs = bool(isinstance(dm_res_rs, dict) and dm_res_rs.get('ok'))
            if is_group:
                if dm_ok_rs and message_id:
                    try:
                        delete_telegram_message(chat_id, message_id)
                    except Exception:
                        pass
                elif not dm_ok_rs:
                    send_telegram_msg(
                        chat_id=chat_id,
                        text="📩 Para enviarte el resumen semanal de actividad por DM, inicia primero una conversación con el bot.",
                        button_text="📩 Abrir Bot en Privado",
                        button_url=_bot_url(),
                        message_thread_id=message_thread_id,
                    )
            return

        # ==============================================================
        # COMANDO: /contarpost (/sumarpost, /addpost) — Acreditar post retroactivo (Staff)
        # ==============================================================
        if cmd_tok_act in ('/contarpost', '/sumarpost', '/addpost'):
            if not _is_staff_id(user_id):
                if not is_group:
                    send_telegram_msg(chat_id=chat_id, text="🛡️ Este comando es exclusivo para el Staff de Celestia.")
                return

            cp_uid = 0
            cp_label = ''
            rep_cp = msg.get('reply_to_message')
            rep_cp_is_topic_root = bool(
                isinstance(rep_cp, dict) and (
                    rep_cp.get('forum_topic_created')
                    or rep_cp.get('forum_topic_edited')
                    or (message_thread_id and int(rep_cp.get('message_id') or 0) == int(message_thread_id))
                )
            )
            if isinstance(rep_cp, dict) and not rep_cp_is_topic_root and isinstance(rep_cp.get('from'), dict):
                rf_cp = rep_cp['from']
                if rf_cp.get('id') and not rf_cp.get('is_bot'):
                    cp_uid = int(rf_cp['id'])
                    cp_un = (rf_cp.get('username') or '').strip()
                    cp_fn = (rf_cp.get('first_name') or '').strip()
                    cp_label = f"@{cp_un}" if cp_un else (cp_fn or f"Miembro_{str(cp_uid)[-4:]}")

            if not cp_uid:
                for ent_cp in (msg.get('entities') or []) + (msg.get('caption_entities') or []):
                    if isinstance(ent_cp, dict) and ent_cp.get('type') == 'text_mention' and isinstance(ent_cp.get('user'), dict):
                        eu_cp = ent_cp['user']
                        if eu_cp.get('id') and not eu_cp.get('is_bot'):
                            cp_uid = int(eu_cp['id'])
                            eu_un = (eu_cp.get('username') or '').strip()
                            eu_fn = (eu_cp.get('first_name') or '').strip()
                            cp_label = f"@{eu_un}" if eu_un else (eu_fn or f"Miembro_{str(cp_uid)[-4:]}")
                            break

            parts_cp = raw_text.split()[1:]
            cp_delta = 1
            cp_tag = 'ig'
            cp_query_parts = []
            for tk in parts_cp:
                tk_l = tk.lower()
                if tk_l.lstrip('#') in ('ig', 'of', 'hot', 'antojo', 'antojos'):
                    cp_tag = 'antojo' if tk_l.lstrip('#') == 'antojos' else tk_l.lstrip('#')
                elif tk_l.startswith(('+', '-')) and tk_l[1:].isdigit():
                    cp_delta = max(-10, min(10, int(tk_l)))
                elif tk_l.isdigit() and int(tk_l) <= 10 and cp_uid:
                    cp_delta = max(1, min(10, int(tk_l)))
                else:
                    cp_query_parts.append(tk)

            if not cp_uid and cp_query_parts:
                # Intentar primero como query de usuario, dejando un posible número final como cantidad
                if len(cp_query_parts) >= 2 and cp_query_parts[-1].isdigit() and int(cp_query_parts[-1]) <= 10:
                    cp_delta = max(1, min(10, int(cp_query_parts.pop())))
                cp_q = ' '.join(cp_query_parts).strip()
                card_cp = store.find_member_identity_by_query(cp_q)
                if card_cp and card_cp.get('tg_id'):
                    cp_uid = int(card_cp['tg_id'])
                    cp_label = card_cp.get('handle') or card_cp.get('first_name') or f"Miembro_{str(cp_uid)[-4:]}"

            if not cp_uid:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=(
                        "📸 <b>Sumar Post Manual — Uso (Staff)</b>\n"
                        "• Responde a una publicación con <code>/contarpost</code> (o <code>/contarpost #of</code>)\n"
                        "• O escribe <code>/contarpost @usuario 1 #ig</code>"
                    ),
                    message_thread_id=message_thread_id,
                )
                return

            if cp_delta == 0:
                cp_delta = 1
            store.staff_adjust_hashtag_posts(
                cp_uid,
                tag=cp_tag,
                delta=cp_delta,
                actor_tg_id=user_id,
                actor_label=handle_real,
                note='Comando /contarpost en Telegram',
            )
            q_cp = store.get_idol_retention_status(cp_uid)
            sign_cp = f"+{cp_delta}" if cp_delta > 0 else str(cp_delta)
            send_telegram_msg(
                chat_id=chat_id,
                text=(
                    f"✅ <b>Post actualizado ({sign_cp} #{cp_tag.capitalize()})</b>\n"
                    f"👤 <b>Miembro:</b> {py_html.escape(cp_label)}\n"
                    f"📊 <b>Meta Idol:</b> <code>{py_html.escape(q_cp['progress_text'])}</code> ({py_html.escape(q_cp['status_badge'])})"
                ),
                message_thread_id=message_thread_id,
            )
            return

        # ==============================================================
        # COMANDO: /aviso — Panel rápido de llamados (falta nombre, foto, planilla)
        # ==============================================================
        cmd_tok_av = text.split()[0].split('@')[0] if text.split() else ''
        if cmd_tok_av in ('/aviso', '/avisos', '/avisar', '/llamado', '/pendiente', '!aviso'):
            if not _is_staff_id(user_id):
                if not is_group:
                    send_telegram_msg(
                        chat_id=chat_id,
                        text="🛡️ Este comando es exclusivo para el Staff de Celestia.",
                    )
                return

            t_uid_av = 0
            t_lbl_av = ''
            reply_mid_av = 0

            rep_av = msg.get('reply_to_message')
            if isinstance(rep_av, dict) and isinstance(rep_av.get('from'), dict):
                rf_u = rep_av['from']
                if rf_u.get('id') and not rf_u.get('is_bot'):
                    t_uid_av = int(rf_u['id'])
                    rf_un = (rf_u.get('username') or '').strip()
                    rf_fn = (rf_u.get('first_name') or '').strip()
                    t_lbl_av = f"@{rf_un}" if rf_un else (rf_fn or f"Miembro_{str(t_uid_av)[-4:]}")
                    reply_mid_av = int(rep_av.get('message_id') or 0)

            if not t_uid_av:
                for ent_av in (msg.get('entities') or []) + (msg.get('caption_entities') or []):
                    if isinstance(ent_av, dict) and ent_av.get('type') == 'text_mention' and isinstance(ent_av.get('user'), dict):
                        eu = ent_av['user']
                        if eu.get('id') and not eu.get('is_bot'):
                            t_uid_av = int(eu['id'])
                            eu_un = (eu.get('username') or '').strip()
                            eu_fn = (eu.get('first_name') or '').strip()
                            t_lbl_av = f"@{eu_un}" if eu_un else (eu_fn or f"Miembro_{str(t_uid_av)[-4:]}")
                            break

            if not t_uid_av:
                parts_av = raw_text.split(None, 1)
                arg_av = parts_av[1].strip() if len(parts_av) > 1 else ''
                if arg_av:
                    card_av = store.find_member_identity_by_query(arg_av)
                    if card_av and card_av.get('tg_id'):
                        t_uid_av = int(card_av['tg_id'])
                        h_av = (card_av.get('handle') or '').strip()
                        fn_av = (card_av.get('first_name') or '').strip()
                        t_lbl_av = h_av if h_av.startswith('@') else (fn_av or h_av or f"Miembro_{str(t_uid_av)[-4:]}")

            if not t_uid_av:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=(
                        "🛡️ <b>Panel Rápido de Avisos — Uso</b>\n"
                        "Responde al mensaje de la persona con <code>/aviso</code>, o escribe:\n"
                        "• <code>/aviso @usuario</code>\n"
                        "• <code>/aviso NombreIdol</code> o <code>/aviso ID</code>"
                    ),
                    message_thread_id=message_thread_id,
                )
                return

            if is_group:
                grp_target_id = int(chat_id)
            else:
                grp_target_id = int(official_gid_str) if (official_gid_str and official_gid_str.lstrip('-').isdigit()) else 0

            pid_av = store.save_staff_notice_panel_ctx({
                'target_uid': t_uid_av,
                'target_label': t_lbl_av,
                'group_chat_id': 0,
                'thread_id': 0,
                'reply_to_msg_id': 0,
                'also_group': False,
                'staff_uid': user_id,
            })
            p_ctx_av = store.get_staff_notice_panel_ctx(pid_av)
            p_txt_av, p_kb_av = _build_staff_notice_panel_ui(p_ctx_av)
            dm_panel_res = send_telegram_msg_result(
                chat_id=user_id,
                text=p_txt_av,
                inline_keyboard=p_kb_av,
            )
            dm_panel_ok = bool(isinstance(dm_panel_res, dict) and dm_panel_res.get('ok'))
            if is_group:
                if dm_panel_ok:
                    if message_id:
                        try:
                            delete_telegram_message(chat_id, message_id)
                        except Exception:
                            pass
                else:
                    send_telegram_msg(
                        chat_id=chat_id,
                        text="📩 Para abrir el panel de avisos en privado, inicia primero una conversación con el bot.",
                        button_text="📩 Abrir Bot en Privado",
                        button_url=_bot_url(),
                        message_thread_id=message_thread_id,
                    )
            elif not dm_panel_ok:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=p_txt_av,
                    inline_keyboard=p_kb_av,
                )
            return

        # ==============================================================
        # COMANDOS DE MODERACIÓN STAFF (Respondiendo a un mensaje)
        # ==============================================================
        if text.startswith(('/sincronizar', '/censar', '/registrar_todos', '/censo')):
            if not _is_staff_id(user_id):
                return
            res_s = store.sync_unregistered_group_members(force=True)
            total_censo = res_s.get('total_censo', UserRole.objects.exclude(is_banned=True).count())
            tg_tot = res_s.get('tg_group_total', 0)
            send_telegram_msg(
                chat_id=chat_id,
                text=(
                    f"📋 <b>CENSO Y AUTO-REGISTRO OFICIAL — CELESTIA</b> ✨\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"✅ <b>Miembros registrados en el censo:</b> {total_censo}"
                    + (f" (de {tg_tot} cuentas en el grupo, excluyendo bots)\n" if tg_tot else "\n")
                    + f"🆕 <b>Detectados en este escaneo:</b> +{res_s.get('registered_count', 0)}\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"👇 <b>¿Aún no apareces en la lista?</b>\n"
                    f"Toca el botón de abajo <b>una sola vez</b> (o escribe cualquier mensaje en el chat) para quedar registrado/a automáticamente como <b>Cliente</b> sin llenar formularios:"
                ),
                inline_keyboard=[[
                    {'text': '✨ Registrarme en 1 Toque (Automático)', 'callback_data': 'auto_reg_click'}
                ]],
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/miembros', '/listamiembros')):
            if not _is_staff_id(user_id):
                return
            raw_arg = text.split(None, 1)[1].strip().lower() if ' ' in text else ''
            tokens = [t.strip() for t in raw_arg.split() if t.strip()]
            do_sync = any(t in ('sync', 'actualizar', 'refrescar') for t in tokens)
            filt = 'all'
            for t in tokens:
                if t in ('idols', 'idol'):
                    filt = 'idol'
                elif t in ('clientes', 'cliente'):
                    filt = 'cliente'
                elif t in ('staff', 'admin', 'mods'):
                    filt = 'staff'
                elif t in ('sin@', 'sin_arroba', 'sinarroba', 'nohandle'):
                    filt = 'nohandle'

            if do_sync:
                store.sync_unregistered_group_members(force=True)

            from collections import defaultdict as _dd_m
            idols_map_m = _dd_m(list)
            for _id_obj in IdolProfile.objects.all().order_by('stage_name'):
                idols_map_m[_id_obj.telegram_user_id].append({
                    'id': _id_obj.id,
                    'stage_name': _id_obj.stage_name,
                    'group': _id_obj.group or '',
                })

            all_m = store.get_all_member_activities(idols_by_tg=idols_map_m)
            tg_tot_m = store.get_cached_group_member_count(force=do_sync)
            diff_m = max(0, tg_tot_m - len(all_m)) if tg_tot_m else 0

            if filt == 'idol':
                filtered_m = [m for m in all_m if m.get('role_group') == 'idol']
                filt_title = "SOLO IDOLS"
            elif filt == 'cliente':
                filtered_m = [m for m in all_m if m.get('role_group') == 'cliente']
                filt_title = "SOLO CLIENTES"
            elif filt == 'staff':
                filtered_m = [m for m in all_m if m.get('role_group') == 'staff']
                filt_title = "SOLO STAFF"
            elif filt == 'nohandle':
                filtered_m = [m for m in all_m if not m.get('tg_handle')]
                filt_title = "SIN @USERNAME"
            else:
                filtered_m = list(all_m)
                filt_title = "TODOS LOS REGISTRADOS"

            filtered_m.sort(key=lambda m: ((m.get('display_name') or '').lower(), int(m.get('tg_id') or 0)))

            lines_m = []
            for idx_m, m in enumerate(filtered_m, 1):
                d_name = py_html.escape(m.get('display_name') or f"Miembro_{m['tg_id']}")
                uid_m = m['tg_id']
                handle_m = m.get('tg_handle') or ''
                handle_str = f"@{py_html.escape(handle_m)}" if handle_m else "<i>sin @</i>"
                r_grp = m.get('role_group', 'cliente')
                if r_grp == 'staff':
                    role_tag = f"🛡️ {py_html.escape(m.get('role_label') or 'Staff')}"
                elif r_grp == 'idol':
                    inames = py_html.escape(m.get('idol_names') or '')
                    role_tag = f"🎤 Idol ({inames})" if inames else "🎤 Idol"
                else:
                    role_tag = "👤 Cliente"
                lines_m.append(
                    f"{idx_m}. <a href=\"tg://user?id={uid_m}\"><b>{d_name}</b></a> — {handle_str} · {role_tag}"
                )

            per_page = 40
            total_pages = max(1, (len(lines_m) + per_page - 1) // per_page)
            dm_m_ok = False
            if not lines_m:
                dm_m_res = send_telegram_msg_result(
                    chat_id=user_id,
                    text=f"📋 <b>LISTA DE MIEMBROS ({filt_title})</b>\n\nNo hay miembros que coincidan con este filtro.",
                )
                dm_m_ok = bool(isinstance(dm_m_res, dict) and dm_m_res.get('ok'))
            else:
                for p_idx in range(total_pages):
                    chunk = lines_m[p_idx * per_page : (p_idx + 1) * per_page]
                    hdr = (
                        f"📋 <b>MIEMBROS REGISTRADOS — {filt_title} (A→Z)</b>"
                        + (f" · Pág. {p_idx + 1}/{total_pages}" if total_pages > 1 else "")
                        + "\n━━━━━━━━━━━━━━━━━━━━\n"
                    )
                    if p_idx == 0:
                        hdr += f"✅ <b>Registrados:</b> {len(all_m)}"
                        if tg_tot_m:
                            hdr += f" · 👥 <b>En grupo:</b> {tg_tot_m}"
                            if diff_m > 0:
                                hdr += f" (≈{diff_m} sin registrar/bots)"
                        hdr += "\n"
                        if filt != 'all':
                            hdr += f"🔎 <b>Mostrando:</b> {len(filtered_m)} ({filt_title})\n"
                        hdr += "━━━━━━━━━━━━━━━━━━━━\n"
                    footer = ""
                    if p_idx == total_pages - 1:
                        footer = (
                            "\n━━━━━━━━━━━━━━━━━━━━\n"
                            "💡 <i>Toca cualquier nombre para abrir su perfil en Telegram.</i>\n"
                            "<i>Usa</i> <code>/miembros sync</code> <i>para actualizar nombres reales, o filtra con</i> "
                            "<code>/miembros idols</code> · <code>/miembros clientes</code> · <code>/miembros sin@</code>"
                        )
                    body_chunk = (
                        "<blockquote expandable>" + "\n".join(chunk) + "</blockquote>"
                        if len(chunk) > 6 else "\n".join(chunk)
                    )
                    dm_m_res = send_telegram_msg_result(
                        chat_id=user_id,
                        text=hdr + body_chunk + footer,
                    )
                    dm_m_ok = dm_m_ok or bool(isinstance(dm_m_res, dict) and dm_m_res.get('ok'))

            if is_group:
                if dm_m_ok and message_id:
                    try:
                        delete_telegram_message(chat_id, message_id)
                    except Exception:
                        pass
                else:
                    _send_ephemeral_if_group(
                        chat_id,
                        "📩 Te envié la lista detallada de miembros (A→Z) a tu chat privado.",
                        in_group_flag=True,
                        delay_sec=25,
                        owner_uid=user_id,
                        thread_id=message_thread_id,
                        add_close=False,
                    )
            return

        if is_group and text.startswith(('/warn', '/mute', '/unmute', '/ban', '/expediente')):
            if not _is_staff_id(user_id):
                return
            reply_msg = msg.get('reply_to_message')
            if not reply_msg or not reply_msg.get('from'):
                send_telegram_msg(
                    chat_id=chat_id,
                    text="ℹ️ Responde al mensaje de un miembro para usar este comando de moderación.",
                    message_thread_id=message_thread_id,
                )
                return
            target = reply_msg['from']
            t_uid = target.get('id')
            t_name = f"@{target.get('username')}" if target.get('username') else target.get('first_name', str(t_uid))
            arg_str = raw_text.split(None, 1)[1].strip() if len(raw_text.split(None, 1)) > 1 else ''

            if text.startswith('/warn'):
                reason_w = arg_str or 'Incumplimiento de normas'
                dossier = store.add_warning(t_uid, reason_w, handle_real)
                try:
                    AdminAuditLog.objects.create(
                        admin_tg_id=int(user_id or 0),
                        action='WARN_MEMBER',
                        target_tg_id=int(t_uid or 0),
                        details=f"Advertencia ({len(dossier['warnings'])}/3): {reason_w}",
                    )
                except Exception:
                    pass
                wc = len(dossier['warnings'])
                extra = ''
                if wc >= 3 and mod_cfg.get('auto_mute_at_3_warns'):
                    mins = int(mod_cfg.get('auto_mute_minutes', 120))
                    restrict_chat_member(chat_id, t_uid, minutes=mins, can_send=False)
                    store.record_sanction(t_uid, f"Auto-silencio {mins}m", arg_str, handle_real)
                    extra = f"\n🔇 Se aplicó silencio automático de <b>{mins} min</b> por llegar a 3 advertencias."
                dm_warn_res = send_telegram_msg_result(
                    chat_id=t_uid,
                    text=(
                        f"⚠️ <b>Advertencia privada ({wc}/3) — Celestia</b>\n"
                        f"📝 {py_html.escape(reason_w)}{extra}"
                    ),
                )
                dm_warn_ok = bool(isinstance(dm_warn_res, dict) and dm_warn_res.get('ok'))
                if int(user_id or 0) != int(t_uid or 0):
                    send_telegram_msg_result(
                        chat_id=user_id,
                        text=(
                            f"🛡️ <b>Advertencia registrada ({wc}/3)</b>\n"
                            f"👤 {py_html.escape(t_name)} (<code>{t_uid}</code>)\n"
                            f"📝 {py_html.escape(reason_w)}{extra}\n"
                            + ("📩 Aviso enviado por privado (DM)." if dm_warn_ok else "⚠️ Guardada en historial, pero el usuario aún no inicia DM con el bot.")
                        ),
                    )
                if is_group and message_id:
                    try:
                        delete_telegram_message(chat_id, message_id)
                    except Exception:
                        pass
                return

            if text.startswith('/mute'):
                parts = arg_str.split(None, 1)
                mins = int(parts[0]) if (parts and parts[0].isdigit()) else 60
                reason = parts[1] if (len(parts) > 1 and parts[0].isdigit()) else arg_str
                mins = max(5, min(43200, mins))
                restrict_chat_member(chat_id, t_uid, minutes=mins, can_send=False)
                store.record_sanction(t_uid, f"Silencio {mins}m", reason, handle_real)
                try:
                    AdminAuditLog.objects.create(
                        admin_tg_id=int(user_id or 0),
                        action='MUTE_MEMBER',
                        target_tg_id=int(t_uid or 0),
                        details=f"Silenciado {mins}m en grupo" + (f": {reason}" if reason else ""),
                    )
                except Exception:
                    pass
                send_telegram_msg(
                    chat_id=chat_id,
                    text=f"🔇 <b>{py_html.escape(t_name)}</b> ha sido silenciado por <b>{mins} min</b>." + (f"\n📝 {py_html.escape(reason)}" if reason else ""),
                    message_thread_id=message_thread_id,
                )
                return

            if text.startswith('/unmute'):
                restrict_chat_member(chat_id, t_uid, minutes=0, can_send=True)
                store.record_sanction(t_uid, "Silencio retirado", arg_str, handle_real)
                try:
                    AdminAuditLog.objects.create(
                        admin_tg_id=int(user_id or 0),
                        action='UNMUTE_MEMBER',
                        target_tg_id=int(t_uid or 0),
                        details="Silencio retirado en el grupo",
                    )
                except Exception:
                    pass
                send_telegram_msg(
                    chat_id=chat_id,
                    text=f"🔊 Permisos de chat restaurados para <b>{py_html.escape(t_name)}</b>.",
                    message_thread_id=message_thread_id,
                )
                return

            if text.startswith('/ban'):
                ban_chat_member(chat_id, t_uid)
                UserRole.objects.update_or_create(
                    telegram_id=t_uid,
                    defaults={'is_banned': True, 'ban_reason': arg_str or 'Expulsado por Staff de Celestia'}
                )
                store.record_sanction(t_uid, "Expulsión", arg_str, handle_real)
                try:
                    AdminAuditLog.objects.create(
                        admin_tg_id=int(user_id or 0),
                        action='BAN_MEMBER',
                        target_tg_id=int(t_uid or 0),
                        details=f"Expulsado del grupo: {arg_str or 'Normas Celestia'}",
                    )
                except Exception:
                    pass
                send_telegram_msg(
                    chat_id=chat_id,
                    text=f"⛔ <b>{py_html.escape(t_name)}</b> ha sido expulsado de <b>Celestia</b>.",
                    message_thread_id=message_thread_id,
                )
                return

            if text.startswith('/expediente'):
                d = store.get_member_dossier(t_uid)
                act = store.get_member_activity(t_uid)
                send_telegram_msg(
                    chat_id=user_id,
                    text=(
                        f"📁 <b>Expediente — {py_html.escape(t_name)}</b> (<code>{t_uid}</code>)\n"
                        f"⚠️ Advertencias: <b>{len(d['warnings'])}/3</b>\n"
                        f"💬 Mensajes (sem/mes/total): <b>{act.get('msg_week', 0)} / {act.get('msg_month', 0)} / {act.get('msg_total', 0)}</b>\n"
                        f"📝 Notas internas: <b>{len(d['notes'])}</b>"
                    ),
                    button_text="🛡️ Abrir Ficha Completa",
                    button_url=f"{_app_url()}/celestia/staff/?tg_id={user_id}&tab=moderacion&inspect={t_uid}",
                )
                return

        # ==============================================================
        # COMANDO: /libre <nombre> (Consulta instantánea de disponibilidad)
        # ==============================================================
        if text.startswith('/libre'):
            parts = raw_text.split(None, 1)
            if len(parts) < 2 or not parts[1].strip():
                _send_ephemeral_if_group(
                    chat_id,
                    "ℹ️ Uso: <code>/libre Karina</code> para comprobar si esa Idol está disponible en Celestia.",
                    in_group_flag=is_group,
                    delay_sec=35,
                    owner_uid=user_id,
                    thread_id=message_thread_id,
                )
                return
            query = parts[1].strip()
            matches = list(IdolProfile.objects.filter(stage_name__icontains=query)[:5])
            if not matches:
                _send_ephemeral_if_group(
                    chat_id,
                    (
                        f"✅ <b>{py_html.escape(query)}</b> está <b>LIBRE</b> en Celestia.\n"
                        f"🎀 Puedes registrarla ahora mismo (si eres Cliente, tu cuenta pasará automáticamente a Idol)."
                    ),
                    in_group_flag=is_group,
                    delay_sec=60,
                    owner_uid=user_id,
                    button_text="✨ Registrar / Ser Idol",
                    button_url=_bot_url("debut") if is_group else f"{_app_url()}/celestia/idols/?tg_id={user_id}&tg_username={encode_param(handle_real)}&debut=1",
                    thread_id=message_thread_id,
                )
            else:
                lines = [f"🎀 <b>Resultados en Celestia para «{py_html.escape(query)}»:</b>\n"]
                for m in matches:
                    grp = f" ({py_html.escape(m.group)})" if m.group else ""
                    lines.append(f"  • <b>{py_html.escape(m.stage_name)}</b>{grp} — ocupada por {py_html.escape(m.get_display_owner())}")
                _send_ephemeral_if_group(
                    chat_id,
                    "\n".join(lines),
                    in_group_flag=is_group,
                    delay_sec=60,
                    owner_uid=user_id,
                    thread_id=message_thread_id,
                )
            return

        # Verificar en segundo plano Hiatus vencidos, citas de rol colgadas y radar automático de inactividad (0 lag)
        store.trigger_hiatus_expiry_check_bg()
        store.trigger_rp_auto_cleanup_bg()
        store.trigger_inactivity_auto_alert_bg()
        store.trigger_weekly_staff_digest_bg()
        store.trigger_interview_join_reminder_bg()

        # ==============================================================
        # SISTEMA DE CITAS, TIEMPO DE ROL Y CALIFICACIÓN (1-10) EN TEMA
        # ==============================================================
        if text.startswith(('/temacitas', '/temarol', '/settemarol')):
            if not _is_staff_id(user_id):
                send_telegram_msg(chat_id=chat_id, text="⛔ Solo el Staff puede configurar el Tema de Citas/Rol.", message_thread_id=message_thread_id)
                return
            parts_tc = raw_text.split()
            arg_tc = parts_tc[1].lower() if len(parts_tc) >= 2 else ''
            if arg_tc in ('quitar', 'off', 'libre', 'reset'):
                store.save_rp_topic_config(clear_topic=True)
                send_telegram_msg(
                    chat_id=chat_id,
                    text="✅ Restricción de tema eliminada: ahora <code>/disponible</code> puede usarse en cualquier tema del grupo.",
                    message_thread_id=message_thread_id,
                )
                return
            if arg_tc in ('min', 'minimo', 'mínimo') and len(parts_tc) >= 3 and parts_tc[2].isdigit():
                cfg_u = store.save_rp_topic_config(min_minutes_to_rate=int(parts_tc[2]))
                send_telegram_msg(
                    chat_id=chat_id,
                    text=f"✅ Mínimo de duración para calificar (1–10) actualizado a <b>{cfg_u['min_minutes_to_rate']} minutos</b>.",
                    message_thread_id=message_thread_id,
                )
                return
            if not is_group:
                send_telegram_msg(chat_id=chat_id, text="ℹ️ Ejecuta <code>/temacitas</code> directamente dentro del Tema del grupo donde quieres que funcionen las citas de rol.")
                return
            cfg_u = store.save_rp_topic_config(
                chat_id=chat_id,
                topic_id=message_thread_id or 0,
                topic_name=(chat.get('title') or 'Celestia'),
            )
            send_telegram_msg(
                chat_id=chat_id,
                text=(
                    f"✅ <b>¡Tema Oficial de Citas &amp; Rol configurado!</b>\n\n"
                    f"📌 <b>Topic ID:</b> <code>{cfg_u['topic_id'] or 'General'}</code>\n"
                    f"⏱️ <b>Mínimo para calificar (1-10):</b> {cfg_u['min_minutes_to_rate']} min <i>(cámbialo con <code>/temacitas min X</code>)</i>\n\n"
                    f"🎀 Las Idols ya pueden escribir <code>/disponible</code> (o <code>/disponible nota</code>) aquí mismo."
                ),
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/midisponible', '/mianuncio', '/tarjeta', '/configdisponible')) or (not is_group and text.startswith('/start') and 'midisponible' in text.lower()):
            my_idols_cfg = list(IdolProfile.objects.filter(telegram_user_id=user_id).order_by('stage_name'))
            ur_cfg = UserRole.objects.filter(telegram_id=user_id).first()
            if not my_idols_cfg and not (ur_cfg and ur_cfg.role == 'idol'):
                _send_ephemeral_if_group(
                    chat_id,
                    "🎀 Solo las <b>Idols</b> pueden personalizar su anuncio <code>/disponible</code>. Usa <code>/seridol</code> si quieres debutar como Idol.",
                    in_group_flag=is_group,
                    delay_sec=40,
                    owner_uid=user_id,
                    thread_id=message_thread_id,
                )
                return
            if is_group:
                _send_ephemeral_if_group(
                    chat_id,
                    f"✨ <b>{py_html.escape(handle_real)}</b>, personaliza tu anuncio de <code>/disponible</code> (estilo, frase fija, temáticas, horario y foto/GIF) desde tu chat privado con el bot:",
                    in_group_flag=True,
                    delay_sec=45,
                    owner_uid=user_id,
                    button_text="✨ Personalizar mi /disponible",
                    button_url=_bot_url("midisponible"),
                    thread_id=message_thread_id,
                )
                return
            store.clear_rp_ad_wizard(user_id)
            m_txt, m_kb, _ = store.build_rp_ad_menu_payload(user_id, idols_list=my_idols_cfg)
            send_telegram_msg_result(chat_id=chat_id, text=m_txt, inline_keyboard=m_kb)
            return

        if text.startswith(('/disponible', '/disp', '/abrirrol')):
            if not is_group:
                send_telegram_msg(chat_id=chat_id, text="ℹ️ Usa <code>/disponible</code> dentro del grupo oficial (en el tema de Citas/Rol).")
                return
            rp_cfg = store.get_rp_topic_config()
            req_topic = rp_cfg.get('topic_id')
            if req_topic and int(message_thread_id or 0) != int(req_topic):
                _send_ephemeral_if_group(
                    chat_id,
                    "📌 <b>Usa <code>/disponible</code> únicamente dentro del Tema oficial de Citas/Rol</b> para mantener ordenado el grupo.",
                    in_group_flag=True,
                    delay_sec=35,
                    owner_uid=user_id,
                    thread_id=message_thread_id,
                )
                return

            user_idols = list(IdolProfile.objects.filter(telegram_user_id=user_id).order_by('stage_name'))
            ur_disp = UserRole.objects.filter(telegram_id=user_id).first()
            is_user_idol = bool(user_idols) or bool(ur_disp and ur_disp.role == 'idol')
            if not is_user_idol:
                _send_ephemeral_if_group(
                    chat_id,
                    (
                        f"🥂 <b>{py_html.escape(handle_real)}</b>, solo las <b>Idols</b> pueden ponerse disponibles.\n"
                        f"Como Cliente, usa <code>/buscorol [trama]</code> o toca <b>📩 Solicitar Rol</b> en una tarjeta — o usa <code>/seridol</code> para debutar como Idol."
                    ),
                    in_group_flag=True,
                    delay_sec=45,
                    owner_uid=user_id,
                    thread_id=message_thread_id,
                )
                return

            existing_open = store.find_active_rp_session_for_user(user_id, statuses=('in_progress', 'accepted', 'requested', 'available'))
            if existing_open and int(existing_open.get('idol_tg_id') or 0) == user_id:
                st_lbl = {
                    'available': 'disponible',
                    'requested': 'con una solicitud pendiente',
                    'accepted': 'con una cita confirmada por iniciar',
                    'in_progress': 'en un rol activo',
                }.get(existing_open.get('status'), 'activa')
                _send_ephemeral_if_group(
                    chat_id,
                    f"ℹ️ <b>{py_html.escape(existing_open.get('idol_name') or handle_real)}</b>, ya tienes una tarjeta <b>{st_lbl}</b> (#{existing_open['id']}). Usa los botones de esa tarjeta o escribe <code>/finrol</code> si estás en rol.",
                    in_group_flag=True,
                    delay_sec=40,
                    owner_uid=user_id,
                    thread_id=message_thread_id,
                )
                return

            parts_d = raw_text.split(None, 1)
            note_d = parts_d[1].strip()[:160] if len(parts_d) > 1 else ''
            duo_mode = False
            duo_sub = None
            if note_d.lower() == 'duo' or note_d.lower().startswith('duo ') or note_d.lower() == 'dúo' or note_d.lower().startswith('dúo '):
                duo_sub = store.get_idol_subunit(user_id)
                if not duo_sub:
                    _send_ephemeral_if_group(
                        chat_id,
                        "👯‍♀️ Aún no formas parte de ninguna Sub-unidad activa. Usa <code>/duo @compañera [Nombre]</code> o créala en el Catálogo web.",
                        in_group_flag=True,
                        delay_sec=40,
                        owner_uid=user_id,
                        thread_id=message_thread_id,
                    )
                    return
                duo_mode = True
                note_d = note_d.split(None, 1)[1].strip() if len(note_d.split()) > 1 else ''

            chosen_idol = None
            if len(user_idols) > 1 and not duo_mode:
                # Si escribió el nombre de una de sus Idols justo después de /disponible, elegirla directo
                if note_d:
                    low_note = note_d.lower()
                    for idl in user_idols:
                        sname = (idl.stage_name or '').strip()
                        if sname and (low_note == sname.lower() or low_note.startswith(sname.lower() + ' ')):
                            chosen_idol = idl
                            note_d = note_d[len(sname):].strip()
                            break
                if chosen_idol is None:
                    choices_list = [
                        {
                            'stage_name': idl.stage_name,
                            'group': idl.group or '',
                            'label': f"{idl.stage_name} ({idl.group})" if idl.group else idl.stage_name,
                        }
                        for idl in user_idols[:4]
                    ]
                    draft = store.create_rp_idol_draft(
                        tg_id=user_id,
                        handle=handle_real,
                        note=note_d,
                        idols_list=choices_list,
                        chat_id=chat_id,
                        topic_id=message_thread_id,
                    )
                    kb_pick = [
                        [{'text': f"🎀 {c['label'][:36]}", 'callback_data': f"rp_pick_idol:{draft['id']}:{i}"}]
                        for i, c in enumerate(choices_list)
                    ]
                    kb_pick.append([{'text': '❌ Cancelar', 'callback_data': f"rp_pick_cancel:{draft['id']}"}])
                    note_preview = f"\n📝 <i>«{py_html.escape(note_d)}»</i>" if note_d else ""
                    send_telegram_msg_result(
                        chat_id=chat_id,
                        text=(
                            f"🎀 <b>{py_html.escape(handle_real)}</b>, tienes <b>{len(user_idols)} Idols</b> registradas.{note_preview}\n"
                            f"¿Con cuál personaje deseas abrir disponibilidad para rol?"
                        ),
                        inline_keyboard=kb_pick,
                        message_thread_id=message_thread_id,
                    )
                    return
            elif len(user_idols) >= 1:
                chosen_idol = user_idols[0]

            if chosen_idol is not None:
                idol_display = f"{chosen_idol.stage_name} ({chosen_idol.group})" if chosen_idol.group else chosen_idol.stage_name
                idol_stage = chosen_idol.stage_name
            else:
                idol_display = handle_real
                idol_stage = ''

            duo_p_uid = 0
            duo_p_handle = ''
            duo_u_name = ''
            if duo_mode and duo_sub:
                duo_p_uid = int(duo_sub['idol_b_uid']) if int(duo_sub['idol_a_uid']) == user_id else int(duo_sub['idol_a_uid'])
                duo_p_handle = duo_sub['idol_b_stage'] if int(duo_sub['idol_a_uid']) == user_id else duo_sub['idol_a_stage']
                duo_u_name = duo_sub.get('name') or 'Dúo'
            sess, status_code = store.create_rp_availability(
                idol_tg_id=user_id,
                idol_handle=handle_real,
                idol_name=idol_display,
                note=note_d,
                chat_id=chat_id,
                topic_id=message_thread_id,
                idol_stage_name=idol_stage,
                duo_partner_uid=duo_p_uid,
                duo_partner_handle=duo_p_handle,
                duo_unit_name=duo_u_name,
            )
            if status_code == 'blocked':
                send_telegram_msg(
                    chat_id=chat_id,
                    text=f"⚠️ {py_html.escape(sess.get('error', 'No puedes abrir disponibilidad en este momento.'))}",
                    message_thread_id=message_thread_id,
                )
                return
            if status_code == 'already_open':
                send_telegram_msg(
                    chat_id=chat_id,
                    text=f"ℹ️ Ya tienes una tarjeta de cita activa (#{sess['id']}).",
                    message_thread_id=message_thread_id,
                )
                return

            res_msg, used_media = store.send_rp_availability_card(
                chat_id,
                sess,
                message_thread_id=message_thread_id,
            )
            if isinstance(res_msg, dict) and res_msg.get('ok'):
                mid_new = (res_msg.get('result') or {}).get('message_id')
                if mid_new:
                    store.attach_rp_session_message(sess['id'], mid_new, has_media=used_media)
            return

        if text.startswith(('/buscorol', '/buscarrol', '/busco_rol')):
            if not is_group:
                send_telegram_msg(chat_id=chat_id, text="ℹ️ Usa <code>/buscorol [trama]</code> dentro del Tema oficial de Citas/Rol en el grupo.")
                return
            rp_cfg = store.get_rp_topic_config()
            req_topic = rp_cfg.get('topic_id')
            if req_topic and int(message_thread_id or 0) != int(req_topic):
                send_telegram_msg(
                    chat_id=chat_id,
                    text="📌 <b>Usa <code>/buscorol</code> únicamente dentro del Tema oficial de Citas/Rol</b> para mantener ordenado el grupo.",
                    message_thread_id=message_thread_id,
                )
                return
            parts_b = raw_text.split(None, 1)
            note_b = parts_b[1].strip()[:160] if len(parts_b) > 1 else ''
            sess_b, st_b = store.create_rp_seek_session(
                client_tg_id=user_id,
                client_handle=handle_real,
                note=note_b,
                chat_id=chat_id,
                topic_id=message_thread_id,
            )
            if st_b == 'blocked':
                send_telegram_msg(
                    chat_id=chat_id,
                    text=f"⚠️ {py_html.escape(sess_b.get('error', 'No puedes publicar una búsqueda de rol ahora.'))}",
                    message_thread_id=message_thread_id,
                )
                return
            if st_b == 'already_open':
                send_telegram_msg(
                    chat_id=chat_id,
                    text=f"ℹ️ <b>{py_html.escape(handle_real)}</b>, ya tienes una búsqueda o rol activo (#{sess_b['id']}). Finalízalo o cancélalo antes de abrir otro.",
                    message_thread_id=message_thread_id,
                )
                return
            card_txt, card_kb = _render_rp_card(sess_b)
            res_msg = send_telegram_msg_result(
                chat_id=chat_id,
                text=card_txt,
                inline_keyboard=card_kb,
                message_thread_id=message_thread_id,
            )
            if isinstance(res_msg, dict) and res_msg.get('ok'):
                mid_new = (res_msg.get('result') or {}).get('message_id')
                if mid_new:
                    store.attach_rp_session_message(sess_b['id'], mid_new)
            return

        if text.startswith(('/duo', '/dúo', '/unidad', '/subunidad')):
            parts_u = raw_text.split(None, 2)
            arg_u = parts_u[1].strip() if len(parts_u) >= 2 else ''
            if arg_u.lower() in ('salir', 'disolver', 'romper'):
                rem_u, err_u = store.dissolve_idol_subunit(user_id)
                if err_u:
                    send_telegram_msg(chat_id=chat_id, text=f"⚠️ {py_html.escape(err_u)}", message_thread_id=message_thread_id)
                else:
                    send_telegram_msg(chat_id=chat_id, text=f"💔 Sub-unidad <b>{py_html.escape(rem_u['name'])}</b> disuelta.", message_thread_id=message_thread_id)
                return
            if not arg_u and not msg.get('reply_to_message'):
                cur_u = store.get_idol_subunit(user_id)
                if cur_u:
                    other_st = cur_u['idol_b_stage'] if int(cur_u['idol_a_uid']) == user_id else cur_u['idol_a_stage']
                    send_telegram_msg(
                        chat_id=chat_id,
                        text=(
                            f"👯‍♀️ <b>Tu Sub-unidad Oficial</b>\n"
                            f"✨ <b>{py_html.escape(cur_u['name'])}</b> (con <b>{py_html.escape(other_st)}</b>)\n"
                            f"🤝 Colabs juntas: <b>{cur_u.get('colabs_count', 0)}</b>\n\n"
                            f"💡 Usa <code>/disponible duo</code> para abrir cita juntas, o <code>/duo salir</code> para disolver."
                        ),
                        message_thread_id=message_thread_id,
                    )
                else:
                    send_telegram_msg(
                        chat_id=chat_id,
                        text="👯‍♀️ Uso: <code>/duo @compañera [Nombre del Dúo]</code> (o responde a un mensaje de otra Idol con <code>/duo Nombre</code>).",
                        message_thread_id=message_thread_id,
                    )
                return
            target_partner_uid, _p_lbl = store.resolve_colab_partner_from_message(msg, user_id)
            if not target_partner_uid:
                send_telegram_msg(
                    chat_id=chat_id,
                    text="⚠️ Menciona con <code>@usuario</code> (o responde al mensaje) de otra Idol registrada en Celestia.",
                    message_thread_id=message_thread_id,
                )
                return
            unit_nm = ''
            if arg_u.startswith('@') and len(parts_u) >= 3:
                unit_nm = parts_u[2].strip()
            elif not arg_u.startswith('@'):
                unit_nm = raw_text.split(None, 1)[1].strip() if ' ' in raw_text else ''
            inv_obj, err_inv = store.create_subunit_invite(user_id, target_partner_uid, unit_name=unit_nm)
            if err_inv:
                send_telegram_msg(chat_id=chat_id, text=f"⚠️ {py_html.escape(err_inv)}", message_thread_id=message_thread_id)
                return
            send_telegram_msg(
                chat_id=target_partner_uid,
                text=(
                    f"👯‍♀️ <b>¡Invitación de Sub-unidad / Dúo!</b>\n\n"
                    f"🎀 <b>{py_html.escape(inv_obj['from_stage'])}</b> ({py_html.escape(handle_real)}) te invita a formar el Dúo:\n"
                    f"✨ <b>{py_html.escape(inv_obj['unit_name'])}</b>\n\n"
                    f"Aparecerán conectadas en el Catálogo y podrán abrir roles juntas."
                ),
                inline_keyboard=[[
                    {'text': '✅ Aceptar Dúo', 'callback_data': f"subunit_acc:{inv_obj['id']}"},
                    {'text': '❌ Rechazar', 'callback_data': f"subunit_rej:{inv_obj['id']}"},
                ]],
            )
            send_telegram_msg(
                chat_id=chat_id,
                text=f"📩 Invitación de Sub-unidad <b>{py_html.escape(inv_obj['unit_name'])}</b> enviada por privado a <b>{py_html.escape(inv_obj['to_stage'])}</b>.",
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/buscotrama', '/tramaidol', '/busco_trama')):
            parts_bt = raw_text.split(None, 1)
            body_bt = parts_bt[1].strip() if len(parts_bt) > 1 else ''
            if not body_bt:
                open_plots = store.list_idol_plots(only_open=True)[:6]
                if not open_plots:
                    send_telegram_msg(
                        chat_id=chat_id,
                        text="🎬 <b>CARTELERA DE TRAMAS (IDOLS)</b>\n\n<i>No hay búsquedas específicas abiertas ahora.</i>\n🎀 Si eres Idol, publica una con: <code>/buscotrama Busco mánager para drama secreto</code>",
                        message_thread_id=message_thread_id,
                    )
                    return
                lines_bt = ["🎬 <b>TRAMAS BUSCADAS POR IDOLS</b>", "━━━━━━━━━━━━━━━━━━━━"]
                for pl in open_plots:
                    duo_tag = " 👯‍♀️" if pl.get('is_duo') else ""
                    lines_bt.append(f"• <code>#{pl['id']}</code> <b>{py_html.escape(pl['stage_name'])}</b>{duo_tag}: <i>{py_html.escape(pl['title'])}</i>")
                lines_bt.append("\n✨ Entra al Catálogo web para postularte a cualquiera o usa <code>/buscotrama tu idea</code>.")
                send_telegram_msg(
                    chat_id=chat_id,
                    text="\n".join(lines_bt),
                    button_text="🎬 Ver Cartelera Completa",
                    button_url=_bot_url("idols") if is_group else f"{_app_url()}/celestia/idols/?tg_id={user_id}",
                    message_thread_id=message_thread_id,
                )
                return
            my_id_bt = IdolProfile.objects.filter(telegram_user_id=user_id).order_by('stage_name').first()
            st_bt = my_id_bt.stage_name if my_id_bt else handle_real
            pl_obj, err_bt = store.create_idol_plot(
                tg_id=user_id,
                idol_handle=handle_real,
                stage_name=st_bt,
                title=body_bt[:80],
                looking_for='',
                description=body_bt,
            )
            if err_bt:
                send_telegram_msg(chat_id=chat_id, text=f"⚠️ {py_html.escape(err_bt)}", message_thread_id=message_thread_id)
                return
            send_telegram_msg(
                chat_id=chat_id,
                text=(
                    f"🎬 <b>IDOL BUSCA TRAMA ESPECÍFICA</b> <i>(#{pl_obj['id']})</i>\n"
                    f"────────────\n\n"
                    f"🎀 <b>Idol:</b> {py_html.escape(pl_obj['stage_name'])} ({py_html.escape(handle_real)})\n"
                    f"<blockquote>📝 <i>«{py_html.escape(pl_obj['description'] or pl_obj['title'])}»</i></blockquote>\n\n"
                    f"👇 <i>¿Te gustaría interpretar esta trama? Postúlate en 1 toque:</i>"
                ),
                inline_keyboard=[
                    [{'text': '🙋 Me postulo a esta trama', 'callback_data': f"plot_apply:{pl_obj['id']}"}],
                    [{'text': '🔕 Cerrar búsqueda', 'callback_data': f"plot_close:{pl_obj['id']}"}],
                ],
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/resena', '/reseña', '/review')):
            parts_rv = raw_text.split(None, 1)
            rest_rv = parts_rv[1].strip() if len(parts_rv) > 1 else ''
            target_sid = None
            review_body = rest_rv
            m_sid = re.match(r'^#?(\d+)\s+(.+)$', rest_rv)
            if m_sid:
                target_sid = int(m_sid.group(1))
                review_body = m_sid.group(2).strip()
            else:
                target_sid = store.get_pending_rp_review_session_id(user_id)
            if not target_sid:
                send_telegram_msg(
                    chat_id=chat_id,
                    text="ℹ️ No tienes una calificación reciente pendiente de reseña. Usa <code>/resena #ID tu opinión</code> (ej: <code>/resena #12 Excelente rol</code>).",
                    message_thread_id=message_thread_id,
                )
                return
            if not review_body:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=f"✍️ Escribe tu comentario así: <code>/resena #{target_sid} Muy buena interpretación y rápida</code>",
                    message_thread_id=message_thread_id,
                )
                return
            sess_rv, err_rv = store.add_rp_session_review(target_sid, user_id, review_body)
            if err_rv:
                send_telegram_msg(chat_id=chat_id, text=f"⚠️ {py_html.escape(err_rv)}", message_thread_id=message_thread_id)
                return
            card_txt, card_kb = _render_rp_card(sess_rv)
            if sess_rv.get('chat_id') and sess_rv.get('message_id'):
                _update_rp_msg(sess_rv, card_txt, card_kb)
            send_telegram_msg(
                chat_id=chat_id,
                text=f"💬 ¡Reseña guardada en el rol <b>#{sess_rv['id']}</b> de <b>{py_html.escape(sess_rv.get('idol_name') or 'Idol')}</b>!",
                message_thread_id=message_thread_id,
            )
            if sess_rv.get('idol_tg_id'):
                send_telegram_msg(
                    chat_id=sess_rv['idol_tg_id'],
                    text=(
                        f"💬 <b>¡Nueva reseña en tu perfil de rol!</b>\n"
                        f"⭐ <b>{sess_rv.get('rating')}/10</b> de {py_html.escape(sess_rv.get('client_handle') or 'Cliente')}\n"
                        f"<i>«{py_html.escape(sess_rv.get('review_text') or '')}»</i>"
                    ),
                )
            return

        if text.startswith(('/forzarcierre', '/cerrarcita', '/forceclose')):
            if not _is_staff_id(user_id):
                send_telegram_msg(chat_id=chat_id, text="⛔ Solo el Staff puede forzar el cierre de citas.", message_thread_id=message_thread_id)
                return
            parts_fc = raw_text.split()
            target_sid = None
            reason_fc = ''
            if len(parts_fc) >= 2 and parts_fc[1].lstrip('#').isdigit():
                target_sid = int(parts_fc[1].lstrip('#'))
                reason_fc = ' '.join(parts_fc[2:]).strip()[:120]
            elif reply_msg:
                r_txt_fc = (reply_msg.get('text') or '')
                m_fc = re.search(r'#(\d+)', r_txt_fc)
                if m_fc:
                    target_sid = int(m_fc.group(1))
                reason_fc = ' '.join(parts_fc[1:]).strip()[:120]
            if not target_sid:
                send_telegram_msg(
                    chat_id=chat_id,
                    text="ℹ️ Responde a una tarjeta de cita con <code>/forzarcierre</code> o escribe <code>/forzarcierre #ID</code>.",
                    message_thread_id=message_thread_id,
                )
                return
            sess_fc, err_fc = store.force_close_rp_session(target_sid, user_id, staff_label=handle_real, reason=reason_fc)
            if err_fc:
                send_telegram_msg(chat_id=chat_id, text=f"⚠️ {py_html.escape(err_fc)}", message_thread_id=message_thread_id)
                return
            send_telegram_msg(
                chat_id=chat_id,
                text=f"🛡️ Cita <b>#{sess_fc['id']}</b> cerrada forzosamente por {py_html.escape(handle_real)}.",
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/anularrol', '/anularnota', '/anularcita')):
            if not _is_staff_id(user_id):
                send_telegram_msg(chat_id=chat_id, text="⛔ Solo el Staff puede anular roles o calificaciones.", message_thread_id=message_thread_id)
                return
            parts_an = raw_text.split()
            target_sid_an = None
            reason_an = ''
            if len(parts_an) >= 2 and parts_an[1].lstrip('#').isdigit():
                target_sid_an = int(parts_an[1].lstrip('#'))
                reason_an = ' '.join(parts_an[2:]).strip()[:120]
            elif reply_msg:
                r_txt_an = (reply_msg.get('text') or reply_msg.get('caption') or '')
                m_an = re.search(r'#(\d+)', r_txt_an)
                if m_an:
                    target_sid_an = int(m_an.group(1))
                reason_an = ' '.join(parts_an[1:]).strip()[:120]
            if not target_sid_an:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=(
                        "ℹ️ <b>Cómo anular un rol o calificación injusta:</b>\n"
                        "• Responde a la tarjeta del rol con <code>/anularrol [motivo]</code>\n"
                        "• O escribe <code>/anularrol #ID [motivo]</code> (ej. <code>/anularrol #20 El rol no ocurrió</code>)"
                    ),
                    message_thread_id=message_thread_id,
                )
                return
            sess_an, prev_r_an, new_st_an, err_an = store.annul_rp_session(
                target_sid_an,
                user_id,
                staff_label=handle_real,
                reason=reason_an,
            )
            if err_an:
                send_telegram_msg(chat_id=chat_id, text=f"⚠️ {py_html.escape(err_an)}", message_thread_id=message_thread_id)
                return
            removed_line = f"\n🗑️ <b>Nota removida:</b> {prev_r_an}/10" if prev_r_an is not None else ""
            avg_line = ""
            if isinstance(new_st_an, dict):
                if new_st_an.get('ratings_count', 0) > 0:
                    avg_line = f"\n📊 <b>Nuevo promedio de {py_html.escape(sess_an.get('idol_name') or 'Idol')}:</b> <b>{new_st_an['avg_rating_str']}</b> ({new_st_an['ratings_count']} notas)"
                else:
                    avg_line = f"\n📊 <b>Promedio de {py_html.escape(sess_an.get('idol_name') or 'Idol')}:</b> <i>Sin calificaciones aún</i>"
            reason_line = f"\n📝 <b>Motivo:</b> {py_html.escape(reason_an)}" if reason_an else ""
            send_telegram_msg(
                chat_id=chat_id,
                text=(
                    f"🛡️ <b>Rol #{sess_an['id']} anulado por {py_html.escape(handle_real)}</b>\n"
                    f"🎀 {py_html.escape(sess_an.get('idol_name') or 'Idol')} × {py_html.escape(sess_an.get('client_handle') or '-')}"
                    f"{removed_line}{avg_line}{reason_line}\n\n"
                    f"<i>La tarjeta y las estadísticas ya fueron actualizadas.</i>"
                ),
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/finrol', '/terminarrol', '/cerrarrol')):
            sess_act = store.find_active_rp_session_for_user(user_id, statuses=('in_progress',))
            if not sess_act:
                send_telegram_msg(
                    chat_id=chat_id,
                    text="ℹ️ No tienes ningún rol en curso en este momento.",
                    message_thread_id=message_thread_id,
                )
                return
            sess_done, err_fin = store.finish_rp_session(sess_act['id'], user_id, is_staff=_is_staff_id(user_id))
            if err_fin:
                send_telegram_msg(chat_id=chat_id, text=f"⚠️ {py_html.escape(err_fin)}", message_thread_id=message_thread_id)
                return
            card_txt, card_kb = _render_rp_card(sess_done)
            if sess_done.get('chat_id') and sess_done.get('message_id'):
                _update_rp_msg(sess_done, card_txt, card_kb)
                if not is_group or int(sess_done['chat_id']) != int(chat_id) or int(sess_done.get('topic_id') or 0) != int(message_thread_id or 0):
                    dur_s = store.format_rp_duration(sess_done.get('duration_seconds', 0))
                    send_telegram_msg(
                        chat_id=chat_id,
                        text=f"🏁 Rol #{sess_done['id']} finalizado (<b>{dur_s}</b>). La tarjeta del tema de Citas fue actualizada para calificar.",
                        message_thread_id=message_thread_id,
                    )
            else:
                send_telegram_msg(chat_id=chat_id, text=card_txt, inline_keyboard=card_kb, message_thread_id=message_thread_id)
            return

        if text.startswith(('/citas', '/disponibles', '/enrol')):
            actives = store.list_active_rp_sessions()
            if not actives:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=(
                        "📋 <b>CITAS Y ROLES ACTIVOS — CELESTIA</b>\n\n"
                        "<i>No hay Idols disponibles ni roles en curso en este momento.</i>\n"
                        "🎀 Idols: <code>/disponible</code> · 🥂 Clientes: <code>/buscorol [trama]</code>"
                    ),
                    message_thread_id=message_thread_id,
                )
                return
            lines = ["📋 <b>CITAS Y ROLES ACTIVOS — CELESTIA</b>", "━━━━━━━━━━━━━━━━━━━━"]
            avail = [a for a in actives if a.get('status') == 'available']
            seeking = [a for a in actives if a.get('status') == 'seeking']
            busy = [a for a in actives if a.get('status') in ('requested', 'accepted', 'in_progress')]
            if avail:
                lines.append("🟢 <b>IDOLS DISPONIBLES AHORA:</b>")
                for a in avail:
                    note_p = f" — <i>«{py_html.escape(a['note'])}»</i>" if a.get('note') else ""
                    lines.append(f"  • <code>#{a['id']}</code> <b>{py_html.escape(a['idol_name'])}</b> ({py_html.escape(a['idol_handle'])}){note_p}")
            if seeking:
                if avail:
                    lines.append("")
                lines.append("🔍 <b>CLIENTES BUSCANDO ROL:</b>")
                for sk in seeking:
                    note_p = f" — <i>«{py_html.escape(sk['note'])}»</i>" if sk.get('note') else ""
                    lines.append(f"  • <code>#{sk['id']}</code> <b>{py_html.escape(sk.get('client_handle') or 'Cliente')}</b>{note_p}")
            if busy:
                if avail or seeking:
                    lines.append("")
                lines.append("🔴 <b>EN CITA / EN ROL:</b>")
                st_icons = {'requested': '📩 Solicitado', 'accepted': '🟡 Confirmado', 'in_progress': '🔴 En rol'}
                for b in busy:
                    dur_tag = ""
                    if b.get('status') == 'in_progress' and b.get('started_at'):
                        try:
                            _sdt = store._parse_iso(b['started_at'])
                            if _sdt:
                                _els = max(0, int((timezone.now() - _sdt).total_seconds()))
                                dur_tag = f" — ⏱️ {store.format_rp_duration(_els) if _els >= 60 else 'recién iniciado'}"
                        except Exception:
                            dur_tag = ""
                    lines.append(
                        f"  • <code>#{b['id']}</code> {st_icons.get(b.get('status'), '🔴')} <b>{py_html.escape(b['idol_name'])}</b> × <b>{py_html.escape(b.get('client_handle') or '')}</b>{dur_tag}"
                    )
            send_telegram_msg(chat_id=chat_id, text="\n".join(lines), message_thread_id=message_thread_id)
            return

        if text.startswith(('/toprol', '/topcalificaciones', '/topnotas', '/calificaciones')):
            lb_rp = store.get_rp_leaderboard(limit=10)
            top_r = lb_rp.get('top_rated') or []
            top_h = lb_rp.get('top_hours') or []
            if not top_r and not top_h:
                send_telegram_msg(
                    chat_id=chat_id,
                    text="🏆 <b>TOP ROL Y CALIFICACIONES — CELESTIA</b>\n\n<i>Aún no hay roles finalizados ni calificaciones registradas.</i>",
                    message_thread_id=message_thread_id,
                )
                return
            medals = ['🥇', '🥈', '🥉']
            lines = ["🏆 <b>TOP ROL &amp; CALIFICACIONES (1–10)</b>", "━━━━━━━━━━━━━━━━━━━━"]
            if top_r:
                lines.append("⭐ <b>MEJOR CALIFICADAS:</b>")
                for idx_r, row in enumerate(top_r[:7]):
                    m = medals[idx_r] if idx_r < 3 else f"{idx_r+1}."
                    lines.append(
                        f"  {m} <b>{py_html.escape(row['display_name'])}</b> — ⭐ <b>{row['avg_rating_str']}</b> "
                        f"<i>({row['ratings_count']} reseñas · {row['idol_hours_str']})</i>"
                    )
            if top_h:
                lines.append("")
                lines.append("⏱️ <b>MÁS TIEMPO EN ROL:</b>")
                for idx_h, row in enumerate(top_h[:7]):
                    m = medals[idx_h] if idx_h < 3 else f"{idx_h+1}."
                    lines.append(
                        f"  {m} <b>{py_html.escape(row['display_name'])}</b> — <b>{row['idol_hours_str']}</b> "
                        f"<i>({row['idol_sessions']} roles · ⭐ {row['avg_rating_str']})</i>"
                    )
            send_telegram_msg(chat_id=chat_id, text="\n".join(lines), message_thread_id=message_thread_id)
            return

        # ==============================================================
        # COMANDO: /ayuda (/help, /comandos) — Menú interactivo por categorías
        # ==============================================================
        if text.startswith(('/ayuda', '/help', '/comandos', '!ayuda', '!comandos')):
            h_txt, h_kb = _build_help_menu(
                cat='main',
                is_staff_flag=_is_staff_id(user_id),
                in_group=is_group,
                uid_for_link=user_id,
            )
            _send_ephemeral_if_group(
                chat_id,
                h_txt,
                in_group_flag=is_group,
                delay_sec=75,
                owner_uid=user_id,
                inline_keyboard=h_kb,
                thread_id=message_thread_id,
                add_close=False,
            )
            return

        # ==============================================================
        # COMANDO: /volvi (/finhiatus, /quitarhiatus, /regrese)
        # ==============================================================
        if text.startswith(('/volvi', '/volví', '/finhiatus', '/quitarhiatus', '/regrese', '/regresé')):
            prof_h = UserProfile.objects.filter(telegram_user_id=user_id).first()
            if prof_h and prof_h.is_shield_active:
                store.set_member_hiatus(user_id, 0)
                send_telegram_msg(
                    chat_id=chat_id,
                    text=(
                        f"☀️ <b>¡Bienvenid@ de vuelta, {py_html.escape(handle_real)}!</b>\n"
                        f"Tu permiso de Hiatus fue finalizado y tu cuenta ya vuelve a estado <b>Activo</b>."
                    ),
                    message_thread_id=message_thread_id,
                )
            else:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=f"ℹ️ {py_html.escape(handle_real)}, no tienes ningún permiso de Hiatus activo en este momento.",
                    message_thread_id=message_thread_id,
                )
            return

        # ==============================================================
        # COMANDO: /hiatus <dias> [motivo]  |  /hiatus lista
        # ==============================================================
        if text.startswith(('/hiatus', '/enhiatus')):
            parts = raw_text.split(None, 2)
            arg1 = parts[1].strip().lower() if len(parts) >= 2 else ''
            if text.startswith('/enhiatus') or arg1 in ('lista', 'list', 'activos', 'ver', 'quienes', 'todos'):
                active_list = store.list_active_hiatus_members()
                if not active_list:
                    _send_ephemeral_if_group(
                        chat_id,
                        "🌙 <b>Permisos de Hiatus Activos</b>\n\n<i>Actualmente no hay ningún miembro en Hiatus.</i>",
                        in_group_flag=is_group,
                        delay_sec=50,
                        owner_uid=user_id,
                        thread_id=message_thread_id,
                    )
                    return
                item_lines = []
                for it in active_list[:30]:
                    idol_part = f" · 🎀 <i>{py_html.escape(it['idols_str'])}</i>" if it['idols_str'] else ""
                    item_lines.append(
                        f"• <b>{py_html.escape(it['handle'])}</b>{idol_part}\n"
                        f"   ⏳ Quedan <b>{it['days_left']}d</b> (hasta {it['until_str']}) — <i>{py_html.escape(it['reason'][:80])}</i>"
                    )
                body_h = (
                    "<blockquote expandable>" + "\n".join(item_lines) + "</blockquote>"
                    if len(item_lines) > 5 else "\n".join(item_lines)
                )
                txt_hl = (
                    f"🌙 <b>MIEMBROS EN HIATUS ACTIVO ({len(active_list)})</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"{body_h}\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"💡 <i>Usa <code>/volvi</code> para terminar tu Hiatus antes de tiempo.</i>"
                )
                _send_ephemeral_if_group(
                    chat_id,
                    txt_hl,
                    in_group_flag=is_group,
                    delay_sec=75,
                    owner_uid=user_id,
                    thread_id=message_thread_id,
                )
                return

            if len(parts) >= 2 and parts[1].isdigit():
                days = int(parts[1])
                reason = parts[2].strip() if len(parts) >= 3 else 'Registrado desde chat'
            elif len(parts) >= 2:
                days = 7
                reason = raw_text.split(None, 1)[1].strip()
            else:
                days = 7
                reason = 'Registrado desde chat'
            days = max(1, min(30, days))
            until_dt = store.set_member_hiatus(user_id, days, reason)
            until_str = timezone.localtime(until_dt).strftime('%d/%m/%Y') if until_dt else ''
            send_telegram_msg(
                chat_id=chat_id,
                text=(
                    f"🌙 <b>Permiso de Hiatus activado</b>\n\n"
                    f"👤 <b>Miembro:</b> {py_html.escape(handle_real)}\n"
                    f"📅 <b>Duración:</b> {days} días (hasta <b>{until_str}</b>)\n"
                    f"📝 <b>Motivo:</b> <i>{py_html.escape(reason[:120])}</i>\n\n"
                    f"🛡️ <i>Tu cupo queda protegido. Si regresas antes, toca el botón de abajo o escribe <code>/volvi</code>.</i>"
                ),
                inline_keyboard=[[{'text': '☀️ Ya volví (Quitar Hiatus)', 'callback_data': f'hiatus_end:{user_id}'}]],
                message_thread_id=message_thread_id,
            )
            return

        # ==============================================================
        # COMANDO: /cumples o /cumpleaños
        # ==============================================================
        if text.startswith(('/cumples', '/cumpleanos', '/cumpleaños', '/cumple')):
            parts_bd = raw_text.split(None, 1)
            arg_bd = parts_bd[1].strip() if len(parts_bd) > 1 else ''
            if arg_bd and arg_bd.lower() not in ('lista', 'ver', 'proximos', 'próximos', 'todos'):
                b_day, b_mon = store.parse_chat_birthday_arg(arg_bd)
                if b_day and b_mon:
                    prev_b = store.get_birthday(user_id) or {}
                    store.save_birthday(
                        user_id,
                        handle_real,
                        member_day=b_day,
                        member_month=b_mon,
                        idol_name=prev_b.get('idol_name', ''),
                        idol_day=prev_b.get('idol_day'),
                        idol_month=prev_b.get('idol_month'),
                    )
                    mon_lbl = store.MONTH_NAMES_ES.get(b_mon, str(b_mon))
                    send_telegram_msg(
                        chat_id=chat_id,
                        text=(
                            f"🎂 <b>¡Cumpleaños registrado!</b> ✨\n\n"
                            f"🎈 <b>{py_html.escape(handle_real)}</b> — <b>{b_day:02d} {mon_lbl}</b>\n"
                            f"<i>Te felicitaremos automáticamente en el grupo ese día.</i>"
                        ),
                        message_thread_id=message_thread_id,
                    )
                    return
                send_telegram_msg(
                    chat_id=chat_id,
                    text="🎂 Formato esperado: <code>/cumple DD/MM</code> (por ejemplo <code>/cumple 15/08</code> o <code>/cumple 5 ago</code>).",
                    message_thread_id=message_thread_id,
                )
                return

            upcoming = store.list_upcoming_birthdays()[:10]
            portal_bday_url = _bot_url("cumples") if is_group else f"{_app_url()}/celestia/portal/?tg_id={user_id}&tab=cumples"
            if not upcoming:
                _send_ephemeral_if_group(
                    chat_id,
                    "🎂 <b>Cumpleaños de Celestia</b>\n\nAún no hay fechas registradas.\n💡 <i>Guarda el tuyo rápido aquí con <code>/cumple DD/MM</code> (ej. <code>/cumple 15/08</code>) o desde el Portal.</i>",
                    in_group_flag=is_group,
                    delay_sec=60,
                    owner_uid=user_id,
                    button_text="🎂 Registrar mi Cumpleaños",
                    button_url=portal_bday_url,
                    thread_id=message_thread_id,
                )
            else:
                b_items = []
                for b in upcoming:
                    badge = "🎉 <b>¡HOY!</b>" if b['is_today'] else f"en {b['days_left']}d"
                    icon = "🌟" if b['kind'] == 'idol' else "🎈"
                    extra = f" <i>({py_html.escape(b['sublabel'])})</i>" if b['kind'] == 'idol' else ""
                    b_items.append(f"{icon} <b>{py_html.escape(b['label'])}</b>{extra} — {b['date_text']} ({badge})")
                body_b = (
                    "<blockquote expandable>" + "\n".join(b_items) + "</blockquote>"
                    if len(b_items) > 5 else "\n".join("  " + ln for ln in b_items)
                )
                _send_ephemeral_if_group(
                    chat_id,
                    f"🎂 <b>Próximos Cumpleaños — Celestia</b>\n\n{body_b}\n\n💡 <i>Guarda tu fecha rápido con <code>/cumple DD/MM</code> (ej. <code>/cumple 15/08</code>).</i>",
                    in_group_flag=is_group,
                    delay_sec=75,
                    owner_uid=user_id,
                    button_text="🎂 Guardar / Ver Cumpleaños",
                    button_url=portal_bday_url,
                    thread_id=message_thread_id,
                )
            return

        # ==============================================================
        # COMANDO: /reglas o /guia
        # ==============================================================
        # ==============================================================
        # COMANDO: /perfil (Posts #Ig #Of #Hot #Antojo + Top Música)
        # ==============================================================
        if text.startswith(('/perfil', '/musica', '/música')):
            target_uid = user_id
            target_name = first_name
            target_handle = handle_real

            # Permitir ver el perfil de otro miembro respondiendo a su mensaje o con /perfil @usuario
            reply_from = (msg.get('reply_to_message') or {}).get('from') or {}
            parts_p = raw_text.split(None, 1)
            arg_p = parts_p[1].strip() if len(parts_p) > 1 else ''
            if reply_from.get('id') and not reply_from.get('is_bot'):
                target_uid = int(reply_from['id'])
                target_name = reply_from.get('first_name') or 'Miembro'
                r_un = reply_from.get('username')
                target_handle = f"@{r_un}" if r_un else target_name
            elif arg_p.startswith('@') and len(arg_p) > 1:
                lookup_clean = arg_p.lstrip('@').lower()
                found_prof = (
                    UserProfile.objects.filter(username__iexact=f"@{lookup_clean}").first()
                    or UserProfile.objects.filter(username__iexact=lookup_clean).first()
                )
                if found_prof:
                    target_uid = int(found_prof.telegram_user_id)
                    target_handle = found_prof.username or arg_p
                    target_name = target_handle

            summary = store.get_member_profile_summary(target_uid)
            t_role = UserRole.objects.filter(telegram_id=target_uid).first()
            t_idols = list(IdolProfile.objects.filter(telegram_user_id=target_uid).order_by('stage_name'))

            is_t_admin = (str(target_uid) == ADMIN_TG_ID) or (t_role and t_role.is_admin)
            is_t_mod = (t_role and t_role.is_moderator) and not is_t_admin
            is_t_idol = bool(t_idols) or (t_role and t_role.role == 'idol')
            is_t_client = (t_role and t_role.role in ('cliente', 'client')) and not is_t_idol

            role_parts = []
            if is_t_admin:
                role_parts.append("👑 Admin")
            elif is_t_mod:
                role_parts.append("🛡️ Staff")
            if is_t_idol:
                role_parts.append("🎀 Idol")
            elif is_t_client:
                role_parts.append("💎 Cliente")
            role_label = " · ".join(role_parts) if role_parts else "✨ Miembro"

            pt = summary['posts_total']
            pw = summary['posts_week']

            lines = [
                f"✨ <b>PERFIL CELESTIA — {py_html.escape(target_handle)}</b>",
                f"🏷️ <b>Rol:</b> {role_label}",
            ]
            if t_idols:
                idols_str = ", ".join(
                    f"{i.stage_name} ({i.group})" if i.group else i.stage_name
                    for i in t_idols
                )
                lines.append(f"🌟 <b>Idol(s):</b> {py_html.escape(idols_str)}")

            mar_p = store.get_user_marriage(target_uid)
            if mar_p:
                mar_date = f" <i>(desde {py_html.escape(mar_p['date_pretty'])})</i>" if mar_p.get('date_pretty') else ""
                lines.append(f"💍 <b>Casad@ con:</b> {py_html.escape(mar_p['partner_name'])}{mar_date}")

            t_prof_p = UserProfile.objects.filter(telegram_user_id=target_uid).first()
            if t_prof_p and t_prof_p.is_shield_active:
                lines.append(f"🌙 <b>Estado:</b> En Hiatus (<b>{t_prof_p.days_of_shield_remaining}d</b> restantes)")

            duel_st_p = store.get_user_duel_stats(target_uid, handle=target_handle)
            if duel_st_p['wins'] > 0 or duel_st_p['losses'] > 0:
                lines.append(f"⚔️ <b>Duelos:</b> <b>{duel_st_p['wins']}</b> ganados · {duel_st_p['losses']} perdidos")

            act_p = store.get_member_activity(target_uid)
            lines.append(
                f"💬 <b>Mensajes:</b> <b>{act_p.get('msg_week', 0)}</b> sem · "
                f"<b>{act_p.get('msg_month', 0)}</b> mes · "
                f"<b>{act_p.get('msg_total', 0)}</b> general"
            )

            lines.extend([
                "━━━━━━━━━━━━━━━━━━━━",
                "📊 <b>Publicaciones en el grupo</b> <i>(total · semana)</i>",
                f"  📸 <b>#Ig:</b> {pt['ig']} <i>(sem: {pw['ig']})</i>",
                f"  💎 <b>#Of:</b> {pt['of']} <i>(sem: {pw['of']})</i>",
                f"  🔥 <b>#Hot (Cuarto Rojo):</b> {pt['hot']} <i>(sem: {pw['hot']})</i>",
                f"  🍓 <b>#Antojo:</b> {pt['antojo']} <i>(sem: {pw['antojo']})</i>",
            ])
            rp_st_p = store.get_rp_user_stats(target_uid)
            if is_t_idol:
                ret_q = store.get_idol_retention_status(target_uid)
                lines.append(
                    f"📌 <b>Meta Idol ({py_html.escape(ret_q['status_badge'])}):</b> "
                    f"<code>{py_html.escape(ret_q['progress_text'])}</code> "
                    f"<i>(mín. {ret_q['min_posts_week']} posts/sem o {ret_q['min_roles_month']} roles/mes)</i>"
                )
            if rp_st_p['idol_sessions'] > 0 or rp_st_p['client_sessions'] > 0 or rp_st_p['ratings_count'] > 0:
                lines.append("━━━━━━━━━━━━━━━━━━━━")
                lines.append("🎬 <b>Historial de Rol &amp; Calificación</b>")
                if rp_st_p['idol_sessions'] > 0 or rp_st_p['ratings_count'] > 0:
                    lines.append(
                        f"  🎀 <b>Como Idol:</b> {rp_st_p['idol_month_sessions']} este mes / {rp_st_p['idol_sessions']} total · ⏱️ <b>{rp_st_p['idol_hours_str']}</b> "
                        f"(sem: {rp_st_p['idol_week_hours_str']})"
                    )
                    lines.append(
                        f"  ⭐ <b>Calificación oficial:</b> <b>{rp_st_p['avg_rating_str']}</b> <i>({rp_st_p['ratings_count']} notas)</i>"
                    )
                    revs_p = rp_st_p.get('recent_reviews') or []
                    if revs_p:
                        lines.append("  💬 <b>Últimas reseñas:</b>")
                        for rv_p in revs_p[:3]:
                            lines.append(
                                f"     • ⭐{rv_p.get('score')}/10 <i>«{py_html.escape(rv_p.get('text') or '')}»</i> — {py_html.escape(rv_p.get('client_handle') or '')}"
                            )
                if rp_st_p['client_sessions'] > 0:
                    lines.append(
                        f"  🥂 <b>Como Cliente:</b> {rp_st_p['client_sessions']} roles · ⏱️ <b>{rp_st_p['client_hours_str']}</b>"
                    )
            lines.extend([
                "━━━━━━━━━━━━━━━━━━━━",
                "🎧 <b>Radar Musical</b> <i>(@DeezerMusicBot · @VoiceShazamBot)</i>",
            ])

            top_song = summary.get('top_song')
            if top_song:
                lines.append(
                    f"  🎶 <b>Canción más escuchada:</b> {py_html.escape(top_song['title'])} — "
                    f"{py_html.escape(top_song['artist'])} <i>({top_song['count']}x)</i>"
                )
            elif summary.get('manual_song'):
                lines.append(f"  🎶 <b>Canción favorita:</b> {py_html.escape(summary['manual_song'])}")
            else:
                lines.append("  🎶 <b>Canción más escuchada:</b> <i>Aún sin detecciones</i>")

            top_artists = summary.get('top_artists') or []
            if top_artists:
                lines.append("  🏆 <b>Top Grupos / Artistas:</b>")
                for idx_a, art in enumerate(top_artists[:5], start=1):
                    lines.append(f"     {idx_a}. <b>{py_html.escape(art['name'])}</b> <i>({art['count']}x)</i>")
            elif summary.get('manual_groups'):
                lines.append("  🏆 <b>Top Grupos favoritos:</b> " + py_html.escape(", ".join(summary['manual_groups'][:5])))
            else:
                lines.append("  💡 <i>Comparte canciones con @DeezerMusicBot o @VoiceShazamBot para llenar tu top automáticamente.</i>")

            portal_perfil_url = _bot_url("perfil") if is_group else f"{_app_url()}/celestia/portal/?tg_id={user_id}&tg_username={encode_param(handle_real)}&tab=perfil"
            perfil_kb = [
                [{'text': '✨ Abrir Perfil y Música', 'url': portal_perfil_url}],
                [
                    {'text': '⭐ Estrellas', 'callback_data': f'prof_nav:stars:{target_uid}'},
                    {'text': '🏆 Top Actividad', 'callback_data': 'prof_nav:top:0'},
                    {'text': '💍 Parejas', 'callback_data': 'prof_nav:mar:0'},
                ],
            ]
            send_telegram_msg(
                chat_id=chat_id,
                text="\n".join(lines),
                inline_keyboard=perfil_kb,
                message_thread_id=message_thread_id,
            )
            return

        # ==============================================================
        # COMANDOS: /top, /ranking, /topsemana, /topmes, /topgeneral
        # ==============================================================
        _cmd_tok = (text.split()[0].split('@')[0] if text else '').lower()
        if _cmd_tok in (
            '/ranking', '/top', '!ranking', '!top',
            '/topsemana', '/topsemanal', '!topsemana',
            '/topmes', '/topmensual', '!topmes',
            '/topgeneral', '/toptotal', '/topmensajes', '!topgeneral',
        ):
            _arg_r = (text.split()[1].strip().lower() if len(text.split()) > 1 else '')
            if _cmd_tok in ('/topmes', '/topmensual', '!topmes') or _arg_r.startswith(('mes', 'mens')):
                _period_r = 'month'
            elif _cmd_tok in ('/topgeneral', '/toptotal', '/topmensajes', '!topgeneral') or _arg_r.startswith(('gen', 'tot', 'hist', 'all')):
                _period_r = 'total'
            elif _arg_r.startswith(('post', 'idol', 'pub')):
                _period_r = 'posts'
            else:
                _period_r = 'week'

            btn_rank_url = (
                _bot_url("perfil")
                if is_group
                else f"{_app_url()}/celestia/portal/?tg_id={user_id}&tg_username={encode_param(handle_real)}&tab=perfil"
            )
            txt_rank, kb_rank = store.build_ranking_message_payload(
                period=_period_r,
                limit=10,
                app_btn_url=btn_rank_url,
            )
            send_telegram_msg_result(
                chat_id=chat_id,
                text=txt_rank,
                inline_keyboard=kb_rank,
                message_thread_id=message_thread_id,
            )
            return

        if _cmd_tok in ('/misiones', '/estrellas', '/misestrellas', '!misiones', '!estrellas'):
            from core import stars_store
            stars_url = (
                _bot_url("estrellas")
                if is_group
                else f"{_app_url()}/celestia/estrellas/?tg_id={user_id}&tg_username={encode_param(handle_real)}"
            )
            txt_m, kb_m = stars_store.build_missions_telegram_payload(user_id, app_url=stars_url)
            send_telegram_msg_result(
                chat_id=chat_id,
                text=txt_m,
                inline_keyboard=kb_m,
                message_thread_id=message_thread_id,
            )
            return

        if _cmd_tok in ('/topestrellas', '/topidols', '!topestrellas'):
            from core import stars_store
            _arg_st = (text.split()[1].strip().lower() if len(text.split()) > 1 else '')
            _per_st = 'total' if _arg_st.startswith(('hist', 'tot', 'gen', 'all')) else 'month'
            stars_top_url = (
                _bot_url("estrellas")
                if is_group
                else f"{_app_url()}/celestia/estrellas/?tg_id={user_id}&tg_username={encode_param(handle_real)}&tab=top"
            )
            txt_st, kb_st = stars_store.build_stars_top_telegram_payload(period=_per_st, app_url=stars_top_url)
            send_telegram_msg_result(
                chat_id=chat_id,
                text=txt_st,
                inline_keyboard=kb_st,
                message_thread_id=message_thread_id,
            )
            return

        # ==============================================================
        # COMANDO: /confesar <mensaje> (Confesiones Anónimas al grupo)
        # ==============================================================
        if text.startswith(('/confesar', '/confesion', '/confesión')):
            parts = raw_text.split(None, 1)
            if len(parts) < 2 or len(parts[1].strip()) < 4:
                conf_url = (
                    _bot_url("confesiones")
                    if is_group
                    else f"{_app_url()}/celestia/portal/?tg_id={user_id}&tg_username={encode_param(handle_real)}&tab=confesiones"
                )
                send_telegram_msg(
                    chat_id=chat_id,
                    text=(
                        "💌 <b>Buzón de Confesiones Anónimas — Celestia</b>\n\n"
                        "Envía tu confesión en privado al bot escribiendo:\n"
                        "<code>/confesar Tu confesión o dedicatoria secreta...</code>\n\n"
                        "O envíala directamente desde la pestaña <b>Confesar</b> de la Mini App (tu identidad nunca se muestra)."
                    ),
                    button_text="💌 Abrir Buzón de Confesiones",
                    button_url=conf_url,
                    message_thread_id=message_thread_id,
                )
                return

            if is_group and message_id:
                try:
                    delete_telegram_message(chat_id, message_id)
                except Exception:
                    pass

            conf_text = parts[1].strip()
            item = store.create_confession(user_id, conf_text, target_to='', is_anonymous=True, sender_handle=handle_real)
            target_group_id = getattr(settings, 'TELEGRAM_GROUP_ID', None) or (chat_id if is_group else None)
            card_msg = (
                f"💌 <b>CONFESIÓN ANÓNIMA #{item['id']} — CELESTIA</b>\n"
                f"────────────\n\n"
                f"<blockquote><i>«{py_html.escape(item['text'])}»</i></blockquote>\n\n"
                f"🕵️ <b>Firma:</b> <i>Secreto Anónimo</i>"
            )
            if target_group_id:
                send_telegram_msg(
                    chat_id=target_group_id,
                    text=card_msg,
                    button_text="💌 Enviar Confesión Anónima",
                    button_url=_bot_url("confesiones"),
                    message_thread_id=message_thread_id if is_group else None,
                )
            if not is_group:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=f"✅ Tu <b>Confesión Anónima #{item['id']}</b> fue publicada en el grupo sin revelar tu nombre.",
                )
            return

        # ==============================================================
        # COMANDO: /quienes (/identidad, /historial, /whois) — Detector de cambios de @usuario y nombre
        # ==============================================================
        if text.startswith(('/quienes', '/quien_es', '/identidad', '/historial', '/whois', '!quienes')):
            parts_q = raw_text.split(None, 1)
            arg_q = parts_q[1].strip() if len(parts_q) > 1 else ''
            reply_q = msg.get('reply_to_message')
            card_id = None

            if reply_q and reply_q.get('from') and not reply_q['from'].get('is_bot') and not arg_q:
                rf = reply_q['from']
                rf_uid = rf.get('id')
                if rf_uid:
                    store.track_member_identity(rf_uid, username=rf.get('username') or '', first_name=rf.get('first_name') or '')
                    card_id = store.build_member_identity_card(rf_uid)
            elif arg_q:
                card_id = store.find_member_identity_by_query(arg_q)
            else:
                store.track_member_identity(user_id, username=username or '', first_name=first_name)
                card_id = store.build_member_identity_card(user_id)

            if not card_id:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=(
                        f"🕵️‍♂️ No se encontró ningún miembro con <b>{py_html.escape(arg_q)}</b>.\n"
                        f"<i>Puedes buscar por su @usuario actual, un @usuario antiguo, nombre de Idol o responder directamente a un mensaje suyo con <code>/quienes</code>.</i>"
                    ),
                    message_thread_id=message_thread_id,
                )
                return

            prev_h = card_id.get('previous_handles') or []
            prev_n = card_id.get('previous_names') or []
            hist_list = card_id.get('history') or []
            age_info = card_id.get('account_age') or {}

            lines_id = [
                "🕵️‍♂️ <b>HISTORIAL DE IDENTIDAD — CELESTIA</b>",
                "━━━━━━━━━━━━━━━━━━━━",
                f"👤 <b>Usuario actual:</b> <b>{py_html.escape(card_id['handle'])}</b>"
                + (f" ({py_html.escape(card_id['first_name'])})" if card_id.get('first_name') else ""),
                f"🆔 <b>ID de Telegram:</b> <code>{card_id['tg_id']}</code>",
                f"🏷️ <b>Rol:</b> {py_html.escape(card_id['role_label'])}",
            ]
            if card_id.get('idols_str'):
                lines_id.append(f"🎀 <b>Idol(s):</b> {py_html.escape(card_id['idols_str'])}")
            if age_info.get('badge_text'):
                lines_id.append(f"📅 <b>Antigüedad de cuenta:</b> {py_html.escape(age_info['badge_text'])}")

            lines_id.append("━━━━━━━━━━━━━━━━━━━━")
            if prev_h:
                lines_id.append("🔄 <b>@usuarios anteriores:</b> " + ", ".join(f"<code>{py_html.escape(h)}</code>" for h in prev_h))
            else:
                lines_id.append("🔄 <b>@usuarios anteriores:</b> <i>Sin cambios de @usuario registrados</i>")

            if prev_n:
                lines_id.append("📝 <b>Nombres anteriores:</b> " + ", ".join(py_html.escape(n) for n in prev_n))

            if hist_list:
                lines_id.append("\n📜 <b>Últimos cambios detectados:</b>")
                for ev in hist_list[:6]:
                    icon_ev = "＠" if ev.get('kind') == 'username' else "✏️"
                    lines_id.append(
                        f"  {icon_ev} <code>{py_html.escape(str(ev.get('old', '')))}</code> ➜ "
                        f"<b>{py_html.escape(str(ev.get('new', '')))}</b> <i>({py_html.escape(str(ev.get('date', '')))})</i>"
                    )

            send_telegram_msg(
                chat_id=chat_id,
                text="\n".join(lines_id),
                message_thread_id=message_thread_id,
            )
            return

        # ==============================================================
        # COMANDOS: /preguntar (/ask) y /responder — Buzón CuriousCat / Ask Celestia
        # ==============================================================
        if text.startswith(('/preguntar', '/pregunta', '/ask', '!ask')):
            parts_ask = raw_text.split(None, 1)
            body_ask = parts_ask[1].strip() if len(parts_ask) > 1 else ''
            reply_ask = msg.get('reply_to_message')

            target_uid = None
            target_label = ''
            question_text = ''

            if reply_ask and reply_ask.get('from') and not reply_ask['from'].get('is_bot') and body_ask:
                rf = reply_ask['from']
                target_uid = rf.get('id')
                rf_handle = f"@{rf.get('username')}" if rf.get('username') else (rf.get('first_name') or 'Miembro')
                rf_idols = list(IdolProfile.objects.filter(telegram_user_id=target_uid).values_list('stage_name', flat=True)) if target_uid else []
                target_label = f"{rf_idols[0]} ({rf_handle})" if rf_idols else rf_handle
                question_text = body_ask
            elif body_ask:
                sub_parts = body_ask.split(None, 1)
                if len(sub_parts) == 2:
                    cand_target = store.find_member_identity_by_query(sub_parts[0])
                    if cand_target:
                        target_uid = cand_target['tg_id']
                        t_idols = cand_target.get('idols') or []
                        target_label = f"{t_idols[0]} ({cand_target['handle']})" if t_idols else cand_target['handle']
                        question_text = sub_parts[1].strip()

            if not target_uid or len(question_text) < 3:
                ask_url = (
                    _bot_url("ask")
                    if is_group
                    else f"{_app_url()}/celestia/portal/?tg_id={user_id}&tg_username={encode_param(handle_real)}&tab=ask"
                )
                send_telegram_msg(
                    chat_id=chat_id,
                    text=(
                        "🔥 <b>Buzón Ask / CuriousCat — Celestia</b>\n\n"
                        "Haz preguntas anónimas a cualquier Idol o miembro del grupo:\n"
                        "• Escribe: <code>/preguntar @usuario ¿Tu pregunta aquí?</code>\n"
                        "• O responde al mensaje de alguien con: <code>/preguntar ¿Tu pregunta?</code>\n"
                        "• O entra al <b>Buzón Ask</b> en la Web App para preguntar y responder."
                    ),
                    button_text="🔥 Abrir Buzón Ask en la App",
                    button_url=ask_url,
                    message_thread_id=message_thread_id,
                )
                return

            if is_group and message_id:
                try:
                    delete_telegram_message(chat_id, message_id)
                except Exception:
                    pass

            my_idols_ask = list(IdolProfile.objects.filter(telegram_user_id=user_id).values_list('stage_name', flat=True))
            asker_disp = f"{my_idols_ask[0]} ({handle_real})" if my_idols_ask else handle_real
            q_item = store.create_ask_question(
                target_tg_id=target_uid,
                target_label=target_label,
                asker_tg_id=user_id,
                asker_label=asker_disp,
                question_text=question_text,
                is_anonymous=True,
            )

            # Avisar por mensaje privado al destinatario
            send_telegram_msg(
                chat_id=target_uid,
                text=(
                    f"🔥 <b>Nueva Pregunta Anónima</b> <i>(#{q_item['id']})</i> ✨\n"
                    f"────────────\n\n"
                    f"<blockquote>❓ <i>«{py_html.escape(q_item['question'])}»</i></blockquote>\n\n"
                    f"💬 Responde desde el Portal o escribe aquí:\n"
                    f"<code>/responder {q_item['id']} Tu respuesta aquí</code>"
                ),
                button_text="🔥 Responder en mi Buzón Ask",
                button_url=f"{_app_url()}/celestia/portal/?tg_id={target_uid}&tab=ask",
            )

            # Aviso en el grupo para que sepa que tiene pregunta pendiente
            target_group_id = getattr(settings, 'TELEGRAM_GROUP_ID', None) or (chat_id if is_group else None)
            if target_group_id:
                send_telegram_msg(
                    chat_id=target_group_id,
                    text=(
                        f"🔥 <b>ASK CELESTIA · NUEVA PREGUNTA</b> <i>(#{q_item['id']})</i>\n"
                        f"────────────\n\n"
                        f"🎯 <b>Para:</b> <b>{py_html.escape(target_label)}</b>\n\n"
                        f"<blockquote>🎭 <i>«{py_html.escape(q_item['question'])}»</i></blockquote>\n\n"
                        f"💬 <i>Responde con <code>/responder {q_item['id']} tu respuesta</code> o desde el Portal.</i>"
                    ),
                    button_text="🔥 Abrir Buzón Ask",
                    button_url=_bot_url("ask"),
                    message_thread_id=message_thread_id if is_group else None,
                )
            if not is_group:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=f"✅ Tu pregunta anónima <b>#{q_item['id']}</b> fue enviada a <b>{py_html.escape(target_label)}</b>.",
                )
            return

        if text.startswith(('/responder', '/ans')):
            parts_ans = raw_text.split(None, 2)
            if len(parts_ans) < 3 or not parts_ans[1].lstrip('#').isdigit():
                send_telegram_msg(
                    chat_id=chat_id,
                    text="ℹ️ Uso: <code>/responder &lt;número_de_pregunta&gt; &lt;tu respuesta&gt;</code> (ejemplo: <code>/responder 1 Claro que sí</code>)",
                    message_thread_id=message_thread_id,
                )
                return
            qid_num = int(parts_ans[1].lstrip('#'))
            ans_body = parts_ans[2].strip()
            answered_item, err_msg = store.answer_ask_question(qid_num, user_id, ans_body, is_mod=_is_staff_id(user_id))
            if not answered_item:
                send_telegram_msg(chat_id=chat_id, text=f"⚠️ {py_html.escape(err_msg)}", message_thread_id=message_thread_id)
                return

            from_who = "🎭 Pregunta Anónima" if answered_item.get('is_anonymous', True) else f"👤 Pregunta de {py_html.escape(answered_item.get('asker_label', 'Miembro'))}"
            qa_card = (
                f"🔥 <b>ASK CELESTIA · RESPONDIDA</b> <i>(#{answered_item['id']})</i> ✨\n"
                f"────────────\n\n"
                f"🎀 <b>Responde:</b> <b>{py_html.escape(answered_item['target_label'])}</b>\n"
                f"{from_who}:\n"
                f"<blockquote><i>«{py_html.escape(answered_item['question'])}»</i></blockquote>\n\n"
                f"💬 <b>Respuesta</b>\n"
                f"<blockquote><b>«{py_html.escape(answered_item['answer'])}»</b></blockquote>\n\n"
                f"💡 <i>Pregunta en anónimo con <code>/preguntar @usuario</code> o desde el Portal.</i>"
            )
            target_group_id = getattr(settings, 'TELEGRAM_GROUP_ID', None) or (chat_id if is_group else None)
            if target_group_id:
                send_telegram_msg(
                    chat_id=target_group_id,
                    text=qa_card,
                    button_text="🔥 Hacer una Pregunta Anónima",
                    button_url=_bot_url("ask"),
                    message_thread_id=message_thread_id if is_group else None,
                )
            if not is_group:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=f"✅ Tu respuesta a la pregunta <b>#{answered_item['id']}</b> fue publicada en el grupo.",
                )
            return

        # ==============================================================
        # COMANDOS DE DINÁMICAS DE ROL: /reto, /verdad, /ship
        # ==============================================================
        # ==============================================================
        # COMANDOS DE ACCIÓN / CONTACTO EN ROL CON GIF ANIMADO Y CONTADOR
        # ==============================================================
        rp_cmd_map = {
            '/besar': 'besar', '/beso': 'besar', '/kiss': 'besar', '!besar': 'besar',
            '/morder': 'morder', '/mordisco': 'morder', '/bite': 'morder', '!morder': 'morder',
            '/abrazar': 'abrazar', '/abrazo': 'abrazar', '/hug': 'abrazar', '!abrazar': 'abrazar',
            '/acorralar': 'acorralar', '/pin': 'acorralar', '!acorralar': 'acorralar',
            '/seducir': 'seducir', '/provocar': 'seducir', '/coquetear': 'seducir', '!seducir': 'seducir',
            '/susurrar': 'susurrar', '/susurro': 'susurrar', '!susurrar': 'susurrar',
            '/nalgada': 'nalgada', '/spank': 'nalgada', '/azotar': 'nalgada', '!nalgada': 'nalgada',
            '/acariciar': 'acariciar', '/caricia': 'acariciar', '/pat': 'acariciar', '/mimar': 'acariciar', '!acariciar': 'acariciar',
        }

        # Gestión rápida de GIFs personalizados por Staff (/addgif <acción> respondiendo a un GIF)
        if text.startswith(('/addgif', '/setgif')):
            if not _is_staff_id(user_id):
                send_telegram_msg(chat_id=chat_id, text="⚠️ Solo el Admin o Staff puede guardar GIFs personalizados.", message_thread_id=message_thread_id)
                return
            tokens_g = raw_text.split()
            raw_act = tokens_g[1].lower().lstrip('/') if len(tokens_g) > 1 else ''
            norm_act = rp_cmd_map.get(f"/{raw_act}", raw_act)
            if norm_act not in store.RP_INTERACTION_CATALOG:
                valid_keys = ", ".join(store.RP_INTERACTION_CATALOG.keys())
                send_telegram_msg(
                    chat_id=chat_id,
                    text=(
                        f"🎬 <b>Guardar GIF para Acción</b>\n\n"
                        f"Responde a cualquier GIF en el chat con:\n"
                        f"<code>/addgif besar</code> (o <code>{valid_keys}</code>)\n\n"
                        f"También puedes pasar un enlace directo: <code>/addgif besar https://.../gif.gif</code>"
                    ),
                    message_thread_id=message_thread_id,
                )
                return

            gif_ref = ''
            reply_g = msg.get('reply_to_message') or {}
            if reply_g.get('animation') and reply_g['animation'].get('file_id'):
                gif_ref = reply_g['animation']['file_id']
            elif reply_g.get('video') and reply_g['video'].get('file_id'):
                gif_ref = reply_g['video']['file_id']
            elif reply_g.get('document') and reply_g['document'].get('file_id'):
                gif_ref = reply_g['document']['file_id']
            elif len(tokens_g) > 2 and tokens_g[2].startswith('http'):
                gif_ref = tokens_g[2].strip()

            if not gif_ref:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=f"⚠️ Responde directamente a un GIF del chat con <code>/addgif {norm_act}</code> o pega una URL válida.",
                    message_thread_id=message_thread_id,
                )
                return

            total_g = store.add_custom_rp_gif(norm_act, gif_ref)
            send_telegram_msg(
                chat_id=chat_id,
                text=f"✅ <b>GIF guardado para /{norm_act}</b> ({total_g} GIF(s) personalizados activos para esta acción).",
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/cleargifs', '/delgifs')):
            if not _is_staff_id(user_id):
                return
            tokens_c = raw_text.split()
            raw_act = tokens_c[1].lower().lstrip('/') if len(tokens_c) > 1 else 'all'
            norm_act = rp_cmd_map.get(f"/{raw_act}", raw_act)
            store.clear_custom_rp_gifs(norm_act)
            lbl_c = "todas las acciones" if norm_act == 'all' else f"/{norm_act}"
            send_telegram_msg(
                chat_id=chat_id,
                text=f"🧹 Se restauraron los GIFs por defecto para <b>{lbl_c}</b>.",
                message_thread_id=message_thread_id,
            )
            return

        first_token_cmd = text.split()[0].split('@')[0] if text.split() else ''
        if first_token_cmd in rp_cmd_map:
            act_key = rp_cmd_map[first_token_cmd]
            my_idols_rp = list(IdolProfile.objects.filter(telegram_user_id=user_id).values_list('stage_name', flat=True))
            actor_disp = f"{my_idols_rp[0]} ({handle_real})" if my_idols_rp else handle_real

            target_disp = ''
            parts_rp = raw_text.split(None, 1)
            reply_rp = msg.get('reply_to_message')
            if len(parts_rp) > 1 and parts_rp[1].strip():
                target_disp = parts_rp[1].strip()[:60]
            elif reply_rp and reply_rp.get('from') and not reply_rp['from'].get('is_bot'):
                rf = reply_rp['from']
                rf_uid = rf.get('id')
                rf_handle = f"@{rf.get('username')}" if rf.get('username') else (rf.get('first_name') or 'Miembro')
                rf_idols = list(IdolProfile.objects.filter(telegram_user_id=rf_uid).values_list('stage_name', flat=True)) if rf_uid else []
                target_disp = f"{rf_idols[0]} ({rf_handle})" if rf_idols else rf_handle
            else:
                picked_t = store._pick_random_members(1, exclude_tg_id=user_id)[0]
                target_disp = picked_t['display']

            rp_res = store.execute_rp_interaction(act_key, actor_disp, target_disp)
            caption_html = (
                f"{rp_res['title']}\n"
                f"────────────\n\n"
                f"<blockquote>{rp_res['narrative_html']}</blockquote>\n\n"
                f"📊 <i>Contador: <b>{rp_res['action_count']} {rp_res['action_noun']}</b> ({rp_res['total_count']} en total)</i>"
            )
            send_telegram_animation(
                chat_id=chat_id,
                animation=rp_res.get('gif_url'),
                fallback_animation=rp_res.get('fallback_gif_url'),
                caption=caption_html,
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/reto', '!reto', '/verdad', '!verdad')):
            rv_kind = 'verdad' if text.startswith(('/verdad', '!verdad')) else 'reto'
            target_label = handle_real
            target_uid_rv = user_id
            rv_level = 'picante'
            reply_msg = msg.get('reply_to_message')
            parts_rv = raw_text.split()
            arg_tokens = []
            for tok in parts_rv[1:]:
                low_t = tok.strip().lower()
                if low_t in ('suave', 'picante', 'extremo'):
                    rv_level = low_t
                else:
                    arg_tokens.append(tok)
            if arg_tokens:
                target_label = " ".join(arg_tokens).strip()[:60]
                target_uid_rv = 0
            elif reply_msg and reply_msg.get('from') and not reply_msg['from'].get('is_bot'):
                rf = reply_msg['from']
                target_label = f"@{rf.get('username')}" if rf.get('username') else (rf.get('first_name') or target_label)
                target_uid_rv = int(rf.get('id') or 0)
            g_rv = store.create_rv_game(
                rv_kind,
                target_label=target_label,
                target_uid=target_uid_rv,
                level=rv_level,
                creator_uid=user_id,
            )
            txt_rv, kb_rv = store.render_rv_game_payload(g_rv)
            send_telegram_msg(
                chat_id=chat_id,
                text=txt_rv,
                inline_keyboard=kb_rv,
                message_thread_id=message_thread_id,
            )
            return

        # ==============================================================
        # COMANDOS DE JUEGOS RANDOM Y PAREJA DEL DÍA (/parejadeldia, /juegos, /match, /kmb, /botella, /boda, /duelo, /oraculo)
        # ==============================================================
        if text.startswith(('/casino', '/jugar')):
            w_cas = store.get_casino_wallet(user_id, display_name=handle_real)
            chips_n = int(w_cas.get('chips') or 0)
            bonus_hint = " · 🎁 <i>Bono diario listo</i>" if w_cas.get('can_daily') else ""
            if is_group:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=(
                        f"🎰 <b>Casino Celestia (Ocio)</b>\n"
                        f"🪙 <b>Saldo de {py_html.escape(handle_real)}:</b> <b>{chips_n:,} fichas</b>{bonus_hint}\n"
                        f"<i>Slots · Blackjack 21 · Ruleta · Dado · Ranking en la Mini App (cero spam).</i>"
                    ),
                    button_text="🎰 Abrir Casino Celestia",
                    button_url=_bot_url("casino"),
                    message_thread_id=message_thread_id,
                )
            else:
                cas_url = f"{_app_url()}/celestia/casino/?tg_id={user_id}&tg_username={encode_param(handle_real)}"
                send_telegram_msg(
                    chat_id=chat_id,
                    text=(
                        f"🎰 <b>Casino Celestia (Ocio)</b>\n\n"
                        f"🪙 <b>Tu saldo actual:</b> <b>{chips_n:,} fichas</b>{bonus_hint}\n"
                        f"Toca el botón inferior para jugar Tragamonedas, Blackjack 21, Ruleta, Dado o Buscaminas:"
                    ),
                    button_text="🎰 Entrar al Casino",
                    button_url=cas_url,
                )
            return

        if text.startswith(('/topcasino', '/rankingcasino')):
            lb_c = store.get_casino_leaderboard(limit=10)
            if not lb_c:
                txt_lb = "🎰 <b>Top Casino Celestia</b>\n\nTodavía nadie ha estrenado las mesas. ¡Usa <code>/casino</code> y reclama tus 1,000 fichas gratis!"
            else:
                medals = ['🥇', '🥈', '🥉']
                rows_lb = []
                for idx_c, r_c in enumerate(lb_c):
                    mk = medals[idx_c] if idx_c < 3 else f"<b>{idx_c+1}.</b>"
                    rows_lb.append(
                        f"{mk} <b>{py_html.escape(r_c['name'])}</b> — <b>{r_c['chips']:,}</b> fichas "
                        f"<i>(récord +{r_c['biggest_win']:,})</i>"
                    )
                txt_lb = (
                    "🎰 <b>TOP CASINO CELESTIA (OCIO)</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    + "\n".join(rows_lb)
                )
            cas_btn_url = _bot_url("casino") if is_group else f"{_app_url()}/celestia/casino/?tg_id={user_id}&tg_username={encode_param(handle_real)}"
            send_telegram_msg(
                chat_id=chat_id,
                text=txt_lb,
                button_text="🎰 Abrir Casino Celestia",
                button_url=cas_btn_url,
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/juegos', '/dinamicas', '/dinámicas', '!juegos')):
            cfg_dc = store.get_daily_couple_config()
            hr_lbl = cfg_dc.get('target_hour', '14:00')
            _send_ephemeral_if_group(
                chat_id,
                (
                    "🎮 <b>JUEGOS Y DINÁMICAS — CELESTIA</b> ✨\n"
                    "<i>Interactivos con botones en cualquier topic del grupo:</i>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    f"💘 <code>/parejadeldia</code> — Pareja Oficial del Día ({py_html.escape(hr_lbl)})\n"
                    "📰 <code>/dispatch</code> — Exclusiva Dispatch (reacciona, confirma o desmiente)\n"
                    "💞 <code>/ship</code> · 🏆 <code>/topships</code> — Compatibilidad, nombre y ranking semanal\n"
                    "💍 <code>/boda</code> · <code>/parejas</code> · <code>/divorcio</code> — Propuesta real y registro\n"
                    "⚔️ <code>/duelo</code> — Duelo con votación en vivo y revancha\n"
                    "💋 <code>/kmb</code> · 🥂 <code>/match</code> · 🍾 <code>/botella</code>\n"
                    "🎲 <code>/reto</code> · <code>/verdad</code> <i>(suave/picante/extremo)</i> · 🔮 <code>/oraculo</code>\n"
                    "🎰 <code>/casino</code> · 💌 <code>/confesar</code>\n"
                    "💋 <b>Acciones RP:</b> <code>/besar</code> · <code>/morder</code> · <code>/abrazar</code> · <code>/acorralar</code> · <code>/seducir</code>"
                ),
                in_group_flag=is_group,
                delay_sec=75,
                owner_uid=user_id,
                thread_id=message_thread_id,
            )
            return

        if text.startswith(('/parejadeldia', '/pareja_del_dia', '/cupido')) or text in ('/pareja', f'/pareja@{getattr(settings, "TELEGRAM_BOT_USERNAME", "CelestiaKpop_bot").lower()}'):
            parts_dc = raw_text.split()
            arg_dc = parts_dc[1].strip().lower() if len(parts_dc) > 1 else ''
            force_new = False
            if arg_dc in ('nuevo', 'nueva', 'sortear', 'reroll', 'reset'):
                u_role = UserRole.objects.filter(telegram_id=user_id).first()
                is_staff_user = (str(user_id) == ADMIN_TG_ID) or bool(u_role and (u_role.is_admin or u_role.is_moderator))
                if is_staff_user:
                    force_new = True
            couple = store.get_or_draw_daily_couple(force_new=force_new)
            msg_html, kb_dc = store.build_daily_couple_payload(couple, is_auto=force_new)
            send_telegram_msg(
                chat_id=chat_id,
                text=msg_html,
                inline_keyboard=kb_dc,
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/dispatch', '/chisme', '/rumor', '/paparazzi', '!dispatch')):
            parts_dp = raw_text.split()
            reply_dp = msg.get('reply_to_message')
            dp_a = None
            dp_b = None
            uid_a_dp = 0
            uid_b_dp = 0

            def _resolve_handle_uid(tok_str):
                t_c = (tok_str or '').strip()
                if t_c.startswith('@') and len(t_c) > 1:
                    cl = t_c.lstrip('@').lower()
                    fp = (
                        UserProfile.objects.filter(username__iexact=f"@{cl}").first()
                        or UserProfile.objects.filter(username__iexact=cl).first()
                    )
                    if fp:
                        return int(fp.telegram_user_id), (fp.username or t_c)
                return 0, t_c[:50]

            if len(parts_dp) >= 3:
                uid_a_dp, dp_a = _resolve_handle_uid(parts_dp[1])
                uid_b_dp, dp_b = _resolve_handle_uid(" ".join(parts_dp[2:]))
            elif len(parts_dp) == 2 and parts_dp[1].strip().lower() not in ('random', 'azar'):
                my_idols_dp = list(IdolProfile.objects.filter(telegram_user_id=user_id).values_list('stage_name', flat=True))
                dp_a = f"{my_idols_dp[0]} ({handle_real})" if my_idols_dp else handle_real
                uid_a_dp = user_id
                uid_b_dp, dp_b = _resolve_handle_uid(parts_dp[1])
            elif reply_dp and reply_dp.get('from') and not reply_dp['from'].get('is_bot'):
                rf = reply_dp['from']
                my_idols_dp = list(IdolProfile.objects.filter(telegram_user_id=user_id).values_list('stage_name', flat=True))
                dp_a = f"{my_idols_dp[0]} ({handle_real})" if my_idols_dp else handle_real
                uid_a_dp = user_id
                uid_b_dp = int(rf.get('id') or 0)
                dp_b = f"@{rf.get('username')}" if rf.get('username') else (rf.get('first_name') or 'Miembro')

            dp_g = store.create_dispatch_game(
                name_a=dp_a,
                name_b=dp_b,
                uid_a=uid_a_dp,
                uid_b=uid_b_dp,
                save_history=True,
            )
            txt_dp, kb_dp = store.render_dispatch_game_payload(dp_g)
            send_telegram_msg(
                chat_id=chat_id,
                text=txt_dp,
                inline_keyboard=kb_dp,
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/match', '/cita', '!match')):
            parts_m = raw_text.split()
            is_random_pair = len(parts_m) > 1 and parts_m[1].strip().lower() in ('random', 'azar', 'todos')
            my_idols_m = list(IdolProfile.objects.filter(telegram_user_id=user_id).values_list('stage_name', flat=True))
            req_display = f"{my_idols_m[0]} ({handle_real})" if my_idols_m else handle_real
            g_m = store.create_match_game(
                requester_label=req_display,
                requester_tg_id=user_id,
                random_pair=is_random_pair,
            )
            txt_m, kb_m = store.render_match_game_payload(g_m)
            send_telegram_msg(
                chat_id=chat_id,
                text=txt_m,
                inline_keyboard=kb_m,
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/kmb', '/besoboda', '/bmb', '!kmb')):
            g_k = store.create_kmb_game(user_id, handle_real)
            txt_k, kb_k = store.render_kmb_game_payload(g_k)
            send_telegram_msg(
                chat_id=chat_id,
                text=txt_k,
                inline_keyboard=kb_k,
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/botella', '/ruleta', '!botella')):
            g_b = store.create_bottle_game(handle_real, from_uid=user_id)
            txt_b, kb_b = store.render_bottle_game_payload(g_b)
            send_telegram_msg(
                chat_id=chat_id,
                text=txt_b,
                inline_keyboard=kb_b,
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/boda', '/casar', '!boda')):
            parts_w = raw_text.split()
            reply_w = msg.get('reply_to_message')
            w_a = None
            w_b = None
            target_uid_w = 0
            target_lbl_w = ''
            if len(parts_w) >= 3:
                w_a = parts_w[1].strip()[:50]
                w_b = " ".join(parts_w[2:]).strip()[:50]
            elif len(parts_w) == 2:
                w_a = handle_real
                raw_target_w = parts_w[1].strip()[:50]
                w_b = raw_target_w
                if raw_target_w.startswith('@') and len(raw_target_w) > 1:
                    cl_w = raw_target_w.lstrip('@').lower()
                    fp_w = (
                        UserProfile.objects.filter(username__iexact=f"@{cl_w}").first()
                        or UserProfile.objects.filter(username__iexact=cl_w).first()
                    )
                    if fp_w and int(fp_w.telegram_user_id) != user_id:
                        target_uid_w = int(fp_w.telegram_user_id)
                        target_lbl_w = fp_w.username or raw_target_w
                        w_b = target_lbl_w
            elif reply_w and reply_w.get('from') and not reply_w['from'].get('is_bot'):
                rf = reply_w['from']
                w_a = handle_real
                w_b = f"@{rf.get('username')}" if rf.get('username') else (rf.get('first_name') or 'Miembro')
                rf_uid = int(rf.get('id') or 0)
                if rf_uid > 0 and rf_uid != user_id:
                    target_uid_w = rf_uid
                    target_lbl_w = w_b

            if target_uid_w > 0:
                my_mar = store.get_user_marriage(user_id)
                if my_mar:
                    send_telegram_msg(
                        chat_id=chat_id,
                        text=f"💍 Ya tienes un matrimonio activo con <b>{py_html.escape(my_mar['partner_name'])}</b>.\nUsa <code>/divorcio</code> primero si quieres volver a casarte.",
                        message_thread_id=message_thread_id,
                    )
                    return
                t_mar = store.get_user_marriage(target_uid_w)
                if t_mar:
                    send_telegram_msg(
                        chat_id=chat_id,
                        text=f"💍 <b>{py_html.escape(target_lbl_w)}</b> ya está casad@ con <b>{py_html.escape(t_mar['partner_name'])}</b> en Celestia.",
                        message_thread_id=message_thread_id,
                    )
                    return

            g_w = store.create_wedding_game(
                proposer_uid=user_id,
                proposer_label=handle_real,
                target_uid=target_uid_w,
                target_label=target_lbl_w,
                name_a=w_a,
                name_b=w_b,
            )
            txt_w, kb_w = store.render_wedding_game_payload(g_w)
            send_telegram_msg(
                chat_id=chat_id,
                text=txt_w,
                inline_keyboard=kb_w,
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/parejas', '/matrimonios', '/casados', '!parejas')):
            mar_list = store.list_all_marriages(limit=25)
            lines_m = [
                "💍 <b>PAREJAS CASADAS OFICIALES — CELESTIA</b> ✨",
                "────────────",
            ]
            if mar_list:
                for idx_m, m_it in enumerate(mar_list, 1):
                    dt_p = f" · <i>{py_html.escape(m_it.get('date_pretty', ''))}</i>" if m_it.get('date_pretty') else ""
                    lines_m.append(
                        f"{idx_m}. ❤️ <b>{py_html.escape(m_it.get('name_a', ''))}</b> × <b>{py_html.escape(m_it.get('name_b', ''))}</b>{dt_p}"
                    )
                lines_m.append("\n<i>Proponle boda a alguien con <code>/boda @usuario</code> o respondiendo a su mensaje.</i>")
            else:
                lines_m.append("<i>Todavía no hay matrimonios oficiales registrados. ¡Sé la primera pareja respondiendo a alguien con <code>/boda</code>!</i>")
            _send_ephemeral_if_group(
                chat_id,
                "\n".join(lines_m),
                in_group_flag=is_group,
                delay_sec=75,
                owner_uid=user_id,
                thread_id=message_thread_id,
            )
            return

        if text.startswith(('/divorcio', '/divorciar', '!divorcio')):
            div_m, err_div = store.divorce_user_marriage(user_id, actor_label=handle_real)
            if err_div:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=f"💔 {py_html.escape(err_div)}",
                    message_thread_id=message_thread_id,
                )
                return
            dp_div = store.create_dispatch_game(
                name_a=div_m.get('name_a'),
                name_b=div_m.get('name_b'),
                uid_a=div_m.get('uid_a', 0),
                uid_b=div_m.get('uid_b', 0),
                custom_text=(
                    f"¡DIVORCIO RELÁMPAGO EN CELESTIA! {div_m.get('name_a')} y {div_m.get('name_b')} "
                    f"acaban de firmar oficialmente su separación ante todo el grupo 💔"
                ),
                save_history=True,
            )
            txt_dp_d, kb_dp_d = store.render_dispatch_game_payload(dp_div)
            send_telegram_msg(
                chat_id=chat_id,
                text=txt_dp_d,
                inline_keyboard=kb_dp_d,
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/duelo', '/versus', '/vs', '!duelo')):
            parts_d = raw_text.split()
            reply_d = msg.get('reply_to_message')
            d_a = None
            d_b = None
            uid_a_d = 0
            uid_b_d = 0

            def _resolve_duel_uid(tok_str):
                t_c = (tok_str or '').strip()
                if t_c.startswith('@') and len(t_c) > 1:
                    cl = t_c.lstrip('@').lower()
                    fp = (
                        UserProfile.objects.filter(username__iexact=f"@{cl}").first()
                        or UserProfile.objects.filter(username__iexact=cl).first()
                    )
                    if fp:
                        return int(fp.telegram_user_id), (fp.username or t_c)
                return 0, t_c[:50]

            if len(parts_d) >= 3:
                uid_a_d, d_a = _resolve_duel_uid(parts_d[1])
                uid_b_d, d_b = _resolve_duel_uid(" ".join(parts_d[2:]))
            elif len(parts_d) == 2:
                d_a = handle_real
                uid_a_d = user_id
                uid_b_d, d_b = _resolve_duel_uid(parts_d[1])
            elif reply_d and reply_d.get('from') and not reply_d['from'].get('is_bot'):
                rf = reply_d['from']
                d_a = handle_real
                uid_a_d = user_id
                uid_b_d = int(rf.get('id') or 0)
                d_b = f"@{rf.get('username')}" if rf.get('username') else (rf.get('first_name') or 'Rival')

            g_dl = store.create_duel_game(
                name_a=d_a,
                name_b=d_b,
                uid_a=uid_a_d,
                uid_b=uid_b_d,
                creator_uid=user_id,
            )
            txt_dl, kb_dl = store.render_duel_game_payload(g_dl)
            send_telegram_msg(
                chat_id=chat_id,
                text=txt_dl,
                inline_keyboard=kb_dl,
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/oraculo', '/oráculo', '/destino', '/bola8', '!oraculo')):
            parts_o = raw_text.split(None, 1)
            q_txt = parts_o[1].strip() if len(parts_o) > 1 else ''
            g_o = store.create_oracle_game(handle_real, question_text=q_txt, asker_uid=user_id)
            txt_o, kb_o = store.render_oracle_game_payload(g_o)
            send_telegram_msg(
                chat_id=chat_id,
                text=txt_o,
                inline_keyboard=kb_o,
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith(('/topships', '/topship', '!topships')):
            txt_ts, _ = store.build_top_ships_payload(limit=10)
            _send_ephemeral_if_group(
                chat_id,
                txt_ts,
                in_group_flag=is_group,
                delay_sec=75,
                owner_uid=user_id,
                thread_id=message_thread_id,
            )
            return

        if text.startswith(('/ship', '/pareja', '!ship')):
            parts = raw_text.split()
            reply_msg = msg.get('reply_to_message')
            name_a = handle_real
            name_b = ''
            if len(parts) >= 3:
                name_a = parts[1].strip()[:50]
                name_b = " ".join(parts[2:]).strip()[:50]
            elif len(parts) == 2:
                name_b = parts[1].strip()[:50]
            elif reply_msg and reply_msg.get('from') and not reply_msg['from'].get('is_bot'):
                rf = reply_msg['from']
                name_b = f"@{rf.get('username')}" if rf.get('username') else (rf.get('first_name') or 'Mystery Idol')

            if not name_b:
                picked_s = store._pick_random_members(1, exclude_tg_id=user_id, prefer_active=True)
                if picked_s and picked_s[0].get('display'):
                    name_b = picked_s[0]['display']
                else:
                    all_idols = list(IdolProfile.objects.values_list('stage_name', flat=True)[:30])
                    if all_idols:
                        import random as _rnd
                        name_b = _rnd.choice(all_idols)
                    else:
                        send_telegram_msg(
                            chat_id=chat_id,
                            text="💘 Uso: <code>/ship @persona1 @persona2</code> (o responde al mensaje de alguien con <code>/ship</code>).",
                            message_thread_id=message_thread_id,
                        )
                        return

            g_s = store.create_ship_game(name_a, name_b, creator_uid=user_id)
            txt_s, kb_s = store.render_ship_game_payload(g_s)
            send_telegram_msg(
                chat_id=chat_id,
                text=txt_s,
                inline_keyboard=kb_s,
                message_thread_id=message_thread_id,
            )
            return

        if text.startswith('/testbienvenida'):
            if not _is_staff_id(user_id):
                send_telegram_msg(
                    chat_id=chat_id,
                    text="🔒 Solo el Staff puede probar la bienvenida.",
                    message_thread_id=message_thread_id,
                )
                return
            arg_parts = text.split(None, 1)
            role_arg = arg_parts[1].strip().lower() if len(arg_parts) > 1 else ''
            ov_role = 'idol' if role_arg in ('idol', 'idols') else ('client' if role_arg in ('cliente', 'client') else None)
            prev_res = store.send_member_welcome(
                chat_id=getattr(settings, 'TELEGRAM_GROUP_ID', None) or chat_id,
                telegram_id=user_id,
                first_name=first_name,
                username=username or '',
                bot_username=getattr(settings, 'TELEGRAM_BOT_USERNAME', 'CelestiaKpop_bot'),
                is_preview=True,
                preview_target_chat_id=user_id,
                override_role=ov_role,
            )
            if is_group:
                send_telegram_msg(
                    chat_id=chat_id,
                    text="🧪 Te envié la vista previa de la bienvenida a tu chat privado con el bot." if prev_res.get('ok') else "⚠️ Abre primero un chat privado con el bot para recibir la vista previa.",
                    message_thread_id=message_thread_id,
                )
            elif not prev_res.get('ok'):
                send_telegram_msg(chat_id=chat_id, text="⚠️ No pude enviar la vista previa. Revisa la URL del banner/GIF configurado.")
            return

        if text.startswith(('/reglas', '/guia', '/normas')):
            rules = guide_cfg.get('rules') or []
            rules_lines = [f"{idx+1}. {py_html.escape(r)}" for idx, r in enumerate(rules[:10])]
            if len(rules_lines) > 5:
                rules_body = "<blockquote expandable>" + "\n".join(rules_lines) + "</blockquote>"
            elif rules_lines:
                rules_body = "\n".join("  " + ln for ln in rules_lines)
            else:
                rules_body = "Consulta la guía completa en el Portal."
            msg_txt = f"📖 <b>Normas Oficiales — Celestia</b>\n\n{rules_body}"
            btn_url = _bot_url("guia") if is_group else f"{_app_url()}/celestia/portal/?tg_id={user_id}&tab=guia"
            _send_ephemeral_if_group(
                chat_id,
                msg_txt,
                in_group_flag=is_group,
                delay_sec=75,
                owner_uid=user_id,
                button_text="📖 Abrir Guía Interactiva",
                button_url=btn_url,
                thread_id=message_thread_id,
            )
            return

        # ==============================================================
        # COMANDO: /ticket <mensaje> (Solo privado para proteger privacidad)
        # ==============================================================
        if text.startswith('/ticket'):
            if is_group:
                send_telegram_msg(
                    chat_id=chat_id,
                    text="📩 Para enviar un reporte o sugerencia privada al Staff de Celestia, abre el Portal en el botón inferior.",
                    button_text="📩 Abrir Buzón de Tickets",
                    button_url=_bot_url("tickets"),
                    message_thread_id=message_thread_id,
                )
                return
            parts = raw_text.split(None, 1)
            if len(parts) < 2 or len(parts[1].strip()) < 5:
                send_telegram_msg(chat_id=chat_id, text="ℹ️ Uso: <code>/ticket Tu mensaje para el Staff de Celestia</code>")
                return
            t = store.create_ticket(user_id, handle_real, 'duda', parts[1].strip(), is_anonymous=False)
            _notify_staff_tg(
                text=f"📩 <b>Nuevo Ticket #{t['id']} (vía chat)</b>\n👤 {py_html.escape(handle_real)}\n💬 <i>«{py_html.escape(parts[1].strip())}»</i>",
                button_text="🛡️ Atender Ticket",
                button_url=f"{_app_url()}/celestia/staff/?tg_id={{tg_id}}&tab=tickets",
            )
            send_telegram_msg(chat_id=chat_id, text=f"✅ Ticket <b>#{t['id']}</b> enviado al Staff de Celestia.")
            return

        # ==============================================================
        # COMANDO: /seridol, /debut (Autodebut Cliente -> Idol)
        # ==============================================================
        if text.startswith(('/seridol', '/hacermeidol', '/debut', '/quieroseridol')):
            debut_link = (
                _bot_url("debut")
                if is_group
                else f"{_app_url()}/celestia/idols/?tg_id={user_id}&tg_username={encode_param(handle_real)}&debut=1"
            )
            my_idols_list = list(IdolProfile.objects.filter(telegram_user_id=user_id).values_list('stage_name', flat=True))
            is_adm_usr = (str(user_id) == ADMIN_TG_ID)
            if len(my_idols_list) >= 2 and not is_adm_usr:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=(
                        f"🎀 <b>{py_html.escape(first_name)}</b>, ya eres <b>Idol</b> y ocupas tus 2 cupos "
                        f"(<b>{py_html.escape(', '.join(my_idols_list))}</b>).\n"
                        f"Si quieres cambiar de personaje, puedes hacerlo en 1 paso desde la Lista de Idols."
                    ),
                    button_text="🔄 Gestionar mis Idols",
                    button_url=_bot_url("idols") if is_group else f"{_app_url()}/celestia/idols/?tg_id={user_id}&tg_username={encode_param(handle_real)}",
                    message_thread_id=message_thread_id,
                )
            elif len(my_idols_list) == 1:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=(
                        f"🎀 <b>{py_html.escape(first_name)}</b>, ya tienes registrada a <b>{py_html.escape(my_idols_list[0])}</b> "
                        f"y todavía te queda <b>1 cupo libre</b> para llevar una segunda Idol."
                    ),
                    button_text="✨ Registrar mi 2ª Idol",
                    button_url=debut_link,
                    message_thread_id=message_thread_id,
                )
            else:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=(
                        f"🌟 <b>¡Pasa de Cliente a Idol en Celestia!</b>\n\n"
                        f"🥂 ➜ 🎀 <b>{py_html.escape(first_name)}</b>, puedes convertirte en <b>Idol</b> tú mismo/a al instante.\n"
                        f"Solo elige un personaje libre (hasta 2 cupos) y tu cuenta pasará automáticamente a Idol sin esperar al Staff.\n\n"
                        f"💡 <i>Tip: usa <code>/libre Nombre</code> para ver si tu favorita está disponible.</i>"
                    ),
                    button_text="🎀 Convertirme en Idol",
                    button_url=debut_link,
                    message_thread_id=message_thread_id,
                )
            return

        # ==============================================================
        # COMANDO: /ocupadas (Lista de Idols registradas en Celestia)
        # ==============================================================
        is_idols_cmd = (
            text.startswith(('/ocupadas', '/idols_ocupadas', '/idols', '/reparto', '/elenco', '/lista_idols', '/ocupados', '!ocupadas', '.ocupadas'))
            or text in ('ocupadas', 'idols ocupadas', 'lista idols', 'elenco', 'reparto')
        )
        if is_idols_cmd:
            app_link = (
                _bot_url("idols")
                if is_group
                else f"{_app_url()}/celestia/idols/?tg_id={user_id}&tg_username={encode_param(handle_real)}"
            )

            idols_qs = IdolProfile.objects.all().order_by('group', 'stage_name')
            total_idols = idols_qs.count()

            if total_idols == 0:
                _send_ephemeral_if_group(
                    chat_id,
                    (
                        "✨ <b>CELESTIA — LISTA OFICIAL DE IDOLS</b> ✨\n\n"
                        "<i>Todavía no hay Idols registradas en Celestia.</i>"
                    ),
                    in_group_flag=is_group,
                    delay_sec=60,
                    owner_uid=user_id,
                    button_text="🎀 Abrir Lista de Idols",
                    button_url=app_link,
                    thread_id=message_thread_id,
                )
                return

            grouped = defaultdict(list)
            for idol in idols_qs:
                raw_group = (idol.group or '').strip()
                grp_title = raw_group.upper() if raw_group else "SOLISTAS / INDEPENDIENTES"
                grouped[grp_title].append(idol)

            sorted_groups = sorted(grouped.keys(), key=lambda g: ('ZZZ_' if 'SOLISTAS' in g else g))

            use_expandable = (total_idols > 6)
            chunks = []
            body_parts = []
            current_len = 0

            def _flush_idols_chunk(parts_list, is_first, is_last_flag):
                hdr_i = (
                    f"✨ <b>CELESTIA — IDOLS REGISTRADAS ({total_idols})</b> ✨\n━━━━━━━━━━━━━━━━━━━━\n"
                    if is_first else
                    "✨ <b>CELESTIA — IDOLS (Continuación)</b>\n━━━━━━━━━━━━━━━━━━━━\n"
                )
                body_str = "\n".join(parts_list).strip()
                if use_expandable:
                    body_str = f"<blockquote expandable>{body_str}</blockquote>"
                foot_i = (
                    "\n💡 <i>Usa <code>/libre Nombre</code> para consultar disponibilidad o abre el directorio abajo.</i>"
                    if is_last_flag else ""
                )
                return hdr_i + body_str + foot_i

            for grp in sorted_groups:
                idols_in_grp = grouped[grp]
                grp_icon = "🌟" if "SOLISTAS" in grp else "🎀"
                lines_grp = [f"{grp_icon} <b>{py_html.escape(grp)}</b> ({len(idols_in_grp)})"]
                for idol in sorted(idols_in_grp, key=lambda x: x.stage_name.lower()):
                    owner = idol.get_display_owner()
                    lines_grp.append(f"  • <b>{py_html.escape(idol.stage_name)}</b> — {py_html.escape(owner)}")

                group_text = "\n".join(lines_grp) + "\n"
                if body_parts and current_len + len(group_text) > 3200:
                    chunks.append(_flush_idols_chunk(body_parts, is_first=(len(chunks) == 0), is_last_flag=False))
                    body_parts = [group_text]
                    current_len = len(group_text)
                else:
                    body_parts.append(group_text)
                    current_len += len(group_text)

            if body_parts:
                chunks.append(_flush_idols_chunk(body_parts, is_first=(len(chunks) == 0), is_last_flag=True))

            for idx, chunk_text in enumerate(chunks):
                is_last = (idx == len(chunks) - 1)
                _send_ephemeral_if_group(
                    chat_id,
                    chunk_text,
                    in_group_flag=is_group,
                    delay_sec=90,
                    owner_uid=user_id,
                    button_text="🎀 Abrir Directorio Celestia" if is_last else None,
                    button_url=app_link if is_last else None,
                    thread_id=message_thread_id,
                    add_close=is_last,
                )
            return

        # ==============================================================
        # COMANDOS: /start, /id, /menu, /app
        # ==============================================================
        if text.startswith(('/entrevista', '/registro')) or (text.startswith('/start') and ('entrevista' in text.lower() or 'registro' in text.lower())):
            iv_url = _bot_url("entrevista") if is_group else f"{_app_url()}/celestia/entrevista/?tg_id={user_id}&tg_username={encode_param(handle_real)}"
            if is_group:
                send_telegram_msg(
                    chat_id=chat_id,
                    text=(
                        f"📝 <b>Registro y Entrevista — Celestia</b>\n\n"
                        f"Hola, {py_html.escape(first_name)}. Escríbeme por privado para completar tu entrevista (por formulario web o guiada paso a paso en el chat)."
                    ),
                    button_text="📝 Iniciar Entrevista en el Bot",
                    button_url=iv_url,
                    message_thread_id=message_thread_id,
                )
            else:
                iv_kb = [
                    [{'text': '💬 Hacer entrevista aquí en el chat', 'callback_data': 'iv_chat_start'}],
                    [{'text': '🌐 Abrir formulario web', 'url': iv_url}],
                ]
                send_telegram_msg_result(
                    chat_id=chat_id,
                    text=(
                        f"📝 <b>Entrevista de Ingreso — Celestia</b>\n\n"
                        f"Hola, {py_html.escape(first_name)}. Elige cómo prefieres responder tu entrevista:\n"
                        f"• <b>💬 Aquí en el chat:</b> el bot te hace las preguntas una por una.\n"
                        f"• <b>🌐 Formulario web:</b> ves la lista completa de Idols ocupadas y envías en 1 pantalla."
                    ),
                    inline_keyboard=iv_kb,
                )
            return

        if text.startswith(('/start', '/id', '/menu', '/app', 'entrar')):
            # En el grupo oficial: /id y todos los demás comandos funcionan en CUALQUIER topic;
            # pero invocar la Mini App (/start, /app, /menu, entrar) solo se permite en el Topic exclusivo de la App.
            if is_official_group and not text.startswith('/id'):
                allowed_app_topic_raw = (mod_cfg.get('app_topic_id') or '').strip() or str(getattr(settings, 'TELEGRAM_TOPIC_ID', '') or '').strip()
                if mod_cfg.get('app_only_in_topic', True) and allowed_app_topic_raw.isdigit():
                    allowed_tid = int(allowed_app_topic_raw)
                    current_tid = int(message_thread_id) if (message_thread_id and str(message_thread_id).isdigit()) else 0
                    if current_tid != allowed_tid:
                        if message_id:
                            try:
                                delete_telegram_message(chat_id, message_id)
                            except Exception:
                                pass
                        _send_ephemeral_if_group(
                            chat_id,
                            (
                                f"✨ <b>{py_html.escape(first_name)}</b>, los comandos rápidos (<code>/perfil</code>, <code>/top</code>, <code>/idols</code>, <code>/libre</code>, <code>/ship</code>, <code>/reto</code>) "
                                f"funcionan en cualquier topic, pero el acceso a la <b>Mini App</b> se usa en su topic oficial (ID <code>{allowed_tid}</code>) o en tu chat privado con el bot."
                            ),
                            in_group_flag=True,
                            delay_sec=30,
                            owner_uid=user_id,
                            thread_id=message_thread_id,
                            add_close=False,
                        )
                        return

            if not is_group and not text.startswith('/id') and str(user_id) != ADMIN_TG_ID:
                in_grp = is_user_in_group(user_id, force_refresh=True)
                has_role = UserRole.objects.filter(telegram_id=user_id).exists()
                if not in_grp:
                    iv_existing = store.get_interview(user_id)
                    if iv_existing and iv_existing.get('status') == 'approved':
                        inv_link = iv_existing.get('invite_url') or ''
                        if not inv_link:
                            gid_cfg = getattr(settings, 'TELEGRAM_GROUP_ID', None)
                            if gid_cfg:
                                from core.telegram_notify import create_chat_invite_link as _mk_inv
                                lres = _mk_inv(gid_cfg, f"Celestia {user_id}", creates_join_request=False, member_limit=1)
                                if lres.get('ok'):
                                    inv_link = (lres.get('result') or {}).get('invite_link', '')
                                    store.resolve_interview(user_id, 'approved', reviewer=iv_existing.get('reviewer', ''), staff_note=iv_existing.get('staff_note', ''), invite_url=inv_link)
                        if inv_link:
                            send_telegram_msg(
                                chat_id=chat_id,
                                text=(
                                    f"✦ <b>¡Tu entrevista en Celestia está aprobada, {py_html.escape(first_name)}!</b> 🎉\n\n"
                                    f"🔗 <b>Tu enlace personal para entrar al grupo (1 solo uso):</b>\n{inv_link}"
                                ),
                                button_text="✦ Entrar al Grupo Celestia",
                                button_url=inv_link,
                            )
                            return
                    iv_url = f"{_app_url()}/celestia/entrevista/?tg_id={user_id}&tg_username={encode_param(handle_real)}"
                    iv_kb = [
                        [{'text': '💬 Hacer entrevista aquí en el chat', 'callback_data': 'iv_chat_start'}],
                        [{'text': '🌐 Abrir formulario web', 'url': iv_url}],
                    ]
                    send_telegram_msg_result(
                        chat_id=chat_id,
                        text=(
                            f"✦ <b>Bienvenid@ a Celestia, {py_html.escape(first_name)}</b>\n\n"
                            f"Aún no apareces dentro del grupo oficial. Completa tu entrevista rápida para elegir rol (Idol o Cliente) y que el Staff revise tu ingreso:"
                        ),
                        inline_keyboard=iv_kb,
                    )
                    return
                elif not has_role:
                    store.ensure_group_member_registered(user_id, username=username or '', first_name=first_name, is_bot=False)

            start_arg = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ''
            if (not is_group) and (not text.startswith('/id')):
                if start_arg == 'staff' and _is_staff_id(user_id):
                    sh_txt, sh_kb = _build_staff_hub(user_id)
                    send_telegram_msg_result(chat_id=chat_id, text=sh_txt, inline_keyboard=sh_kb)
                    return
                if start_arg in ('', 'entrar', 'menu'):
                    m_txt, m_kb = _build_main_menu(
                        user_id,
                        first_name=first_name,
                        handle_real=handle_real,
                        is_staff_flag=_is_staff_id(user_id),
                    )
                    send_telegram_msg_result(chat_id=chat_id, text=m_txt, inline_keyboard=m_kb)
                    return

            if is_group:
                app_link = _bot_url("menu")
            elif start_arg == 'casino':
                app_link = f"{_app_url()}/celestia/casino/?tg_id={user_id}&tg_username={encode_param(handle_real)}"
            elif start_arg == 'idols':
                app_link = f"{_app_url()}/celestia/idols/?tg_id={user_id}&tg_username={encode_param(handle_real)}"
            elif start_arg in ('debut', 'seridol'):
                app_link = f"{_app_url()}/celestia/idols/?tg_id={user_id}&tg_username={encode_param(handle_real)}&debut=1"
            elif start_arg == 'guia':
                app_link = f"{_app_url()}/celestia/portal/?tg_id={user_id}&tg_username={encode_param(handle_real)}&tab=guia"
            elif start_arg == 'tickets':
                app_link = f"{_app_url()}/celestia/portal/?tg_id={user_id}&tg_username={encode_param(handle_real)}&tab=tickets"
            elif start_arg == 'cumples':
                app_link = f"{_app_url()}/celestia/portal/?tg_id={user_id}&tg_username={encode_param(handle_real)}&tab=cumples"
            elif start_arg in ('estrellas', 'misiones', 'tienda'):
                open_url = f"{_app_url()}/celestia/estrellas/?tg_id={user_id}&tg_username={encode_param(handle_real)}"
                send_telegram_msg(
                    chat_id=chat_id,
                    text="⭐ <b>Centro de Estrellas y Misiones — Celestia</b>\n\nToca el botón inferior para ver tus misiones, reclamar Estrellas y abrir la Tienda de Recompensas:",
                    button_text="⭐ Abrir Estrellas y Tienda",
                    button_url=open_url,
                )
                return
            elif start_arg in ('perfil', 'ranking'):
                app_link = f"{_app_url()}/celestia/portal/?tg_id={user_id}&tg_username={encode_param(handle_real)}&tab=perfil"
            elif start_arg in ('confesiones', 'confesar'):
                app_link = f"{_app_url()}/celestia/portal/?tg_id={user_id}&tg_username={encode_param(handle_real)}&tab=confesiones"
            elif start_arg in ('ask', 'preguntar', 'preguntas'):
                app_link = f"{_app_url()}/celestia/portal/?tg_id={user_id}&tg_username={encode_param(handle_real)}&tab=ask"
            elif start_arg == 'miembros':
                app_link = f"{_app_url()}/celestia/portal/?tg_id={user_id}&tg_username={encode_param(handle_real)}&tab=miembros"
            else:
                app_link = f"{_app_url()}/?tg_id={user_id}&tg_username={encode_param(handle_real)}"

            if text.startswith('/id'):
                extra_diag = ""
                if str(user_id) == ADMIN_TG_ID:
                    from core.telegram_auth import check_group_access_status
                    ok_grp, grp_detail = check_group_access_status()
                    cfg_gid = getattr(settings, 'TELEGRAM_GROUP_ID', 'No configurado')
                    icon_g = "✅" if ok_grp else "❌"
                    extra_diag = (
                        f"\n\n🛡️ <b>Diagnóstico Admin:</b>\n"
                        f"📌 <b>TELEGRAM_GROUP_ID actual:</b> <code>{cfg_gid}</code>\n"
                        f"{icon_g} {py_html.escape(grp_detail)}"
                    )
                id_age = store.estimate_telegram_account_age(user_id)
                texto = (
                    f"🆔 <b>Identificación — Celestia</b>\n\n"
                    f"👤 <b>Nombre:</b> {py_html.escape(first_name)}\n"
                    f"🏷️ <b>Usuario:</b> {py_html.escape(handle_real)}\n"
                    f"🔢 <b>Telegram ID:</b> <code>{user_id}</code>\n"
                    f"📅 <b>Antigüedad estimada:</b> {py_html.escape(id_age['badge_text'])}\n"
                    f"💬 <b>Chat ID:</b> <code>{chat_id}</code>" + (f"\n🧵 <b>Topic ID:</b> <code>{message_thread_id}</code>" if message_thread_id else "") + extra_diag
                )
                btn_txt = "✨ Abrir Celestia"
                _send_ephemeral_if_group(
                    chat_id,
                    texto,
                    in_group_flag=is_group,
                    delay_sec=60,
                    owner_uid=user_id,
                    button_text=btn_txt,
                    button_url=app_link,
                    thread_id=message_thread_id,
                )
                return

            texto = (
                f"✨ <b>¡Hola, {py_html.escape(first_name)}!</b>\n\n"
                f"Abre tu <b>Menú Interactivo de Celestia</b> en privado para gestionar tu perfil, rol, Estrellas, Hiatus o abrir el Portal web:"
            )
            btn_txt = "✨ Abrir mi Menú en el Bot" if is_group else "✨ Abrir Portal Celestia"
            _send_ephemeral_if_group(
                chat_id,
                texto,
                in_group_flag=is_group,
                delay_sec=50,
                owner_uid=user_id,
                button_text=btn_txt,
                button_url=app_link,
                thread_id=message_thread_id,
            )
            return

        # Comando /cancelar en DM para salir de entrevista guiada o editor /midisponible
        if (not is_group) and text.startswith('/cancelar'):
            if store.get_rp_ad_wizard(user_id):
                store.clear_rp_ad_wizard(user_id)
                send_telegram_msg(chat_id=chat_id, text="🔕 Edición de anuncio cancelada. Escribe <code>/midisponible</code> cuando quieras volver.")
                return
            if store.get_iv_chat_session(user_id):
                store.clear_iv_chat_session(user_id)
                send_telegram_msg(chat_id=chat_id, text="🔕 Entrevista guiada cancelada. Cuando gustes volver, escribe <code>/entrevista</code>.")
                return

        # Captura del editor interactivo /midisponible en DM (texto, foto, GIF o archivo de imagen/GIF)
        if (not is_group) and (raw_text or msg.get('photo') or msg.get('animation') or msg.get('document')) and not raw_text.startswith('/'):
            ad_wiz = store.get_rp_ad_wizard(user_id)
            if ad_wiz:
                fld_w = ad_wiz.get('field')
                stg_w = ad_wiz.get('stage_name') or ''
                clean_v = (raw_text or '').strip()
                is_clear = clean_v.lower() in ('borrar', 'ninguno', 'ninguna', 'quitar', 'vaciar', '-')
                saved_ok = False
                if fld_w == 'media':
                    if is_clear:
                        store.save_rp_ad_config(user_id, {'media_type': 'none', 'media_ref': ''}, stage_name=stg_w)
                        saved_ok = True
                    elif msg.get('animation') and (msg.get('animation') or {}).get('file_id'):
                        store.save_rp_ad_config(user_id, {'media_type': 'animation', 'media_ref': msg['animation']['file_id']}, stage_name=stg_w)
                        saved_ok = True
                    elif msg.get('photo'):
                        best_p = msg['photo'][-1]
                        if best_p.get('file_id'):
                            store.save_rp_ad_config(user_id, {'media_type': 'photo', 'media_ref': best_p['file_id']}, stage_name=stg_w)
                            saved_ok = True
                    elif msg.get('document') and (msg.get('document') or {}).get('file_id'):
                        doc_obj = msg['document']
                        doc_mime = (doc_obj.get('mime_type') or '').lower()
                        doc_name = (doc_obj.get('file_name') or '').lower()
                        if doc_mime in ('image/gif', 'video/mp4') or doc_name.endswith(('.gif', '.mp4')):
                            store.save_rp_ad_config(user_id, {'media_type': 'animation', 'media_ref': doc_obj['file_id']}, stage_name=stg_w)
                            saved_ok = True
                        elif doc_mime.startswith('image/') or doc_name.endswith(('.jpg', '.jpeg', '.png', '.webp')):
                            store.save_rp_ad_config(user_id, {'media_type': 'photo', 'media_ref': doc_obj['file_id']}, stage_name=stg_w)
                            saved_ok = True
                        else:
                            send_telegram_msg(chat_id=chat_id, text="⚠️ Ese archivo no es una imagen ni un GIF válido. Envíame una foto, un GIF, una URL HTTPS o escribe <code>borrar</code>.")
                            return
                    elif clean_v.startswith(('http://', 'https://')):
                        is_gif = clean_v.lower().split('?')[0].endswith(('.gif', '.mp4'))
                        store.save_rp_ad_config(user_id, {'media_type': 'animation' if is_gif else 'photo', 'media_ref': clean_v}, stage_name=stg_w)
                        saved_ok = True
                    else:
                        send_telegram_msg(chat_id=chat_id, text="⚠️ Envíame una <b>foto</b>, un <b>GIF</b>, una URL HTTPS o escribe <code>borrar</code> (o <code>/cancelar</code>).")
                        return
                elif fld_w in ('title', 'phrase', 'genres', 'schedule'):
                    val_save = '' if is_clear else clean_v
                    store.save_rp_ad_config(user_id, {fld_w: val_save}, stage_name=stg_w)
                    saved_ok = True

                if saved_ok:
                    store.clear_rp_ad_wizard(user_id)
                    my_idols_w = list(IdolProfile.objects.filter(telegram_user_id=user_id).order_by('stage_name'))
                    m_txt, m_kb, _ = store.build_rp_ad_menu_payload(user_id, idols_list=my_idols_w, selected_stage=stg_w)
                    send_telegram_msg_result(chat_id=chat_id, text="✅ <b>¡Cambio guardado!</b>\n\n" + m_txt, inline_keyboard=m_kb)
                    return

        # Flujo paso a paso de Entrevista Guiada en el chat privado del bot
        if (not is_group) and (raw_text or msg.get('photo')) and not raw_text.startswith('/'):
            iv_sess = store.get_iv_chat_session(user_id)
            if iv_sess:
                step_iv = iv_sess.get('step')
                d_iv = iv_sess.get('data') or {}

                if step_iv == 'idol_name':
                    iname = raw_text.strip()[:60]
                    if len(iname) < 2:
                        send_telegram_msg(chat_id=chat_id, text="⚠️ Escribe el nombre artístico de la Idol que deseas (mínimo 2 caracteres).")
                        return
                    conflict_db = IdolProfile.objects.filter(stage_name__iexact=iname).exclude(telegram_user_id=user_id).first()
                    if conflict_db:
                        send_telegram_msg(
                            chat_id=chat_id,
                            text=f"⛔ <b>«{py_html.escape(conflict_db.stage_name)}»</b> ya está ocupada en Celestia. Escribe otro nombre de Idol disponible:",
                        )
                        return
                    pend_map = store.get_pending_interview_idol_names(exclude_tg_id=user_id)
                    pend_hit = pend_map.get(iname.lower())
                    warn_p = f"\n⚠️ <i>Aviso: otra entrevista pendiente también pidió a {py_html.escape(iname)}, el Staff decidirá según orden.</i>\n" if pend_hit else ""
                    d_iv['idol_name'] = iname
                    iv_sess['data'] = d_iv
                    iv_sess['step'] = 'idol_group'
                    store.save_iv_chat_session(user_id, iv_sess)
                    send_telegram_msg(
                        chat_id=chat_id,
                        text=f"✨ <b>¡{py_html.escape(iname)} está libre!</b>{warn_p}\n🎵 <b>Paso 3/6 — Grupo K-Pop</b>\nEscribe a qué grupo pertenece (o escribe <code>Solista</code>):",
                    )
                    return

                if step_iv == 'idol_group':
                    igrp = raw_text.strip()[:60] or 'Solista'
                    d_iv['idol_group'] = igrp
                    iv_sess['data'] = d_iv
                    iv_sess['step'] = 'age'
                    store.save_iv_chat_session(user_id, iv_sess)
                    send_telegram_msg(
                        chat_id=chat_id,
                        text="🎂 <b>Paso 4/6 — Edad</b>\n\n¿Cuántos años tienes? (Solo números, requisito +18).",
                    )
                    return

                if step_iv == 'age':
                    m_age = re.search(r'\d+', raw_text)
                    age_num = int(m_age.group(0)) if m_age else 0
                    if age_num < 18 or age_num > 99:
                        send_telegram_msg(chat_id=chat_id, text="⚠️ Debes escribir una edad válida entre <b>18 y 99</b> años para ingresar a Celestia.")
                        return
                    d_iv['age'] = str(age_num)
                    iv_sess['data'] = d_iv
                    iv_sess['step'] = 'experience'
                    store.save_iv_chat_session(user_id, iv_sess)
                    kb_exp = [
                        [{'text': '✅ Sí, tengo experiencia', 'callback_data': 'iv_chat_exp:exp_si'}],
                        [{'text': '🟡 Un poco / intermedia', 'callback_data': 'iv_chat_exp:exp_mid'}],
                        [{'text': '🌱 Soy nuev@, quiero aprender', 'callback_data': 'iv_chat_exp:exp_new'}],
                    ]
                    send_telegram_msg_result(
                        chat_id=chat_id,
                        text="🎭 <b>Experiencia en rol</b>\n\nSelecciona tu nivel de experiencia tocando un botón:",
                        inline_keyboard=kb_exp,
                    )
                    return

                if step_iv == 'source_where':
                    d_iv['source_where'] = raw_text.strip()[:200]
                    iv_sess['data'] = d_iv
                    iv_sess['step'] = 'presentation'
                    store.save_iv_chat_session(user_id, iv_sess)
                    send_telegram_msg(
                        chat_id=chat_id,
                        text="💬 <b>Última pregunta — Presentación</b>\n\nCuéntanos brevemente sobre ti y por qué te gustaría unirte a Celestia:",
                    )
                    return

                if step_iv == 'presentation':
                    pres_t = raw_text.strip()[:800]
                    if len(pres_t) < 6:
                        send_telegram_msg(chat_id=chat_id, text="⚠️ Escribe una presentación un poco más completa (al menos una frase corta).")
                        return
                    d_iv['presentation'] = pres_t
                    iv_sess['data'] = d_iv
                    iv_sess['step'] = 'proof'
                    store.save_iv_chat_session(user_id, iv_sess)
                    kb_pr = [
                        [{'text': '✅ Enviar entrevista ahora (sin comprobante)', 'callback_data': 'iv_chat_skip_proof'}],
                        [{'text': '❌ Cancelar', 'callback_data': 'iv_chat_cancel'}],
                    ]
                    send_telegram_msg_result(
                        chat_id=chat_id,
                        text=(
                            "📎 <b>Comprobante o referencia (Opcional)</b>\n\n"
                            "Si alguien te invitó o tienes referencia, escríbela aquí (o envía una captura). "
                            "Si no necesitas adjuntar nada, toca el botón para enviar tu entrevista al Staff:"
                        ),
                        inline_keyboard=kb_pr,
                    )
                    return

                if step_iv == 'proof':
                    note_pr = raw_text.strip()[:240] if raw_text else ('Captura enviada por chat' if msg.get('photo') else '')
                    d_iv['proof_note'] = note_pr
                    iv_saved = store.submit_interview(
                        tg_id=user_id,
                        username=iv_sess.get('username') or handle_real,
                        full_name=iv_sess.get('full_name') or first_name,
                        age=d_iv.get('age', ''),
                        role_choice=d_iv.get('role_choice', 'cliente'),
                        experience=d_iv.get('experience', ''),
                        idol_name=d_iv.get('idol_name', ''),
                        idol_group=d_iv.get('idol_group', ''),
                        source_where=d_iv.get('source_where', ''),
                        presentation=d_iv.get('presentation', ''),
                        proof_note=d_iv.get('proof_note', ''),
                        source_channel='bot_chat',
                        language_code=(user.get('language_code') or iv_sess.get('language_code') or ''),
                    )
                    staff_msg, staff_kb = store.build_interview_staff_alert_payload(
                        iv_saved,
                        already_member=False,
                        is_resubmission=iv_saved.get('was_resubmission', False),
                    )
                    store.notify_staff_synced(f'interview:{user_id}', staff_msg, inline_keyboard=staff_kb)
                    chk_msg = iv_saved.get('tg_profile_check') if isinstance(iv_saved.get('tg_profile_check'), dict) else {}
                    photo_warn_msg = (
                        "\n\n⚠️ <i>Nota: no detectamos tu foto de perfil pública en Telegram. Actívala como visible para todos para evitar demoras.</i>"
                        if chk_msg.get('has_public_photo') is False else ""
                    )
                    send_telegram_msg(
                        chat_id=chat_id,
                        text=(
                            "✅ <b>¡Entrevista enviada al Staff de Celestia!</b>\n\n"
                            "En cuanto la revisen, te avisaremos por este mismo chat con el resultado y tu enlace personal."
                            + photo_warn_msg
                        ),
                    )
                    return

        # Captura automática de reseña corta opcional cuando el Cliente responde por DM tras calificar
        if (not is_group) and raw_text and not raw_text.startswith('/'):
            pend_sid = store.get_pending_rp_review_session_id(user_id)
            if pend_sid:
                sess_rv, err_rv = store.add_rp_session_review(pend_sid, user_id, raw_text)
                if not err_rv and sess_rv:
                    card_txt, card_kb = _render_rp_card(sess_rv)
                    if sess_rv.get('chat_id') and sess_rv.get('message_id'):
                        _update_rp_msg(sess_rv, card_txt, card_kb)
                    send_telegram_msg(
                        chat_id=chat_id,
                        text=f"💬 ¡Reseña añadida al rol <b>#{sess_rv['id']}</b> de <b>{py_html.escape(sess_rv.get('idol_name') or 'Idol')}</b>! Gracias por compartir tu opinión.",
                    )
                    if sess_rv.get('idol_tg_id'):
                        send_telegram_msg(
                            chat_id=sess_rv['idol_tg_id'],
                            text=(
                                f"💬 <b>¡Nueva reseña en tu perfil de rol!</b>\n"
                                f"⭐ <b>{sess_rv.get('rating')}/10</b> de {py_html.escape(sess_rv.get('client_handle') or 'Cliente')}\n"
                                f"<i>«{py_html.escape(sess_rv.get('review_text') or '')}»</i>"
                            ),
                        )
                    return
    except Exception as e:
        import traceback
        print(f"⚠️ Error procesando update de webhook: {e}")
        traceback.print_exc()
    finally:
        close_old_connections()


from concurrent.futures import ThreadPoolExecutor as _TgPoolExecutor
_TELEGRAM_WEBHOOK_EXECUTOR = _TgPoolExecutor(max_workers=4, thread_name_prefix='celestia_wh')


@csrf_exempt
def telegram_webhook(request):
    if request.method == "POST":
        try:
            data = json.loads(request.body.decode('utf-8'))
            # Deduplicación de reintentos de Telegram por update_id (120s)
            upd_id = data.get('update_id') if isinstance(data, dict) else None
            if upd_id is not None:
                from django.core.cache import cache as _wh_cache
                if not _wh_cache.add(f"celestia_tg_upd_{upd_id}", 1, timeout=120):
                    return HttpResponse("OK")
            _TELEGRAM_WEBHOOK_EXECUTOR.submit(_process_telegram_update, data)
        except Exception as e:
            print(f"⚠️ Error recibiendo webhook: {e}")

    return HttpResponse("OK")


def notifications_inbox(request):
    tg_id = resolve_secure_tg_id(request)
    role_obj = UserRole.objects.filter(telegram_id=tg_id).first() if tg_id else None
    is_staff = bool(tg_id) and ((str(tg_id) == ADMIN_TG_ID) or bool(role_obj and (role_obj.is_admin or role_obj.is_moderator)))
    q = f"?tg_id={tg_id}&tab=tickets" if tg_id else "?tab=tickets"
    if is_staff:
        return redirect(f'/celestia/staff/{q}')
    return redirect(f'/celestia/portal/{q}')

@require_POST
def toggle_pin_item(request):
    """Permite al usuario fijar o desanclar un coleccionable o photocard en su perfil nobiliario."""
    tg_id = resolve_secure_tg_id(request)
    if not tg_id:
        raw_tg = request.POST.get('tg_id') or request.GET.get('tg_id')
        tg_id = _safe_tg_int(raw_tg)
    if not tg_id:
        return JsonResponse({'success': False, 'error': 'No autorizado. Se requiere identificación de Telegram.'}, status=401)
    
    item_type = request.POST.get('type', 'badge')
    item_id = str(request.POST.get('id', '0'))
    item_name = request.POST.get('name', 'Coleccionable')
    item_image = request.POST.get('image', '')
    item_rarity = request.POST.get('rarity', 'Común')
    item_series = request.POST.get('series', '')
    
    profile, _ = UserProfile.objects.get_or_create(
        telegram_user_id=tg_id,
        defaults={'username': f'Noble_{tg_id}'}
    )
    
    try:
        raw_pinned = profile.get_pinned_items() if hasattr(profile, 'get_pinned_items') else getattr(profile, 'pinned_items', [])
        if isinstance(raw_pinned, str):
            import json
            try:
                raw_pinned = json.loads(raw_pinned)
            except Exception:
                raw_pinned = []
        if not isinstance(raw_pinned, list):
            raw_pinned = []
    except Exception:
        raw_pinned = []
        
    pinned = list(raw_pinned)
    
    # Comprobar si ya está anclada
    match_idx = -1
    for idx, it in enumerate(pinned):
        if isinstance(it, dict) and it.get('type') == item_type and str(it.get('id')) == item_id:
            match_idx = idx
            break
            
    if match_idx != -1:
        pinned.pop(match_idx)
        is_pinned = False
        msg = f"«{item_name}» desanclada de tu Expositor."
    else:
        if len(pinned) >= 3:
            pinned.pop(0)  # Reemplazar el más antiguo si ya hay 3
        pinned.append({
            'type': item_type,
            'id': item_id,
            'name': item_name,
            'image': item_image,
            'rarity': item_rarity,
            'series': item_series,
        })
        is_pinned = True
        msg = f"✨ «{item_name}» fijada en tu Expositor de Honor."
        
    try:
        profile.pinned_items = pinned
        profile.save()
    except Exception as db_err:
        return JsonResponse({
            'success': False,
            'error': 'Error guardando en base de datos. Ejecuta: python manage.py makemigrations core && python manage.py migrate'
        }, status=500)
    
    return JsonResponse({
        'success': True,
        'is_pinned': is_pinned,
        'pinned_count': len(pinned),
        'message': msg
    })

def _bot_url(start_param=''):
    from django.conf import settings as _s
    uname = getattr(_s, 'TELEGRAM_BOT_USERNAME', 'CelestiaKpop_bot').lstrip('@')
    return f"https://t.me/{uname}?start={start_param}" if start_param else f"https://t.me/{uname}"


def _app_url(path=''):
    import os as _os
    from django.conf import settings as _s
    base = (
        _os.environ.get('APP_BASE_URL')
        or getattr(_s, 'APP_BASE_URL', '')
        or _os.environ.get('RENDER_EXTERNAL_URL')
        or 'https://kingdom-pleasure-app.onrender.com'
    ).strip().rstrip('/')
    return f"{base}{path}"

