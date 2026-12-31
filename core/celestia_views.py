# core/celestia_views.py
import html as py_html
from collections import defaultdict
from urllib.parse import quote as encode_param

from django.conf import settings
from django.contrib import messages
from django.shortcuts import render, redirect
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from core.models import UserProfile, UserRole, AdminAuditLog, KingdomSetting
from idols.models import IdolProfile
from core.telegram_auth import is_user_in_group
from core.telegram_notify import (
    send_telegram_msg,
    send_telegram_photo,
    restrict_chat_member,
    ban_chat_member,
    unban_chat_member,
    approve_chat_join_request,
    decline_chat_join_request,
    create_chat_invite_link,
    setup_bot_webhook_and_commands,
)
from core import celestia_store as store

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


def _safe_json_for_script(obj):
    import json as _sjson
    return (
        _sjson.dumps(obj, ensure_ascii=False)
        .replace('<', '\u003c')
        .replace('>', '\u003e')
        .replace('&', '\u0026')
        .replace('\u2028', '\\u2028')
        .replace('\u2029', '\\u2029')
    )


def _resolve_tg_id(request):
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


def _resolve_username(request, tg_id, create_profile=True):
    raw = request.POST.get('tg_username') or request.GET.get('tg_username') or ''
    clean = str(raw).strip()
    has_clean = bool(clean and clean not in ['None', 'undefined', 'null'])
    if has_clean and not clean.startswith('@') and not clean.startswith('Miembro_') and not clean.startswith('Noble_'):
        clean = f"@{clean}"
    clean = clean[:100]

    can_persist = has_clean and not (
        clean.startswith('@')
        and UserProfile.objects.filter(username__iexact=clean).exclude(telegram_user_id=tg_id).exists()
    )

    if not create_profile:
        prof = UserProfile.objects.filter(telegram_user_id=tg_id).first()
        if prof and can_persist and prof.username != clean:
            prof.username = clean
            prof.save(update_fields=['username'])
        if has_clean:
            return clean
        return (prof.username if prof and prof.username else None) or f"Usuario_{tg_id}"

    prof, _ = UserProfile.objects.get_or_create(telegram_user_id=tg_id)
    if has_clean:
        if can_persist and prof.username != clean:
            prof.username = clean
            prof.save(update_fields=['username'])
        return clean
    return prof.username or f"Miembro_{tg_id}"


def _get_staff_flags(tg_id):
    role_obj = UserRole.objects.filter(telegram_id=tg_id).first()
    is_admin = (str(tg_id) == ADMIN_TG_ID) or (
        role_obj and (
            getattr(role_obj, 'staff_role', 'none') == 'admin' or
            role_obj.role == 'admin' or
            getattr(role_obj, 'is_admin', False)
        )
    )
    is_mod = bool(
        is_admin or (
            role_obj and (
                getattr(role_obj, 'staff_role', 'none') == 'moderador' or
                role_obj.role == 'moderador' or
                getattr(role_obj, 'is_moderator', False)
            )
        )
    )
    return is_admin, is_mod, role_obj


def _notify_all_staff(text, button_text=None, button_url=None, inline_keyboard=None):
    staff_ids = {int(ADMIN_TG_ID)}
    for r in UserRole.objects.all():
        if r.is_admin or r.is_moderator:
            staff_ids.add(int(r.telegram_id))
    for sid in staff_ids:
        url_for_sid = button_url.format(tg_id=sid) if (button_url and '{tg_id}' in button_url) else button_url
        send_telegram_msg(
            chat_id=sid,
            text=text,
            button_text=button_text,
            button_url=url_for_sid,
            inline_keyboard=inline_keyboard,
        )


def _group_id_or_none():
    gid = getattr(settings, 'TELEGRAM_GROUP_ID', None)
    if gid and str(gid).strip() not in ['', 'None', '0']:
        return str(gid).strip()
    return None


# ==============================================================================
# 1. PORTAL DEL MIEMBRO (GUÍA, REGLAS, ACTIVIDAD, HIATUS Y TICKETS)
# ==============================================================================

@csrf_exempt
def member_portal(request):
    tg_id = _resolve_tg_id(request)
    if str(tg_id) != ADMIN_TG_ID and not is_user_in_group(tg_id):
        return render(request, 'core/access_denied.html', store.get_access_denied_context(tg_id))
    raw_u = (request.GET.get('tg_username') or '').strip()
    if not UserRole.objects.filter(telegram_id=tg_id).exists():
        store.ensure_group_member_registered(tg_id, username=raw_u)

    tg_username = _resolve_username(request, tg_id)
    is_admin, is_mod, role_obj = _get_staff_flags(tg_id)
    user_profile, _ = UserProfile.objects.get_or_create(telegram_user_id=tg_id)
    active_tab = request.GET.get('tab', 'guia')
    if active_tab not in ('guia', 'perfil', 'miembros', 'ask', 'confesiones', 'hiatus', 'cumples', 'tickets'):
        active_tab = 'guia'

    if request.method == 'POST':
        action = request.POST.get('action', '').strip()
        store.invalidate_directory_cache()

        if action == 'set_hiatus':
            try:
                days = int(request.POST.get('days', 7))
            except (ValueError, TypeError):
                days = 7
            days = max(1, min(30, days))
            reason = request.POST.get('reason', '').strip()
            store.set_member_hiatus(tg_id, days, reason)
            messages.success(request, f"Permiso de ausencia activado por {days} días. Tu cupo queda protegido.")
            _notify_all_staff(
                f"🌙 <b>Permiso de Ausencia (Hiatus) — Celestia</b>\n\n"
                f"👤 <b>Miembro:</b> {py_html.escape(tg_username)} (<code>{tg_id}</code>)\n"
                f"📅 <b>Duración:</b> {days} días\n"
                f"📝 <b>Motivo:</b> {py_html.escape(reason or 'Sin motivo especificado')}"
            )
            return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=hiatus")

        elif action == 'cancel_hiatus':
            store.set_member_hiatus(tg_id, 0, '')
            messages.info(request, "Permiso de ausencia desactivado. ¡Bienvenida/o de vuelta a Celestia!")
            return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=hiatus")

        elif action == 'create_ticket':
            category = request.POST.get('category', 'duda').strip()
            message_text = request.POST.get('message', '').strip()
            is_anon = request.POST.get('is_anonymous') == '1'
            if len(message_text) < 5:
                messages.error(request, "Escribe al menos 5 caracteres para enviar tu ticket.")
                return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=tickets")
            t = store.create_ticket(tg_id, tg_username, category, message_text, is_anonymous=is_anon)
            sender_label = "Anónimo" if is_anon else f"{py_html.escape(tg_username)} (<code>{tg_id}</code>)"
            _notify_all_staff(
                f"📩 <b>Nuevo Ticket en Celestia (#{t['id']})</b>\n\n"
                f"🏷️ <b>Categoría:</b> {py_html.escape(category.capitalize())}\n"
                f"👤 <b>Remitente:</b> {sender_label}\n"
                f"💬 <i>«{py_html.escape(message_text)}»</i>",
                button_text="🛡️ Atender en Panel Staff",
                button_url=f"{_app_url()}/celestia/staff/?tg_id={{tg_id}}&tab=tickets",
            )
            messages.success(request, f"Ticket #{t['id']} enviado al Staff de Celestia. Recibirás la respuesta por aquí y en Telegram.")
            return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=tickets")

        elif action == 'save_birthday':
            m_day = request.POST.get('member_day', '').strip()
            m_month = request.POST.get('member_month', '').strip()
            i_name = request.POST.get('idol_name', '').strip()
            i_day = request.POST.get('idol_day', '').strip()
            i_month = request.POST.get('idol_month', '').strip()
            saved = store.save_birthday(tg_id, tg_username, m_day, m_month, i_name, i_day, i_month)
            if saved:
                messages.success(request, "🎂 Cumpleaños guardado en Celestia. ¡El bot te felicitará en el grupo!")
            else:
                messages.info(request, "Se limpiaron tus fechas de cumpleaños.")
            return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=cumples")

        elif action == 'delete_birthday':
            store.delete_birthday(tg_id)
            messages.info(request, "Tus fechas de cumpleaños fueron eliminadas.")
            return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=cumples")
        elif action == 'save_music_prefs':
            groups_txt = request.POST.get('manual_groups', '').strip()
            song_txt = request.POST.get('manual_song', '').strip()
            store.save_manual_music_prefs(tg_id, groups_text=groups_txt, song_text=song_txt)
            messages.success(request, "🎧 Preferencias musicales guardadas en tu Perfil Celestia.")
            return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=perfil")
        elif action == 'clear_auto_music':
            store.clear_auto_music_stats(tg_id)
            messages.info(request, "Historial automático de música reiniciado.")
            return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=perfil")
        elif action == 'clear_post_stats':
            store.clear_hashtag_post_stats(tg_id)
            messages.info(request, "Tu contador de publicaciones (#Ig, #Of, #Hot, #Antojo) fue reiniciado a 0.")
            return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=perfil")
        elif action == 'send_confession':
            conf_text = (request.POST.get('confession_text') or '').strip()
            target_to = (request.POST.get('target_to') or '').strip()[:80]
            is_anon = request.POST.get('is_anonymous', '1') == '1'
            if len(conf_text) < 4:
                messages.error(request, "Escribe al menos 4 caracteres para enviar tu confesión.")
                return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=confesiones")
            item = store.create_confession(
                tg_id,
                conf_text,
                target_to=target_to,
                is_anonymous=is_anon,
                sender_handle=tg_username,
            )
            gid = _group_id_or_none()
            to_line = f"🎯 <b>Para:</b> {py_html.escape(target_to)}\n" if target_to else ""
            from_line = "🕵️ <b>Firma:</b> <i>Secreto Anónimo</i>" if is_anon else f"✍️ <b>Firma:</b> {py_html.escape(tg_username)}"
            if gid:
                send_telegram_msg(
                    chat_id=gid,
                    text=(
                        f"💌 <b>CONFESIÓN #{item['id']} — CELESTIA</b>\n"
                        f"────────────\n\n"
                        f"{to_line}"
                        f"<blockquote><i>«{py_html.escape(item['text'])}»</i></blockquote>\n\n"
                        f"{from_line}"
                    ),
                    button_text="💌 Enviar Confesión Anónima",
                    button_url=_bot_url("confesiones"),
                )
            messages.success(request, f"💌 ¡Confesión #{item['id']} publicada en el grupo y en el Muro de Celestia!")
            return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=confesiones")

        elif action == 'send_ask_question':
            target_raw = (request.POST.get('target_tg_id') or '').strip()
            question_text = (request.POST.get('question_text') or '').strip()
            is_anon = request.POST.get('is_anonymous', '1') == '1'
            target_uid_safe = _safe_tg_int(target_raw)
            if not target_uid_safe or len(question_text) < 3:
                messages.error(request, "Selecciona un destinatario y escribe una pregunta de al menos 3 caracteres.")
                return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=ask")

            target_uid = target_uid_safe
            t_card = store.build_member_identity_card(target_uid)
            t_idols = t_card.get('idols') or []
            target_label = f"{t_idols[0]} ({t_card['handle']})" if t_idols else t_card['handle']

            my_idols_q = list(IdolProfile.objects.filter(telegram_user_id=tg_id).values_list('stage_name', flat=True))
            asker_disp = f"{my_idols_q[0]} ({tg_username})" if my_idols_q else tg_username
            q_item = store.create_ask_question(
                target_tg_id=target_uid,
                target_label=target_label,
                asker_tg_id=tg_id,
                asker_label=asker_disp,
                question_text=question_text,
                is_anonymous=is_anon,
            )

            from_lbl = "🎭 Anónimo" if is_anon else py_html.escape(asker_disp)
            send_telegram_msg(
                chat_id=target_uid,
                text=(
                    f"🔥 <b>Nueva Pregunta en tu Buzón Ask</b> <i>(#{q_item['id']})</i>\n"
                    f"────────────\n\n"
                    f"👤 <b>De:</b> {from_lbl}\n\n"
                    f"<blockquote>❓ <i>«{py_html.escape(q_item['question'])}»</i></blockquote>\n\n"
                    f"💬 Responde desde el Portal o escribe:\n"
                    f"<code>/responder {q_item['id']} Tu respuesta aquí</code>"
                ),
                button_text="🔥 Responder en mi Buzón Ask",
                button_url=f"{_app_url()}/celestia/portal/?tg_id={target_uid}&tab=ask",
            )
            gid = _group_id_or_none()
            if gid:
                send_telegram_msg(
                    chat_id=gid,
                    text=(
                        f"🔥 <b>ASK CELESTIA · NUEVA PREGUNTA</b> <i>(#{q_item['id']})</i>\n"
                        f"────────────\n\n"
                        f"🎯 <b>Para:</b> <b>{py_html.escape(target_label)}</b>\n"
                        f"👤 <b>De:</b> {from_lbl}\n\n"
                        f"<blockquote>❓ <i>«{py_html.escape(q_item['question'])}»</i></blockquote>\n\n"
                        f"💬 <i>Responde en el Portal o con <code>/responder {q_item['id']} tu respuesta</code>.</i>"
                    ),
                    button_text="🔥 Abrir Buzón Ask",
                    button_url=_bot_url("ask"),
                )
            messages.success(request, f"🔥 ¡Pregunta #{q_item['id']} enviada al buzón de {target_label}!")
            return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=ask")

        elif action == 'answer_ask_question':
            qid_raw = (request.POST.get('question_id') or '').strip()
            answer_text = (request.POST.get('answer_text') or '').strip()
            answered_item, err_msg = store.answer_ask_question(qid_raw, tg_id, answer_text, is_mod=is_mod)
            if not answered_item:
                messages.error(request, err_msg)
                return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=ask")

            gid = _group_id_or_none()
            if gid:
                from_who = "🎭 Pregunta Anónima" if answered_item.get('is_anonymous', True) else f"👤 Pregunta de {py_html.escape(answered_item.get('asker_label', 'Miembro'))}"
                send_telegram_msg(
                    chat_id=gid,
                    text=(
                        f"🔥 <b>ASK CELESTIA · RESPONDIDA</b> <i>(#{answered_item['id']})</i> ✨\n"
                        f"────────────\n\n"
                        f"🎀 <b>Responde:</b> <b>{py_html.escape(answered_item['target_label'])}</b>\n"
                        f"{from_who}:\n"
                        f"<blockquote><i>«{py_html.escape(answered_item['question'])}»</i></blockquote>\n\n"
                        f"💬 <b>Respuesta</b>\n"
                        f"<blockquote><b>«{py_html.escape(answered_item['answer'])}»</b></blockquote>\n\n"
                        f"💡 <i>Pregunta en anónimo con <code>/preguntar @usuario</code> o desde el Portal.</i>"
                    ),
                    button_text="🔥 Hacer una Pregunta Anónima",
                    button_url=_bot_url("ask"),
                )
            messages.success(request, f"✨ ¡Respuesta a la pregunta #{answered_item['id']} publicada en el grupo y en el Muro Ask!")
            return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=ask")

        elif action == 'delete_ask_question':
            qid_raw = (request.POST.get('question_id') or '').strip()
            store.delete_ask_question(qid_raw, tg_id, is_mod=is_mod)
            messages.info(request, "Pregunta descartada de tu buzón.")
            return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=ask")

    guide = store.get_guide_config()
    my_activity = store.get_member_activity(tg_id)
    my_tickets = store.list_tickets(only_tg_id=tg_id)
    my_idols = list(IdolProfile.objects.filter(telegram_user_id=tg_id).order_by('stage_name'))
    my_birthday = store.get_birthday(tg_id)
    upcoming_birthdays = store.list_upcoming_birthdays()[:20]
    try:
        profile_summary = store.get_member_profile_summary(tg_id)
    except Exception:
        profile_summary = {'posts_total': {'ig': 0, 'of': 0, 'hot': 0, 'antojo': 0}, 'posts_week': {'ig': 0, 'of': 0, 'hot': 0, 'antojo': 0}, 'top_artists': [], 'top_songs': [], 'total_plays': 0, 'manual_groups': [], 'manual_groups_csv': '', 'manual_song': ''}
    try:
        weekly_leaderboard = store.get_weekly_leaderboard(limit=10)
    except Exception:
        weekly_leaderboard = []
    confessions_list = store.list_confessions(limit=25)
    try:
        daily_couple = store.get_or_draw_daily_couple(force_new=False)
    except Exception:
        daily_couple = None
    try:
        members_directory = store.get_public_members_directory()
    except Exception:
        members_directory = []
    try:
        ask_box = store.get_ask_box_data(tg_id)
    except Exception:
        ask_box = {'pending_for_me': [], 'pending_count': 0, 'public_answered': []}

    is_idol_role = (len(my_idols) > 0) or bool(role_obj and role_obj.role == 'idol')
    is_client_role = not is_idol_role
    idol_retention_quota = store.get_idol_retention_status(tg_id) if is_idol_role else None
    inactivity_auto_cfg = store.get_inactivity_auto_config()

    return render(request, 'celestia/portal.html', {
        'idol_retention_quota': idol_retention_quota,
        'inactivity_auto_cfg': inactivity_auto_cfg,
        'tg_id': tg_id,
        'tg_username': tg_username,
        'is_admin': is_admin,
        'is_mod': is_mod,
        'is_idol_role': is_idol_role,
        'is_client_role': is_client_role,
        'current_role_label': 'Idol' if is_idol_role else 'Cliente',
        'user_profile': user_profile,
        'active_tab': active_tab,
        'guide': guide,
        'my_activity': my_activity,
        'my_tickets': my_tickets,
        'my_idols': my_idols,
        'my_birthday': my_birthday,
        'upcoming_birthdays': upcoming_birthdays,
        'profile_summary': profile_summary,
        'weekly_leaderboard': weekly_leaderboard,
        'confessions_list': confessions_list,
        'daily_couple': daily_couple,
        'daily_couple_cfg': store.get_daily_couple_config(),
        'members_directory': members_directory,
        'ask_box': ask_box,
        'months_list': [
            (1, 'Enero'), (2, 'Febrero'), (3, 'Marzo'), (4, 'Abril'),
            (5, 'Mayo'), (6, 'Junio'), (7, 'Julio'), (8, 'Agosto'),
            (9, 'Septiembre'), (10, 'Octubre'), (11, 'Noviembre'), (12, 'Diciembre'),
        ],
    })


# ==============================================================================
# 2. DIRECTORIO OFICIAL DE IDOLS REGISTRADAS DE CELESTIA
# ==============================================================================

@csrf_exempt
def idols_directory(request):
    import json as _json

    tg_id = _resolve_tg_id(request)
    if str(tg_id) != ADMIN_TG_ID and not is_user_in_group(tg_id):
        return render(request, 'core/access_denied.html', store.get_access_denied_context(tg_id))
    raw_u = (request.GET.get('tg_username') or '').strip()
    if not UserRole.objects.filter(telegram_id=tg_id).exists():
        store.ensure_group_member_registered(tg_id, username=raw_u)

    tg_username = _resolve_username(request, tg_id)
    is_admin, is_mod, role_obj = _get_staff_flags(tg_id)
    redir_idols = f"/celestia/idols/?tg_id={tg_id}&tg_username={encode_param(tg_username)}"

    if request.method == 'POST':
        action = request.POST.get('action', '').strip()
        store.invalidate_directory_cache()

        if action == 'register_idol':
            stage_name = request.POST.get('stage_name', '').strip()[:60]
            group_name = request.POST.get('group', '').strip()[:60]
            if group_name.lower() in ('solista', 'solo', 'ninguno', 'independiente'):
                group_name = ''
            if not stage_name:
                messages.error(request, "Debes indicar el nombre artístico de la Idol.")
                return redirect(redir_idols)

            # Verificar límite de 2 personajes (IdolProfile.clean() impone máximo 2 cupos por cuenta)
            my_count = IdolProfile.objects.filter(telegram_user_id=tg_id).count()
            if my_count >= 2:
                messages.error(request, "Ya ocupas tus 2 cupos de Idol. Usa «Cambiar» en una de tus tarjetas para reemplazarla.")
                return redirect(redir_idols)

            # Anti-evasión del límite mensual de 3 cambios (por nivel de cupo):
            # solo consume 1 cambio si el usuario liberó ese mismo nivel de cupo este mes;
            # agregar una Idol secundaria (cupo #2) nunca descuenta cambios por liberaciones del cupo #1.
            quota = store.get_idol_change_quota(tg_id)
            raw_counts_as_swap = (not is_mod) and store.will_register_count_as_swap(tg_id, my_count)
            restored_same_idol = raw_counts_as_swap and store.is_same_as_last_released_idol(tg_id, stage_name)
            counts_as_swap = raw_counts_as_swap and (not restored_same_idol)
            if counts_as_swap and not quota.get('can_change', False):
                messages.error(
                    request,
                    f"⛔ Ya alcanzaste el límite de {quota['limit']} cambios de personaje en {quota['month_name']}. "
                    f"Tu contador se reinicia el {quota['next_reset']} (o solicita ayuda al Staff)."
                )
                return redirect(redir_idols)

            # Verificar duplicado por nombre (case-insensitive)
            existing = IdolProfile.objects.filter(stage_name__iexact=stage_name).first()
            if existing:
                messages.error(request, f"«{existing.stage_name}» ya está ocupada por {existing.get_display_owner()}.")
                return redirect(redir_idols)

            photo_file = request.FILES.get('photo')
            if photo_file:
                try:
                    from idols.views import optimize_uploaded_image
                    photo_file = optimize_uploaded_image(photo_file, max_dimension=800, quality=80)
                except Exception:
                    pass

            try:
                new_idol = IdolProfile.objects.create(
                    telegram_user_id=tg_id,
                    owner_username=tg_username[:100],
                    stage_name=stage_name,
                    group=group_name,
                    bio=f"Idol registrada en Celestia por {tg_username}"[:800],
                    photo=photo_file if photo_file else None,
                )
            except Exception as _cre_err:
                messages.error(request, f"No se pudo registrar la Idol: {_cre_err}")
                return redirect(redir_idols)
            # Asegura rol de juego 'idol' preservando su cargo de Staff (Admin/Mod + Idol)
            ur, ur_created = UserRole.objects.get_or_create(
                telegram_id=tg_id,
                defaults={'role': 'idol', 'staff_role': 'admin' if str(tg_id) == ADMIN_TG_ID else 'none'},
            )
            was_client = ur_created or (ur.role != 'idol')
            if not ur_created:
                preserved_staff = ur.staff_role
                if str(tg_id) == ADMIN_TG_ID or ur.role == 'admin':
                    preserved_staff = 'admin'
                elif ur.role == 'moderador' and preserved_staff == 'none':
                    preserved_staff = 'moderador'
                ur.role = 'idol'
                ur.staff_role = preserved_staff
                ur.save(update_fields=['role', 'staff_role'])
            UserProfile.objects.get_or_create(
                telegram_user_id=tg_id,
                defaults={'username': tg_username},
            )

            try:
                AdminAuditLog.objects.create(
                    admin_tg_id=tg_id,
                    action='CLIENT_TO_IDOL' if was_client else 'REGISTER_IDOL',
                    target_tg_id=tg_id,
                    details=(
                        f"Autodebut Cliente -> Idol: registró a «{new_idol.stage_name}» ({group_name or 'Solista'})."
                        if was_client
                        else f"Registró a «{new_idol.stage_name}» ({group_name or 'Solista'})" + (" [contó como cambio mensual]" if counts_as_swap else "")
                    ),
                )
            except Exception:
                pass

            if counts_as_swap:
                updated_q = store.record_idol_change_usage(
                    tg_id,
                    old_name='Cupo liberado',
                    new_name=new_idol.stage_name,
                    consume_pending_release=True,
                    target_slot=my_count + 1,
                )
                if was_client:
                    messages.success(
                        request,
                        f"🎉 ¡Debut completado! Pasaste de Cliente a Idol con «{new_idol.stage_name}» (Cambios usados este mes: {updated_q['used']}/{updated_q['limit']})."
                    )
                else:
                    messages.success(
                        request,
                        f"✨ ¡{new_idol.stage_name} quedó registrada! (Cambios usados este mes: {updated_q['used']}/{updated_q['limit']})."
                    )
            elif restored_same_idol:
                store.clear_same_idol_self_release(tg_id, new_idol.stage_name, target_slot=my_count + 1)
                messages.success(request, f"✨ ¡{new_idol.stage_name} volvió a quedar registrada a tu nombre sin consumir cambios mensuales!")
            else:
                if was_client:
                    messages.success(request, f"🎉 ¡Felicidades! Pasaste de Cliente a Idol en Celestia con «{new_idol.stage_name}».")
                else:
                    messages.success(request, f"✨ ¡{new_idol.stage_name} quedó registrada a tu nombre en Celestia!")

            gid = _group_id_or_none()
            if gid:
                grp_str = f" ({py_html.escape(group_name)})" if group_name else " (Solista)"
                if was_client:
                    group_msg = (
                        f"🌟 <b>¡Nuevo Debut en Celestia!</b>\n\n"
                        f"🥂 ➜ 🎀 <b>{py_html.escape(tg_username)}</b> pasó de <b>Cliente</b> a <b>Idol</b>\n"
                        f"🎤 <b>Personaje:</b> {py_html.escape(stage_name)}{grp_str}"
                    )
                else:
                    group_msg = (
                        f"✨ <b>Nuevo Registro en Celestia</b>\n\n"
                        f"🎀 <b>Idol:</b> {py_html.escape(stage_name)}{grp_str}\n"
                        f"👤 <b>Registrada por:</b> {py_html.escape(tg_username)}"
                    )
                send_telegram_msg(chat_id=gid, text=group_msg)
            return redirect(redir_idols)

        elif action == 'change_idol':
            old_idol_id = request.POST.get('old_idol_id', '').strip()
            new_stage_name = request.POST.get('new_stage_name', '').strip()[:60]
            new_group_name = request.POST.get('new_group', '').strip()[:60]
            if new_group_name.lower() in ('solista', 'solo', 'ninguno', 'independiente'):
                new_group_name = ''
            old_idol_int = _safe_tg_int(old_idol_id)
            if not old_idol_int or not new_stage_name:
                messages.error(request, "Selecciona la Idol que deseas cambiar y escribe el nombre de la nueva Idol.")
                return redirect(redir_idols)
            idol_obj = IdolProfile.objects.filter(id=old_idol_int).first()
            if not idol_obj:
                messages.error(request, "No se encontró la Idol original.")
                return redirect(redir_idols)
            if idol_obj.telegram_user_id != tg_id and not is_mod:
                messages.error(request, "Solo la persona dueña o el Staff puede cambiar esta Idol.")
                return redirect(redir_idols)

            is_same_character = store.is_same_idol_identity(idol_obj.stage_name, new_stage_name)
            quota = store.get_idol_change_quota(idol_obj.telegram_user_id)
            if (not is_same_character) and (not is_mod) and (not quota.get('can_change', False)):
                messages.error(
                    request,
                    f"⛔ Has alcanzado el máximo de {quota['limit']} cambios de personaje permitidos en {quota['month_name']}. "
                    f"Podrás volver a cambiar el {quota['next_reset']}."
                )
                return redirect(redir_idols)

            conflict = IdolProfile.objects.filter(stage_name__iexact=new_stage_name).exclude(id=idol_obj.id).first()
            if conflict:
                messages.error(request, f"«{conflict.stage_name}» ya está ocupada por {conflict.get_display_owner()}. Elige otra Idol disponible.")
                return redirect(redir_idols)

            prev_name = idol_obj.stage_name
            prev_group = idol_obj.group
            photo_file = request.FILES.get('photo')
            if photo_file:
                try:
                    from idols.views import optimize_uploaded_image
                    idol_obj.photo = optimize_uploaded_image(photo_file, max_dimension=800, quality=80)
                except Exception:
                    idol_obj.photo = photo_file
            idol_obj.stage_name = new_stage_name
            idol_obj.group = new_group_name
            idol_obj.save()

            if is_same_character:
                messages.success(request, f"📷 ¡Datos de «{idol_obj.stage_name}» actualizados sin consumir cambios mensuales!")
                return redirect(redir_idols)

            AdminAuditLog.objects.create(
                admin_tg_id=tg_id,
                action='CHANGE_IDOL',
                target_tg_id=idol_obj.telegram_user_id,
                details=f"Cambió Idol «{prev_name}» por «{new_stage_name} ({new_group_name or 'Solista'})»",
            )
            if not is_mod:
                updated_q = store.record_idol_change_usage(idol_obj.telegram_user_id, prev_name, new_stage_name)
                quota_suffix = f" Te quedan {updated_q['remaining']}/{updated_q['limit']} cambios este mes."
            else:
                quota_suffix = " (Modo Staff: sin límite)."

            messages.success(request, f"🔄 ¡Cambio completado! Pasaste de «{prev_name}» a «{new_stage_name}».{quota_suffix}")
            gid = _group_id_or_none()
            if gid:
                prev_grp_str = f" ({py_html.escape(prev_group)})" if prev_group else ""
                new_grp_str = f" ({py_html.escape(new_group_name)})" if new_group_name else " (Solista)"
                send_telegram_msg(
                    chat_id=gid,
                    text=(
                        f"🔄 <b>Cambio Oficial de Idol en Celestia</b>\n\n"
                        f"👤 <b>Miembro:</b> {py_html.escape(tg_username)}\n"
                        f"📤 <b>Liberó:</b> {py_html.escape(prev_name)}{prev_grp_str}\n"
                        f"🎀 <b>Nueva Idol:</b> <b>{py_html.escape(new_stage_name)}</b>{new_grp_str}"
                    ),
                )
            return redirect(redir_idols)

        elif action == 'edit_idol_details':
            idol_id = request.POST.get('idol_id', '').strip()
            new_group_name = request.POST.get('group', '').strip()[:60]
            if new_group_name.lower() in ('solista', 'solo', 'ninguno', 'independiente'):
                new_group_name = ''
            idol_id_int = _safe_tg_int(idol_id)
            idol_obj = IdolProfile.objects.filter(id=idol_id_int).first() if idol_id_int else None
            if not idol_obj:
                messages.error(request, "No se encontró esa Idol.")
                return redirect(redir_idols)
            if idol_obj.telegram_user_id != tg_id and not is_mod:
                messages.error(request, "Solo la persona dueña o el Staff puede editar esta Idol.")
                return redirect(redir_idols)
            old_stage = idol_obj.stage_name
            old_group = idol_obj.group or ''
            if is_mod and 'stage_name' in request.POST:
                new_stage_name = request.POST.get('stage_name', '').strip()[:60]
                if not new_stage_name:
                    messages.error(request, "El nombre artístico no puede quedar vacío.")
                    return redirect(redir_idols)
                if new_stage_name.lower() != (idol_obj.stage_name or '').strip().lower():
                    dup_idol = IdolProfile.objects.filter(stage_name__iexact=new_stage_name).exclude(id=idol_obj.id).first()
                    if dup_idol:
                        messages.error(request, f"Ya existe otra Idol llamada «{dup_idol.stage_name}» en Celestia.")
                        return redirect(redir_idols)
                idol_obj.stage_name = new_stage_name
            photo_file = request.FILES.get('photo')
            if photo_file:
                try:
                    from idols.views import optimize_uploaded_image
                    idol_obj.photo = optimize_uploaded_image(photo_file, max_dimension=800, quality=80)
                except Exception:
                    idol_obj.photo = photo_file
            idol_obj.group = new_group_name
            idol_obj.save()
            store.invalidate_directory_cache()
            if is_mod and idol_obj.telegram_user_id != tg_id:
                AdminAuditLog.objects.create(
                    admin_tg_id=tg_id,
                    action='edit_idol_details',
                    target_tg_id=idol_obj.telegram_user_id,
                    details=f"Edición Staff Idol #{idol_obj.id}: '{old_stage}' ({old_group or 'Solista'}) -> '{idol_obj.stage_name}' ({idol_obj.group or 'Solista'})"
                )
            messages.success(request, f"✨ ¡Ficha de «{idol_obj.stage_name}» actualizada! (No consume cambios del mes).")
            return redirect(redir_idols)

        elif action == 'release_idol':
            idol_id = request.POST.get('idol_id', '').strip()
            idol_id_int = _safe_tg_int(idol_id)
            if not idol_id_int:
                messages.error(request, "Idol inválida.")
                return redirect(redir_idols)
            idol = IdolProfile.objects.filter(id=idol_id_int).first()
            if not idol:
                messages.error(request, "Esa Idol ya no existe.")
                return redirect(redir_idols)
            if idol.telegram_user_id != tg_id and not is_mod:
                messages.error(request, "Solo la persona dueña o el Staff puede liberar esta Idol.")
                return redirect(redir_idols)

            released_name = idol.stage_name
            owner_tg = idol.telegram_user_id
            slots_before = IdolProfile.objects.filter(telegram_user_id=owner_tg).count()
            idol.delete()
            if owner_tg == tg_id and not is_mod:
                store.mark_idol_self_release(tg_id, released_name=released_name, slots_before=slots_before)
            if is_mod and owner_tg != tg_id:
                AdminAuditLog.objects.create(
                    admin_tg_id=tg_id,
                    action='RELEASE_IDOL',
                    target_tg_id=owner_tg,
                    details=f"Liberó la Idol «{released_name}» en Celestia."
                )
            else:
                try:
                    AdminAuditLog.objects.create(
                        admin_tg_id=tg_id,
                        action='SELF_RELEASE_IDOL',
                        target_tg_id=owner_tg,
                        details=f"Liberó su cupo de «{released_name}» en Celestia."
                    )
                except Exception:
                    pass
                send_telegram_msg(
                    chat_id=owner_tg,
                    text=f"ℹ️ El Staff de <b>Celestia</b> ha liberado el cupo de <b>{py_html.escape(released_name)}</b>."
                )
            messages.info(request, f"El cupo de «{released_name}» ha sido liberado.")
            next_url = request.POST.get('next_url', '').strip()
            if next_url.startswith('/celestia/'):
                return redirect(next_url)
            return redirect(redir_idols)

        elif action == 'switch_to_client':
            active_cnt = IdolProfile.objects.filter(telegram_user_id=tg_id).count()
            if active_cnt > 0:
                messages.error(request, "Primero libera tus Idols activas si deseas volver a rol Cliente.")
                return redirect(redir_idols)
            ur = UserRole.objects.filter(telegram_id=tg_id).first()
            if ur:
                preserved_staff = ur.staff_role
                if str(tg_id) == ADMIN_TG_ID or ur.role == 'admin':
                    preserved_staff = 'admin'
                elif ur.role == 'moderador' and preserved_staff == 'none':
                    preserved_staff = 'moderador'
                ur.role = 'cliente'
                ur.staff_role = preserved_staff
                ur.save(update_fields=['role', 'staff_role'])
            else:
                UserRole.objects.get_or_create(
                    telegram_id=tg_id,
                    defaults={'role': 'cliente', 'staff_role': 'admin' if str(tg_id) == ADMIN_TG_ID else 'none'},
                )
            try:
                AdminAuditLog.objects.create(
                    admin_tg_id=tg_id,
                    action='IDOL_TO_CLIENT',
                    target_tg_id=tg_id,
                    details="Volvió voluntariamente al rol Cliente (sin Idols activas).",
                )
            except Exception:
                pass
            messages.success(request, "🥂 Tu cuenta cambió a rol Cliente. Cuando quieras volver a ser Idol, elige tu personaje aquí.")
            return redirect(redir_idols)

        elif action == 'warn_idol_activity':
            if not is_mod:
                messages.error(request, "Solo el Admin o Staff puede enviar avisos de actividad.")
                return redirect(redir_idols)
            target_uid_raw = request.POST.get('target_tg_id', '').strip()
            idol_name_ctx = request.POST.get('idol_name', '').strip()[:60]
            custom_note = request.POST.get('warning_note', '').strip()[:240]
            target_uid = _safe_tg_int(target_uid_raw)
            if not target_uid:
                messages.error(request, "Usuario inválido para enviar aviso.")
                return redirect(redir_idols)
            acts_map = {m['tg_id']: m for m in store.get_all_member_activities()}
            m_act = acts_map.get(target_uid, {})
            u_idols = list(IdolProfile.objects.filter(telegram_user_id=target_uid).values_list('stage_name', flat=True))
            idols_str = ", ".join(u_idols) if u_idols else (idol_name_ctx or "tu Idol")
            days_in = int(m_act.get('days_inactive', 999))
            days_lbl = f"{days_in} días sin actividad" if days_in < 900 else "sin mensajes recientes"
            quota = store.get_idol_retention_status(target_uid)
            note_blk = f"\n\n💬 <b>Nota del Staff:</b> <i>{py_html.escape(custom_note)}</i>" if custom_note else ""
            dm_txt = (
                f"🔔 <b>Aviso Oficial de Meta de Idol — Celestia</b> ✨\n\n"
                f"Hola <b>{py_html.escape(m_act.get('username') or 'Miembro')}</b>, el Staff revisó tu registro de actividad ({days_lbl}).\n"
                f"🎀 <b>Idol(s):</b> <b>{py_html.escape(idols_str)}</b>\n"
                f"📊 <b>Tu progreso:</b> <code>{py_html.escape(quota['progress_text'])}</code> ({py_html.escape(quota['status_badge'])})\n"
                f"📌 <b>Mínimo para conservar tu Idol:</b> al menos <b>{quota['min_posts_week']} posts con hashtag</b> en la semana <b>o</b> <b>{quota['min_roles_month']} roles completados</b> en el mes.{note_blk}\n\n"
                f"Completa tu meta o solicita un <b>Permiso de Ausencia (Hiatus)</b> desde el botón inferior."
            )
            ok_dm = send_telegram_msg(
                chat_id=target_uid,
                text=dm_txt,
                button_text="🌙 Abrir Portal / Pedir Hiatus",
                button_url=f"{_app_url()}/celestia/portal/?tg_id={target_uid}&tab=hiatus",
                sync=True,
            )
            store.record_idol_activity_notice(
                target_uid,
                sent_by=tg_username,
                note=custom_note or quota['progress_text'],
                idol_names=idols_str,
            )
            AdminAuditLog.objects.create(
                admin_tg_id=tg_id,
                action='WARN_IDOL_ACTIVITY',
                target_tg_id=target_uid,
                details=f"Aviso de actividad enviado por Idol(s): {idols_str} ({quota['progress_text']})" + (f" | Nota: {custom_note}" if custom_note else ""),
            )
            if ok_dm:
                messages.success(request, f"🔔 Aviso de actividad enviado por privado a la dueña de «{idols_str}».")
            else:
                messages.warning(request, f"Aviso registrado en la lista para «{idols_str}», pero el bot no pudo entregar el DM (el usuario no ha iniciado chat con el bot).")
            return redirect(redir_idols)

        elif action == 'warn_weekly_posts_bulk':
            if not is_mod:
                messages.error(request, "Solo el Admin o Staff puede enviar avisos masivos.")
                return redirect(redir_idols)
            t_mode_pw = (request.POST.get('warn_scope') or 'urgent').strip().lower()
            custom_note_pw = request.POST.get('warning_note', '').strip()[:240]
            force_resend_pw = (request.POST.get('force_resend') == '1')
            res_pw = store.send_weekly_posts_dm_warnings(
                target_mode=t_mode_pw,
                sent_by=tg_username,
                custom_note=custom_note_pw,
                respect_cooldown_hours=(0 if force_resend_pw else 24),
                app_url=_app_url(),
            )
            AdminAuditLog.objects.create(
                admin_tg_id=tg_id,
                action='WARN_WEEKLY_POSTS_BULK',
                details=(
                    f"Aviso rápido posts semanales ({t_mode_pw}): "
                    f"{res_pw['sent']} entregados, {res_pw['failed']} fallidos, "
                    f"{res_pw['skipped_cooldown']} omitidos (cooldown)"
                ),
            )
            if res_pw['targets'] == 0:
                messages.info(request, "✨ No hay Idols pendientes en esta categoría.")
            elif res_pw['sent'] > 0:
                extra_sk = f" ({res_pw['skipped_cooldown']} ya avisada(s) recientemente)" if res_pw['skipped_cooldown'] else ""
                messages.success(request, f"📩 Aviso de posts semanales enviado a {res_pw['sent']} Idol(s){extra_sk}.")
            elif res_pw['skipped_cooldown'] == res_pw['targets']:
                messages.info(request, "Todas las Idols pendientes ya fueron avisadas en las últimas 24h.")
            else:
                messages.warning(request, f"Aviso registrado para {res_pw['failed']} Idol(s), pero el bot no pudo entregar el DM.")
            return redirect(redir_idols)

        elif action == 'add_idol_post_manual':
            if not is_mod:
                messages.error(request, "Solo el Admin o Staff puede acreditar posts manualmente.")
                return redirect(redir_idols)
            target_uid_raw = request.POST.get('target_tg_id', '').strip()
            idol_name_ctx = request.POST.get('idol_name', '').strip()[:60]
            post_tag = (request.POST.get('post_tag') or 'ig').strip().lower()
            if post_tag not in ('ig', 'of', 'hot', 'antojo'):
                post_tag = 'ig'
            target_uid = _safe_tg_int(target_uid_raw)
            if not target_uid:
                messages.error(request, "Usuario inválido para sumar post.")
                return redirect(redir_idols)
            store.staff_adjust_hashtag_posts(
                target_uid,
                tag=post_tag,
                delta=1,
                actor_tg_id=tg_id,
                actor_label=tg_username,
                note=f"Radar Catálogo ({idol_name_ctx or target_uid})",
            )
            q_new = store.get_idol_retention_status(target_uid)
            messages.success(request, f"📸 +1 post (#{post_tag.capitalize()}) sumado a {idol_name_ctx or target_uid} · Ahora: {q_new['progress_text']} ({q_new['status_badge']}).")
            return redirect(redir_idols)

        elif action == 'warn_all_inactive_idols':
            if not is_mod:
                messages.error(request, "Solo el Admin o Staff puede enviar avisos masivos.")
                return redirect(redir_idols)
            custom_note = request.POST.get('warning_note', '').strip()[:240]
            acts_map = {m['tg_id']: m for m in store.get_all_member_activities()}
            pm_map_all = store.get_all_post_music_map()
            rp_map_all = store.get_all_rp_stats_map()
            ia_cfg = store.get_inactivity_auto_config()
            min_pw = int(ia_cfg.get('min_posts_week', 2) or 2)
            min_rm = int(ia_cfg.get('min_roles_month', 2) or 2)
            enforce_q = bool(ia_cfg.get('enforce_quota', True))
            idols_by_owner = defaultdict(list)
            for idl in IdolProfile.objects.all().order_by('stage_name'):
                idols_by_owner[idl.telegram_user_id].append(idl.stage_name)

            targets = []
            for owner_uid, idl_names in idols_by_owner.items():
                if str(owner_uid) == str(ADMIN_TG_ID):
                    continue
                m_act = acts_map.get(owner_uid, {})
                if m_act.get('is_banned') or m_act.get('is_hiatus'):
                    continue
                pw_u = int((pm_map_all.get(owner_uid) or {}).get('week_posts', 0) or 0)
                rm_u = int((rp_map_all.get(owner_uid) or {}).get('idol_month_sessions', 0) or 0)
                q_u = store.evaluate_idol_retention_quota(
                    posts_week=pw_u,
                    rp_month_sessions=rm_u,
                    is_hiatus=False,
                    min_posts_week=min_pw,
                    min_roles_month=min_rm,
                )
                in_risk = (not q_u['compliant']) if enforce_q else (m_act.get('status') in ('inactive', 'warning'))
                if enforce_q and m_act.get('status') in ('inactive', 'warning') and not q_u['compliant']:
                    in_risk = True
                if in_risk:
                    targets.append((owner_uid, idl_names, m_act, q_u))

            if not targets:
                messages.info(request, "Todas las Idols cumplen el mínimo (2 posts/sem o 2 roles/mes) o tienen Hiatus vigente.")
                return redirect(redir_idols)

            sent_ok = 0
            note_blk = f"\n\n💬 <b>Nota del Staff:</b> <i>{py_html.escape(custom_note)}</i>" if custom_note else ""
            for owner_uid, idl_names, m_act, q_u in targets:
                idols_str = ", ".join(idl_names)
                days_in = int(m_act.get('days_inactive', 999))
                days_lbl = f"{days_in} días sin actividad" if days_in < 900 else "sin mensajes recientes"
                dm_txt = (
                    f"🔔 <b>Aviso Oficial de Meta de Idol — Celestia</b> ✨\n\n"
                    f"Hola <b>{py_html.escape(m_act.get('username') or 'Miembro')}</b>, revisamos tu registro de Idol ({days_lbl}).\n"
                    f"🎀 <b>Idol(s) en revisión:</b> <b>{py_html.escape(idols_str)}</b>\n"
                    f"📊 <b>Tu progreso:</b> <code>{py_html.escape(q_u['progress_text'])}</code>\n"
                    f"📌 <b>Mínimo para conservar tu Idol:</b> al menos <b>{q_u['min_posts_week']} posts con hashtag</b> en la semana <b>o</b> <b>{q_u['min_roles_month']} roles completados</b> en el mes.{note_blk}\n\n"
                    f"Completa tu meta o solicita un <b>Permiso de Ausencia (Hiatus)</b> desde el botón inferior."
                )
                ok_dm = send_telegram_msg(
                    chat_id=owner_uid,
                    text=dm_txt,
                    button_text="🌙 Abrir Portal / Pedir Hiatus",
                    button_url=f"{_app_url()}/celestia/portal/?tg_id={owner_uid}&tab=hiatus",
                    sync=True,
                )
                store.record_idol_activity_notice(
                    owner_uid,
                    sent_by=tg_username,
                    note=custom_note or q_u['progress_text'],
                    idol_names=idols_str,
                )
                if ok_dm:
                    sent_ok += 1

            AdminAuditLog.objects.create(
                admin_tg_id=tg_id,
                action='WARN_ALL_INACTIVE_IDOLS',
                details=f"Aviso masivo a Idols inactivas/en riesgo: {sent_ok}/{len(targets)} entregados.",
            )
            messages.success(request, f"📩 Aviso enviado a {sent_ok}/{len(targets)} dueña(s) de Idols en riesgo o inactivas.")
            return redirect(redir_idols)

        elif action == 'save_rp_ad':
            stage_n = request.POST.get('stage_name', '').strip()[:60]
            owns_stage = IdolProfile.objects.filter(telegram_user_id=tg_id, stage_name__iexact=stage_n).exists() if stage_n else False
            is_idol_u = owns_stage or IdolProfile.objects.filter(telegram_user_id=tg_id).exists() or bool(role_obj and role_obj.role == 'idol')
            if not is_idol_u:
                messages.error(request, "Solo las Idols pueden personalizar su anuncio /disponible.")
                return redirect(redir_idols)
            if request.POST.get('reset_ad') == '1':
                store.reset_rp_ad_config(tg_id, stage_name=stage_n)
                messages.success(request, f"♻️ Anuncio /disponible de «{stage_n or 'tu perfil'}» restablecido al formato estándar.")
                return redirect(redir_idols)
            ad_data = {
                'style': request.POST.get('ad_style', 'classic').strip().lower(),
                'title': request.POST.get('ad_title', '').strip()[:60],
                'phrase': request.POST.get('ad_phrase', '').strip()[:220],
                'genres': request.POST.get('ad_genres', '').strip()[:100],
                'schedule': request.POST.get('ad_schedule', '').strip()[:80],
                'media_type': request.POST.get('ad_media_type', 'none').strip().lower(),
                'media_ref': request.POST.get('ad_media_ref', '').strip()[:500],
            }
            if request.POST.get('clear_media') == '1':
                ad_data['media_type'] = 'none'
                ad_data['media_ref'] = ''
            store.save_rp_ad_config(tg_id, ad_data, stage_name=stage_n)
            messages.success(request, f"✨ Anuncio /disponible de «{stage_n or 'tu perfil'}» guardado. Saldrá así la próxima vez que uses /disponible.")
            return redirect(redir_idols)

        elif action == 'preview_rp_ad':
            stage_n = request.POST.get('stage_name', '').strip()[:60]
            idl_obj = IdolProfile.objects.filter(telegram_user_id=tg_id, stage_name__iexact=stage_n).first() if stage_n else IdolProfile.objects.filter(telegram_user_id=tg_id).first()
            idl_disp = f"{idl_obj.stage_name} ({idl_obj.group})" if (idl_obj and idl_obj.group) else (idl_obj.stage_name if idl_obj else tg_username)
            idl_st = idl_obj.stage_name if idl_obj else stage_n
            ad_c = store.get_rp_ad_config(tg_id, stage_name=idl_st)
            fake_sess = {
                'id': 0,
                'status': 'available',
                'idol_tg_id': tg_id,
                'idol_handle': tg_username,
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
            res_p, _ = store.send_rp_availability_card(tg_id, fake_sess)
            if isinstance(res_p, dict) and res_p.get('ok'):
                messages.success(request, f"🧪 Vista previa del anuncio de «{idl_st or 'tu perfil'}» enviada a tu chat privado con el bot.")
            else:
                messages.error(request, "No pude enviarte la vista previa por DM. Inicia primero @CelestiaKpop_bot en privado.")
            return redirect(redir_idols)

        elif action == 'invite_subunit':
            partner_uid_raw = request.POST.get('partner_tg_id', '').strip()
            unit_name = request.POST.get('unit_name', '').strip()[:50]
            if not IdolProfile.objects.filter(telegram_user_id=tg_id).exists():
                messages.error(request, "Debes tener al menos una Idol registrada para formar una Sub-unidad.")
                return redirect(redir_idols)
            partner_uid = _safe_tg_int(partner_uid_raw)
            if not partner_uid:
                messages.error(request, "Selecciona a una compañera válida para invitar.")
                return redirect(redir_idols)
            inv_obj, err_inv = store.create_subunit_invite(tg_id, partner_uid, unit_name=unit_name)
            if err_inv:
                messages.error(request, err_inv)
                return redirect(redir_idols)
            send_telegram_msg(
                chat_id=partner_uid,
                text=(
                    f"👯‍♀️ <b>¡Invitación de Sub-unidad / Dúo!</b>\n\n"
                    f"🎀 <b>{py_html.escape(inv_obj['from_stage'])}</b> ({py_html.escape(tg_username)}) te invita a formar el Dúo:\n"
                    f"✨ <b>{py_html.escape(inv_obj['unit_name'])}</b>\n\n"
                    f"Aparecerán conectadas en el Catálogo y podrán abrir roles juntas."
                ),
                inline_keyboard=[[
                    {'text': '✅ Aceptar Dúo', 'callback_data': f"subunit_acc:{inv_obj['id']}"},
                    {'text': '❌ Rechazar', 'callback_data': f"subunit_rej:{inv_obj['id']}"},
                ]],
            )
            messages.success(request, f"📩 Invitación enviada a {inv_obj['to_stage']} para formar «{inv_obj['unit_name']}».")
            return redirect(redir_idols)

        elif action == 'respond_subunit':
            invite_id = request.POST.get('invite_id', '').strip()
            decision = request.POST.get('decision', '').strip().lower()
            accept_f = (decision == 'accept')
            res_u, status_u = store.respond_subunit_invite(invite_id, tg_id, accept=accept_f)
            if not res_u:
                messages.error(request, status_u)
                return redirect(redir_idols)
            if status_u == 'accepted':
                other_uid = int(res_u['idol_a_uid']) if int(res_u['idol_b_uid']) == tg_id else int(res_u['idol_b_uid'])
                other_st = res_u['idol_a_stage'] if int(res_u['idol_b_uid']) == tg_id else res_u['idol_b_stage']
                my_st = res_u['idol_b_stage'] if int(res_u['idol_b_uid']) == tg_id else res_u['idol_a_stage']
                send_telegram_msg(
                    chat_id=other_uid,
                    text=(
                        f"👯‍♀️ <b>¡Sub-unidad Oficial Formada!</b>\n"
                        f"<b>{py_html.escape(my_st)}</b> aceptó formar <b>{py_html.escape(res_u['name'])}</b> contigo.\n"
                        f"Ya pueden usar <code>/disponible duo</code> para abrir roles juntas."
                    ),
                )
                messages.success(request, f"👯‍♀️ ¡Sub-unidad «{res_u['name']}» formada con {other_st}!")
            else:
                from_uid_rej = int(res_u.get('from_uid') or 0)
                if from_uid_rej:
                    send_telegram_msg(
                        chat_id=from_uid_rej,
                        text=f"ℹ️ <b>{py_html.escape(res_u.get('to_stage') or 'Tu compañera')}</b> rechazó la invitación del Dúo «{py_html.escape(res_u.get('unit_name') or 'Dúo')}».",
                    )
                messages.info(request, "Invitación de Sub-unidad rechazada.")
            return redirect(redir_idols)

        elif action == 'dissolve_subunit':
            rem_u, err_d = store.dissolve_idol_subunit(tg_id)
            if err_d:
                messages.error(request, err_d)
                return redirect(redir_idols)
            other_uid = int(rem_u['idol_a_uid']) if int(rem_u['idol_b_uid']) == tg_id else int(rem_u['idol_b_uid'])
            my_st = rem_u['idol_b_stage'] if int(rem_u['idol_b_uid']) == tg_id else rem_u['idol_a_stage']
            send_telegram_msg(
                chat_id=other_uid,
                text=f"ℹ️ <b>{py_html.escape(my_st)}</b> ha disuelto la Sub-unidad <b>{py_html.escape(rem_u.get('name') or 'Dúo')}</b>.",
            )
            messages.info(request, f"Has salido de la Sub-unidad «{rem_u.get('name') or 'Dúo'}».")
            return redirect(redir_idols)

        elif action == 'toggle_pin_review':
            stage_n = request.POST.get('stage_name', '').strip()[:60]
            sid_raw = request.POST.get('session_id', '').strip()
            owns_idol = IdolProfile.objects.filter(telegram_user_id=tg_id).exists()
            sid_int = _safe_tg_int(sid_raw)
            if not owns_idol or not sid_int:
                messages.error(request, "No se pudo fijar esa reseña.")
                return redirect(redir_idols)
            pinned_res, pin_msg = store.toggle_pin_idol_review(tg_id, stage_n, sid_int)
            if pinned_res is None:
                messages.error(request, pin_msg)
            elif pinned_res:
                messages.success(request, pin_msg)
            else:
                messages.info(request, pin_msg)
            return redirect(redir_idols)

        elif action == 'create_plot':
            title_pl = request.POST.get('title', '').strip()
            looking_pl = request.POST.get('looking_for', '').strip()
            desc_pl = request.POST.get('description', '').strip()
            genres_pl = request.POST.get('genres', '').strip()
            is_duo_pl = request.POST.get('is_duo') == '1'
            stage_n_pl = request.POST.get('stage_name', '').strip()[:60]
            idl_pl = (
                IdolProfile.objects.filter(telegram_user_id=tg_id, stage_name__iexact=stage_n_pl).first()
                if stage_n_pl else IdolProfile.objects.filter(telegram_user_id=tg_id).order_by('stage_name').first()
            )
            st_pl = idl_pl.stage_name if idl_pl else stage_n_pl
            pl_obj, err_pl = store.create_idol_plot(
                tg_id=tg_id,
                idol_handle=tg_username,
                stage_name=st_pl,
                title=title_pl,
                looking_for=looking_pl,
                description=desc_pl,
                genres=genres_pl,
                is_duo=is_duo_pl,
            )
            if err_pl:
                messages.error(request, err_pl)
            else:
                messages.success(request, f"🎬 Búsqueda de trama #{pl_obj['id']} publicada en la cartelera.")
            return redirect(redir_idols)

        elif action == 'apply_plot':
            plot_id_a = request.POST.get('plot_id', '').strip()
            note_a = request.POST.get('note', '').strip()
            pl_res, err_ap = store.apply_to_idol_plot(plot_id_a, tg_id, tg_username, note=note_a)
            if err_ap:
                messages.error(request, err_ap)
                return redirect(redir_idols)
            note_line = f"\n📝 <i>«{py_html.escape(note_a)}»</i>" if note_a else ""
            send_telegram_msg(
                chat_id=int(pl_res['idol_tg_id']),
                text=(
                    f"🙋 <b>¡Nueva postulación para tu trama #{pl_res['id']}!</b>\n\n"
                    f"🎬 <b>Trama:</b> {py_html.escape(pl_res['title'])}\n"
                    f"👤 <b>Postulante:</b> {py_html.escape(tg_username)}{note_line}\n\n"
                    f"¿Quieres abrir una cita de rol con esta persona ahora?"
                ),
                inline_keyboard=[[
                    {'text': '✅ Aceptar y Abrir Cita', 'callback_data': f"plot_accept:{pl_res['id']}:{tg_id}"},
                ]],
            )
            messages.success(request, f"🙋 ¡Te postulaste a la trama #{pl_res['id']} de {pl_res['stage_name']}! Le avisamos por privado.")
            return redirect(redir_idols)

        elif action == 'accept_plot_applicant':
            plot_id_pa = request.POST.get('plot_id', '').strip()
            client_uid_raw = request.POST.get('client_tg_id', '').strip()
            cli_uid = _safe_tg_int(client_uid_raw)
            if not cli_uid:
                messages.error(request, "Postulante inválido.")
                return redirect(redir_idols)
            sess_pa, plot_pa, err_pa = store.accept_idol_plot_applicant(plot_id_pa, tg_id, cli_uid)
            if err_pa:
                messages.error(request, err_pa)
                return redirect(redir_idols)
            target_cid = sess_pa.get('chat_id')
            if target_cid:
                res_pc, used_m = store.send_rp_availability_card(
                    chat_id=target_cid,
                    session=sess_pa,
                    message_thread_id=sess_pa.get('topic_id'),
                )
                pm_id = (res_pc.get('result') or {}).get('message_id') if isinstance(res_pc, dict) and res_pc.get('ok') else None
                if pm_id:
                    store.attach_rp_session_message(sess_pa['id'], pm_id, has_media=used_m)
            send_telegram_msg(
                chat_id=cli_uid,
                text=(
                    f"🎉 <b>¡Te aceptaron en la trama #{plot_pa['id']}!</b>\n"
                    f"🎀 <b>Idol:</b> {py_html.escape(plot_pa['stage_name'])} ({py_html.escape(plot_pa['idol_handle'])})\n"
                    f"🎬 <b>Trama:</b> {py_html.escape(plot_pa['title'])}\n"
                    f"Tu cita <code>#{sess_pa['id']}</code> ya está confirmada y lista para iniciar."
                ),
            )
            messages.success(request, f"🎉 ¡Postulante aceptado! Cita #{sess_pa['id']} abierta para «{plot_pa['title']}».")
            return redirect(redir_idols)

        elif action == 'close_plot':
            plot_id_c = request.POST.get('plot_id', '').strip()
            ok_c, msg_c = store.close_idol_plot(plot_id_c, tg_id, is_staff=is_mod)
            if ok_c:
                messages.info(request, msg_c)
            else:
                messages.error(request, msg_c)
            return redirect(redir_idols)

    all_idols = list(IdolProfile.objects.all().order_by('group', 'stage_name'))
    try:
        from core import stars_store as _st_dir
        idol_ranks_map = _st_dir.get_all_idol_ranks_map()
        idol_colab_counts = _st_dir.get_all_idol_colab_counts()
    except Exception:
        idol_ranks_map = {}
        idol_colab_counts = {}
    subunits_map = store.get_all_idol_subunits_map()
    pinned_reviews_map = store.get_all_pinned_reviews_map()
    open_plots_raw = store.list_idol_plots(only_open=True)
    idols_by_tg_pre = defaultdict(list)
    for _i in all_idols:
        idols_by_tg_pre[_i.telegram_user_id].append(_i.stage_name)
    activities_by_tg = {m['tg_id']: m for m in store.get_all_member_activities(idols_by_tg=idols_by_tg_pre)}

    notices_map = store.get_idol_activity_notices()
    post_music_bulk = store.get_all_post_music_map()
    rp_stats_bulk = store.get_all_rp_stats_map()
    ia_cfg = store.get_inactivity_auto_config()
    min_pw_dir = int(ia_cfg.get('min_posts_week', 2) or 2)
    min_rm_dir = int(ia_cfg.get('min_roles_month', 2) or 2)
    grouped_dict = defaultdict(list)
    flat_idols_list = []
    occupied_payload = []
    existing_groups_set = set()
    status_counts = {'active': 0, 'warning': 0, 'inactive': 0, 'hiatus': 0, 'quota_missing': 0, 'newcomer': 0}

    for idol in all_idols:
        clean_grp = (idol.group or '').strip()
        if clean_grp:
            existing_groups_set.add(clean_grp)
        grp_title = clean_grp.upper() or 'SOLISTAS / INDEPENDIENTES'
        act = activities_by_tg.get(idol.telegram_user_id)
        owner_disp = idol.get_display_owner()
        photo_url = idol.safe_photo_url

        pm_row = post_music_bulk.get(idol.telegram_user_id)
        posts_week_cnt = pm_row['week_posts'] if pm_row else 0
        posts_month_cnt = pm_row['month_posts'] if pm_row else 0
        posts_total_cnt = pm_row['total_posts'] if pm_row else 0

        act_status = act['status'] if act else 'active'
        is_newcomer_owner = bool(act and act.get('is_newcomer'))
        if is_newcomer_owner:
            status_counts['newcomer'] += 1
        if act_status in status_counts:
            status_counts[act_status] += 1
        days_in = int(act.get('days_inactive', 0)) if act else 0
        if days_in >= 900:
            days_in_lbl = 'Sin msgs'
        elif days_in == 0:
            days_in_lbl = 'Hoy'
        elif days_in == 1:
            days_in_lbl = 'hace 1d'
        else:
            days_in_lbl = f'hace {days_in}d'

        last_notice = notices_map.get(str(idol.telegram_user_id))
        stage_low = (idol.stage_name or '').strip().lower()
        rp_owner_row = rp_stats_bulk.get(idol.telegram_user_id) or {}
        rp_stage_row = (rp_owner_row.get('by_idol') or {}).get(stage_low) or {}
        rp_avg_val = rp_stage_row.get('avg_rating') if rp_stage_row.get('ratings_count', 0) > 0 else rp_owner_row.get('avg_rating')
        rp_sess_val = int(rp_stage_row.get('sessions') or rp_owner_row.get('idol_sessions', 0))
        rp_rcnt_val = int(rp_stage_row.get('ratings_count') or rp_owner_row.get('ratings_count', 0))
        sub_info = subunits_map.get(idol.telegram_user_id)
        subunit_label = ''
        if sub_info:
            partner_st = sub_info.get('idol_b_stage') if int(sub_info.get('idol_a_uid') or 0) == idol.telegram_user_id else sub_info.get('idol_a_stage')
            subunit_label = f"{sub_info.get('name') or 'Dúo'} · con {partner_st}"
        colab_cnt = int(idol_colab_counts.get(idol.telegram_user_id, 0) or 0)
        medals_list = store.compute_idol_medals(
            rp_stat={'sessions': rp_sess_val, 'ratings_count': rp_rcnt_val, 'avg_rating': rp_avg_val},
            rank_info=idol_ranks_map.get(idol.telegram_user_id),
            colab_count=colab_cnt,
            subunit=sub_info,
            posts_total=posts_total_cnt,
        )
        pin_key = f"{idol.telegram_user_id}:{stage_low}"
        pinned_revs = [dict(x) for x in (pinned_reviews_map.get(pin_key) or []) if isinstance(x, dict)][:2]
        pinned_sids = {int(x.get('session_id') or 0) for x in pinned_revs}
        raw_revs_list = (rp_stage_row.get('recent_reviews') or rp_owner_row.get('recent_reviews') or [])[:6]
        tagged_revs = [{**rv, 'is_pinned': int(rv.get('session_id') or 0) in pinned_sids} for rv in raw_revs_list if isinstance(rv, dict)]

        quota_obj = store.evaluate_idol_retention_quota(
            posts_week=posts_week_cnt,
            rp_month_sessions=int(rp_owner_row.get('idol_month_sessions', 0) or 0),
            is_hiatus=(act_status == 'hiatus'),
            min_posts_week=min_pw_dir,
            min_roles_month=min_rm_dir,
        )
        notice_st_val, notice_st_lbl, _ = store._compute_notice_response_state(
            last_notice,
            last_msg_dt=act.get('last_msg_at') if act else None,
            last_react_dt=act.get('last_reaction_at') if act else None,
            last_rp_dt=store._parse_iso(rp_owner_row.get('last_rp_at')),
            is_compliant=bool(quota_obj.get('compliant')),
        )

        item_dict = {
            'id': idol.id,
            'stage_name': idol.stage_name,
            'group': clean_grp or 'Solista',
            'group_upper': grp_title,
            'owner': owner_disp,
            'telegram_user_id': idol.telegram_user_id,
            'is_mine': (idol.telegram_user_id == tg_id),
            'photo_url': photo_url,
            'can_release': (idol.telegram_user_id == tg_id) or is_mod,
            'activity_status': act_status,
            'activity_label': act['status_label'] if act else 'Activa',
            'is_newcomer': is_newcomer_owner,
            'days_since_join': int(act.get('days_since_join', 999)) if act else 999,
            'days_inactive': days_in,
            'days_inactive_label': days_in_lbl,
            'msg_week': int(act.get('msg_week', 0)) if act else 0,
            'msg_month': int(act.get('msg_month', 0)) if act else 0,
            'msg_total': int(act.get('msg_total', 0)) if act else 0,
            'react_month': int(act.get('react_month', 0)) if act else 0,
            'posts_week': posts_week_cnt,
            'posts_month': posts_month_cnt,
            'posts_total': posts_total_cnt,
            'last_notice': last_notice,
            'notice_status': notice_st_val,
            'notice_status_label': notice_st_lbl,
            'rp_rating_str': (
                ((rp_stats_bulk.get(idol.telegram_user_id) or {}).get('by_idol', {}).get((idol.stage_name or '').strip().lower()) or {}).get('avg_rating_str')
                if ((rp_stats_bulk.get(idol.telegram_user_id) or {}).get('by_idol', {}).get((idol.stage_name or '').strip().lower()) or {}).get('ratings_count', 0) > 0
                else (rp_stats_bulk.get(idol.telegram_user_id) or {}).get('avg_rating_str', 'Sin notas')
            ),
            'rp_ratings_count': int(
                ((rp_stats_bulk.get(idol.telegram_user_id) or {}).get('by_idol', {}).get((idol.stage_name or '').strip().lower()) or {}).get('ratings_count')
                or (rp_stats_bulk.get(idol.telegram_user_id) or {}).get('ratings_count', 0)
            ),
            'rp_hours_str': (
                ((rp_stats_bulk.get(idol.telegram_user_id) or {}).get('by_idol', {}).get((idol.stage_name or '').strip().lower()) or {}).get('hours_str')
                if ((rp_stats_bulk.get(idol.telegram_user_id) or {}).get('by_idol', {}).get((idol.stage_name or '').strip().lower()) or {}).get('sessions', 0) > 0
                else (rp_stats_bulk.get(idol.telegram_user_id) or {}).get('idol_hours_str', '0m')
            ),
            'rp_week_hours_str': (
                ((rp_stats_bulk.get(idol.telegram_user_id) or {}).get('by_idol', {}).get((idol.stage_name or '').strip().lower()) or {}).get('week_hours_str')
                if ((rp_stats_bulk.get(idol.telegram_user_id) or {}).get('by_idol', {}).get((idol.stage_name or '').strip().lower()) or {}).get('sessions', 0) > 0
                else (rp_stats_bulk.get(idol.telegram_user_id) or {}).get('idol_week_hours_str', '0m')
            ),
            'rp_sessions': int(
                ((rp_stats_bulk.get(idol.telegram_user_id) or {}).get('by_idol', {}).get((idol.stage_name or '').strip().lower()) or {}).get('sessions')
                or (rp_stats_bulk.get(idol.telegram_user_id) or {}).get('idol_sessions', 0)
            ),
            'rp_month_sessions': int((rp_stats_bulk.get(idol.telegram_user_id) or {}).get('idol_month_sessions', 0) or 0),
            'quota': quota_obj,
            'rp_reviews': tagged_revs,
            'pinned_reviews': pinned_revs,
            'medals': medals_list,
            'subunit_label': subunit_label,
            'colab_count': colab_cnt,
            'is_featured': bool(idol.is_featured),
            'featured_until_str': (
                timezone.localtime(idol.is_featured_until).strftime('%d/%m %H:%M')
                if idol.is_featured and idol.is_featured_until else ''
            ),
            'star_rank_label': (
                (idol_ranks_map.get(idol.telegram_user_id) or {}).get('label', '')
                if (idol_ranks_map.get(idol.telegram_user_id) or {}).get('min_stars', 0) > 0 else ''
            ),
        }
        grouped_dict[grp_title].append(item_dict)
        flat_idols_list.append(item_dict)
        occupied_payload.append({
            'id': idol.id,
            'name': idol.stage_name,
            'lower': idol.stage_name.strip().lower(),
            'owner': owner_disp,
        })

    status_counts['quota_missing'] = sum(1 for it in flat_idols_list if not it['quota']['compliant'] and not it['is_newcomer'])
    enforce_q_dir = bool(ia_cfg.get('enforce_quota', True))
    risk_owners_set = {
        it['telegram_user_id']
        for it in flat_idols_list
        if str(it['telegram_user_id']) != str(ADMIN_TG_ID)
        and not it['quota']['is_hiatus']
        and not it['is_newcomer']
        and ((not it['quota']['compliant']) if enforce_q_dir else (it['activity_status'] in ('inactive', 'warning')))
    }
    status_counts['at_risk'] = len(risk_owners_set)
    status_priority = {'inactive': 0, 'warning': 1, 'hiatus': 2, 'active': 3}
    idols_by_inactivity = sorted(
        flat_idols_list,
        key=lambda x: (
            0 if not x['quota']['compliant'] else 1,
            status_priority.get(x['activity_status'], 3),
            -x['days_inactive'],
            x['posts_week'],
            x['rp_month_sessions'],
            x['stage_name'].lower(),
        )
    )

    sorted_groups = sorted(grouped_dict.keys(), key=lambda g: ('ZZZ_' if 'SOLISTAS' in g else g))
    grouped_list = [
        {
            'name': g,
            'items': grouped_dict[g],
            'at_risk_count': sum(1 for it in grouped_dict[g] if it['activity_status'] in ('inactive', 'warning')),
        }
        for g in sorted_groups
    ]
    my_idols = [i for i in all_idols if i.telegram_user_id == tg_id]
    my_idol_cards = [
        {
            'id': i.id,
            'stage_name': i.stage_name,
            'group': (i.group or '').strip(),
            'group_label': (i.group or '').strip() or 'Solista',
            'photo_url': i.safe_photo_url,
        }
        for i in my_idols
    ]

    popular_kpop_groups = [
        'aespa', 'BLACKPINK', 'TWICE', 'IVE', 'LE SSERAFIM', 'NewJeans',
        'ITZY', '(G)I-DLE', 'Red Velvet', 'BABYMONSTER', 'ILLIT', 'NMIXX',
        'KISS OF LIFE', 'Stray Kids', 'BTS', 'ENHYPEN', 'SEVENTEEN', 'TXT', 'Solista',
    ]
    seen_low = set()
    group_suggestions = []
    for g in list(sorted(existing_groups_set)) + popular_kpop_groups:
        gl = g.lower()
        if gl not in seen_low:
            seen_low.add(gl)
            group_suggestions.append(g)

    change_quota = store.get_idol_change_quota(tg_id)
    can_change_now = is_mod or change_quota['can_change']
    next_reg_counts_as_swap = (not is_mod) and store.will_register_count_as_swap(tg_id, len(my_idols))
    can_register_more = (len(my_idols) < 2 or is_admin) and (is_mod or (not next_reg_counts_as_swap) or change_quota['can_change'])
    empty_slot_numbers = list(range(len(my_idols) + 1, 3))
    is_idol_role = (len(my_idols) > 0) or bool(role_obj and role_obj.role == 'idol')
    is_client_role = not is_idol_role
    auto_open_debut = (request.GET.get('debut') == '1') and can_register_more

    my_rp_ads_map = {}
    for mc in my_idol_cards:
        st_name_k = (mc.get('stage_name') or '').strip()
        ad_cfg_c = store.get_rp_ad_config(tg_id, stage_name=st_name_k)
        st_info = store.RP_AD_STYLES.get(ad_cfg_c.get('style', 'classic'), store.RP_AD_STYLES['classic'])
        mc['ad_style_label'] = st_info['label']
        mc['has_custom_ad'] = bool(
            ad_cfg_c.get('style') != 'classic'
            or ad_cfg_c.get('title')
            or ad_cfg_c.get('phrase')
            or ad_cfg_c.get('genres')
            or ad_cfg_c.get('schedule')
            or ad_cfg_c.get('media_type') != 'none'
        )
        my_rp_ads_map[st_name_k.lower()] = ad_cfg_c
    rp_ad_style_choices = store.get_rp_ad_style_choices_for_user(tg_id, is_staff=is_mod)
    featured_idols = [it for it in flat_idols_list if it.get('is_featured')]

    my_subunit = subunits_map.get(tg_id)
    my_subunit_partner_stage = ''
    if my_subunit:
        my_subunit_partner_stage = (
            my_subunit.get('idol_b_stage')
            if int(my_subunit.get('idol_a_uid') or 0) == tg_id
            else my_subunit.get('idol_a_stage')
        )
    my_subunit_invites = store.list_pending_subunit_invites_for_user(tg_id)
    seen_sub_uids = set()
    subunit_candidates = []
    for _ci in all_idols:
        cuid = int(_ci.telegram_user_id)
        if cuid == tg_id or cuid in subunits_map or cuid in seen_sub_uids:
            continue
        seen_sub_uids.add(cuid)
        subunit_candidates.append({
            'tg_id': cuid,
            'stage_name': _ci.stage_name,
            'group_label': (_ci.group or '').strip() or 'Solista',
            'owner': _ci.get_display_owner(),
        })
    subunit_candidates.sort(key=lambda x: x['stage_name'].lower())

    open_plots = []
    for pl in open_plots_raw:
        p_copy = dict(pl)
        p_copy['is_mine'] = (int(pl.get('idol_tg_id') or 0) == tg_id)
        p_copy['can_close'] = p_copy['is_mine'] or is_mod
        p_copy['already_applied'] = any(int(a.get('uid') or 0) == tg_id for a in (pl.get('applicants') or []))
        open_plots.append(p_copy)

    return render(request, 'celestia/idols_directory.html', {
        'tg_id': tg_id,
        'tg_username': tg_username,
        'is_admin': is_admin,
        'is_mod': is_mod,
        'is_idol_role': is_idol_role,
        'is_client_role': is_client_role,
        'auto_open_debut': auto_open_debut,
        'grouped_list': grouped_list,
        'total_idols': len(all_idols),
        'my_idols': my_idols,
        'my_idol_cards': my_idol_cards,
        'my_rp_ads_json': _safe_json_for_script(my_rp_ads_map),
        'rp_ad_style_choices': rp_ad_style_choices,
        'featured_idols': featured_idols,
        'my_subunit': my_subunit,
        'my_subunit_partner_stage': my_subunit_partner_stage,
        'my_subunit_invites': my_subunit_invites,
        'subunit_candidates': subunit_candidates,
        'open_plots': open_plots,
        'empty_slot_numbers': empty_slot_numbers,
        'can_register_more': can_register_more,
        'can_change_now': can_change_now,
        'next_reg_counts_as_swap': next_reg_counts_as_swap,
        'change_quota': change_quota,
        'group_suggestions': group_suggestions,
        'occupied_idols_json': _safe_json_for_script(occupied_payload),
        'idol_status_counts': status_counts,
        'idols_by_inactivity': idols_by_inactivity,
        'weekly_posts_warn': (store.build_weekly_posts_warning_list(skip_staff=False, cooldown_hours=24) if is_mod else None),
        'my_idol_retention': store.get_idol_retention_status(tg_id) if is_idol_role else None,
        'idol_retention_cfg': ia_cfg,
    })


# ==============================================================================
# 3. CENTRO DE CONTROL STAFF DE CELESTIA (GESTIÓN COMPLETA DEL GRUPO)
# ==============================================================================

@csrf_exempt
def staff_panel(request):
    tg_id = _resolve_tg_id(request)
    tg_username = _resolve_username(request, tg_id)
    is_admin, is_mod, role_obj = _get_staff_flags(tg_id)

    if not is_mod:
        messages.error(request, "Esta sección está reservada al Staff de Celestia.")
        return redirect(f"/celestia/portal/?tg_id={tg_id}&tg_username={encode_param(tg_username)}")

    active_tab = request.GET.get('tab', 'actividad')
    if active_tab not in ('actividad', 'tickets', 'moderacion', 'herramientas', 'estrellas', 'logs'):
        active_tab = 'actividad'
    inspect_tg_raw = request.GET.get('inspect', '').strip()
    gid = _group_id_or_none()

    if request.method == 'POST':
        action = request.POST.get('action', '').strip()
        store.invalidate_directory_cache()
        back_tab = request.POST.get('back_tab', active_tab)
        if back_tab not in ('actividad', 'tickets', 'moderacion', 'herramientas'):
            back_tab = 'herramientas'
        inspect_param = request.POST.get('inspect', '').strip()
        base_redirect = f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab={back_tab}"
        if inspect_param.isdigit():
            base_redirect += f"&inspect={inspect_param}"

        # --- A. TICKETS ---
        if action == 'reply_ticket':
            tid = request.POST.get('ticket_id', '').strip()
            reply_text = request.POST.get('reply_text', '').strip()
            new_status = request.POST.get('new_status', 'resolved').strip()
            if not reply_text:
                messages.error(request, "Escribe una respuesta antes de enviar.")
                return redirect(base_redirect)
            t = store.reply_ticket(tid, f"Staff ({tg_username})", reply_text, new_status=new_status)
            if t:
                send_telegram_msg(
                    chat_id=t['tg_id'],
                    text=(
                        f"🛡️ <b>Respuesta del Staff de Celestia — Ticket #{t['id']}</b>\n\n"
                        f"💬 {py_html.escape(reply_text)}\n\n"
                        f"<i>Estado actual: {'Resuelto ✅' if new_status == 'resolved' else 'En seguimiento 🔄'}</i>"
                    ),
                    button_text="📩 Ver Mis Tickets",
                    button_url=f"{_app_url()}/celestia/portal/?tg_id={t['tg_id']}&tab=tickets",
                )
                AdminAuditLog.objects.create(
                    admin_tg_id=tg_id, action='REPLY_TICKET', target_tg_id=t['tg_id'],
                    details=f"Respondió ticket #{tid} ({new_status})"
                )
                messages.success(request, f"Respuesta enviada al usuario del Ticket #{tid}.")
            return redirect(base_redirect)

        elif action == 'close_ticket':
            tid = request.POST.get('ticket_id', '').strip()
            store.update_ticket_status(tid, 'resolved')
            messages.info(request, f"Ticket #{tid} marcado como resuelto.")
            return redirect(base_redirect)

        # --- B. SOLICITUDES DE INGRESO ---
        elif action == 'selective_reset':
            if not is_admin:
                messages.error(request, 'Solo los Administradores pueden ejecutar un reinicio selectivo.')
                return redirect(base_redirect)
            scope = request.POST.get('reset_scope', '').strip()
            if scope == 'tickets_interviews':
                KingdomSetting.objects.filter(key__startswith='ticket:').delete()
                KingdomSetting.objects.filter(key__startswith='interview:').delete()
                KingdomSetting.objects.filter(key__startswith='joinreq:').delete()
                AdminAuditLog.objects.create(admin_tg_id=tg_id, action='CELESTIA_RESET_QUEUE', details='Limpieza de entrevistas, tickets y solicitudes')
                messages.success(request, 'Entrevistas, tickets y solicitudes limpiados. Tus miembros, monedas e idols siguen intactos.')
            elif scope == 'idols_list':
                deleted_count, _ = IdolProfile.objects.all().delete()
                AdminAuditLog.objects.create(admin_tg_id=tg_id, action='CELESTIA_RESET_IDOLS', details=f'Lista de idols reiniciada ({deleted_count} registros)')
                messages.success(request, f'Lista de Idols reiniciada ({deleted_count} registros eliminados) para nueva temporada en Celestia.')
            elif scope == 'analytics':
                KingdomSetting.objects.filter(key='celestia_stats_v1').delete()
                KingdomSetting.objects.filter(key__startswith='activity:').delete()
                AdminAuditLog.objects.create(admin_tg_id=tg_id, action='CELESTIA_RESET_ANALYTICS', details='Contadores de actividad y analítica reiniciados')
                messages.success(request, 'Analítica de 7 días y contadores de mensajes reiniciados a cero.')
            elif scope == 'full_zero':
                store.full_reset_from_zero(tg_id)
                messages.success(request, '🔄 Reinicio total desde 0 completado. Todos los miembros, idols, entrevistas, tickets y actividad fueron borrados; todos deberán registrarse desde 0 (incluidos quienes ya están en el grupo).')
            return redirect(base_redirect)

        elif action in ['approve_interview', 'reject_interview', 'request_interview_changes']:
            target_uid = request.POST.get('target_tg_id', '').strip()
            preset_code = request.POST.get('reason_code', '').strip()
            staff_note = request.POST.get('staff_note', '').strip()[:300]
            if not staff_note and preset_code:
                if action == 'request_interview_changes':
                    staff_note = store.INTERVIEW_CHANGE_REASONS.get(preset_code, '')
                elif action == 'reject_interview':
                    staff_note = store.INTERVIEW_REJECT_REASONS.get(preset_code, '')
            uid_int = _safe_tg_int(target_uid)
            if uid_int:
                if action == 'approve_interview':
                    _, ok, msg_txt = store.approve_interview_and_provision(
                        uid_int, reviewer=tg_id, group_id=gid, staff_note=staff_note
                    )
                    status_lbl = "✅ Entrevista APROBADA (Panel Staff)"
                elif action == 'request_interview_changes':
                    _, ok, msg_txt = store.request_interview_changes_and_notify(
                        uid_int, reviewer=tg_id, staff_note=staff_note
                    )
                    status_lbl = "💬 Corrección solicitada (Panel Staff)"
                else:
                    _, ok, msg_txt = store.reject_interview_and_notify(
                        uid_int, reviewer=tg_id, group_id=gid, staff_note=staff_note
                    )
                    status_lbl = "❌ Entrevista RECHAZADA (Panel Staff)"
                if ok:
                    store.sync_resolve_staff_alerts(
                        f"interview:{uid_int}",
                        status_line=status_lbl,
                        actor_label=py_html.escape(tg_username),
                    )
                    messages.success(request, msg_txt)
                else:
                    messages.error(request, msg_txt)
            return redirect(base_redirect)

        elif action == 'clear_interview_cooldown':
            target_uid = request.POST.get('target_tg_id', '').strip()
            uid_cl = _safe_tg_int(target_uid)
            if uid_cl:
                store.clear_interview_cooldown(uid_cl)
                messages.success(request, f"🔓 Periodo de espera retirado para el usuario {target_uid}.")
            return redirect(base_redirect)
        elif action == 'recheck_interview_tg_profile':
            target_uid = request.POST.get('target_tg_id', '').strip()
            uid_rc = _safe_tg_int(target_uid)
            if uid_rc:
                _, ok_rc, msg_rc = store.refresh_interview_tg_profile(uid_rc)
                if ok_rc:
                    messages.success(request, msg_rc)
                else:
                    messages.error(request, msg_rc)
            return redirect(base_redirect)

        elif action == 'remind_approved_interview':
            target_uid = request.POST.get('target_tg_id', '').strip()
            uid_rm = _safe_tg_int(target_uid)
            if uid_rm:
                ok, msg_txt = store.remind_approved_interview_join(uid_rm, actor_label=tg_username)
                if ok:
                    messages.success(request, msg_txt)
                else:
                    messages.error(request, msg_txt)
            return redirect(base_redirect)

        elif action == 'revoke_approved_interview':
            target_uid = request.POST.get('target_tg_id', '').strip()
            staff_note = request.POST.get('staff_note', '').strip()[:240]
            uid_rv = _safe_tg_int(target_uid)
            if uid_rv:
                _, ok, msg_txt = store.revoke_approved_interview_and_release(
                    uid_rv, reviewer=tg_id, group_id=gid, staff_note=staff_note
                )
                if ok:
                    messages.success(request, msg_txt)
                else:
                    messages.error(request, msg_txt)
            return redirect(base_redirect)

        elif action == 'save_interview_settings':
            cur_ic = store.get_interview_config()
            cur_ic['reject_cooldown_hours'] = request.POST.get('reject_cooldown_hours', '12')
            cur_ic['join_remind_hours'] = request.POST.get('join_remind_hours', '24')
            saved_ic = store.save_interview_config(cur_ic)
            messages.success(
                request,
                f"⚙️ Reglas de entrevistas guardadas (Espera tras rechazo: {saved_ic['reject_cooldown_hours']}h · Recordatorio de ingreso: {saved_ic['join_remind_hours']}h)."
            )
            return redirect(base_redirect)

        elif action in ['approve_join', 'decline_join']:
            target_uid = request.POST.get('target_tg_id', '').strip()
            target_chat = request.POST.get('target_chat_id', '').strip() or gid
            uid_int = _safe_tg_int(target_uid)
            if uid_int:
                if target_chat:
                    if action == 'approve_join':
                        res = approve_chat_join_request(target_chat, uid_int)
                    else:
                        res = decline_chat_join_request(target_chat, uid_int)
                else:
                    res = {'ok': False, 'error': 'TELEGRAM_GROUP_ID no configurado'}
                store.resolve_join_request(uid_int, 'approved' if action == 'approve_join' else 'declined')
                if target_chat:
                    j_lbl = "✅ Solicitud APROBADA (Panel Staff)" if action == 'approve_join' else "❌ Solicitud RECHAZADA (Panel Staff)"
                    store.sync_resolve_staff_alerts(
                        f"join:{uid_int}:{target_chat}",
                        status_line=j_lbl,
                        actor_label=py_html.escape(tg_username),
                    )
                AdminAuditLog.objects.create(
                    admin_tg_id=tg_id, action=action.upper(), target_tg_id=uid_int,
                    details=f"Solicitud de ingreso {'aprobada' if action == 'approve_join' else 'rechazada'}"
                )
                if res.get('ok'):
                    messages.success(request, f"Solicitud de {uid_int} {'aprobada' if action == 'approve_join' else 'rechazada'} en Telegram.")
                else:
                    messages.warning(request, f"Estado actualizado en panel (Telegram reportó: {res.get('error', 'sin respuesta')}).")
            return redirect(base_redirect)

        # --- C. AVISO DE INACTIVIDAD ---
        elif action == 'ping_inactive':
            target_uid = request.POST.get('target_tg_id', '').strip()
            uid_p = _safe_tg_int(target_uid)
            if uid_p:
                ok_p = send_telegram_msg(
                    chat_id=uid_p,
                    text=(
                        f"✨ <b>Recordatorio de Actividad — Celestia</b>\n\n"
                        f"Notamos que llevas varios días sin actividad o mensajes recientes en el grupo. "
                        f"Si estás ocupada/o, recuerda participar un poco o activar un <b>Permiso de Ausencia (Hiatus)</b> "
                        f"desde el Portal para proteger tu cupo."
                    ),
                    button_text="🌙 Activar Hiatus / Entrar",
                    button_url=f"{_app_url()}/celestia/portal/?tg_id={uid_p}&tab=hiatus",
                    sync=True,
                )
                AdminAuditLog.objects.create(
                    admin_tg_id=tg_id,
                    action='PING_INACTIVE_MEMBER',
                    target_tg_id=uid_p,
                    details=f"Recordatorio individual de actividad enviado (DM ok={ok_p}).",
                )
                if ok_p:
                    messages.success(request, f"📩 Recordatorio de actividad enviado por DM al ID {uid_p}.")
                else:
                    messages.warning(request, f"No se pudo enviar DM al ID {uid_p} (puede que aún no haya iniciado chat con el bot).")
            return redirect(base_redirect)

        elif action == 'add_idol_post_manual':
            target_uid = request.POST.get('target_tg_id', '').strip()
            uid_p = _safe_tg_int(target_uid)
            post_tag = (request.POST.get('post_tag') or 'ig').strip().lower()
            if post_tag not in ('ig', 'of', 'hot', 'antojo'):
                post_tag = 'ig'
            if uid_p:
                store.staff_adjust_hashtag_posts(
                    uid_p,
                    tag=post_tag,
                    delta=1,
                    actor_tg_id=tg_id,
                    actor_label=tg_username,
                    note="Panel Staff Actividad",
                )
                q_new = store.get_idol_retention_status(uid_p)
                messages.success(request, f"📸 +1 post (#{post_tag.capitalize()}) sumado al ID {uid_p} · Ahora: {q_new['progress_text']} ({q_new['status_badge']}).")
            else:
                messages.error(request, "ID inválido para sumar post.")
            return redirect(base_redirect)

        # --- D. MODERACIÓN Y EXPEDIENTE ---
        elif action in ['warn_member', 'clear_warns', 'add_note', 'mute_member', 'unmute_member', 'ban_member', 'delete_user', 'update_member_roles', 'staff_quick_notice']:
            target_uid = request.POST.get('target_tg_id', '').strip()
            uid_int = _safe_tg_int(target_uid)
            if not uid_int:
                messages.error(request, "ID de miembro inválido.")
                return redirect(base_redirect)
            reason = request.POST.get('reason', '').strip()

            if action == 'warn_member':
                dossier = store.add_warning(uid_int, reason, tg_username)
                warn_count = len(dossier['warnings'])
                mod_cfg = store.get_mod_config()
                AdminAuditLog.objects.create(
                    admin_tg_id=tg_id, action='WARN_MEMBER', target_tg_id=uid_int,
                    details=f"Advertencia #{warn_count}: {reason}"
                )
                send_telegram_msg(
                    chat_id=uid_int,
                    text=(
                        f"⚠️ <b>Advertencia del Staff — Celestia ({warn_count}/3)</b>\n\n"
                        f"📝 <b>Motivo:</b> {py_html.escape(reason or 'Incumplimiento de normas')}"
                    ),
                )
                if warn_count >= 3 and mod_cfg.get('auto_mute_at_3_warns') and gid:
                    mins = int(mod_cfg.get('auto_mute_minutes', 120))
                    restrict_chat_member(gid, uid_int, minutes=mins, can_send=False)
                    store.record_sanction(uid_int, f"Auto-silencio {mins}m (3 advertencias)", reason, tg_username)
                    messages.warning(request, f"Advertencia {warn_count}/3 registrada y silencio automático de {mins} min aplicado.")
                else:
                    messages.success(request, f"Advertencia {warn_count}/3 registrada para el usuario {uid_int}.")

            elif action == 'clear_warns':
                store.clear_warnings(uid_int)
                messages.info(request, f"Advertencias limpiadas para {uid_int}.")

            elif action == 'add_note':
                if reason:
                    store.add_staff_note(uid_int, reason, tg_username)
                    messages.success(request, "Nota interna guardada en el expediente.")

            elif action == 'mute_member':
                try:
                    mins = max(5, min(43200, int(request.POST.get('minutes', 60))))
                except (ValueError, TypeError):
                    mins = 60
                res = restrict_chat_member(gid, uid_int, minutes=mins, can_send=False) if gid else {'ok': False, 'error': 'Sin TELEGRAM_GROUP_ID'}
                store.record_sanction(uid_int, f"Silencio {mins} min", reason, tg_username)
                AdminAuditLog.objects.create(
                    admin_tg_id=tg_id, action='MUTE_MEMBER', target_tg_id=uid_int,
                    details=f"Silenciado {mins}m: {reason}"
                )
                if res.get('ok'):
                    messages.success(request, f"Usuario {uid_int} silenciado por {mins} minutos en Telegram.")
                else:
                    messages.warning(request, f"Sanción anotada en expediente (Telegram: {res.get('error', 'requiere bot admin')}).")

            elif action == 'unmute_member':
                res = restrict_chat_member(gid, uid_int, minutes=0, can_send=True) if gid else {'ok': False, 'error': 'Sin TELEGRAM_GROUP_ID'}
                store.record_sanction(uid_int, "Silencio retirado", reason, tg_username)
                if res.get('ok'):
                    messages.success(request, f"Permisos de chat restaurados para {uid_int}.")
                else:
                    messages.warning(request, f"Registrado (Telegram: {res.get('error', 'sin respuesta')}).")

            elif action == 'update_member_roles':
                if not is_admin:
                    messages.error(request, "Solo los Administradores pueden modificar roles.")
                else:
                    new_role = (request.POST.get('new_role') or 'none').strip().lower()
                    new_staff = (request.POST.get('new_staff') or 'none').strip().lower()
                    if new_role not in ('idol', 'cliente', 'none'):
                        new_role = 'none'
                    if new_staff not in ('none', 'moderador', 'admin'):
                        new_staff = 'none'
                    if str(uid_int) == str(ADMIN_TG_ID):
                        new_staff = 'admin'
                    UserRole.objects.update_or_create(
                        telegram_id=uid_int,
                        defaults={'role': new_role, 'staff_role': new_staff},
                    )
                    AdminAuditLog.objects.create(
                        admin_tg_id=tg_id,
                        action='update_member_roles',
                        target_tg_id=uid_int,
                        details=f"Rol={new_role}, Staff={new_staff}",
                    )
                    messages.success(request, f"✦ Roles de {uid_int} actualizados: Rol={new_role.upper()} · Staff={new_staff.upper()}.")

            elif action == 'delete_user':
                if not is_admin:
                    messages.error(request, "Solo los Administradores pueden borrar usuarios del sistema.")
                elif str(uid_int) in (str(ADMIN_TG_ID), str(tg_id)):
                    messages.error(request, "No puedes eliminar tu propia cuenta ni la del Administrador principal.")
                else:
                    store.delete_user_completely(uid_int, actor_tg_id=tg_id)
                    messages.success(request, f"Usuario {uid_int} eliminado completamente (perfil, saldo, idols y expediente).")
                    return redirect(f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=moderacion")

            elif action == 'ban_member':
                res = ban_chat_member(gid, uid_int) if gid else {'ok': False, 'error': 'Sin TELEGRAM_GROUP_ID'}
                UserRole.objects.update_or_create(
                    telegram_id=uid_int,
                    defaults={'is_banned': True, 'ban_reason': reason or 'Expulsado por Staff de Celestia'}
                )
                store.record_sanction(uid_int, "Expulsión / Ban", reason, tg_username)
                AdminAuditLog.objects.create(
                    admin_tg_id=tg_id, action='BAN_MEMBER', target_tg_id=uid_int,
                    details=f"Expulsado: {reason}"
                )
                if res.get('ok'):
                    messages.success(request, f"Usuario {uid_int} expulsado del grupo y bloqueado en Celestia.")
                else:
                    messages.warning(request, f"Bloqueado en la app (Telegram: {res.get('error', 'requiere bot admin')}).")

            elif action == 'staff_quick_notice':
                notice_kind = (request.POST.get('notice_kind') or 'all').strip().lower()
                ident_qn = store.get_member_identity_history(uid_int)
                t_lbl_qn = ident_qn.get('current_username') or ident_qn.get('current_name') or f"Miembro_{str(uid_int)[-4:]}"
                ok_any, dm_ok, grp_ok, kind_lbl = store.dispatch_staff_quick_notice(
                    kind=notice_kind,
                    target_uid=uid_int,
                    target_label=t_lbl_qn,
                    staff_uid=tg_id,
                    staff_label=tg_username,
                    group_chat_id=None,
                    also_group=False,
                    app_url=_app_url(),
                )
                if ok_any and dm_ok:
                    messages.success(request, f"Aviso '{kind_lbl}' enviado en privado (DM ✅) a {t_lbl_qn}.")
                else:
                    messages.warning(request, f"No se pudo enviar por privado (DM): {t_lbl_qn} aún no inicia una conversación con el bot.")

            return redirect(base_redirect)

        # --- E. FILTROS Y MODO NOCTURNO ---
        elif action == 'save_mod_config':
            try:
                ns = int(request.POST.get('night_start_hour', 2)) % 24
                ne = int(request.POST.get('night_end_hour', 8)) % 24
                am = max(5, min(1440, int(request.POST.get('auto_mute_minutes', 120))))
                iw = max(1, min(30, int(request.POST.get('inactive_warn_days', 4))))
                ic = max(iw + 1, min(60, int(request.POST.get('inactive_critical_days', 8))))
            except (ValueError, TypeError):
                ns, ne, am, iw, ic = 2, 8, 120, 4, 8

            app_tid_clean = (request.POST.get('app_topic_id') or '').strip()
            if app_tid_clean and not app_tid_clean.isdigit():
                app_tid_clean = ''
            store.save_mod_config({
                'anti_links': request.POST.get('anti_links') == '1',
                'delete_service_msgs': request.POST.get('delete_service_msgs') == '1',
                'night_mode_enabled': request.POST.get('night_mode_enabled') == '1',
                'night_start_hour': ns,
                'night_end_hour': ne,
                'auto_mute_at_3_warns': request.POST.get('auto_mute_at_3_warns') == '1',
                'auto_mute_minutes': am,
                'inactive_warn_days': iw,
                'inactive_critical_days': ic,
                'app_only_in_topic': request.POST.get('app_only_in_topic') == '1',
                'app_topic_id': app_tid_clean,
            })
            messages.success(request, "Configuración de moderación y filtros guardada.")
            return redirect(base_redirect)

        # --- F. GUÍA Y BIENVENIDA ---
        elif action == 'save_rp_topic_config':
            raw_tid = (request.POST.get('rp_topic_id') or '').strip()
            raw_min = (request.POST.get('min_minutes_to_rate') or '5').strip()
            raw_exp = (request.POST.get('auto_expire_available_hours') or '4').strip()
            raw_rem = (request.POST.get('active_remind_hours') or '4').strip()
            raw_cls = (request.POST.get('auto_close_active_hours') or '6').strip()
            clear_flag = (raw_tid == '' or raw_tid == '0')
            cfg_rp = store.save_rp_topic_config(
                chat_id=gid,
                topic_id=None if clear_flag else raw_tid,
                min_minutes_to_rate=raw_min,
                auto_expire_available_hours=raw_exp,
                active_remind_hours=raw_rem,
                auto_close_active_hours=raw_cls,
                clear_topic=clear_flag,
            )
            messages.success(
                request,
                f"🌟 Configuración de Citas guardada (Tema: {cfg_rp['topic_id'] or 'Cualquiera'} · Mín: {cfg_rp['min_minutes_to_rate']}m · Expirar: {cfg_rp['auto_expire_available_hours']}h · Auto-cierre rol: {cfg_rp['auto_close_active_hours']}h)."
            )
            return redirect(base_redirect)

        elif action == 'force_close_rp_session':
            raw_sid = (request.POST.get('session_id') or '').strip()
            reason_fc = (request.POST.get('reason') or '').strip()[:120]
            if raw_sid.isdigit():
                sess_fc, err_fc = store.force_close_rp_session(int(raw_sid), tg_id, staff_label=tg_username, reason=reason_fc)
                if err_fc:
                    messages.error(request, err_fc)
                else:
                    messages.success(request, f"🛡️ Cita #{sess_fc['id']} cerrada forzosamente y actualizada en Telegram.")
            return redirect(base_redirect)

        elif action == 'annul_rp_session':
            raw_sid = (request.POST.get('session_id') or '').strip()
            reason_an = (request.POST.get('reason') or '').strip()[:120]
            if raw_sid.isdigit():
                sess_an, prev_r_an, new_st_an, err_an = store.annul_rp_session(
                    int(raw_sid),
                    tg_id,
                    staff_label=tg_username,
                    reason=reason_an,
                )
                if err_an:
                    messages.error(request, err_an)
                else:
                    extra_r = f" (nota {prev_r_an}/10 eliminada)" if prev_r_an is not None else ""
                    extra_avg = ""
                    if isinstance(new_st_an, dict) and new_st_an.get('ratings_count', 0) > 0:
                        extra_avg = f" · Nuevo promedio: {new_st_an['avg_rating_str']}"
                    messages.success(
                        request,
                        f"🛡️ Rol #{sess_an['id']} anulado{extra_r}{extra_avg}. Tarjeta y estadísticas actualizadas.",
                    )
            return redirect(base_redirect)

        elif action == 'run_rp_cleanup_now':
            res_cl = store.run_rp_auto_cleanup()
            messages.success(
                request,
                f"🧹 Revisión de citas completada: {res_cl.get('expired', 0)} expiradas, {res_cl.get('reminded', 0)} recordatorios, {res_cl.get('auto_closed', 0)} roles auto-cerrados."
            )
            return redirect(base_redirect)

        elif action == 'save_inactivity_auto_config':
            cfg_ia = store.save_inactivity_auto_config(
                enabled=(request.POST.get('enabled') == '1'),
                warn_days=(request.POST.get('warn_days') or '7').strip(),
                grace_hours=(request.POST.get('grace_hours') or '24').strip(),
                cooldown_days=(request.POST.get('cooldown_days') or '3').strip(),
                enforce_quota=(request.POST.get('enforce_quota') == '1'),
                min_posts_week=(request.POST.get('min_posts_week') or '2').strip(),
                min_roles_month=(request.POST.get('min_roles_month') or '2').strip(),
                newcomer_grace_days=(request.POST.get('newcomer_grace_days') or '5').strip(),
                weekly_preventive_dm=(request.POST.get('weekly_preventive_dm') == '1'),
                weekly_digest_staff_dm=(request.POST.get('weekly_digest_staff_dm') == '1'),
                notify_idol_dm=(request.POST.get('notify_idol_dm') == '1'),
                notify_staff_dm=(request.POST.get('notify_staff_dm') == '1'),
                skip_staff=(request.POST.get('skip_staff') == '1'),
            )
            store.save_post_topics_config(
                topic_ig_id=(request.POST.get('topic_ig_id') or '').strip(),
                topic_of_id=(request.POST.get('topic_of_id') or '').strip(),
                topic_hot_id=(request.POST.get('topic_hot_id') or '').strip(),
                topic_antojo_id=(request.POST.get('topic_antojo_id') or '').strip(),
            )
            st_ia = "ACTIVADO" if cfg_ia['enabled'] else "DESACTIVADO"
            messages.success(
                request,
                f"🤖 Radar Idol {st_ia} (mín. {cfg_ia['min_posts_week']}p/sem o {cfg_ia['min_roles_month']}r/mes · {cfg_ia['warn_days']}d · nuevos {cfg_ia['newcomer_grace_days']}d · gracia {cfg_ia['grace_hours']}h) y Temas actualizados."
            )
            return redirect(base_redirect)

        elif action == 'run_inactivity_auto_now':
            res_ia = store.run_inactivity_auto_alert_check(force=True, actor_label=tg_username)
            messages.success(
                request,
                f"📡 Revisión ejecutada ({res_ia.get('checked', 0)} Idols · {res_ia.get('newcomers_skipped', 0)} nuevas protegidas): {res_ia.get('warned', 0)} avisadas · {res_ia.get('grace_expired', 0)} con plazo vencido."
            )
            return redirect(base_redirect)

        elif action == 'send_weekly_digest_now':
            res_wd = store.run_scheduled_weekly_monitoring(force_digest=True, app_url=_app_url())
            sent_wd = int((res_wd or {}).get('digest_sent', 0) or 0)
            fail_wd = int((res_wd or {}).get('digest_failed', 0) or 0)
            wd_msg = f"📊 Resumen semanal ({res_wd.get('week_key')}) enviado por DM a {sent_wd} Admin/Staff."
            if fail_wd > 0:
                wd_msg += f" ({fail_wd} sin DM iniciado con el bot)"
            messages.success(request, wd_msg)
            return redirect(base_redirect)

        elif action == 'save_guide':
            welcome_enabled = request.POST.get('welcome_enabled') == '1'
            welcome_message = request.POST.get('welcome_message', '').strip()[:600]
            welcome_message_idol = request.POST.get('welcome_message_idol', '').strip()[:600]
            welcome_message_client = request.POST.get('welcome_message_client', '').strip()[:600]
            welcome_media_type = request.POST.get('welcome_media_type', 'none').strip().lower()
            if welcome_media_type not in ('none', 'photo', 'animation'):
                welcome_media_type = 'none'
            welcome_media_url = request.POST.get('welcome_media_url', '').strip()[:500]
            raw_wtid = request.POST.get('welcome_topic_id', '').strip()
            welcome_topic_id = raw_wtid if raw_wtid.isdigit() else ''
            welcome_greet_button = request.POST.get('welcome_greet_button') == '1'
            welcome_delete_previous = request.POST.get('welcome_delete_previous') == '1'
            try:
                welcome_auto_delete_minutes = max(0, min(120, int(request.POST.get('welcome_auto_delete_minutes', '0') or 0)))
            except (ValueError, TypeError):
                welcome_auto_delete_minutes = 0
            welcome_dm_enabled = request.POST.get('welcome_dm_enabled') == '1'
            welcome_dm_note = request.POST.get('welcome_dm_note', '').strip()[:300]
            welcome_use_idol_photo = request.POST.get('welcome_use_idol_photo') == '1'
            welcome_include_interview_bio = request.POST.get('welcome_include_interview_bio') == '1'
            tagline = request.POST.get('tagline', '').strip()[:120]
            raw_steps = [s.strip() for s in request.POST.get('steps_text', '').splitlines() if s.strip()]
            raw_rules = [r.strip() for r in request.POST.get('rules_text', '').splitlines() if r.strip()]
            store.save_guide_config({
                'group_name': 'Celestia',
                'tagline': tagline or 'Comunidad Oficial K-Pop & Rol en Telegram',
                'welcome_enabled': welcome_enabled,
                'welcome_message': welcome_message,
                'welcome_message_idol': welcome_message_idol,
                'welcome_message_client': welcome_message_client,
                'welcome_media_type': welcome_media_type,
                'welcome_media_url': welcome_media_url,
                'welcome_topic_id': welcome_topic_id,
                'welcome_greet_button': welcome_greet_button,
                'welcome_delete_previous': welcome_delete_previous,
                'welcome_auto_delete_minutes': welcome_auto_delete_minutes,
                'welcome_dm_enabled': welcome_dm_enabled,
                'welcome_dm_note': welcome_dm_note,
                'welcome_use_idol_photo': welcome_use_idol_photo,
                'welcome_include_interview_bio': welcome_include_interview_bio,
                'steps': raw_steps[:8],
                'rules': raw_rules[:15],
            })
            messages.success(request, "Sistema de bienvenida, guía y reglas de Celestia actualizados.")
            return redirect(base_redirect)

        elif action == 'save_casino_settings':
            cfg_c = store.save_casino_config({
                'announce_jackpots': request.POST.get('casino_announce_jackpots') == '1',
                'topic_id': request.POST.get('casino_topic_id', '').strip(),
                'jackpot_min_win': request.POST.get('casino_jackpot_min_win', '2000').strip(),
            })
            st_lbl = "ACTIVOS" if cfg_c['announce_jackpots'] else "SILENCIADOS"
            messages.success(request, f"🎰 Configuración del Casino guardada (avisos de jackpot {st_lbl}, mínimo +{cfg_c['jackpot_min_win']:,} fichas).")
            return redirect(base_redirect)

        elif action == 'test_welcome':
            preview_role = request.POST.get('preview_role', 'client').strip().lower()
            if preview_role not in ('idol', 'client'):
                preview_role = 'client'
            bot_uname = getattr(settings, 'TELEGRAM_BOT_USERNAME', 'CelestiaKpop_bot')
            res_prev = store.send_member_welcome(
                chat_id=gid,
                telegram_id=tg_id,
                first_name=tg_username.lstrip('@') if tg_username else 'Staff',
                username=tg_username.lstrip('@') if tg_username else '',
                bot_username=bot_uname,
                is_preview=True,
                preview_target_chat_id=tg_id,
                override_role=preview_role,
            )
            if res_prev.get('ok'):
                lbl = 'Idol' if preview_role == 'idol' else 'Cliente'
                messages.success(request, f"🧪 Vista previa ({lbl}) enviada a tu chat privado con el bot.")
            else:
                messages.error(request, "No pude enviarte la vista previa por DM. Asegúrate de haber iniciado @CelestiaKpop_bot.")
            return redirect(base_redirect)

        # --- G. ENLACES DE INVITACIÓN ---
        elif action == 'create_invite':
            label = request.POST.get('label', '').strip() or 'Campaña Celestia'
            needs_approval = request.POST.get('creates_join_request') == '1'
            if not gid:
                messages.error(request, "Configura TELEGRAM_GROUP_ID en Render para crear enlaces de invitación.")
                return redirect(base_redirect)
            res = create_chat_invite_link(gid, label, creates_join_request=needs_approval)
            if res.get('ok') and res.get('result', {}).get('invite_link'):
                link_url = res['result']['invite_link']
                store.save_invite_record(label, link_url, creates_join_request=needs_approval)
                messages.success(request, f"Enlace creado para «{label}».")
            else:
                messages.error(request, f"Telegram no pudo crear el enlace: {res.get('error', 'verifica permisos de administrador')}.")
            return redirect(base_redirect)

        elif action == 'delete_invite':
            iid = request.POST.get('invite_id', '').strip()
            store.delete_invite_record(iid)
            messages.info(request, "Registro de enlace eliminado del panel.")
            return redirect(base_redirect)

        # --- H. ANUNCIOS AL GRUPO ---
        elif action == 'send_announcement':
            title = request.POST.get('title', '').strip() or 'Comunicado de Celestia'
            body = request.POST.get('body', '').strip()
            image_url = request.POST.get('image_url', '').strip()
            also_banner = request.POST.get('also_banner') == '1'

            if not body:
                messages.error(request, "Escribe el contenido del anuncio.")
                return redirect(base_redirect)

            if also_banner:
                KingdomSetting.set_val('broadcast_message', f"{title}: {body[:260]}")
                KingdomSetting.set_val('broadcast_active', 'true')

            sent_ok = False
            if gid:
                formatted = f"✨ <b>{py_html.escape(title)}</b>\n\n{py_html.escape(body)}"
                if image_url.startswith(('http://', 'https://')):
                    res = send_telegram_photo(gid, image_url, caption=formatted)
                    sent_ok = bool(res.get('ok'))
                else:
                    sent_ok = send_telegram_msg(
                        chat_id=gid,
                        text=formatted,
                        button_text="✨ Abrir Portal Celestia",
                        button_url=_bot_url("entrar"),
                        sync=True,
                    )
            store.save_announcement_record(title, body, image_url=image_url, sent_now=True)
            if sent_ok:
                messages.success(request, "Anuncio publicado en el grupo de Telegram.")
            else:
                messages.warning(request, "Anuncio guardado (verifica TELEGRAM_GROUP_ID / permisos del bot para envío directo al grupo).")
            return redirect(base_redirect)

        elif action == 'clear_banner':
            KingdomSetting.set_val('broadcast_active', 'false')
            messages.info(request, "Aviso global retirado de la cabecera.")
            return redirect(base_redirect)

        # --- I. PLANTILLAS RÁPIDAS DEL STAFF ---
        elif action == 'save_quick_template':
            tpl_title = request.POST.get('tpl_title', '').strip()
            tpl_text = request.POST.get('tpl_text', '').strip()
            tpl_topic = request.POST.get('tpl_topic_id', '').strip()
            tpl_btn = request.POST.get('tpl_include_btn') == '1'
            if not tpl_title or not tpl_text:
                messages.error(request, "Completa el título y el texto de la plantilla.")
                return redirect(base_redirect)
            store.save_quick_template(tpl_title, tpl_text, topic_id=tpl_topic, include_portal_btn=tpl_btn)
            messages.success(request, f"Plantilla «{tpl_title}» guardada correctamente.")
            return redirect(base_redirect)

        elif action == 'send_quick_template':
            tpl_id = request.POST.get('tpl_id', '').strip()
            tpl = store.get_quick_template(tpl_id)
            if tpl and gid:
                tid = int(tpl['topic_id']) if str(tpl.get('topic_id', '')).isdigit() else None
                send_telegram_msg(
                    chat_id=gid,
                    text=tpl['text'],
                    button_text="✦ Abrir Celestia" if tpl.get('include_portal_btn') else None,
                    button_url=_bot_url("entrar") if tpl.get('include_portal_btn') else None,
                    message_thread_id=tid,
                )
                AdminAuditLog.objects.create(
                    admin_tg_id=tg_id,
                    action='CELESTIA_QUICK_TEMPLATE',
                    details=f"Plantilla enviada: {tpl['title']}" + (f" (Topic {tid})" if tid else ""),
                )
                messages.success(request, f"📤 Plantilla «{tpl['title']}» enviada al grupo.")
            elif not gid:
                messages.error(request, "TELEGRAM_GROUP_ID no está configurado.")
            return redirect(base_redirect)

        elif action == 'delete_quick_template':
            tpl_id = request.POST.get('tpl_id', '').strip()
            store.delete_quick_template(tpl_id)
            messages.info(request, "Plantilla eliminada.")
            return redirect(base_redirect)

        # --- J-0. PAREJA DEL DÍA AUTOMÁTICA ---
        elif action == 'save_daily_couple_config':
            dc_enabled = request.POST.get('dc_enabled') == '1'
            dc_hour = request.POST.get('dc_target_hour', '14:00').strip()
            dc_topic = request.POST.get('dc_topic_id', '').strip()
            saved_dc = store.save_daily_couple_config(enabled=dc_enabled, target_hour=dc_hour, topic_id=dc_topic)
            messages.success(request, f"💘 Configuración de Pareja del Día guardada (sorteo diario a las {saved_dc['target_hour']}).")
            return redirect(base_redirect)

        elif action == 'draw_daily_couple_now':
            if not gid:
                messages.error(request, "TELEGRAM_GROUP_ID no está configurado.")
                return redirect(base_redirect)
            dc_cfg = store.get_daily_couple_config()
            couple, sent_ok = store.send_daily_couple_announcement(gid, force_new=True, topic_id=dc_cfg.get('topic_id'))
            if sent_ok:
                pa_lbl = (couple.get('person_a') or {}).get('short', 'A')
                pb_lbl = (couple.get('person_b') or {}).get('short', 'B')
                messages.success(request, f"💘 ¡Nueva Pareja del Día sorteada y publicada en el grupo ({pa_lbl} × {pb_lbl})!")
            else:
                messages.warning(request, "Pareja del Día sorteada, pero no se pudo enviar al grupo (revisa permisos del bot).")
            return redirect(base_redirect)

        # --- J-0B. DISPATCH CELESTIA ---
        elif action == 'save_dispatch_config':
            dp_enabled = request.POST.get('dp_enabled') == '1'
            dp_hour = request.POST.get('dp_target_hour', '21:00').strip()
            dp_topic = request.POST.get('dp_topic_id', '').strip()
            saved_dp = store.save_dispatch_config(enabled=dp_enabled, target_hour=dp_hour, topic_id=dp_topic)
            messages.success(request, f"📰 Configuración de Dispatch Celestia guardada (exclusiva diaria a las {saved_dp['target_hour']}).")
            return redirect(base_redirect)

        elif action == 'publish_dispatch_now':
            if not gid:
                messages.error(request, "TELEGRAM_GROUP_ID no está configurado.")
                return redirect(base_redirect)
            dp_cfg = store.get_dispatch_config()
            custom_rumor = request.POST.get('custom_rumor', '').strip()
            name_a = request.POST.get('dp_name_a', '').strip()
            name_b = request.POST.get('dp_name_b', '').strip()
            dp_item, sent_ok = store.send_dispatch_to_group(
                gid,
                name_a=name_a or None,
                name_b=name_b or None,
                custom_text=custom_rumor,
                topic_id=dp_cfg.get('topic_id'),
            )
            if sent_ok:
                messages.success(request, f"📰 ¡Exclusiva #{dp_item['issue']} de Dispatch Celestia publicada en el grupo!")
            else:
                messages.warning(request, "Exclusiva generada, pero no se pudo enviar al grupo (revisa permisos del bot).")
            return redirect(base_redirect)

        # --- J. CUMPLEAÑOS DE CELESTIA ---
        elif action == 'save_bday_config':
            enabled = request.POST.get('bday_enabled') == '1'
            topic_id = request.POST.get('bday_topic_id', '').strip()
            store.save_birthday_config(enabled=enabled, topic_id=topic_id)
            messages.success(request, "🎂 Configuración de cumpleaños actualizada.")
            return redirect(base_redirect)

        elif action == 'celebrate_birthdays_now':
            b_cfg = store.get_birthday_config()
            target_label = request.POST.get('target_label', '').strip()
            target_kind = request.POST.get('target_kind', 'member').strip()
            target_sub = request.POST.get('target_sub', '').strip()
            target_date = request.POST.get('target_date', '').strip()
            if not gid:
                messages.error(request, "TELEGRAM_GROUP_ID no está configurado.")
                return redirect(base_redirect)
            if target_label:
                entries = [{'kind': target_kind, 'label': target_label, 'sublabel': target_sub, 'date_text': target_date}]
            else:
                entries = store.get_todays_birthdays()
            if not entries:
                messages.warning(request, "Hoy no hay cumpleaños registrados para felicitar automáticamente.")
                return redirect(base_redirect)
            store.send_birthday_greeting(gid, entries, topic_id=b_cfg.get('topic_id'))
            messages.success(request, "🎂 ¡Felicitación de cumpleaños enviada al grupo!")
            return redirect(base_redirect)

        # --- K-SYNC. AUTO-REGISTRAR MIEMBROS DEL GRUPO COMO CLIENTES (SIN BOTS) ---
        elif action == 'refund_idol_change_quota':
            t_uid = request.POST.get('target_tg_id', '').strip()
            t_uid_int = _safe_tg_int(t_uid)
            if t_uid_int:
                new_q = store.refund_idol_change_quota(t_uid_int, amount=1)
                AdminAuditLog.objects.create(
                    admin_tg_id=tg_id,
                    action='REFUND_IDOL_CHANGE_QUOTA',
                    target_tg_id=t_uid_int,
                    details=f"Devolvió +1 cambio mensual de Idol (quedó en {new_q['used']}/{new_q['limit']}).",
                )
                messages.success(request, f"✨ Se devolvió +1 cambio mensual al usuario {t_uid} (ahora {new_q['used']}/{new_q['limit']}).")
                return redirect(f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=moderacion&inspect={t_uid}")
            return redirect(base_redirect)

        elif action == 'reset_idol_change_quota':
            t_uid = request.POST.get('target_tg_id', '').strip()
            t_uid_int = _safe_tg_int(t_uid)
            if t_uid_int:
                store.reset_idol_change_quota(t_uid_int)
                AdminAuditLog.objects.create(
                    admin_tg_id=tg_id,
                    action='RESET_IDOL_CHANGE_QUOTA',
                    target_tg_id=t_uid_int,
                    details="Reinició el límite mensual de 3 cambios de Idol del miembro.",
                )
                messages.success(request, f"🔄 Límite mensual de cambios de Idol reiniciado a 0/3 para el usuario {t_uid}.")
                return redirect(f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=moderacion&inspect={t_uid}")
            return redirect(base_redirect)

        elif action == 'sync_group_members':
            try:
                res_s = store.sync_unregistered_group_members(force=True)
                tot_c = res_s.get('total_censo', 0)
                tg_tot = res_s.get('tg_group_total', 0)
                new_c = res_s.get('registered_count', 0)
                ex_rem = res_s.get('ex_members_removed', 0)
                bots_rem = res_s.get('bots_removed', 0)
                grp_info = f" (Telegram reporta {tg_tot} cuentas en el grupo contando bots)" if tg_tot else ""
                messages.success(
                    request,
                    f"🔄 Censo verificado en vivo contra Telegram: +{new_c} nuevos registrados · 🧹 {ex_rem} ex-miembros eliminados (ya no están en el grupo) · 🤖 {bots_rem} bots excluidos · Total real activo: {tot_c} miembros{grp_info}."
                )
            except Exception as _sync_err:
                messages.error(request, f"⚠️ Error durante la sincronización: {_sync_err}")
            return redirect(base_redirect)

        elif action == 'post_group_checkin':
            gid = _group_id_or_none()
            if not gid:
                messages.error(request, "No hay TELEGRAM_GROUP_ID configurado.")
                return redirect(base_redirect)
            res_s = store.sync_unregistered_group_members(force=True)
            tot_c = res_s.get('total_censo', 0)
            ok_post = send_telegram_msg(
                chat_id=gid,
                text=(
                    f"📋 <b>CENSO OFICIAL DE CELESTIA — REGISTRO EN 1 TOQUE</b> ✨\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"👥 <b>Miembros registrados actualmente:</b> {tot_c}\n\n"
                    f"Para quedar registrado/a automáticamente en el sistema de <b>Celestia</b> como <b>Cliente</b> (sin llenar formularios), "
                    f"<b>toca el botón de abajo una sola vez</b> o escribe cualquier mensaje en el chat:"
                ),
                inline_keyboard=[[
                    {'text': '✨ Registrarme en 1 Toque (Automático)', 'callback_data': 'auto_reg_click'}
                ]],
                sync=True,
            )
            if ok_post:
                messages.success(request, "📢 Tarjeta de Registro en 1 Toque publicada en el grupo. Cualquier miembro silencioso que toque el botón quedará registrado al instante como Cliente.")
            else:
                messages.error(request, "No se pudo publicar la tarjeta en el grupo.")
            return redirect(base_redirect)

        # --- K-0. AVISAR A MIEMBROS INACTIVOS EN 1 CLIC ---
        elif action == 'notify_inactive_members':
            single_uid = request.POST.get('target_tg_id', '').strip()
            notify_scope = (request.POST.get('notify_scope') or 'inactive').strip().lower()
            custom_note = request.POST.get('inactive_note', '').strip()[:260]
            idols_map_tmp = defaultdict(list)
            for idl in IdolProfile.objects.all().order_by('stage_name'):
                idols_map_tmp[idl.telegram_user_id].append(
                    f"{idl.stage_name} ({idl.group})" if idl.group else idl.stage_name
                )
            all_acts = store.get_all_member_activities(idols_by_tg=idols_map_tmp)
            if single_uid.isdigit():
                targets = [m for m in all_acts if str(m['tg_id']) == single_uid]
            elif notify_scope == 'silent_month':
                targets = [
                    m for m in all_acts
                    if m.get('silent_month')
                    and not m.get('is_hiatus')
                    and not m.get('is_banned')
                    and str(m['tg_id']) != str(ADMIN_TG_ID)
                ]
            else:
                targets = [
                    m for m in all_acts
                    if m['status'] in ('inactive', 'warning')
                    and not m.get('is_banned')
                    and str(m['tg_id']) != str(ADMIN_TG_ID)
                ]

            if not targets:
                messages.info(request, "No hay miembros pendientes de aviso en esta categoría.")
                return redirect(base_redirect)

            sent_count = 0
            for m in targets:
                uid_t = m['tg_id']
                u_idols = idols_map_tmp.get(uid_t, [])
                idol_line = f"\n🎀 <b>Idol(s) asociadas:</b> {py_html.escape(', '.join(u_idols))}" if u_idols else ""
                if notify_scope == 'silent_month' and not single_uid:
                    days_lbl = "0 mensajes registrados en todo este mes"
                else:
                    days_lbl = f"{m.get('days_no_msg', m['days_inactive'])} días sin mensajes" if m.get('days_no_msg', 999) < 900 else "sin mensajes recientes"
                note_line = f"\n\n💬 <b>Nota del Staff:</b> <i>{py_html.escape(custom_note)}</i>" if custom_note else ""
                dm_text = (
                    f"🔔 <b>Aviso de Actividad — Celestia</b> ✨\n\n"
                    f"Hola, <b>{py_html.escape(m['username'])}</b>. El sistema detectó que tienes <b>{days_lbl}</b> en el grupo oficial.{idol_line}{note_line}\n\n"
                    f"Para conservar tu actividad y cupo en <b>Celestia</b>, por favor participa en el grupo o registra un <b>Permiso de Ausencia (Hiatus)</b> desde el Portal."
                )
                ok_dm = send_telegram_msg(
                    chat_id=uid_t,
                    text=dm_text,
                    button_text="🌙 Abrir Portal / Pedir Hiatus",
                    button_url=f"{_app_url()}/celestia/portal/?tg_id={uid_t}&tab=hiatus",
                    sync=True,
                )
                if ok_dm:
                    sent_count += 1

            AdminAuditLog.objects.create(
                admin_tg_id=tg_id,
                action='NOTIFY_INACTIVE_MEMBERS',
                details=f"Aviso de inactividad enviado a {sent_count}/{len(targets)} miembros.",
            )
            if sent_count > 0:
                messages.success(request, f"📩 Recordatorio de actividad enviado por privado a {sent_count} miembro(s).")
            else:
                messages.warning(request, "No se pudo entregar el mensaje privado (es posible que esos usuarios no hayan iniciado chat privado con el bot).")
            return redirect(base_redirect)

        elif action == 'warn_weekly_posts_bulk':
            t_mode_pw = (request.POST.get('warn_scope') or 'urgent').strip().lower()
            custom_note_pw = request.POST.get('warning_note', '').strip()[:240]
            force_resend_pw = (request.POST.get('force_resend') == '1')
            res_pw = store.send_weekly_posts_dm_warnings(
                target_mode=t_mode_pw,
                sent_by=tg_username,
                custom_note=custom_note_pw,
                respect_cooldown_hours=(0 if force_resend_pw else 24),
                app_url=_app_url(),
            )
            AdminAuditLog.objects.create(
                admin_tg_id=tg_id,
                action='WARN_WEEKLY_POSTS_BULK',
                details=(
                    f"Aviso rápido posts semanales ({t_mode_pw}): "
                    f"{res_pw['sent']} entregados, {res_pw['failed']} fallidos, "
                    f"{res_pw['skipped_cooldown']} omitidos (cooldown)"
                ),
            )
            if res_pw['targets'] == 0:
                messages.info(request, "✨ No hay Idols pendientes en esta categoría.")
            elif res_pw['sent'] > 0:
                extra_sk = f" ({res_pw['skipped_cooldown']} ya avisada(s) recientemente)" if res_pw['skipped_cooldown'] else ""
                messages.success(request, f"📩 Aviso de posts semanales enviado a {res_pw['sent']} Idol(s){extra_sk}.")
            elif res_pw['skipped_cooldown'] == res_pw['targets']:
                messages.info(request, "Todas las Idols pendientes ya fueron avisadas en las últimas 24h.")
            else:
                messages.warning(request, f"Aviso registrado para {res_pw['failed']} Idol(s), pero el bot no pudo entregar el DM.")
            return redirect(base_redirect)

        # --- K-GIF. GESTIÓN DE GIFS PARA ACCIONES DE ROL ---
        elif action == 'add_rp_gif':
            act_key = request.POST.get('rp_action_key', '').strip().lower()
            gif_ref = request.POST.get('gif_ref', '').strip()
            if act_key in store.RP_INTERACTION_CATALOG and gif_ref:
                total_g = store.add_custom_rp_gif(act_key, gif_ref)
                messages.success(request, f"🎬 GIF guardado para /{act_key} ({total_g} GIF(s) personalizados activos).")
            else:
                messages.error(request, "Selecciona una acción válida y pega un enlace .gif/.mp4 o file_id de Telegram.")
            return redirect(base_redirect)

        elif action == 'clear_rp_gifs':
            act_key = request.POST.get('rp_action_key', 'all').strip().lower()
            store.clear_custom_rp_gifs(act_key)
            messages.info(request, "🧹 Se restauraron los GIFs integrados por defecto.")
            return redirect(base_redirect)

        # --- K. RECONECTAR WEBHOOK Y COMANDOS DEL BOT (1 CLIC) ---
        elif action == 'sync_bot_webhook':
            if not is_admin:
                messages.error(request, "Solo el Admin puede reconectar el webhook del bot.")
                return redirect(base_redirect)
            import os as _os
            req_base = (
                _os.environ.get('APP_BASE_URL')
                or getattr(settings, 'APP_BASE_URL', '')
                or _os.environ.get('RENDER_EXTERNAL_URL')
                or request.build_absolute_uri('/').rstrip('/')
            ).strip().rstrip('/')
            res_wh = setup_bot_webhook_and_commands(req_base)
            if res_wh.get('ok'):
                b_uname = res_wh.get('bot_username') or 'bot'
                messages.success(
                    request,
                    f"🔗 ¡Webhook y comandos activados para @{b_uname}! ({res_wh.get('webhook_url')})"
                )
            else:
                messages.error(request, f"❌ Error activando webhook: {res_wh.get('error')}")
            return redirect(base_redirect)

        # --- L. SISTEMA DE ESTRELLAS, MISIONES Y TIENDA (100% PARAMETRIZABLE) ---
        elif action == 'stars_save_rules':
            from core import stars_store
            stars_store.update_stars_rules({
                'enabled': request.POST.get('enabled') == '1',
                'auto_claim_missions': request.POST.get('auto_claim_missions') == '1',
                'rp_min_minutes': request.POST.get('rp_min_minutes', 10),
                'rp_long_minutes': request.POST.get('rp_long_minutes', 30),
                'stars_rp_short': request.POST.get('stars_rp_short', 25),
                'stars_rp_long': request.POST.get('stars_rp_long', 50),
                'rp_review_min_score': request.POST.get('rp_review_min_score', 8),
                'stars_rp_review': request.POST.get('stars_rp_review', 15),
                'rp_daily_cap': request.POST.get('rp_daily_cap', 3),
                'rp_same_client_cooldown_min': request.POST.get('rp_same_client_cooldown_min', 120),
                'stars_post': request.POST.get('stars_post', 15),
                'post_min_text_len': request.POST.get('post_min_text_len', 15),
                'post_daily_cap': request.POST.get('post_daily_cap', 2),
                'stars_welcome': request.POST.get('stars_welcome', 5),
                'welcome_daily_cap': request.POST.get('welcome_daily_cap', 3),
                'stars_colab': request.POST.get('stars_colab', 25),
                'colab_daily_cap': request.POST.get('colab_daily_cap', 2),
                'colab_pair_cooldown_min': request.POST.get('colab_pair_cooldown_min', 120),
            })
            messages.success(request, "⭐ Reglas y valores de Estrellas guardados correctamente.")
            return redirect(f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=estrellas")

        elif action == 'stars_claim_all_pending':
            from core import stars_store
            res_ac = stars_store.auto_claim_all_pending_missions()
            if res_ac['missions_claimed'] > 0:
                messages.success(
                    request,
                    f"🎯 ¡Listo! Se acreditaron {res_ac['missions_claimed']} misiones pendientes (+{res_ac['stars_credited']} ⭐) a {res_ac['idols_updated']} Idols y se les avisó por DM."
                )
            else:
                messages.info(request, "✅ Todas las Idols ya tienen sus misiones completadas al día (sin pendientes).")
            return redirect(f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=estrellas")

        elif action == 'stars_save_ranks':
            from core import stars_store
            ranks_payload = []
            for idx in range(1, 6):
                r_name = (request.POST.get(f'rank_name_{idx}') or '').strip()
                r_icon = (request.POST.get(f'rank_icon_{idx}') or '⭐').strip()
                r_min = request.POST.get(f'rank_min_{idx}', 0)
                if r_name:
                    ranks_payload.append({
                        'id': f'r{idx}',
                        'name': r_name,
                        'icon': r_icon,
                        'min_stars': r_min,
                    })
            stars_store.update_stars_ranks(ranks_payload)
            messages.success(request, "🏅 Rangos mensuales actualizados correctamente.")
            return redirect(f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=estrellas")

        elif action == 'stars_upsert_mission':
            from core import stars_store
            m_obj, m_err = stars_store.upsert_stars_mission({
                'id': (request.POST.get('mission_id') or '').strip(),
                'period': (request.POST.get('period') or 'daily').strip(),
                'title': (request.POST.get('title') or '').strip(),
                'description': (request.POST.get('description') or '').strip(),
                'metric': (request.POST.get('metric') or 'rp_valid').strip(),
                'target': request.POST.get('target', 1),
                'reward_stars': request.POST.get('reward_stars', 15),
                'active': request.POST.get('active', '1') == '1',
            })
            if m_obj:
                messages.success(request, f"🎯 Misión «{m_obj['title']}» guardada.")
            else:
                messages.error(request, m_err or "No se pudo guardar la misión.")
            return redirect(f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=estrellas")

        elif action == 'stars_toggle_mission':
            from core import stars_store
            toggled = stars_store.toggle_stars_mission((request.POST.get('mission_id') or '').strip())
            if toggled:
                st_lbl = "activada" if toggled['active'] else "pausada"
                messages.success(request, f"🎯 Misión «{toggled['title']}» {st_lbl}.")
            return redirect(f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=estrellas")

        elif action == 'stars_delete_mission':
            from core import stars_store
            if stars_store.delete_stars_mission((request.POST.get('mission_id') or '').strip()):
                messages.success(request, "🗑️ Misión eliminada.")
            return redirect(f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=estrellas")

        elif action == 'stars_upsert_shop_item':
            from core import stars_store
            it_obj, it_err = stars_store.upsert_stars_shop_item({
                'id': (request.POST.get('item_id') or '').strip(),
                'kind': (request.POST.get('kind') or 'staff').strip(),
                'title': (request.POST.get('title') or '').strip(),
                'description': (request.POST.get('description') or '').strip(),
                'icon': (request.POST.get('icon') or '🎁').strip(),
                'cost': request.POST.get('cost', 100),
                'param_value': request.POST.get('param_value', 1),
                'daily_limit': request.POST.get('daily_limit', 0),
                'requires_note': request.POST.get('requires_note') == '1',
                'note_placeholder': (request.POST.get('note_placeholder') or '').strip(),
                'active': request.POST.get('active', '1') == '1',
            })
            if it_obj:
                messages.success(request, f"🛍️ Recompensa «{it_obj['title']}» guardada ({it_obj['cost']} ⭐).")
            else:
                messages.error(request, it_err or "No se pudo guardar la recompensa.")
            return redirect(f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=estrellas")

        elif action == 'stars_toggle_shop_item':
            from core import stars_store
            toggled = stars_store.toggle_stars_shop_item((request.POST.get('item_id') or '').strip())
            if toggled:
                st_lbl = "activada" if toggled['active'] else "pausada"
                messages.success(request, f"🛍️ Recompensa «{toggled['title']}» {st_lbl}.")
            return redirect(f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=estrellas")

        elif action == 'stars_delete_shop_item':
            from core import stars_store
            ok_d, err_d = stars_store.delete_stars_shop_item((request.POST.get('item_id') or '').strip())
            if ok_d:
                messages.success(request, "🗑️ Premio del Staff eliminado.")
            else:
                messages.error(request, err_d or "No se pudo eliminar.")
            return redirect(f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=estrellas")

        elif action == 'stars_reset_defaults':
            from core import stars_store
            sec_r = (request.POST.get('section') or 'all').strip().lower()
            stars_store.reset_stars_config_section(sec_r)
            messages.success(request, f"↺ Valores predeterminados restaurados ({sec_r}).")
            return redirect(f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=estrellas")

        elif action == 'stars_resolve_order':
            from core import stars_store
            ord_id = (request.POST.get('order_id') or '').strip()
            ord_act = (request.POST.get('order_action') or 'deliver').strip().lower()
            ok_o, msg_o, _ord = stars_store.resolve_staff_order(
                ord_id, ord_act, actor_label=tg_username, actor_tg_id=tg_id
            )
            if ok_o:
                messages.success(request, msg_o)
                try:
                    store.sync_resolve_staff_alerts(
                        f"star_order:{ord_id}",
                        status_line="✅ ENTREGADO" if ord_act == 'deliver' else "↩️ REEMBOLSADO",
                        actor_label=py_html.escape(tg_username),
                        fallback_text='',
                    )
                except Exception:
                    pass
            else:
                messages.error(request, msg_o)
            return redirect(f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=estrellas")

        elif action == 'stars_adjust_idol':
            from core import stars_store
            t_uid = (request.POST.get('target_tg_id') or '').strip()
            delta_s = (request.POST.get('delta') or '0').strip()
            reason_s = (request.POST.get('reason') or '').strip()
            affect_m = request.POST.get('affect_month', '1') == '1'
            t_uid_int = _safe_tg_int(t_uid)
            if not t_uid_int:
                messages.error(request, "Selecciona una Idol válida.")
            else:
                ok_a, msg_a = stars_store.staff_adjust_idol_stars(
                    t_uid_int, delta_s, reason=reason_s, actor_tg_id=tg_id, actor_label=tg_username, affect_month=affect_m
                )
                if ok_a:
                    messages.success(request, msg_a)
                else:
                    messages.error(request, msg_a)
            return redirect(f"/celestia/staff/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab=estrellas")

    # ---- GET: cargar datos del panel ----
    idols_by_tg = defaultdict(list)
    for idol in IdolProfile.objects.all().order_by('stage_name'):
        idols_by_tg[idol.telegram_user_id].append({'id': idol.id, 'stage_name': idol.stage_name, 'group': idol.group or ''})

    members = store.get_all_member_activities(idols_by_tg=idols_by_tg)
    pm_map_all = store.get_all_post_music_map()
    rp_map_all = store.get_all_rp_stats_map()
    _ia_cfg_sp = store.get_inactivity_auto_config()
    _min_pw_sp = int(_ia_cfg_sp.get('min_posts_week', 2) or 2)
    _min_rm_sp = int(_ia_cfg_sp.get('min_roles_month', 2) or 2)
    for _m in members:
        _pm = pm_map_all.get(_m['tg_id']) or {}
        _rp = rp_map_all.get(_m['tg_id']) or {}
        _m['posts_month'] = int(_pm.get('month_posts', 0) or 0)
        _m['posts_week'] = int(_pm.get('week_posts', 0) or 0)
        _m['posts_total'] = int(_pm.get('total_posts', 0) or 0)
        _m['rp_month_sessions'] = int(_rp.get('idol_month_sessions', 0) or 0)
        _m['client_month_sessions'] = int(_rp.get('client_month_sessions', 0) or 0)
        _m['rp_sessions'] = int(_rp.get('idol_sessions', 0) or 0) + int(_rp.get('client_sessions', 0) or 0)
        if _m.get('role_group') == 'idol' or _m.get('idols'):
            _q_sp = store.evaluate_idol_retention_quota(
                posts_week=_m['posts_week'],
                rp_month_sessions=_m['rp_month_sessions'],
                is_hiatus=bool(_m.get('is_hiatus')),
                min_posts_week=_min_pw_sp,
                min_roles_month=_min_rm_sp,
            )
            _m['idol_quota'] = _q_sp
            if _m.get('last_notice'):
                _nst, _nlbl, _ = store._compute_notice_response_state(
                    _m['last_notice'],
                    last_msg_dt=_m.get('last_msg_at'),
                    last_react_dt=_m.get('last_reaction_at'),
                    last_rp_dt=store._parse_iso(_rp.get('last_rp_at')),
                    is_compliant=bool(_q_sp.get('compliant')),
                )
                _m['notice_status'] = _nst
                _m['notice_status_label'] = _nlbl
        else:
            _m['idol_quota'] = None
    analytics = store.get_group_analytics()
    weekly_trend = store.get_weekly_trend_summary()
    tickets = store.list_tickets()
    open_tickets_count = sum(1 for t in tickets if t.get('status') != 'resolved')
    join_requests = store.list_join_requests(only_pending=True)
    interviews = store.list_interviews(only_pending=False)
    pending_interviews_count = sum(1 for iv in interviews if iv.get('status') == 'pending')
    mod_config = store.get_mod_config()
    guide_config = store.get_guide_config()
    invites = store.list_invites()
    announcements = store.list_announcements()
    recent_logs = AdminAuditLog.objects.all().order_by('-created_at')[:15]
    try:
        audit_timeline = store.build_staff_audit_timeline(limit=150)
    except Exception:
        audit_timeline = {'items': [], 'counts': {'total': 0, 'idols': 0, 'mod': 0, 'stars': 0, 'ingresos': 0, 'sistema': 0}, 'month_label': ''}
    try:
        idol_swaps_month = store.list_monthly_idol_changes_summary()
    except Exception:
        idol_swaps_month = []

    current_month_label = analytics.get('month_label') or store._format_month_label_es()
    inactive_count = sum(1 for m in members if m['status'] == 'inactive')
    warning_count = sum(1 for m in members if m['status'] == 'warning')
    inactive_or_warning_count = sum(
        1 for m in members
        if m['status'] in ('inactive', 'warning') and not m.get('is_banned') and str(m['tg_id']) != str(ADMIN_TG_ID)
    )
    silent_month_count = sum(1 for m in members if m.get('silent_month') and not m.get('is_banned'))
    truly_silent_month_count = sum(1 for m in members if m.get('truly_silent_month') and not m.get('is_banned'))
    newcomer_count = sum(1 for m in members if m.get('is_newcomer') and not m.get('is_banned'))
    notice_pending_count = sum(1 for m in members if m.get('notice_status') == 'pending' and not m.get('is_banned'))
    notice_reactivated_count = sum(1 for m in members if m.get('notice_status') == 'reactivated' and not m.get('is_banned'))
    silent_month_elig_count = sum(
        1 for m in members
        if m.get('silent_month') and not m.get('is_hiatus') and not m.get('is_newcomer') and not m.get('is_banned') and str(m['tg_id']) != str(ADMIN_TG_ID)
    )
    silent_month_idols_count = sum(
        1 for m in members if m.get('silent_month') and m.get('role_group') == 'idol' and not m.get('is_banned')
    )
    silent_month_clients_count = sum(
        1 for m in members if m.get('silent_month') and m.get('role_group') == 'cliente' and not m.get('is_banned')
    )
    active_month_count = sum(1 for m in members if m.get('has_activity_month') and not m.get('is_banned'))
    hiatus_count = sum(1 for m in members if m['status'] == 'hiatus')
    quota_missing_idols_count = sum(
        1 for m in members
        if not m.get('is_banned') and not m.get('is_newcomer') and m.get('idol_quota') and not m['idol_quota']['compliant']
    )
    total_idols = sum(len(v) for v in idols_by_tg.values())
    tg_group_total = store.get_cached_group_member_count()
    missing_vs_group = max(0, tg_group_total - len(members)) if tg_group_total else 0

    inspected_member = None
    inspected_dossier = None
    inspected_role = None
    inspected_identity = None
    inspected_idol_quota = None
    inspected_activity = None
    ins_id_valid = _safe_tg_int(inspect_tg_raw)
    if ins_id_valid is not None:
        ins_id = ins_id_valid
        inspected_member = next((m for m in members if m['tg_id'] == ins_id), {
            'tg_id': ins_id, 'username': f"Miembro_{ins_id}", 'status': 'active', 'status_label': 'Sin registro',
            'msg_total': 0, 'msg_month': 0, 'msg_week': 0, 'idols': idols_by_tg.get(ins_id, [])
        })
        inspected_dossier = store.get_member_dossier(ins_id)
        r_ins = UserRole.objects.filter(telegram_id=ins_id).first()
        eff_game = 'none'
        eff_staff = 'none'
        if r_ins:
            eff_game = 'idol' if r_ins.role == 'idol' else ('cliente' if r_ins.role in ('cliente', 'client', 'vip') else 'none')
            if str(ins_id) == str(ADMIN_TG_ID) or r_ins.staff_role == 'admin' or r_ins.role == 'admin':
                eff_staff = 'admin'
            elif r_ins.staff_role == 'moderador' or r_ins.role == 'moderador':
                eff_staff = 'moderador'
        elif str(ins_id) == str(ADMIN_TG_ID):
            eff_staff = 'admin'
        inspected_role = {'role': eff_game, 'staff_role': eff_staff}
        inspected_identity = store.build_member_identity_card(ins_id)
        inspected_idol_quota = store.get_idol_change_quota(ins_id)
        inspected_activity = store.build_member_activity_dossier(ins_id)

    from core import stars_store as _st_sp
    stars_cfg = _st_sp.get_stars_config()
    stars_orders = _st_sp.list_star_orders()[:30]
    stars_pending_orders_count = sum(1 for o in stars_orders if o.get('status') == 'pending')
    stars_wallets_all = _st_sp._load_wallets()
    stars_mk = _st_sp._month_key()
    stars_idol_members = []
    for m in members:
        if m.get('role_group') == 'idol' or m.get('idols'):
            _w = stars_wallets_all.get(str(m['tg_id'])) or {}
            _bal = int(_w.get('balance', 0)) if isinstance(_w, dict) else 0
            _ms = int(_w.get('month_stars', 0)) if isinstance(_w, dict) and _w.get('month_key') == stars_mk else 0
            stars_idol_members.append({
                'tg_id': m['tg_id'],
                'display_name': m['display_name'],
                'username': m['username'],
                'idol_names': m['idol_names'] or m['display_name'],
                'balance': _bal,
                'month_stars': _ms,
            })
    stars_idol_members.sort(key=lambda x: (-x['balance'], x['idol_names'].lower()))

    return render(request, 'celestia/staff_panel.html', {
        'tg_id': tg_id,
        'tg_username': tg_username,
        'is_admin': is_admin,
        'is_mod': is_mod,
        'active_tab': active_tab,
        'members': members,
        'analytics': analytics,
        'tickets': tickets,
        'open_tickets_count': open_tickets_count,
        'stars_cfg': stars_cfg,
        'stars_orders': stars_orders,
        'stars_pending_orders_count': stars_pending_orders_count,
        'stars_idol_members': stars_idol_members,
        'stars_metric_choices': list(_st_sp.MISSION_METRIC_LABELS.items()),
        'join_requests': join_requests,
        'interviews': interviews,
        'pending_interviews_count': pending_interviews_count,
        'interview_cfg': store.get_interview_config(),
        'iv_reject_reasons': store.INTERVIEW_REJECT_REASONS,
        'iv_change_reasons': store.INTERVIEW_CHANGE_REASONS,
        'mod_config': mod_config,
        'default_topic_id': getattr(settings, 'TELEGRAM_TOPIC_ID', '') or '',
        'night_mode_now': store.is_night_mode_active(mod_config),
        'guide_config': guide_config,
        'guide_steps_text': "\n".join(guide_config.get('steps', [])),
        'guide_rules_text': "\n".join(guide_config.get('rules', [])),
        'invites': invites,
        'announcements': announcements,
        'recent_logs': recent_logs,
        'audit_timeline': audit_timeline,
        'idol_swaps_month': idol_swaps_month,
        'inactive_count': inactive_count,
        'warning_count': warning_count,
        'inactive_or_warning_count': inactive_or_warning_count,
        'rp_gif_catalog': store.get_rp_gif_catalog_summary(),
        'rp_topic_cfg': store.get_rp_topic_config(),
        'active_rp_sessions': store.list_active_rp_sessions(),
        'rp_q': (request.GET.get('rp_q') or '').strip()[:60],
        'rp_status': (request.GET.get('rp_status') or '').strip()[:20],
        'rp_rating': (request.GET.get('rp_rating') or '').strip()[:20],
        'rp_history': store.search_rp_sessions(
            query=(request.GET.get('rp_q') or '').strip(),
            status_filter=(request.GET.get('rp_status') or '').strip(),
            rating_filter=(request.GET.get('rp_rating') or '').strip(),
            limit=35,
        ),
        'inactivity_auto_cfg': store.get_inactivity_auto_config(),
        'post_topics_cfg': store.get_post_topics_config(),
        'hiatus_count': hiatus_count,
        'quota_missing_idols_count': quota_missing_idols_count,
        'weekly_posts_warn': store.build_weekly_posts_warning_list(skip_staff=False, cooldown_hours=24),
        'total_idols': total_idols,
        'tg_group_total': tg_group_total,
        'missing_vs_group': missing_vs_group,
        'inspected_member': inspected_member,
        'inspected_dossier': inspected_dossier,
        'inspected_role': inspected_role,
        'inspected_identity': inspected_identity,
        'inspected_idol_quota': inspected_idol_quota,
        'inspected_activity': inspected_activity,
        'current_month_label': current_month_label,
        'weekly_trend': weekly_trend,
        'silent_month_count': silent_month_count,
        'truly_silent_month_count': truly_silent_month_count,
        'newcomer_count': newcomer_count,
        'notice_pending_count': notice_pending_count,
        'notice_reactivated_count': notice_reactivated_count,
        'silent_month_elig_count': silent_month_elig_count,
        'silent_month_idols_count': silent_month_idols_count,
        'silent_month_clients_count': silent_month_clients_count,
        'active_month_count': active_month_count,
        'has_group_id': bool(gid),
        'broadcast_active': KingdomSetting.get_val('broadcast_active', 'false') == 'true',
        'quick_templates': store.list_quick_templates(),
        'bday_config': store.get_birthday_config(),
        'casino_cfg': store.get_casino_config(),
        'upcoming_birthdays': store.list_upcoming_birthdays()[:12],
        'todays_birthdays': store.get_todays_birthdays(),
        'daily_couple_cfg': store.get_daily_couple_config(),
        'daily_couple_current': store.get_or_draw_daily_couple(force_new=False),
        'dispatch_cfg': store.get_dispatch_config(),
    })


def interview_view(request):
    """Formulario público de entrevista de ingreso a Celestia (Idol o Cliente)."""
    tg_id = _resolve_tg_id(request)
    tg_username = _resolve_username(request, tg_id, create_profile=False)
    cfg = store.get_interview_config()
    already_member = (str(tg_id) == ADMIN_TG_ID) or is_user_in_group(tg_id)
    # Si ya está dentro del Grupo Oficial de Celestia, se registra automáticamente como Cliente y entra directo
    if request.method == 'GET' and request.GET.get('force') != '1':
        if already_member:
            store.ensure_group_member_registered(tg_id, username=tg_username)
            return redirect(f"/?tg_id={tg_id}&tg_username={encode_param(tg_username)}")
    occupied_idols = list(
        IdolProfile.objects.all().order_by('stage_name').values('stage_name', 'group', 'owner_username')
    )
    existing_interview = store.get_interview(tg_id)

    if request.method == 'POST':
        age = request.POST.get('age', '').strip()[:16]
        role_choice = request.POST.get('role_choice', 'cliente').strip().lower()
        experience = request.POST.get('experience', '').strip()[:240]
        idol_name = request.POST.get('idol_name', '').strip()[:60]
        idol_group = request.POST.get('idol_group', '').strip()[:60]
        source_where = request.POST.get('source_where', '').strip()[:200]
        presentation = request.POST.get('presentation', '').strip()[:800]
        proof_note = request.POST.get('proof_note', '').strip()[:240]
        proof_image_data = request.POST.get('proof_image_data', '').strip()
        idol_photo_data = request.POST.get('idol_photo_data', '').strip()
        if idol_photo_data and not idol_photo_data.startswith('data:image/'):
            idol_photo_data = ''
        accepted_req = request.POST.get('accept_requirements') == '1'
        full_name = request.POST.get('full_name', '').strip()[:80] or tg_username
        redir = f"/celestia/entrevista/?tg_id={tg_id}&tg_username={encode_param(tg_username)}"

        if role_choice not in ('idol', 'cliente'):
            role_choice = 'cliente'

        # Miembros que YA están dentro del grupo: registro instantáneo desde 0 SIN aprobación del Staff
        if already_member:
            if role_choice == 'idol':
                if not idol_name or not idol_group:
                    messages.error(request, 'Si eliges ser Idol, debes escribir el nombre de la idol y su grupo.')
                    return redirect(redir)
                conflict = IdolProfile.objects.filter(stage_name__iexact=idol_name).exclude(telegram_user_id=tg_id).first()
                if conflict:
                    messages.error(
                        request,
                        f'«{conflict.stage_name}» ya está ocupada en Celestia. Elige otra idol que no esté en la lista.',
                    )
                    return redirect(redir)

            existing_r = UserRole.objects.filter(telegram_id=tg_id).first()
            if existing_r:
                preserved_staff = existing_r.staff_role
                if str(tg_id) == ADMIN_TG_ID or existing_r.role == 'admin':
                    preserved_staff = 'admin'
                elif existing_r.role == 'moderador' and preserved_staff == 'none':
                    preserved_staff = 'moderador'
                existing_r.role = 'idol' if role_choice == 'idol' else 'cliente'
                existing_r.staff_role = preserved_staff
                existing_r.save(update_fields=['role', 'staff_role'])
            else:
                UserRole.objects.get_or_create(
                    telegram_id=tg_id,
                    defaults={
                        'role': 'idol' if role_choice == 'idol' else 'cliente',
                        'staff_role': 'admin' if str(tg_id) == ADMIN_TG_ID else 'none',
                    },
                )

            UserProfile.objects.get_or_create(
                telegram_user_id=tg_id,
                defaults={'username': tg_username},
            )

            if role_choice == 'idol':
                idol_group_clean = '' if idol_group.lower() in ('solista', 'solo', 'ninguno', 'independiente', '') else idol_group
                display_grp = idol_group_clean or 'Solista'
                idol_photo_file = store.decode_data_url_to_image_file(idol_photo_data, filename_prefix=f'idol_{tg_id}') if idol_photo_data else None
                if not idol_photo_file:
                    raw_upload = request.FILES.get('idol_photo')
                    if raw_upload:
                        try:
                            from idols.views import optimize_uploaded_image
                            idol_photo_file = optimize_uploaded_image(raw_upload, max_dimension=800, quality=80)
                        except Exception:
                            idol_photo_file = raw_upload
                idol_defaults = {
                    'group': idol_group_clean,
                    'bio': f'Idol registrada en Celestia ({display_grp}).',
                    'owner_username': tg_username,
                }
                if idol_photo_file:
                    idol_defaults['photo'] = idol_photo_file
                try:
                    idol_obj, created_idol = IdolProfile.objects.get_or_create(
                        telegram_user_id=tg_id,
                        stage_name=idol_name,
                        defaults=idol_defaults,
                    )
                except Exception as _iv_err:
                    messages.error(request, f"No se pudo registrar la Idol ({_iv_err}).")
                    return redirect(redir)
                if (not created_idol) and idol_photo_file and not idol_obj.photo:
                    idol_obj.photo = idol_photo_file
                    idol_obj.save(update_fields=['photo'])
                try:
                    cur_cnt = IdolProfile.objects.filter(telegram_user_id=tg_id).count()
                    store.clear_pending_release_for_slot(tg_id, cur_cnt)
                except Exception:
                    pass
                photo_msg_suffix = ' con su foto' if idol_obj.photo else ''
                messages.success(request, f'✦ ¡Registro completado! Quedaste como Idol con {idol_name} ({display_grp}){photo_msg_suffix}.')
            else:
                messages.success(request, '✦ ¡Registro completado! Quedaste registrado/a como Cliente en Celestia.')

            try:
                AdminAuditLog.objects.create(
                    admin_tg_id=tg_id,
                    action='CELESTIA_MEMBER_SELF_REGISTER',
                    target_tg_id=tg_id,
                    details=f"Registro directo desde 0 (miembro en grupo): {role_choice} {idol_name}".strip(),
                )
            except Exception:
                pass
            return redirect(f"/?tg_id={tg_id}&tg_username={encode_param(tg_username)}")

        if proof_image_data and not proof_image_data.startswith('data:image/'):
            proof_image_data = ''

        if not accepted_req:
            messages.error(request, 'Debes confirmar que cumples los requisitos de ingreso de Celestia.')
            return redirect(redir)

        if not age or not presentation:
            messages.error(request, 'Completa tu edad y una breve presentación para enviar la entrevista.')
            return redirect(redir)

        if role_choice == 'idol':
            if not idol_name or not idol_group:
                messages.error(request, 'Si eliges ser Idol, debes escribir el nombre de la idol y su grupo.')
                return redirect(redir)
            conflict = IdolProfile.objects.filter(stage_name__iexact=idol_name).first()
            if conflict:
                messages.error(
                    request,
                    f'«{conflict.stage_name}» ya está ocupada en Celestia. Elige otra idol que no esté en la lista.',
                )
                return redirect(redir)

        cd_check = store.get_interview_cooldown_info(existing_interview)
        if cd_check.get('blocked'):
            messages.error(request, f"⏳ Tu entrevista anterior fue rechazada hace poco. Podrás volver a postular en {cd_check['remaining_str']}.")
            return redirect(redir)

        iv = store.submit_interview(
            tg_id=tg_id,
            username=tg_username,
            full_name=full_name,
            age=age,
            role_choice=role_choice,
            experience=experience,
            idol_name=idol_name,
            idol_group=idol_group,
            source_where=source_where,
            presentation=presentation,
            proof_note=proof_note,
            proof_image_data=proof_image_data[:120000],
            idol_photo_data=idol_photo_data[:160000] if role_choice == 'idol' else '',
            source_channel='web',
            language_code=(
                request.POST.get('language_code', '').strip()
                or (request.META.get('HTTP_ACCEPT_LANGUAGE', '').split(',')[0].split(';')[0].strip())
            )[:24],
            timezone_name=request.POST.get('timezone_name', '').strip()[:80],
        )

        staff_msg, kb = store.build_interview_staff_alert_payload(
            iv,
            already_member=already_member,
            is_resubmission=iv.get('was_resubmission', False),
        )
        store.notify_staff_synced(f'interview:{tg_id}', staff_msg, inline_keyboard=kb)

        iv_chk = iv.get('tg_profile_check') if isinstance(iv.get('tg_profile_check'), dict) else {}
        if iv_chk.get('has_public_photo') is False:
            messages.warning(request, 'Entrevista enviada al Staff. ⚠️ No detectamos tu foto de perfil pública en Telegram; actívala para todos para evitar demoras en tu aprobación.')
        else:
            messages.success(request, 'Entrevista enviada al Staff de Celestia. Te avisaremos por el bot en cuanto sea revisada.')
        return redirect(redir)

    cooldown_info = store.get_interview_cooldown_info(existing_interview)
    pending_idols_map = store.get_pending_interview_idol_names(exclude_tg_id=tg_id)
    prefill = existing_interview if isinstance(existing_interview, dict) else {}

    return render(request, 'celestia/interview.html', {
        'tg_id': tg_id,
        'tg_username': tg_username,
        'hide_bottom_nav': True,
        'already_member': already_member,
        'config': cfg,
        'occupied_idols': occupied_idols,
        'occupied_names_lower': [x['stage_name'].strip().lower() for x in occupied_idols],
        'pending_idol_names_lower': list(pending_idols_map.keys()),
        'existing_interview': existing_interview,
        'cooldown_info': cooldown_info,
        'prefill': prefill,
        'reapply': (request.GET.get('reapply') == '1') and (not cooldown_info.get('blocked')),
    })

# ==============================================================================
# 5. CASINO CELESTIA (MINI APP DE OCIO + API JSON)
# ==============================================================================

def casino_view(request):
    import json as _json
    tg_id = _resolve_tg_id(request)
    if str(tg_id) != ADMIN_TG_ID and not is_user_in_group(tg_id):
        return render(request, 'core/access_denied.html', store.get_access_denied_context(tg_id))

    raw_u = (request.GET.get('tg_username') or '').strip()
    if not UserRole.objects.filter(telegram_id=tg_id).exists():
        store.ensure_group_member_registered(tg_id, username=raw_u)

    tg_username = _resolve_username(request, tg_id)
    wallet = store.get_casino_wallet(tg_id, display_name=tg_username)
    bj_state = store.get_casino_bj_state(tg_id, display_name=tg_username)
    mines_state = store.get_casino_mines_state(tg_id, display_name=tg_username)
    leaderboard = store.get_casino_leaderboard(limit=15)

    return render(request, 'celestia/casino.html', {
        'tg_id': tg_id,
        'tg_username': tg_username,
        'wallet': wallet,
        'wallet_json': _safe_json_for_script(wallet),
        'bj_state_json': _safe_json_for_script(bj_state),
        'mines_state_json': _safe_json_for_script(mines_state),
        'leaderboard_json': _safe_json_for_script(leaderboard),
        'casino_cfg': store.get_casino_config(),
    })


@csrf_exempt
def casino_api(request):
    import json as _json
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Método no permitido'}, status=405)

    try:
        body = _json.loads(request.body.decode('utf-8') or '{}')
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}

    from core.telegram_auth import verify_telegram_init_data
    init_data_raw = str(body.get('init_data') or '').strip()
    verified_user = None
    sess_ver_id = _safe_tg_int(request.session.get('tg_verified_id'))
    if init_data_raw:
        verified_user = verify_telegram_init_data(init_data_raw)
        if not verified_user:
            return JsonResponse({'ok': False, 'error': 'Sesión de Telegram expirada. Reabre el Casino desde el bot.'}, status=403)
        tg_id = _safe_tg_int(verified_user.get('id'))
        if not tg_id:
            return JsonResponse({'ok': False, 'error': 'Identidad de Telegram inválida.'}, status=403)
        request.session['tg_verified_id'] = tg_id
        request.session['tg_id'] = tg_id
    elif sess_ver_id is not None:
        tg_id = sess_ver_id
    else:
        raw_tg = body.get('tg_id') or request.GET.get('tg_id') or request.POST.get('tg_id') or ''
        tg_id = _safe_tg_int(raw_tg)
        if not tg_id:
            return JsonResponse({'ok': False, 'error': 'Sesión de Telegram no detectada.'}, status=400)

    if str(tg_id) != ADMIN_TG_ID and not is_user_in_group(tg_id):
        return JsonResponse({'ok': False, 'error': 'Acceso exclusivo para miembros del grupo Celestia.'}, status=403)

    display_name = str(body.get('tg_username') or request.GET.get('tg_username') or '').strip()[:100]
    if not display_name:
        prof = UserProfile.objects.filter(telegram_user_id=tg_id).first()
        display_name = (prof.username if prof and prof.username else f"Miembro_{str(tg_id)[-4:]}")

    action = str(body.get('action') or '').strip().lower()

    if action == 'state':
        w = store.get_casino_wallet(tg_id, display_name=display_name)
        bj = store.get_casino_bj_state(tg_id, display_name=display_name)
        mn = store.get_casino_mines_state(tg_id, display_name=display_name)
        lb = store.get_casino_leaderboard(limit=15)
        return JsonResponse({'ok': True, 'wallet': w, 'bj': bj, 'mines': mn, 'leaderboard': lb})

    if action == 'daily':
        res, err = store.claim_casino_daily(tg_id, display_name=display_name)
        if err:
            return JsonResponse({'ok': False, 'error': err})
        return JsonResponse({'ok': True, **res})

    if action == 'rescue':
        res, err = store.claim_casino_rescue(tg_id, display_name=display_name)
        if err:
            return JsonResponse({'ok': False, 'error': err})
        return JsonResponse({'ok': True, **res})

    if action == 'slots':
        res, err = store.play_casino_slots(tg_id, body.get('bet'), display_name=display_name)
        if err:
            return JsonResponse({'ok': False, 'error': err})
        return JsonResponse({'ok': True, **res})

    if action == 'roulette':
        res, err = store.play_casino_roulette(
            tg_id,
            body.get('bet'),
            body.get('bet_type'),
            bet_number=body.get('bet_number'),
            display_name=display_name,
        )
        if err:
            return JsonResponse({'ok': False, 'error': err})
        return JsonResponse({'ok': True, **res})

    if action == 'dice':
        res, err = store.play_casino_dice(
            tg_id,
            body.get('bet'),
            body.get('pick_type'),
            pick_number=body.get('pick_number'),
            display_name=display_name,
        )
        if err:
            return JsonResponse({'ok': False, 'error': err})
        return JsonResponse({'ok': True, **res})

    if action == 'bj_deal':
        res, err = store.play_casino_bj_deal(tg_id, body.get('bet'), display_name=display_name)
        if err:
            return JsonResponse({'ok': False, 'error': err})
        return JsonResponse({'ok': True, 'bj': res, 'wallet': res['wallet']})

    if action == 'bj_move':
        res, err = store.play_casino_bj_action(tg_id, body.get('move'), display_name=display_name)
        if err:
            return JsonResponse({'ok': False, 'error': err})
        return JsonResponse({'ok': True, 'bj': res, 'wallet': res['wallet']})

    if action == 'mines_start':
        res, err = store.play_casino_mines_start(
            tg_id, body.get('bet'), body.get('mines', 5), display_name=display_name
        )
        if err:
            return JsonResponse({'ok': False, 'error': err})
        return JsonResponse({'ok': True, 'mines': res, 'wallet': res['wallet']})

    if action == 'mines_reveal':
        res, err = store.play_casino_mines_reveal(tg_id, body.get('cell'), display_name=display_name)
        if err:
            return JsonResponse({'ok': False, 'error': err})
        return JsonResponse({'ok': True, 'mines': res, 'wallet': res['wallet']})

    if action == 'mines_cashout':
        res, err = store.play_casino_mines_cashout(tg_id, display_name=display_name)
        if err:
            return JsonResponse({'ok': False, 'error': err})
        return JsonResponse({'ok': True, 'mines': res, 'wallet': res['wallet']})

    if action == 'leaderboard':
        return JsonResponse({'ok': True, 'leaderboard': store.get_casino_leaderboard(limit=15)})

    return JsonResponse({'ok': False, 'error': 'Acción no reconocida.'}, status=400)



@csrf_exempt
def telegram_auth_verify(request):
    import json as _json
    from core.telegram_auth import verify_telegram_init_data
    if request.method != 'POST':
        return JsonResponse({'ok': False}, status=405)
    try:
        body = _json.loads(request.body.decode('utf-8') or '{}')
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    info = verify_telegram_init_data(str(body.get('init_data') or ''))
    if not info:
        return JsonResponse({'ok': False, 'error': 'Firma inválida'}, status=403)
    request.session['tg_verified_id'] = int(info['id'])
    request.session['tg_id'] = int(info['id'])
    return JsonResponse({'ok': True, 'tg_id': int(info['id'])})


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


# ==============================================================================
# 6. CENTRO DE ESTRELLAS, MISIONES Y TIENDA PARA IDOLS (/celestia/estrellas/)
# ==============================================================================

def stars_hub(request):
    tg_id = _resolve_tg_id(request)
    if not tg_id:
        return render(request, 'core/access_denied.html', {
            'reason': 'Abre Celestia desde Telegram para consultar tus Estrellas y Misiones.'
        })
    if str(tg_id) != ADMIN_TG_ID and not is_user_in_group(tg_id):
        return render(request, 'core/access_denied.html', store.get_access_denied_context(tg_id))
    raw_u = (request.GET.get('tg_username') or '').strip()
    if not UserRole.objects.filter(telegram_id=tg_id).exists():
        store.ensure_group_member_registered(tg_id, username=raw_u)

    from core import stars_store

    tg_username = _resolve_username(request, tg_id)
    is_admin, is_mod, role_obj = _get_staff_flags(tg_id)
    active_tab = (request.GET.get('tab') or request.POST.get('tab') or 'misiones').strip().lower()
    if active_tab not in ('misiones', 'tienda', 'top', 'historial', 'info'):
        active_tab = 'misiones'

    if request.method == 'POST':
        action = (request.POST.get('action') or '').strip()
        redir_tab = (request.POST.get('tab') or active_tab).strip().lower()
        redir_url = f"/celestia/estrellas/?tg_id={tg_id}&tg_username={encode_param(tg_username)}&tab={redir_tab}"

        if action == 'claim_mission':
            m_id = (request.POST.get('mission_id') or '').strip()
            ok, msg_txt, _rw = stars_store.claim_mission(tg_id, m_id)
            if ok:
                messages.success(request, msg_txt)
            else:
                messages.error(request, msg_txt)
            return redirect(redir_url)

        if action == 'redeem_item':
            item_id = (request.POST.get('item_id') or '').strip()
            idol_id = (request.POST.get('idol_id') or '').strip()
            note = (request.POST.get('note') or '').strip()
            ok, msg_txt = stars_store.redeem_shop_item(
                tg_id,
                item_id,
                idol_id=idol_id or None,
                note=note,
                username=tg_username,
            )
            if ok:
                messages.success(request, msg_txt)
            else:
                messages.error(request, msg_txt)
            return redirect(redir_url)

    is_idol_eligible = stars_store.is_eligible_idol(tg_id)
    if not is_idol_eligible and active_tab in ('misiones', 'tienda', 'historial') and not request.GET.get('tab'):
        active_tab = 'top'

    stars_cfg = stars_store.get_stars_config()
    stars_profile = stars_store.get_idol_stars_profile(tg_id) if is_idol_eligible else None
    my_idols = list(IdolProfile.objects.filter(telegram_user_id=tg_id).order_by('stage_name'))
    my_orders = stars_store.list_star_orders(only_tg_id=tg_id)[:15] if is_idol_eligible else []
    top_month = stars_store.get_stars_leaderboard(period='month', limit=15)
    top_total = stars_store.get_stars_leaderboard(period='total', limit=15)

    unlocked_set = set((stars_profile or {}).get('unlocked_styles') or [])
    shop_items_view = []
    for it in stars_cfg.get('shop_items') or []:
        if not it.get('active', True):
            continue
        row = dict(it)
        row['already_owned'] = bool(it.get('action') == 'unlock_rp_style' and it.get('style_key') in unlocked_set)
        row['can_afford'] = bool(stars_profile and stars_profile['balance'] >= int(it.get('cost', 0)))
        row['missing_stars'] = max(0, int(it.get('cost', 0)) - int((stars_profile or {}).get('balance', 0)))
        shop_items_view.append(row)

    return render(request, 'celestia/stars.html', {
        'tg_id': tg_id,
        'tg_username': tg_username,
        'is_admin': is_admin,
        'is_mod': is_mod,
        'is_idol_eligible': is_idol_eligible,
        'active_tab': active_tab,
        'stars_cfg': stars_cfg,
        'stars_profile': stars_profile,
        'my_idols': my_idols,
        'my_orders': my_orders,
        'shop_items': shop_items_view,
        'top_month': top_month,
        'top_total': top_total,
    })
