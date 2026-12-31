# core/celestia_store.py
"""
Capa de persistencia estructurada para el sistema de gestión de Celestia.
Usa KingdomSetting con claves prefijadas por entidad para evitar colisiones
y operar sin requerir migraciones adicionales en producción.
"""
import base64
import json
import re
import unicodedata
import uuid
from datetime import datetime, timedelta
from django.utils import timezone
from core.models import KingdomSetting, UserProfile, UserRole, AdminAuditLog
from idols.models import IdolProfile


DEFAULT_GUIDE = {
    'group_name': 'Celestia',
    'tagline': 'Comunidad Oficial K-Pop & Rol en Telegram',
    'welcome_enabled': True,
    'welcome_message': (
        '¡Bienvenida/o a Celestia, {name}! Nos alegra muchísimo tenerte por aquí. '
        'Consulta la guía rápida y las normas desde los botones inferiores para comenzar.'
    ),
    'welcome_message_idol': '',
    'welcome_message_client': '',
    'welcome_media_type': 'none',
    'welcome_media_url': '',
    'welcome_topic_id': '',
    'welcome_greet_button': True,
    'welcome_delete_previous': False,
    'welcome_auto_delete_minutes': 0,
    'welcome_dm_enabled': True,
    'welcome_dm_note': '',
    'welcome_use_idol_photo': True,
    'welcome_include_interview_bio': True,
    'steps': [
        'Lee las normas básicas de convivencia y respeto del grupo.',
        'Revisa la Lista Oficial de Idols (/ocupadas) para ver qué personajes están disponibles.',
        'Si vas a ausentarte varios días, registra un Permiso de Ausencia (Hiatus) para conservar tu cupo.',
    ],
    'rules': [
        'Respeto ante todo: cero acoso, doxxing o discusiones personales en el chat principal.',
        'Cero spam, enlaces externos o promoción de otros grupos sin permiso del Staff.',
        'Para conservar tu cupo de Idol debes realizar mínimo 2 posts con hashtag en la semana o 2 roles completados en el mes (salvo Hiatus activo).',
        'Máximo 2 Idols registradas por miembro; los cupos inactivos pueden ser liberados por el Staff.',
        'Usa el Buzón de Tickets ante cualquier problema, queja o sugerencia.',
    ],
}

DEFAULT_MOD_CONFIG = {
    'anti_links': False,
    'delete_service_msgs': False,
    'night_mode_enabled': False,
    'night_start_hour': 2,
    'night_end_hour': 8,
    'auto_mute_at_3_warns': True,
    'auto_mute_minutes': 120,
    'inactive_warn_days': 4,
    'inactive_critical_days': 8,
    'app_only_in_topic': True,
    'app_topic_id': '',
}


import threading as _store_threading
from contextlib import contextmanager as _contextmanager
from django.db import transaction as _db_transaction

_STORE_MEM_LOCK = _store_threading.RLock()
_CACHED_JSON_KEYS = {
    'celestia_mod_v1': 60,
    'celestia_guide_v1': 60,
    'celestia_welcome_v1': 60,
    'celestia_casino_cfg_v1': 60,
    'celestia_rp_topic_cfg_v1': 60,
    'celestia_bday_cfg_v1': 60,
    'celestia_daily_couple_cfg_v1': 60,
    'celestia_dispatch_cfg_v1': 60,
}


def _get_json(key, default):
    from django.core.cache import cache as _jcache
    ttl = _CACHED_JSON_KEYS.get(key)
    ckey = f"kset_json_{key}" if ttl else None
    raw = None
    if ckey:
        cached = _jcache.get(ckey)
        if cached is not None:
            raw = cached
    if raw is None:
        raw = KingdomSetting.get_val(key, '')
        if ckey:
            _jcache.set(ckey, raw, timeout=ttl)
    if not raw:
        return json.loads(json.dumps(default))
    try:
        data = json.loads(raw)
        if isinstance(default, dict) and isinstance(data, dict):
            merged = json.loads(json.dumps(default))
            merged.update(data)
            return merged
        if isinstance(default, list) and not isinstance(data, list):
            return json.loads(json.dumps(default))
        return data
    except Exception:
        return json.loads(json.dumps(default))


def _set_json(key, data):
    from django.core.cache import cache as _jcache
    payload = json.dumps(data, ensure_ascii=False)
    KingdomSetting.set_val(key, payload)
    if key in _CACHED_JSON_KEYS:
        _jcache.set(f"kset_json_{key}", payload, timeout=_CACHED_JSON_KEYS[key])


@_contextmanager
def _locked_setting_tx(key):
    """Bloqueo transaccional seguro (RLock + select_for_update) para evitar pérdida de datos en concurrencia."""
    with _STORE_MEM_LOCK:
        with _db_transaction.atomic():
            try:
                KingdomSetting.objects.select_for_update().filter(key=key).first()
            except Exception:
                pass
            yield


def _now_iso():
    return timezone.now().isoformat()


def _parse_iso(val):
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(val)
        if timezone.is_naive(dt):
            dt = timezone.make_aware(dt, timezone.get_current_timezone())
        return dt
    except Exception:
        return None


# ==============================================================================
# 1. GUÍA, BIENVENIDA Y REGLAS DE CELESTIA
# ==============================================================================

def get_guide_config():
    return _get_json('celestia_guide_v1', DEFAULT_GUIDE)


def save_guide_config(data):
    cfg = get_guide_config()
    cfg.update(data)
    _set_json('celestia_guide_v1', cfg)
    return cfg


# ==============================================================================
# 2. CONFIGURACIÓN DE MODERACIÓN Y FILTROS
# ==============================================================================

def get_mod_config():
    return _get_json('celestia_mod_v1', DEFAULT_MOD_CONFIG)


def save_mod_config(data):
    cfg = get_mod_config()
    cfg.update(data)
    _set_json('celestia_mod_v1', cfg)
    return cfg


def is_night_mode_active(cfg=None):
    cfg = cfg or get_mod_config()
    if not cfg.get('night_mode_enabled'):
        return False
    now_hour = timezone.localtime(timezone.now()).hour
    start_h = int(cfg.get('night_start_hour', 2)) % 24
    end_h = int(cfg.get('night_end_hour', 8)) % 24
    if start_h == end_h:
        return False
    if start_h < end_h:
        return start_h <= now_hour < end_h
    return now_hour >= start_h or now_hour < end_h


# ==============================================================================
# 3. ACTIVIDAD DE MIEMBROS, SEMÁFORO DE INACTIVIDAD Y ESTADÍSTICAS
# ==============================================================================

def _current_week_key():
    now = timezone.localtime(timezone.now())
    iso = now.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _current_act_month_key():
    now = timezone.localtime(timezone.now())
    return now.strftime('%Y-%m')


def _format_month_label_es(month_key=''):
    mk = str(month_key or _current_act_month_key()).strip()
    try:
        y_str, m_str = mk.split('-', 1)
        m_num = int(m_str)
        names = {
            1: 'Enero', 2: 'Febrero', 3: 'Marzo', 4: 'Abril',
            5: 'Mayo', 6: 'Junio', 7: 'Julio', 8: 'Agosto',
            9: 'Septiembre', 10: 'Octubre', 11: 'Noviembre', 12: 'Diciembre',
        }
        return f"{names.get(m_num, m_str)} {y_str}"
    except Exception:
        return mk


def _effective_msg_month(rec, week_key=None, month_key=None):
    """Calcula mensajes del mes actual con migración suave desde msg_week si aún no tenía month_key."""
    if not isinstance(rec, dict):
        return 0
    mk = month_key or _current_act_month_key()
    wk = week_key or _current_week_key()
    if rec.get('month_key') == mk:
        return int(rec.get('msg_month', 0))
    if not rec.get('month_key') and rec.get('week_key') == wk:
        return int(rec.get('msg_week', 0))
    return 0


def record_group_activity(tg_id, username='', first_name='', is_group_msg=True, is_reaction=False):
    if not tg_id:
        return
    tg_id = int(tg_id)
    now = timezone.localtime(timezone.now())
    week_key = _current_week_key()
    month_key = _current_act_month_key()
    key = f"activity:{tg_id}"
    rec = _get_json(key, {
        'tg_id': tg_id,
        'username': '',
        'first_name': '',
        'msg_total': 0,
        'msg_month': 0,
        'month_key': month_key,
        'msg_week': 0,
        'week_key': week_key,
        'react_total': 0,
        'react_month': 0,
        'react_week': 0,
        'last_reaction_at': '',
        'first_seen': now.isoformat(),
        'last_seen': _now_iso(),
        'last_msg_at': now.isoformat() if is_group_msg else '',
        'hiatus_reason': '',
    })
    if not rec.get('first_seen'):
        rec['first_seen'] = rec.get('last_seen') or now.isoformat()
    if username:
        rec['username'] = username if username.startswith('@') else f"@{username}"
    if first_name:
        rec['first_name'] = first_name[:60]
    if rec.get('week_key') != week_key:
        rec['week_key'] = week_key
        rec['msg_week'] = 0
        rec['react_week'] = 0
    if rec.get('month_key') != month_key:
        # Si es la primera vez que activamos contador mensual en este registro, heredar lo de la semana actual
        seed_m = int(rec.get('msg_week', 0)) if (not rec.get('month_key') and rec.get('week_key') == week_key) else 0
        rec['month_key'] = month_key
        rec['msg_month'] = seed_m
        rec['react_month'] = 0
    if is_group_msg:
        rec['msg_total'] = int(rec.get('msg_total', 0)) + 1
        rec['msg_month'] = int(rec.get('msg_month', 0)) + 1
        rec['msg_week'] = int(rec.get('msg_week', 0)) + 1
        rec['last_msg_at'] = now.isoformat()
    if is_reaction:
        rec['react_total'] = int(rec.get('react_total', 0) or 0) + 1
        rec['react_month'] = int(rec.get('react_month', 0) or 0) + 1
        rec['react_week'] = int(rec.get('react_week', 0) or 0) + 1
        rec['last_reaction_at'] = now.isoformat()
    rec['last_seen'] = now.isoformat()
    _set_json(key, rec)

    try:
        track_member_identity(tg_id, username=username, first_name=first_name)
    except Exception:
        pass

    if is_group_msg:
        _increment_analytics(now, kind='msg')
        try:
            from core import stars_store
            stars_store.record_idol_chat_msg_for_missions(tg_id)
        except Exception:
            pass
    elif is_reaction:
        _increment_analytics(now, kind='reaction')


def _increment_analytics(now_dt, kind='msg'):
    day_key = now_dt.strftime('%Y-%m-%d')
    hour_key = f"{now_dt.hour:02d}"
    with _locked_setting_tx('celestia_stats_v1'):
        stats = _get_json('celestia_stats_v1', {'days': {}, 'hours': {}, 'joins': {}, 'leaves': {}, 'reactions': {}})
        if kind == 'reaction':
            reacts = stats.get('reactions', {}) if isinstance(stats.get('reactions'), dict) else {}
            reacts[day_key] = int(reacts.get(day_key, 0)) + 1
            if len(reacts) > 30:
                for old_k in sorted(reacts.keys())[:-30]:
                    reacts.pop(old_k, None)
            stats['reactions'] = reacts
        else:
            days = stats.get('days', {})
            days[day_key] = int(days.get(day_key, 0)) + 1
            # Conservar últimos 30 días
            if len(days) > 30:
                for old_k in sorted(days.keys())[:-30]:
                    days.pop(old_k, None)
            stats['days'] = days

            hours = stats.get('hours', {})
            hours[hour_key] = int(hours.get(hour_key, 0)) + 1
            stats['hours'] = hours
        _set_json('celestia_stats_v1', stats)


def record_membership_event(event_type='join'):
    now_dt = timezone.localtime(timezone.now())
    day_key = now_dt.strftime('%Y-%m-%d')
    with _locked_setting_tx('celestia_stats_v1'):
        stats = _get_json('celestia_stats_v1', {'days': {}, 'hours': {}, 'joins': {}, 'leaves': {}})
        bucket_name = 'joins' if event_type == 'join' else 'leaves'
        bucket = stats.get(bucket_name, {})
        bucket[day_key] = int(bucket.get(day_key, 0)) + 1
        if len(bucket) > 30:
            for old_k in sorted(bucket.keys())[:-30]:
                bucket.pop(old_k, None)
        stats[bucket_name] = bucket
        _set_json('celestia_stats_v1', stats)


def set_member_hiatus(tg_id, days, reason=''):
    tg_id = int(tg_id)
    profile, _ = UserProfile.objects.get_or_create(telegram_user_id=tg_id)
    key = f"activity:{tg_id}"
    if days <= 0:
        profile.inactivity_shield_until = None
        profile.save(update_fields=['inactivity_shield_until'])
        rec = _get_json(key, {'tg_id': tg_id})
        rec['hiatus_reason'] = ''
        rec['hiatus_until'] = ''
        rec['hiatus_expiry_notified'] = True
        rec['hiatus_pre_expiry_notified'] = True
        rec['last_seen'] = _now_iso()
        _set_json(key, rec)
        invalidate_directory_cache()
        return None
    until_dt = timezone.now() + timedelta(days=min(30, int(days)))
    profile.inactivity_shield_until = until_dt
    profile.save(update_fields=['inactivity_shield_until'])
    rec = _get_json(key, {
        'tg_id': tg_id,
        'username': profile.username or f"Miembro_{tg_id}",
        'first_name': '',
        'msg_total': 0,
        'msg_month': 0,
        'month_key': _current_act_month_key(),
        'msg_week': 0,
        'week_key': _current_week_key(),
        'last_seen': _now_iso(),
    })
    rec['hiatus_reason'] = (reason or 'Ausencia registrada')[:140]
    rec['hiatus_until'] = until_dt.isoformat()
    rec['hiatus_expiry_notified'] = False
    rec['hiatus_pre_expiry_notified'] = False
    _set_json(key, rec)
    invalidate_directory_cache()
    return until_dt


def extend_member_hiatus(tg_id, add_days=7):
    """Extiende un Hiatus existente (o reactiva) sumando add_days, con tope máximo de 30 días desde hoy."""
    uid = int(tg_id)
    add_d = max(1, min(30, int(add_days or 7)))
    now = timezone.now()
    profile, _ = UserProfile.objects.get_or_create(telegram_user_id=uid)
    base_dt = profile.inactivity_shield_until if (profile.inactivity_shield_until and profile.inactivity_shield_until > now) else now
    max_dt = now + timedelta(days=30)
    new_until = min(max_dt, base_dt + timedelta(days=add_d))
    profile.inactivity_shield_until = new_until
    profile.save(update_fields=['inactivity_shield_until'])
    key = f"activity:{uid}"
    rec = _get_json(key, {'tg_id': uid, 'username': profile.username or f"Miembro_{uid}"})
    if not rec.get('hiatus_reason'):
        rec['hiatus_reason'] = 'Extensión de Hiatus'
    rec['hiatus_until'] = new_until.isoformat()
    rec['hiatus_expiry_notified'] = False
    rec['hiatus_pre_expiry_notified'] = False
    _set_json(key, rec)
    invalidate_directory_cache()
    days_left = max(1, (new_until - now).days + (1 if (new_until - now).seconds > 0 else 0))
    return new_until, days_left


def list_active_hiatus_members():
    """Devuelve lista ordenada de todos los miembros actualmente en Hiatus."""
    now = timezone.now()
    active_profiles = list(
        UserProfile.objects.filter(inactivity_shield_until__gt=now).order_by('inactivity_shield_until')
    )
    if not active_profiles:
        return []
    uids = [p.telegram_user_id for p in active_profiles]
    act_keys = [f"activity:{uid}" for uid in uids]
    reasons_map = {}
    for row in KingdomSetting.objects.filter(key__in=act_keys):
        try:
            rec = json.loads(row.value)
            reasons_map[int(rec.get('tg_id'))] = rec
        except Exception:
            continue
    idols_map = {}
    for idl in IdolProfile.objects.filter(telegram_user_id__in=uids).order_by('stage_name'):
        idols_map.setdefault(idl.telegram_user_id, []).append(idl.stage_name)

    items = []
    for prof in active_profiles:
        uid = prof.telegram_user_id
        rec = reasons_map.get(uid) or {}
        handle = rec.get('username') or prof.username or f"Miembro_{str(uid)[-4:]}"
        if handle and not handle.startswith('@') and not handle.startswith('Miembro_') and ' ' not in handle:
            handle = f"@{handle}"
        until_dt = prof.inactivity_shield_until
        days_left = max(1, (until_dt - now).days + (1 if (until_dt - now).seconds > 0 else 0))
        items.append({
            'tg_id': uid,
            'handle': handle,
            'idols_str': ', '.join(idols_map.get(uid, [])),
            'days_left': days_left,
            'until_str': timezone.localtime(until_dt).strftime('%d/%m/%Y'),
            'reason': (rec.get('hiatus_reason') or 'Sin motivo especificado').strip(),
        })
    return items


def check_and_notify_expired_hiatus():
    """Detecta permisos de Hiatus recién vencidos y envía aviso amable por DM al miembro y al Admin."""
    from core.telegram_notify import send_telegram_msg
    from django.conf import settings as _settings
    import html as _h

    now = timezone.now()
    expired_profiles = list(
        UserProfile.objects.filter(inactivity_shield_until__isnull=False, inactivity_shield_until__lte=now)
    )
    if not expired_profiles:
        return 0

    uids = [p.telegram_user_id for p in expired_profiles]
    idols_map = {}
    for idl in IdolProfile.objects.filter(telegram_user_id__in=uids).order_by('stage_name'):
        idols_map.setdefault(idl.telegram_user_id, []).append(idl.stage_name)

    base_url = (getattr(_settings, 'APP_BASE_URL', '') or '').strip().rstrip('/')
    notified = 0
    staff_lines = []

    for prof in expired_profiles:
        uid = prof.telegram_user_id
        key = f"activity:{uid}"
        rec = _get_json(key, {'tg_id': uid})
        already_notified = bool(rec.get('hiatus_expiry_notified'))

        prof.inactivity_shield_until = None
        prof.save(update_fields=['inactivity_shield_until'])

        rec['hiatus_reason'] = ''
        rec['hiatus_until'] = ''
        rec['hiatus_expiry_notified'] = True
        _set_json(key, rec)

        if not already_notified:
            notified += 1
            handle = rec.get('username') or prof.username or f"Miembro_{str(uid)[-4:]}"
            idols_lbl = ', '.join(idols_map.get(uid, []))
            btn_url = f"{base_url}/celestia/portal/?tg_id={uid}&tab=hiatus" if base_url else None
            send_telegram_msg(
                chat_id=uid,
                text=(
                    f"☀️ <b>¡Tu permiso de Hiatus en Celestia ha terminado!</b>\n\n"
                    f"Bienvenid@ de vuelta, <b>{_h.escape(handle)}</b>. Tu cupo vuelve al conteo normal de actividad.\n"
                    f"💡 Si necesitas extender tu ausencia unos días más, usa <code>/hiatus 7 motivo</code> o el botón de abajo."
                ),
                button_text="🌙 Abrir Portal / Extender Hiatus" if btn_url else None,
                button_url=btn_url,
            )
            if idols_lbl:
                staff_lines.append(f"• <b>{_h.escape(handle)}</b> (🎀 {_h.escape(idols_lbl)})")
            else:
                staff_lines.append(f"• <b>{_h.escape(handle)}</b>")

    if staff_lines:
        send_telegram_msg(
            chat_id=7474444797,
            text=(
                f"☀️ <b>Aviso automático — Hiatus finalizados</b>\n\n"
                + "\n".join(staff_lines)
                + "\n\n<i>Ya volvieron a estado activo en el radar de Celestia.</i>"
            ),
        )
    if notified:
        invalidate_directory_cache()
    return notified


def check_and_remind_expiring_hiatus():
    """Envía recordatorio por DM cuando falta <= 24 horas para que termine el Hiatus de un miembro."""
    from core.telegram_notify import send_telegram_msg
    import html as _h

    now = timezone.now()
    horizon = now + timedelta(hours=24)
    soon_profiles = list(
        UserProfile.objects.filter(
            inactivity_shield_until__gt=now,
            inactivity_shield_until__lte=horizon,
        )
    )
    if not soon_profiles:
        return 0

    reminded = 0
    for prof in soon_profiles:
        uid = int(prof.telegram_user_id)
        key = f"activity:{uid}"
        rec = _get_json(key, {'tg_id': uid})
        if rec.get('hiatus_pre_expiry_notified'):
            continue
        rec['hiatus_pre_expiry_notified'] = True
        _set_json(key, rec)

        until_dt = prof.inactivity_shield_until
        hrs_left = max(1, int((until_dt - now).total_seconds() // 3600))
        until_str = timezone.localtime(until_dt).strftime('%d/%m/%Y %H:%M')
        handle = rec.get('username') or prof.username or f"Miembro_{str(uid)[-4:]}"
        reason_s = (rec.get('hiatus_reason') or '').strip()
        reason_line = f"\n📝 <b>Motivo registrado:</b> <i>{_h.escape(reason_s[:100])}</i>" if reason_s else ""
        send_telegram_msg(
            chat_id=uid,
            text=(
                f"⏳ <b>Tu permiso de Hiatus vence pronto — Celestia</b>\n\n"
                f"Hola <b>{_h.escape(handle)}</b>, a tu Hiatus le quedan aproximadamente <b>{hrs_left}h</b> "
                f"(finaliza el <b>{until_str}</b>).{reason_line}\n\n"
                f"<i>¿Ya estás de vuelta o necesitas unos días más? Elige abajo en 1 toque:</i>"
            ),
            inline_keyboard=[[
                {'text': '☀️ Ya volví', 'callback_data': f'hiatus_end:{uid}'},
                {'text': '⏳ Extender +7 días', 'callback_data': f'hiatus_ext:{uid}:7'},
            ]],
        )
        reminded += 1
    return reminded


def trigger_hiatus_expiry_check_bg():
    """Ejecuta vencimientos y avisos previos (24h) de Hiatus en segundo plano como máximo cada 30 min."""
    from django.core.cache import cache as _hcache
    import threading
    if _hcache.get('celestia_hiatus_expiry_chk_v1'):
        return
    _hcache.set('celestia_hiatus_expiry_chk_v1', True, timeout=1800)
    def _run():
        try:
            check_and_notify_expired_hiatus()
        except Exception:
            pass
        try:
            check_and_remind_expiring_hiatus()
        except Exception:
            pass
    try:
        threading.Thread(target=_run, daemon=True).start()
    except Exception:
        pass


def get_member_activity(tg_id):
    wk = _current_week_key()
    mk = _current_act_month_key()
    rec = _get_json(f"activity:{int(tg_id)}", {
        'tg_id': int(tg_id),
        'username': '',
        'first_name': '',
        'msg_total': 0,
        'msg_month': 0,
        'month_key': mk,
        'msg_week': 0,
        'week_key': wk,
        'last_seen': None,
        'hiatus_reason': '',
    })
    if not isinstance(rec, dict):
        rec = {'tg_id': int(tg_id), 'msg_total': 0, 'msg_month': 0, 'msg_week': 0}
    rec['msg_month'] = _effective_msg_month(rec, week_key=wk, month_key=mk)
    rec['month_key'] = mk
    if rec.get('week_key') != wk:
        rec['msg_week'] = 0
    rec['msg_total'] = int(rec.get('msg_total', 0))
    return rec


SERVICE_OR_BOT_IDS = {'0', '777000', '1087968824', '136817688', '123456789'}


def is_bot_account(tg_id=None, username='', first_name='', is_bot_flag=False):
    """Detecta si una cuenta es un bot de Telegram o cuenta de servicio para excluirla del registro."""
    if is_bot_flag:
        return True
    if tg_id is not None and str(tg_id).strip() in SERVICE_OR_BOT_IDS:
        return True
    clean_u = (username or '').strip().lstrip('@').lower()
    if clean_u and (clean_u.endswith('bot') or clean_u.endswith('_bot')):
        return True
    clean_f = (first_name or '').strip().lstrip('@').lower()
    if clean_f and (clean_f.endswith('_bot') or clean_f in ('groupanonymousbot', 'channel_bot', 'telegram')):
        return True
    return False


def invalidate_member_reg_cache(tg_id):
    if not tg_id:
        return
    try:
        from django.core.cache import cache as _ic
        _ic.delete(f"celestia_reg_seen_{int(tg_id)}")
        _ic.delete(f"celestia_id_seen_{int(tg_id)}")
    except Exception:
        pass


def ensure_group_member_registered(tg_id, username='', first_name='', is_bot=False, last_name='', force_refresh=False):
    """
    Registra automáticamente como Cliente ('cliente') a cualquier miembro humano del grupo oficial
    que aún no tenga UserRole (excepto bots). Si ya tiene Idol registrada, su rol queda como 'idol'.
    """
    full_name = f"{(first_name or '').strip()} {(last_name or '').strip()}".strip()
    if not tg_id or is_bot_account(tg_id, username, full_name, is_bot):
        return None
    try:
        uid = int(tg_id)
    except (ValueError, TypeError):
        return None
    if uid <= 0 or str(uid) in SERVICE_OR_BOT_IDS:
        return None

    clean_u = (username or '').strip().lstrip('@')
    clean_f = full_name
    display_handle = f"@{clean_u}" if clean_u else (clean_f or None)

    from django.core.cache import cache as _rcache
    _reg_sig = f"{clean_u}|{clean_f}"
    _reg_ckey = f"celestia_reg_seen_{uid}"
    if not force_refresh and _rcache.get(_reg_ckey) == _reg_sig:
        return None

    has_idol = IdolProfile.objects.filter(telegram_user_id=uid).exists()
    is_main_admin = (str(uid) == '7474444797')

    ur = UserRole.objects.filter(telegram_id=uid).first()
    if ur:
        if ur.is_banned:
            return ur
        updated_fields = []
        if is_main_admin and ur.staff_role != 'admin':
            ur.staff_role = 'admin'
            updated_fields.append('staff_role')
        if ur.role in ('none', '') or (has_idol and ur.role == 'cliente'):
            ur.role = 'idol' if has_idol else ('admin' if is_main_admin else 'cliente')
            updated_fields.append('role')
        if updated_fields:
            ur.save(update_fields=updated_fields)
    else:
        default_role = 'idol' if has_idol else ('admin' if is_main_admin else 'cliente')
        default_staff = 'admin' if is_main_admin else 'none'
        ur = UserRole.objects.create(
            telegram_id=uid,
            role=default_role,
            staff_role=default_staff,
        )

    prof, _ = UserProfile.objects.get_or_create(
        telegram_user_id=uid,
        defaults={'username': display_handle or f"Miembro_{str(uid)[-4:]}"},
    )
    if display_handle:
        cur_p_u = (prof.username or '').strip()
        if not cur_p_u or cur_p_u.startswith(('Miembro_', 'Noble_', 'Usuario_')) or display_handle.startswith('@'):
            if prof.username != display_handle:
                prof.username = display_handle
                prof.save(update_fields=['username'])
        if display_handle.startswith('@'):
            UserProfile.objects.filter(username__iexact=display_handle).exclude(telegram_user_id=uid).update(username='')
            IdolProfile.objects.filter(owner_username__iexact=display_handle).exclude(telegram_user_id=uid).update(owner_username='')
        if has_idol and display_handle.startswith('@'):
            IdolProfile.objects.filter(telegram_user_id=uid).update(owner_username=display_handle)

    act_key = f"activity:{uid}"
    rec = _get_json(act_key, None)
    if not isinstance(rec, dict):
        rec = {
            'tg_id': uid,
            'username': prof.username or display_handle or f"Miembro_{str(uid)[-4:]}",
            'first_name': clean_f,
            'msg_total': 0,
            'msg_month': 0,
            'month_key': _current_act_month_key(),
            'msg_week': 0,
            'week_key': _current_week_key(),
            'last_seen': _now_iso(),
            'hiatus_reason': '',
        }
        _set_json(act_key, rec)
    else:
        changed_act = False
        if display_handle and (not rec.get('username') or str(rec.get('username')).startswith(('Miembro_', 'Noble_')) or display_handle.startswith('@')):
            if rec.get('username') != display_handle:
                rec['username'] = display_handle
                changed_act = True
        if clean_f and rec.get('first_name') != clean_f:
            rec['first_name'] = clean_f
            changed_act = True
        if changed_act:
            _set_json(act_key, rec)

    try:
        track_member_identity(uid, username=clean_u, first_name=clean_f)
    except Exception:
        pass

    if ur and not getattr(ur, "is_banned", False):
        _rcache.set(_reg_ckey, _reg_sig, timeout=600)
    return ur


def sync_unregistered_group_members(force=False):
    """
    Escanea administradores del grupo y todos los IDs conocidos en el sistema, verifica contra
    el Grupo Oficial de Telegram (getChatMember / getChatAdministrators) y registra automáticamente
    como Clientes ('cliente') a todos los miembros humanos que están en el grupo y no estaban registrados,
    excluyendo y limpiando cualquier bot.
    """
    from django.core.cache import cache as _scache
    from django.conf import settings as _settings
    from core.telegram_notify import tg_api_call

    cache_key = 'celestia_auto_group_sync_v1'
    if not force and _scache.get(cache_key):
        return {'registered_count': 0, 'bots_removed': 0, 'cached': True}
    _scache.set(cache_key, True, timeout=900)

    group_id = getattr(_settings, 'TELEGRAM_GROUP_ID', None)
    if not group_id or str(group_id).strip() in ('', 'None', '0'):
        return {'registered_count': 0, 'bots_removed': 0, 'cached': False}

    registered_count = 0
    bots_removed = 0

    # 1. Eliminar cualquier cuenta bot que se haya colado en UserRole o UserProfile
    profiles_by_id = {p.telegram_user_id: p for p in UserProfile.objects.all()}
    for r_obj in list(UserRole.objects.all()):
        p_obj = profiles_by_id.get(r_obj.telegram_id)
        p_uname = p_obj.username if p_obj else ''
        if is_bot_account(r_obj.telegram_id, username=p_uname):
            r_obj.delete()
            if p_obj:
                p_obj.delete()
            KingdomSetting.objects.filter(key=f"activity:{r_obj.telegram_id}").delete()
            bots_removed += 1

    existing_roles = {r.telegram_id: r for r in UserRole.objects.all()}

    # 2. Consultar getChatAdministrators del grupo oficial para registrar admins/mods humanos
    try:
        adm_res = tg_api_call('getChatAdministrators', {'chat_id': group_id}, timeout=5)
        if adm_res.get('ok') and isinstance(adm_res.get('result'), list):
            for item in adm_res['result']:
                u_info = (item or {}).get('user') or {}
                uid = u_info.get('id')
                if not uid:
                    continue
                if is_bot_account(uid, u_info.get('username', ''), u_info.get('first_name', ''), u_info.get('is_bot', False)):
                    if uid in existing_roles:
                        UserRole.objects.filter(telegram_id=uid).delete()
                        UserProfile.objects.filter(telegram_user_id=uid).delete()
                        KingdomSetting.objects.filter(key=f"activity:{uid}").delete()
                        existing_roles.pop(uid, None)
                        bots_removed += 1
                    continue
                was_missing = (uid not in existing_roles) or (existing_roles[uid].role in ('none', ''))
                ur = ensure_group_member_registered(
                    uid,
                    username=u_info.get('username', ''),
                    first_name=u_info.get('first_name', ''),
                    last_name=u_info.get('last_name', ''),
                    is_bot=False,
                    force_refresh=bool(force),
                )
                if ur:
                    existing_roles[uid] = ur
                    if was_missing:
                        registered_count += 1
    except Exception:
        pass

    # 3. Recolectar todos los IDs candidatos vistos en CUALQUIER tabla, sesión de Django o store de Celestia
    import time as _time
    import re as _re
    start_ts = _time.monotonic()
    candidate_ids = set()

    def _add_cand_iter(iterable):
        for val in iterable:
            if val is not None:
                s_val = str(val).strip()
                if s_val.isdigit() and 5 <= len(s_val) <= 13:
                    candidate_ids.add(int(s_val))

    try:
        _add_cand_iter(UserProfile.objects.values_list('telegram_user_id', flat=True))
        _add_cand_iter(IdolProfile.objects.values_list('telegram_user_id', flat=True))
        _add_cand_iter(AdminAuditLog.objects.exclude(target_tg_id__isnull=True).values_list('target_tg_id', flat=True))
        _add_cand_iter(AdminAuditLog.objects.values_list('admin_tg_id', flat=True))
        for det_txt in AdminAuditLog.objects.values_list('details', flat=True):
            if det_txt:
                _add_cand_iter(_re.findall(r'\b[1-9]\d{6,11}\b', str(det_txt)))
    except Exception:
        pass

    # 3b. Escanear todas las sesiones de Django (django_session conserva tg_id de todo quien abrió la Web App alguna vez)
    try:
        from django.contrib.sessions.models import Session
        for sess in Session.objects.all():
            try:
                s_data = sess.get_decoded()
                if isinstance(s_data, dict) and s_data.get('tg_id'):
                    _add_cand_iter([s_data.get('tg_id')])
            except Exception:
                continue
    except Exception:
        pass

    # 3c. Escanear todas las tablas secundarias de idols/models.py que guardan IDs de Telegram
    try:
        from idols.models import (
            PostUnlock, CustomRequest, Review, PostComment,
            UserPhotocard, PhotocardTrade, IdolTribute, RoleSessionRequest, Photocard
        )
        _add_cand_iter(PostUnlock.objects.values_list('client_telegram_id', flat=True))
        _add_cand_iter(CustomRequest.objects.values_list('client_telegram_id', flat=True))
        _add_cand_iter(Review.objects.values_list('client_telegram_id', flat=True))
        _add_cand_iter(PostComment.objects.values_list('author_telegram_id', flat=True))
        _add_cand_iter(UserPhotocard.objects.values_list('telegram_user_id', flat=True))
        _add_cand_iter(PhotocardTrade.objects.values_list('sender_telegram_id', flat=True))
        _add_cand_iter(PhotocardTrade.objects.values_list('receiver_telegram_id', flat=True))
        _add_cand_iter(IdolTribute.objects.values_list('client_telegram_id', flat=True))
        _add_cand_iter(RoleSessionRequest.objects.values_list('client_telegram_id', flat=True))
        _add_cand_iter(Photocard.objects.values_list('created_by_tg_id', flat=True))
    except Exception:
        pass

    # 3d. Escanear absolutamente todas las filas de KingdomSetting (postmusic:<uid>, bday:<uid>, interview:<uid>, joinreq:<uid>, etc.)
    try:
        for row in KingdomSetting.objects.all():
            if ':' in row.key:
                tail = row.key.split(':', 1)[1].strip()
                if tail.isdigit():
                    _add_cand_iter([tail])
            if row.value:
                _add_cand_iter(_re.findall(r'\b[1-9]\d{6,11}\b', str(row.value)))
    except Exception:
        pass

    # Incluir también todos los UserRole existentes para verificar que realmente SIGUEN dentro del grupo
    for existing_uid in list(existing_roles.keys()):
        if existing_uid and str(existing_uid).isdigit():
            candidate_ids.add(int(existing_uid))

    ex_members_removed = 0

    def _purge_non_member(u_id):
        """Elimina del censo activo a alguien que ya salió del grupo oficial (conservando solo baneos explícitos)."""
        r_cur = existing_roles.get(u_id)
        had_record = bool(r_cur and not r_cur.is_banned) or UserProfile.objects.filter(telegram_user_id=u_id).exists()
        if r_cur and not r_cur.is_banned:
            r_cur.delete()
            existing_roles.pop(u_id, None)
        UserProfile.objects.filter(telegram_user_id=u_id).delete()
        IdolProfile.objects.filter(telegram_user_id=u_id).delete()
        KingdomSetting.objects.filter(key=f"activity:{u_id}").delete()
        return had_record

    # 4. Verificar contra getChatMember en el grupo oficial:
    # Primero verificamos a los que YA están en existing_roles (para depurar de inmediato a quien ya se salió del grupo),
    # y luego a los demás candidatos.
    sorted_candidates = sorted(
        candidate_ids,
        key=lambda u: (0 if u in existing_roles else 1, u)
    )
    for uid in sorted_candidates:
        if (_time.monotonic() - start_ts) > 20.0:
            break
        if uid <= 0 or str(uid) in SERVICE_OR_BOT_IDS:
            continue
        if str(uid) == '7474444797':
            continue
        cur_role = existing_roles.get(uid)
        if cur_role and cur_role.is_banned:
            continue

        needs_role = (cur_role is None) or (cur_role.role in ('none', ''))
        # Si force=False y ya tiene rol, igual lo verificamos si no se ha verificado recientemente
        try:
            cm_res = tg_api_call('getChatMember', {'chat_id': group_id, 'user_id': uid}, timeout=3)
            if not cm_res.get('ok'):
                err_txt = str(cm_res.get('error', '')).lower()
                if cm_res.get('status') == 400 or 'user not found' in err_txt or 'participant_id_invalid' in err_txt or 'invalid user_id' in err_txt:
                    if _purge_non_member(uid):
                        ex_members_removed += 1
                continue

            res_obj = cm_res.get('result') or {}
            st = res_obj.get('status', '')
            u_info = res_obj.get('user') or {}

            # ESTRICTO: Solo está en el grupo si su status actual es creator, administrator, member,
            # o restricted CON is_member=True. Si status es "left" o "kicked" (estuvo antes pero ya se salió), NO está en el grupo.
            is_in_group = (
                st in ('creator', 'administrator', 'member')
                or (st == 'restricted' and bool(res_obj.get('is_member', False)))
            )

            if is_bot_account(uid, u_info.get('username', ''), u_info.get('first_name', ''), u_info.get('is_bot', False)):
                UserRole.objects.filter(telegram_id=uid).delete()
                UserProfile.objects.filter(telegram_user_id=uid).delete()
                KingdomSetting.objects.filter(key=f"activity:{uid}").delete()
                existing_roles.pop(uid, None)
                bots_removed += 1
                continue

            if is_in_group:
                ur = ensure_group_member_registered(
                    uid,
                    username=u_info.get('username', ''),
                    first_name=u_info.get('first_name', ''),
                    last_name=u_info.get('last_name', ''),
                    is_bot=False,
                    force_refresh=bool(force),
                )
                if ur:
                    existing_roles[uid] = ur
                    if needs_role:
                        registered_count += 1
            else:
                # Estuvo antes en el grupo (status="left" o "kicked"), pero YA NO ESTÁ en el grupo: eliminarlo del censo
                if _purge_non_member(uid):
                    ex_members_removed += 1
        except Exception:
            continue

    total_censo = UserRole.objects.exclude(is_banned=True).count()
    tg_group_total = 0
    try:
        cnt_res = tg_api_call('getChatMemberCount', {'chat_id': group_id}, timeout=4)
        if cnt_res.get('ok'):
            tg_group_total = int(cnt_res.get('result') or 0)
    except Exception:
        pass

    return {
        'registered_count': registered_count,
        'ex_members_removed': ex_members_removed,
        'bots_removed': bots_removed,
        'total_censo': total_censo,
        'tg_group_total': tg_group_total,
        'candidates_checked': len(candidate_ids),
        'cached': False,
    }


def _trigger_background_group_sync():
    """Lanza la sincronización automática en segundo plano (máx. cada 15 min) sin bloquear la carga de páginas."""
    from django.core.cache import cache as _scache
    import threading
    if _scache.get('celestia_auto_group_sync_v1'):
        return
    _scache.set('celestia_auto_group_sync_v1', True, timeout=900)
    def _bg():
        try:
            sync_unregistered_group_members(force=True)
        except Exception:
            pass
    try:
        threading.Thread(target=_bg, daemon=True).start()
    except Exception:
        pass


def invalidate_directory_cache():
    """Limpia cachés breves de vistas para reflejar cambios al instante."""
    try:
        from django.core.cache import cache as _c
        _c.delete_many([
            'celestia_public_dir_v1',
            'celestia_weekly_lb_v1',
            'celestia_ctx_broadcast_v1',
        ])
    except Exception:
        pass


def _parse_notice_dt(notice):
    """Devuelve datetime aware de un aviso en celestia_idol_warnings_v1 (ISO o 'dd/mm HH:MM')."""
    if not isinstance(notice, dict):
        return None
    iso_val = notice.get('sent_at_iso') or ''
    if iso_val:
        dt = _parse_iso(iso_val)
        if dt is not None:
            return dt
    raw_s = (notice.get('sent_at') or '').strip()
    if not raw_s:
        return None
    dt = _parse_iso(raw_s)
    if dt is not None:
        return dt
    try:
        now_loc = timezone.localtime(timezone.now())
        parsed = datetime.strptime(raw_s, '%d/%m %H:%M').replace(year=now_loc.year)
        if timezone.is_naive(parsed):
            parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
        if (parsed - now_loc).total_seconds() > 86400:
            parsed = parsed.replace(year=now_loc.year - 1)
        return parsed
    except Exception:
        return None


def _compute_notice_response_state(notice, last_msg_dt=None, last_react_dt=None, last_rp_dt=None, is_compliant=None):
    """
    Evalúa si un miembro avisado respondió tras recibir su último aviso.
    Retorna (status, label, hrs_since): status in ('none', 'pending', 'reactivated').
    """
    notice_dt = _parse_notice_dt(notice)
    if notice_dt is None:
        return 'none', '', None
    now = timezone.now()
    hrs_since = max(0, int((now - notice_dt).total_seconds() // 3600))
    latest_act = None
    for dt_c in (last_msg_dt, last_react_dt, last_rp_dt):
        if dt_c is not None and (latest_act is None or dt_c > latest_act):
            latest_act = dt_c
    responded_by_act = bool(latest_act is not None and latest_act > (notice_dt + timedelta(seconds=10)))
    if is_compliant is True or responded_by_act:
        return 'reactivated', '✅ Reactivada tras aviso', hrs_since
    time_txt = f"{hrs_since}h" if hrs_since < 48 else f"{hrs_since // 24}d"
    return 'pending', f'⏳ Avisada hace {time_txt} (sin resp.)', hrs_since


def get_all_member_activities(idols_by_tg=None):
    _trigger_background_group_sync()

    cfg = get_mod_config()
    warn_days = int(cfg.get('inactive_warn_days', 4))
    crit_days = int(cfg.get('inactive_critical_days', 8))
    ia_cfg = get_inactivity_auto_config()
    newcomer_grace_days = max(1, int(ia_cfg.get('newcomer_grace_days', 5) or 5))
    now = timezone.now()
    week_key = _current_week_key()
    month_key = _current_act_month_key()

    profiles_map = {p.telegram_user_id: p for p in UserProfile.objects.all()}
    roles_map = {r.telegram_id: r for r in UserRole.objects.all()}

    earliest_idol_dt_map = {}
    for _uid_i, _cdt in IdolProfile.objects.values_list('telegram_user_id', 'created_at'):
        if _cdt is not None:
            _prev_i = earliest_idol_dt_map.get(int(_uid_i))
            if _prev_i is None or _cdt < _prev_i:
                earliest_idol_dt_map[int(_uid_i)] = _cdt

    activity_map = {}
    for row in KingdomSetting.objects.filter(key__startswith='activity:'):
        try:
            rec = json.loads(row.value)
            uid = int(rec.get('tg_id'))
            activity_map[uid] = rec
        except Exception:
            continue

    # Asegurar que cualquier dueño de Idol tenga UserRole y que no haya bots
    idol_owner_ids = set(idols_by_tg.keys()) if idols_by_tg else set(IdolProfile.objects.values_list('telegram_user_id', flat=True))
    for i_uid in idol_owner_ids:
        if i_uid not in roles_map:
            ur_i = ensure_group_member_registered(i_uid)
            if ur_i:
                roles_map[i_uid] = ur_i

    registered_ids = set(roles_map.keys()) | {7474444797} | idol_owner_ids

    # Limpiar únicamente registros huérfanos que NO pertenecen al grupo oficial (ya verificados arriba) o que sean bots
    orphan_act_ids = set(activity_map.keys()) - registered_ids
    if orphan_act_ids:
        KingdomSetting.objects.filter(key__in=[f"activity:{uid}" for uid in orphan_act_ids]).delete()
        UserProfile.objects.filter(telegram_user_id__in=orphan_act_ids).delete()
        for uid in orphan_act_ids:
            activity_map.pop(uid, None)
            profiles_map.pop(uid, None)

    all_ids = [
        uid for uid in registered_ids
        if not is_bot_account(
            uid,
            username=(activity_map.get(uid, {}).get('username') or (profiles_map.get(uid).username if profiles_map.get(uid) else '')),
            first_name=activity_map.get(uid, {}).get('first_name', ''),
        )
    ]

    rp_map = get_all_rp_stats_map()
    notices_map = get_idol_activity_notices()

    members = []
    for uid in all_ids:
        raw_rec = activity_map.get(uid)
        rec = raw_rec if isinstance(raw_rec, dict) else {}
        prof = profiles_map.get(uid)
        role = roles_map.get(uid)

        last_dt = _parse_iso(rec.get('last_seen'))
        if not last_dt and role and role.created_at:
            last_dt = role.created_at
        last_msg_dt = _parse_iso(rec.get('last_msg_at'))
        if not last_msg_dt and int(rec.get('msg_total', 0) or 0) > 0:
            last_msg_dt = _parse_iso(rec.get('last_seen'))
        last_react_dt = _parse_iso(rec.get('last_reaction_at'))

        rp_row = rp_map.get(uid) or {}
        last_rp_dt = _parse_iso(rp_row.get('last_rp_at'))

        effective_last_dt = None
        for _dc in (last_dt, last_msg_dt, last_react_dt, last_rp_dt):
            if _dc is not None and (effective_last_dt is None or _dc > effective_last_dt):
                effective_last_dt = _dc

        days_inactive = max(0, (now - effective_last_dt).days) if effective_last_dt else 999
        days_no_msg = max(0, (now - last_msg_dt).days) if last_msg_dt else 999

        # Protección automática de recién ingresos (#7)
        join_candidates = []
        fs_dt = _parse_iso(rec.get('first_seen'))
        if fs_dt is not None:
            join_candidates.append(fs_dt)
        if role and role.created_at:
            join_candidates.append(role.created_at)
        if uid in earliest_idol_dt_map:
            join_candidates.append(earliest_idol_dt_map[uid])
        if last_msg_dt is not None:
            join_candidates.append(last_msg_dt)
        joined_dt = min(join_candidates) if join_candidates else effective_last_dt
        days_since_join = max(0, int((now - joined_dt).total_seconds() // 86400)) if joined_dt else 999
        is_newcomer = bool(joined_dt is not None and days_since_join < newcomer_grace_days and str(uid) != '7474444797')

        is_hiatus = bool(prof and prof.is_shield_active)
        hiatus_days = prof.days_of_shield_remaining if is_hiatus else 0
        hiatus_reason = rec.get('hiatus_reason', '') if is_hiatus else ''

        if is_hiatus:
            status = 'hiatus'
            status_label = f'Hiatus ({hiatus_days}d)'
        elif days_inactive <= warn_days:
            status = 'active'
            status_label = '🌱 Nuevo ingreso' if is_newcomer else 'Activo'
        elif is_newcomer:
            status = 'active'
            status_label = f'🌱 Nuevo ({days_since_join}d)'
        elif days_inactive < crit_days:
            status = 'warning'
            status_label = f'{days_inactive}d inactivo'
        else:
            status = 'inactive'
            status_label = f'{days_inactive}d inactivo' if days_inactive < 999 else 'Sin actividad'

        msg_week = int(rec.get('msg_week', 0)) if rec.get('week_key') == week_key else 0
        msg_month = _effective_msg_month(rec, week_key=week_key)
        react_week = int(rec.get('react_week', 0) or 0) if rec.get('week_key') == week_key else 0
        react_month = int(rec.get('react_month', 0) or 0) if rec.get('month_key') == month_key else 0
        react_total = int(rec.get('react_total', 0) or 0)
        rp_idol_month = int(rp_row.get('idol_month_sessions', 0) or 0)
        rp_client_month = int(rp_row.get('client_month_sessions', 0) or 0)
        has_other_activity = bool(react_month > 0 or rp_idol_month > 0 or rp_client_month > 0)
        has_activity_month = bool(msg_month > 0 or has_other_activity)
        truly_silent_month = bool(not has_activity_month)

        raw_u = (rec.get('username') or (prof.username if prof and prof.username else '') or '').strip()
        first_n = (rec.get('first_name') or '').strip()
        if raw_u.startswith('@'):
            username = raw_u
            tg_handle = raw_u.lstrip('@')
        elif raw_u and not raw_u.startswith(('Miembro_', 'Noble_', 'Usuario_')) and ' ' not in raw_u:
            username = f"@{raw_u}"
            tg_handle = raw_u
        else:
            username = raw_u or f"Miembro_{uid}"
            tg_handle = ''

        display_name = first_n or (raw_u if raw_u and not raw_u.startswith('@') else username)
        member_idols = (idols_by_tg or {}).get(uid, [])
        s_role = getattr(role, 'staff_role', 'none') if role else 'none'
        g_role = getattr(role, 'role', 'cliente') if role else 'cliente'
        if str(uid) == '7474444797' or s_role == 'admin' or g_role == 'admin':
            role_group = 'staff'
            role_label = 'Admin'
        elif s_role == 'moderador' or g_role == 'moderador':
            role_group = 'staff'
            role_label = 'Mod'
        elif member_idols or g_role == 'idol':
            role_group = 'idol'
            role_label = 'Idol'
        else:
            role_group = 'cliente'
            role_label = 'Cliente'

        idol_names_list = []
        for _mi in (member_idols or []):
            if isinstance(_mi, dict):
                _sn = str(_mi.get('stage_name') or _mi.get('name') or '').strip()
            else:
                _sn = str(_mi or '').strip()
            if _sn:
                idol_names_list.append(_sn)
        idol_names_str = ', '.join(idol_names_list)

        msg_total_val = int(rec.get('msg_total', 0) or 0)
        if not last_msg_dt and msg_total_val == 0:
            last_msg_label = 'Nunca habló'
            last_msg_date_str = 'Sin mensajes'
        else:
            if days_no_msg == 0:
                last_msg_label = 'Hoy'
            elif days_no_msg == 1:
                last_msg_label = 'Ayer'
            else:
                last_msg_label = f'Hace {days_no_msg}d'
            last_msg_date_str = timezone.localtime(last_msg_dt).strftime('%d/%m %H:%M') if last_msg_dt else 'Sin mensajes'

        last_notice = notices_map.get(str(uid)) if isinstance(notices_map, dict) else None
        notice_status, notice_status_label, notice_hrs_since = _compute_notice_response_state(
            last_notice,
            last_msg_dt=last_msg_dt,
            last_react_dt=last_react_dt,
            last_rp_dt=last_rp_dt,
        )

        members.append({
            'tg_id': uid,
            'username': username,
            'tg_handle': tg_handle,
            'first_name': first_n,
            'display_name': display_name,
            'has_real_name': bool(first_n),
            'role_group': role_group,
            'role_label': role_label,
            'idol_names': idol_names_str,
            'msg_total': msg_total_val,
            'msg_month': msg_month,
            'msg_week': msg_week,
            'react_total': react_total,
            'react_month': react_month,
            'react_week': react_week,
            'rp_idol_month': rp_idol_month,
            'client_month_sessions': rp_client_month,
            'silent_month': bool(msg_month == 0),
            'has_other_activity': has_other_activity,
            'has_activity_month': has_activity_month,
            'truly_silent_month': truly_silent_month,
            'is_newcomer': is_newcomer,
            'days_since_join': days_since_join,
            'last_notice': last_notice if isinstance(last_notice, dict) else None,
            'notice_status': notice_status,
            'notice_status_label': notice_status_label,
            'notice_hrs_since': notice_hrs_since,
            'days_inactive': days_inactive,
            'days_no_msg': days_no_msg,
            'last_seen': effective_last_dt,
            'last_msg_at': last_msg_dt,
            'last_reaction_at': last_react_dt,
            'last_msg_label': last_msg_label,
            'last_msg_date_str': last_msg_date_str,
            'status': status,
            'status_label': status_label,
            'is_hiatus': is_hiatus,
            'hiatus_days': hiatus_days,
            'hiatus_reason': hiatus_reason,
            'is_banned': bool(role and role.is_banned),
            'staff_role': s_role,
            'idols': member_idols,
        })

    order_weight = {'inactive': 0, 'warning': 1, 'hiatus': 2, 'active': 3}
    members.sort(key=lambda m: (order_weight.get(m['status'], 4), -m['days_inactive'], -m['msg_week']))
    return members


def get_cached_group_member_count(force=False):
    """Devuelve el número total de cuentas en el grupo oficial (cacheado 5 min) para comparar contra el censo."""
    from django.core.cache import cache as _gcache
    from django.conf import settings as _settings
    from core.telegram_notify import tg_api_call

    ckey = 'celestia_tg_group_member_count_v1'
    if not force:
        cached = _gcache.get(ckey)
        if cached is not None:
            return cached
    group_id = getattr(_settings, 'TELEGRAM_GROUP_ID', None)
    if not group_id or str(group_id).strip() in ('', 'None', '0'):
        return 0
    try:
        res = tg_api_call('getChatMemberCount', {'chat_id': group_id}, timeout=4)
        if res.get('ok') and isinstance(res.get('result'), int):
            val = int(res['result'])
            _gcache.set(ckey, val, timeout=300)
            return val
    except Exception:
        pass
    return 0


def get_group_analytics():
    stats = _get_json('celestia_stats_v1', {'days': {}, 'hours': {}, 'joins': {}, 'leaves': {}, 'reactions': {}})
    now = timezone.localtime(timezone.now())
    days_series = []
    max_day = 1
    joins_7d = 0
    leaves_7d = 0
    total_7d = 0
    reactions_7d = 0
    react_dict = stats.get('reactions', {}) or {}
    for i in range(6, -1, -1):
        d = now - timedelta(days=i)
        dk = d.strftime('%Y-%m-%d')
        cnt = int(stats.get('days', {}).get(dk, 0))
        joins_7d += int(stats.get('joins', {}).get(dk, 0))
        leaves_7d += int(stats.get('leaves', {}).get(dk, 0))
        reactions_7d += int(react_dict.get(dk, 0) or 0)
        total_7d += cnt
        if cnt > max_day:
            max_day = cnt
        days_series.append({
            'label': d.strftime('%d/%m'),
            'count': cnt,
        })
    for item in days_series:
        item['pct'] = max(6, int((item['count'] / max_day) * 100)) if item['count'] > 0 else 4

    days_dict = stats.get('days', {}) or {}
    joins_dict = stats.get('joins', {}) or {}
    leaves_dict = stats.get('leaves', {}) or {}
    today_str = now.strftime('%Y-%m-%d')
    month_prefix = now.strftime('%Y-%m-')
    today_count = int(days_dict.get(today_str, 0) or 0)
    total_30d = sum(int(v or 0) for v in days_dict.values())
    total_month = sum(int(v or 0) for k, v in days_dict.items() if str(k).startswith(month_prefix))
    reactions_month = sum(int(v or 0) for k, v in react_dict.items() if str(k).startswith(month_prefix))
    joins_30d = sum(int(v or 0) for v in joins_dict.values())
    leaves_30d = sum(int(v or 0) for v in leaves_dict.values())
    hours = stats.get('hours', {})
    peak_hour = max(hours.items(), key=lambda x: x[1])[0] + ':00' if hours else 'Sin datos'
    return {
        'days_series': days_series,
        'today_count': today_count,
        'total_7d': total_7d,
        'total_month': total_month,
        'total_30d': total_30d,
        'reactions_7d': reactions_7d,
        'reactions_month': reactions_month,
        'joins_7d': joins_7d,
        'leaves_7d': leaves_7d,
        'joins_30d': joins_30d,
        'leaves_30d': leaves_30d,
        'peak_hour': peak_hour,
        'month_label': _format_month_label_es(now.strftime('%Y-%m')),
    }


# ==============================================================================
# 4. BUZÓN DE TICKETS (REPORTES, QUEJAS Y SUGERENCIAS)
# ==============================================================================

def create_ticket(tg_id, username, category, message, is_anonymous=False):
    tid = uuid.uuid4().hex[:8]
    data = {
        'id': tid,
        'tg_id': int(tg_id),
        'username': username or f"Miembro_{tg_id}",
        'category': category if category in ['reporte', 'sugerencia', 'duda', 'hiatus'] else 'duda',
        'message': message.strip()[:600],
        'is_anonymous': bool(is_anonymous),
        'status': 'open',
        'replies': [],
        'created_at': _now_iso(),
    }
    _set_json(f"ticket:{tid}", data)
    return data


def get_ticket(tid):
    raw = KingdomSetting.get_val(f"ticket:{tid}", '')
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def list_tickets(only_tg_id=None):
    items = []
    for row in KingdomSetting.objects.filter(key__startswith='ticket:'):
        try:
            t = json.loads(row.value)
            if only_tg_id is not None and int(t.get('tg_id', 0)) != int(only_tg_id):
                continue
            items.append(t)
        except Exception:
            continue
    status_order = {'open': 0, 'in_progress': 1, 'resolved': 2}
    items.sort(key=lambda x: (status_order.get(x.get('status', 'open'), 3), x.get('created_at', '')), reverse=False)
    # Within same status, newest first
    open_list = sorted([x for x in items if x.get('status') != 'resolved'], key=lambda x: x.get('created_at', ''), reverse=True)
    closed_list = sorted([x for x in items if x.get('status') == 'resolved'], key=lambda x: x.get('created_at', ''), reverse=True)
    return open_list + closed_list


def reply_ticket(tid, staff_name, reply_text, new_status='in_progress'):
    t = get_ticket(tid)
    if not t:
        return None
    t.setdefault('replies', []).append({
        'by': staff_name,
        'text': reply_text.strip()[:500],
        'at': _now_iso(),
    })
    if new_status in ['open', 'in_progress', 'resolved']:
        t['status'] = new_status
    _set_json(f"ticket:{tid}", t)
    return t


def update_ticket_status(tid, new_status):
    t = get_ticket(tid)
    if not t or new_status not in ['open', 'in_progress', 'resolved']:
        return None
    t['status'] = new_status
    _set_json(f"ticket:{tid}", t)
    return t


# ==============================================================================
# 5. EXPEDIENTE DE MIEMBROS (ADVERTENCIAS, NOTAS Y SANCIONES)
# ==============================================================================

def get_member_dossier(tg_id):
    return _get_json(f"dossier:{int(tg_id)}", {
        'tg_id': int(tg_id),
        'warnings': [],
        'notes': [],
        'sanctions': [],
    })


def add_warning(tg_id, reason, staff_label):
    d = get_member_dossier(tg_id)
    d['warnings'].append({
        'id': uuid.uuid4().hex[:6],
        'reason': (reason or 'Incumplimiento de normas')[:200],
        'by': staff_label,
        'at': _now_iso(),
    })
    _set_json(f"dossier:{int(tg_id)}", d)
    return d


def clear_warnings(tg_id):
    d = get_member_dossier(tg_id)
    d['warnings'] = []
    _set_json(f"dossier:{int(tg_id)}", d)
    return d


def add_staff_note(tg_id, text, staff_label):
    d = get_member_dossier(tg_id)
    d['notes'].insert(0, {
        'text': text.strip()[:250],
        'by': staff_label,
        'at': _now_iso(),
    })
    d['notes'] = d['notes'][:25]
    _set_json(f"dossier:{int(tg_id)}", d)
    return d


def record_sanction(tg_id, action, reason, staff_label):
    d = get_member_dossier(tg_id)
    d['sanctions'].insert(0, {
        'action': action,
        'reason': (reason or '')[:200],
        'by': staff_label,
        'at': _now_iso(),
    })
    d['sanctions'] = d['sanctions'][:30]
    _set_json(f"dossier:{int(tg_id)}", d)
    return d


# ==============================================================================
# 6. SOLICITUDES DE INGRESO (JOIN REQUESTS)
# ==============================================================================

def save_join_request(tg_id, chat_id, username='', first_name='', bio='', invite_link=''):
    data = {
        'tg_id': int(tg_id),
        'chat_id': int(chat_id),
        'username': username or '',
        'first_name': first_name or f"Usuario_{tg_id}",
        'bio': (bio or '')[:200],
        'invite_link': invite_link or '',
        'status': 'pending',
        'created_at': _now_iso(),
    }
    _set_json(f"joinreq:{int(tg_id)}", data)
    return data


def list_join_requests(only_pending=True):
    items = []
    for row in KingdomSetting.objects.filter(key__startswith='joinreq:'):
        try:
            jr = json.loads(row.value)
            if only_pending and jr.get('status') != 'pending':
                continue
            items.append(jr)
        except Exception:
            continue
    items.sort(key=lambda x: x.get('created_at', ''), reverse=True)
    for it in items:
        it['account_age'] = estimate_telegram_account_age(it.get('tg_id'))
    return items


def resolve_join_request(tg_id, new_status):
    key = f"joinreq:{int(tg_id)}"
    raw = KingdomSetting.get_val(key, '')
    if not raw:
        return None
    try:
        jr = json.loads(raw)
        jr['status'] = new_status
        jr['resolved_at'] = _now_iso()
        _set_json(key, jr)
        return jr
    except Exception:
        return None


# ==============================================================================
# 7. RASTREO DE ENLACES DE INVITACIÓN Y ANUNCIOS
# ==============================================================================

def save_invite_record(label, invite_url, creates_join_request=True):
    iid = uuid.uuid4().hex[:8]
    data = {
        'id': iid,
        'label': label.strip()[:50],
        'url': invite_url,
        'creates_join_request': bool(creates_join_request),
        'joins': 0,
        'created_at': _now_iso(),
    }
    _set_json(f"invite:{iid}", data)
    return data


def list_invites():
    items = []
    for row in KingdomSetting.objects.filter(key__startswith='invite:'):
        try:
            items.append(json.loads(row.value))
        except Exception:
            continue
    items.sort(key=lambda x: x.get('created_at', ''), reverse=True)
    return items


def increment_invite_join(invite_url):
    if not invite_url:
        return
    for row in KingdomSetting.objects.filter(key__startswith='invite:'):
        try:
            inv = json.loads(row.value)
            if inv.get('url') == invite_url:
                inv['joins'] = int(inv.get('joins', 0)) + 1
                _set_json(row.key, inv)
                return
        except Exception:
            continue


def delete_invite_record(iid):
    KingdomSetting.objects.filter(key=f"invite:{iid}").delete()


def save_announcement_record(title, text, image_url='', sent_now=True, scheduled_for=''):
    aid = uuid.uuid4().hex[:8]
    data = {
        'id': aid,
        'title': title.strip()[:80],
        'text': text.strip()[:1200],
        'image_url': image_url.strip()[:300],
        'status': 'sent' if sent_now else 'scheduled',
        'scheduled_for': scheduled_for,
        'created_at': _now_iso(),
    }
    _set_json(f"ann:{aid}", data)
    return data


def list_announcements():
    items = []
    for row in KingdomSetting.objects.filter(key__startswith='ann:'):
        try:
            items.append(json.loads(row.value))
        except Exception:
            continue
    items.sort(key=lambda x: x.get('created_at', ''), reverse=True)
    return items[:20]


def delete_announcement_record(aid):
    KingdomSetting.objects.filter(key=f"ann:{aid}").delete()

# ---------------------------------------------------------------------------
# 10. ENTREVISTAS DE INGRESO (IDOL O CLIENTE — WEB + CHAT GUIADO + SEMÁFORO)
# ---------------------------------------------------------------------------

DEFAULT_INTERVIEW_CONFIG = {
    'enabled': True,
    'welcome_text': 'Responde esta entrevista para solicitar tu ingreso oficial a Celestia. El Staff revisará tu ficha y te avisará por el bot.',
    'requirements': [
        'Debes contar con una foto de perfil pública y un nombre legible en Telegram.',
        'Si ingresas como Idol, revisa antes la lista de idols ocupadas y escribe una disponible con su grupo.',
        'Las Idols deben hacer mínimo 2 posts en la semana o 2 roles completados en el mes (salvo Hiatus) para conservar su cupo.',
    ],
    'reject_cooldown_hours': 12,
    'join_remind_hours': 24,
}

INTERVIEW_REJECT_REASONS = {
    'foto': 'Falta foto de perfil pública y/o nombre legible en Telegram.',
    'idol': 'La Idol solicitada ya está ocupada o reservada en Celestia.',
    'corta': 'Respuestas demasiado cortas o incompletas; cuéntanos un poco más.',
    'req': 'No cumple los requisitos de ingreso de Celestia.',
    'edad': 'No cumple el requisito mínimo de edad (+18).',
}

INTERVIEW_CHANGE_REASONS = {
    'idol': 'La Idol que pediste ya fue solicitada u ocupada. Por favor elige otra disponible.',
    'foto': 'Activa tu foto de perfil pública y nombre legible en Telegram y vuelve a confirmar.',
    'user': 'Configura un @usuario público en Telegram para poder identificarte en el grupo.',
    'pres': 'Amplía un poco más tu presentación / motivo de ingreso.',
    'comp': 'Adjunta el comprobante o referencia de quién te invitó.',
}


def get_interview_config():
    cfg = _get_json('celestia_interview_cfg_v1', None)
    if not isinstance(cfg, dict):
        return dict(DEFAULT_INTERVIEW_CONFIG)
    merged = dict(DEFAULT_INTERVIEW_CONFIG)
    merged.update(cfg)
    return merged


def save_interview_config(cfg):
    clean = dict(DEFAULT_INTERVIEW_CONFIG)
    clean.update(cfg)
    try:
        clean['reject_cooldown_hours'] = max(0, min(168, int(clean.get('reject_cooldown_hours', 12))))
    except (TypeError, ValueError):
        clean['reject_cooldown_hours'] = 12
    try:
        clean['join_remind_hours'] = max(4, min(168, int(clean.get('join_remind_hours', 24))))
    except (TypeError, ValueError):
        clean['join_remind_hours'] = 24
    _set_json('celestia_interview_cfg_v1', clean)
    return clean


def get_interview_cooldown_info(iv):
    """Comprueba si una entrevista rechazada está en periodo de espera anti-spam."""
    if not isinstance(iv, dict) or iv.get('status') != 'rejected':
        return {'blocked': False, 'remaining_str': '', 'until_iso': ''}
    until_iso = (iv.get('cooldown_until') or '').strip()
    if not until_iso:
        return {'blocked': False, 'remaining_str': '', 'until_iso': ''}
    dt = _parse_iso(until_iso)
    if not dt:
        return {'blocked': False, 'remaining_str': '', 'until_iso': ''}
    now = timezone.now()
    rem_secs = int((dt - now).total_seconds())
    if rem_secs <= 0:
        return {'blocked': False, 'remaining_str': '', 'until_iso': ''}
    hrs = rem_secs // 3600
    mins = (rem_secs % 3600) // 60
    if hrs > 0:
        lbl = f"{hrs}h {mins:02d}m"
    else:
        lbl = f"{max(1, mins)} min"
    return {'blocked': True, 'remaining_str': lbl, 'until_iso': until_iso}


def clear_interview_cooldown(tg_id):
    iv = get_interview(tg_id)
    if not iv:
        return False
    iv['cooldown_until'] = ''
    _set_json(f"interview:{int(tg_id)}", iv)
    return True


def get_pending_interview_idol_names(exclude_tg_id=None):
    """Devuelve {idol_lower: {tg_id, username, idol_name}} para entrevistas pendientes/en corrección."""
    out = {}
    ex = int(exclude_tg_id) if exclude_tg_id else None
    for row in KingdomSetting.objects.filter(key__startswith='interview:'):
        try:
            it = json.loads(row.value)
        except Exception:
            continue
        if not isinstance(it, dict):
            continue
        if it.get('status') not in ('pending', 'needs_changes'):
            continue
        if it.get('role_choice') != 'idol':
            continue
        uid = int(it.get('tg_id') or 0)
        if ex and uid == ex:
            continue
        iname = (it.get('idol_name') or '').strip()
        if iname:
            out[iname.lower()] = {
                'tg_id': uid,
                'username': it.get('username') or f"ID {uid}",
                'idol_name': iname,
            }
    return out


_INVISIBLE_NAME_CHARS_RE = re.compile(r'[\u200b-\u200f\u202a-\u202e\ufeff\u2800\u034f\u3164\u00ad\u115f\u1160\uffa0]')
_LATIN_ALNUM_RE = re.compile(r'[A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9]')


def evaluate_readable_name(raw_name, tg_full_name=''):
    """Evalúa si el nombre del usuario en Telegram es legible y no está vacío o hecho solo de símbolos/espacios invisibles."""
    cand = (tg_full_name or '').strip() or (raw_name or '').strip()
    visible = _INVISIBLE_NAME_CHARS_RE.sub('', cand).strip()
    if not visible or re.match(r'^(Usuario|Miembro|Noble)_\d+$', visible, re.IGNORECASE):
        return {
            'status': 'invalid',
            'checked_name': visible or cand,
            'reason': 'Sin nombre visible o legible en Telegram',
        }
    nfkc = unicodedata.normalize('NFKC', visible)
    alnum_nfkc = _LATIN_ALNUM_RE.findall(nfkc)
    alnum_raw = _LATIN_ALNUM_RE.findall(visible)
    if len(alnum_nfkc) < 2:
        return {
            'status': 'invalid',
            'checked_name': visible[:48],
            'reason': f'Nombre ilegible o solo símbolos («{visible[:24]}»)',
        }
    if len(alnum_raw) < 2 and len(alnum_nfkc) >= 2:
        return {
            'status': 'fancy',
            'checked_name': visible[:48],
            'reason': f'Nombre con tipografía especial («{visible[:28]}»)',
        }
    non_space_len = max(1, len(re.sub(r'\s+', '', visible)))
    if (len(alnum_raw) / non_space_len) < 0.35:
        return {
            'status': 'fancy',
            'checked_name': visible[:48],
            'reason': f'Nombre con muchos símbolos decorativos («{visible[:28]}»)',
        }
    return {
        'status': 'ok',
        'checked_name': visible[:48],
        'reason': 'Nombre legible en Telegram',
    }


def _safe_int(val, default=0):
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def run_interview_tg_profile_check(tg_id, fallback_full_name=''):
    """Verifica en tiempo real foto de perfil pública y legibilidad de nombre en Telegram."""
    tg_info = {}
    try:
        from core.telegram_notify import inspect_telegram_user_profile
        tg_info = inspect_telegram_user_profile(tg_id, fetch_photo_b64=True, timeout=2.5) or {}
    except Exception:
        tg_info = {}
    tg_fname = (tg_info.get('tg_full_name') or '').strip()
    name_eval = evaluate_readable_name(fallback_full_name, tg_full_name=tg_fname)
    raw_ph_b64 = (tg_info.get('tg_photo_data') or '').strip()
    if not raw_ph_b64.startswith('data:image/') or len(raw_ph_b64) > 120000:
        raw_ph_b64 = ''
    return {
        'checked_at': _now_iso(),
        'has_public_photo': tg_info.get('has_public_photo'),
        'photo_count': _safe_int(tg_info.get('photo_count'), 0),
        'tg_photo_data': raw_ph_b64,
        'tg_full_name': tg_fname[:80],
        'tg_username': (tg_info.get('tg_username') or '')[:64],
        'name_status': name_eval['status'],
        'name_reason': name_eval['reason'],
        'checked_name': name_eval['checked_name'],
        'api_error': (tg_info.get('api_error') or '')[:120],
    }


def refresh_interview_tg_profile(tg_id):
    """Re-verifica bajo demanda la foto pública y el nombre legible en Telegram de una entrevista."""
    iv = get_interview(tg_id)
    if not isinstance(iv, dict):
        return None, False, 'No se encontró la entrevista solicitada.'
    uid = int(tg_id)
    fallback_n = iv.get('full_name') or iv.get('username') or ''
    chk = run_interview_tg_profile_check(uid, fallback_full_name=fallback_n)
    iv['tg_profile_check'] = chk
    if chk.get('tg_full_name') and (not iv.get('full_name') or iv['full_name'].startswith(('Usuario_', 'Miembro_'))):
        iv['full_name'] = chk['tg_full_name']
    if chk.get('tg_username') and (not iv.get('username') or iv['username'].startswith(('Usuario_', 'Miembro_'))):
        iv['username'] = chk['tg_username']
    _set_json(f"interview:{uid}", iv)
    ph_txt = (
        'con foto pública ✅' if chk.get('has_public_photo') is True
        else ('SIN foto visible 🚫' if chk.get('has_public_photo') is False else 'foto no accesible ⚠️')
    )
    nm_txt = (
        'nombre legible ✅' if chk.get('name_status') == 'ok'
        else ('nombre con símbolos ⚠️' if chk.get('name_status') == 'fancy' else 'nombre ilegible ⛔')
    )
    return iv, True, f"🔍 Perfil Telegram verificado: {ph_txt} · {nm_txt}."


def build_interview_verification_signals(iv, all_interviews=None, taken_idols_lower=None):
    """
    Calcula el semáforo de verificación automática para el Staff:
    - Antigüedad de cuenta Telegram
    - Presencia de @usuario público
    - Intentos previos, rechazos previos y expediente/sanciones
    - Conflicto de Idol (ya ocupada o pedida en otra entrevista pendiente)
    - Comprobante adjunto
    """
    uid = _safe_int(iv.get('tg_id'), 0)
    age_info = estimate_telegram_account_age(uid)
    flags = []
    red_count = 0
    amber_count = 0

    # 1. Antigüedad de cuenta
    if age_info.get('risk') == 'new_alert':
        red_count += 1
        flags.append({'tone': 'red', 'text': f"🚨 {age_info.get('badge_text', 'Cuenta muy nueva')}"})
    elif age_info.get('risk') == 'recent':
        amber_count += 1
        flags.append({'tone': 'amber', 'text': f"⚠️ {age_info.get('badge_text', 'Cuenta reciente')}"})
    else:
        flags.append({'tone': 'green', 'text': f"📅 {age_info.get('badge_text', 'Cuenta consolidada')}"})

    # 2. @usuario público
    uname = (iv.get('username') or '').strip()
    has_public_handle = uname.startswith('@') and len(uname) > 2
    if not has_public_handle:
        amber_count += 1
        flags.append({'tone': 'amber', 'text': '⚠️ Sin @usuario público en Telegram'})
    else:
        flags.append({'tone': 'green', 'text': f'🏷️ Handle público ({uname})'})

    # 3. Intentos / rechazos previos / expediente
    attempts = _safe_int(iv.get('attempts_count'), 1)
    rejections = _safe_int(iv.get('rejections_count'), 0)
    if rejections > 0:
        amber_count += 1
        flags.append({'tone': 'amber', 'text': f'🔁 {rejections} rechazo(s) previo(s) ({attempts} intentos)'})
    elif attempts > 1:
        flags.append({'tone': 'sky', 'text': f'🔄 Reenvío / corrección (intento #{attempts})'})

    try:
        dos = get_member_dossier(uid)
        w_cnt = len(dos.get('warnings') or [])
        s_cnt = len(dos.get('sanctions') or [])
        if w_cnt > 0 or s_cnt > 0:
            red_count += 1
            flags.append({'tone': 'red', 'text': f'🚨 Expediente previo: {w_cnt} avisos · {s_cnt} sanciones'})
    except Exception:
        pass

    # 4. Conflicto de Idol (solo para solicitudes Idol)
    if iv.get('role_choice') == 'idol' and (iv.get('idol_name') or '').strip():
        in_low = iv['idol_name'].strip().lower()
        if taken_idols_lower is None:
            taken_idols_lower = {
                (n or '').strip().lower()
                for n in IdolProfile.objects.exclude(telegram_user_id=uid).values_list('stage_name', flat=True)
            }
        if in_low in taken_idols_lower and iv.get('status') in ('pending', 'needs_changes'):
            red_count += 1
            flags.append({'tone': 'red', 'text': f"⛔ «{iv['idol_name']}» ya está ocupada actualmente"})
        else:
            # Revisar si otra entrevista pendiente pide la misma Idol
            pending_conflict = None
            if all_interviews is not None:
                for other in all_interviews:
                    if not isinstance(other, dict):
                        continue
                    if int(other.get('tg_id') or 0) == uid:
                        continue
                    if other.get('status') in ('pending', 'needs_changes') and other.get('role_choice') == 'idol':
                        if (other.get('idol_name') or '').strip().lower() == in_low:
                            pending_conflict = other
                            break
            else:
                pend_map = get_pending_interview_idol_names(exclude_tg_id=uid)
                pending_conflict = pend_map.get(in_low)
            if pending_conflict and iv.get('status') in ('pending', 'needs_changes'):
                amber_count += 1
                other_u = pending_conflict.get('username') or f"ID {pending_conflict.get('tg_id')}"
                flags.append({'tone': 'amber', 'text': f"⚠️ Otra entrevista pendiente ({other_u}) también pidió a {iv['idol_name']}"})

    # 5. Verificación automática de Foto de Perfil Pública y Nombre Legible en Telegram
    tg_chk = iv.get('tg_profile_check') if isinstance(iv.get('tg_profile_check'), dict) else {}
    has_pub_photo = tg_chk.get('has_public_photo', None)
    tg_photo_data = (tg_chk.get('tg_photo_data') or '').strip()
    if has_pub_photo is True:
        flags.append({'tone': 'green', 'text': '📸 Foto de perfil pública en Telegram'})
    elif has_pub_photo is False:
        red_count += 1
        flags.append({'tone': 'red', 'text': '🚫 Sin foto de perfil visible en Telegram (vacía u oculta)'})
    else:
        amber_count += 1
        flags.append({'tone': 'amber', 'text': '⚠️ Foto de perfil TG sin verificar (pulsa Verificar TG)'})

    tg_live_name = (tg_chk.get('tg_full_name') or '').strip()
    name_eval = evaluate_readable_name(iv.get('full_name') or '', tg_full_name=tg_live_name)
    if name_eval['status'] == 'invalid':
        red_count += 1
        flags.append({'tone': 'red', 'text': f"⛔ {name_eval['reason']}"})
    elif name_eval['status'] == 'fancy':
        amber_count += 1
        flags.append({'tone': 'amber', 'text': f"⚠️ {name_eval['reason']}"})
    else:
        flags.append({'tone': 'green', 'text': f"✅ Nombre legible: «{name_eval['checked_name'][:28]}»"})

    # 6. Comprobante
    if iv.get('proof_image_data') or (iv.get('proof_note') or '').strip():
        flags.append({'tone': 'green', 'text': '📎 Comprobante / referencia adjunta'})

    if red_count > 0:
        level, badge = 'red', '🔴 ALERTA (Revisar)'
    elif amber_count > 0:
        level, badge = 'amber', '🟡 ÁMBAR (Atención)'
    else:
        level, badge = 'green', '🟢 VERDE (Verificado)'

    return {
        'level': level,
        'badge': badge,
        'flags': flags,
        'account_age': age_info,
        'has_public_handle': has_public_handle,
        'has_public_photo': has_pub_photo,
        'tg_photo_data': tg_photo_data,
        'name_status': name_eval['status'],
        'checked_name': name_eval['checked_name'],
        'tg_full_name': tg_live_name,
        'tg_checked_at': tg_chk.get('checked_at', ''),
    }



_INTERVIEW_LANG_NAMES = {
    'es': 'Español',
    'en': 'Inglés',
    'pt': 'Portugués',
    'fr': 'Francés',
    'de': 'Alemán',
    'it': 'Italiano',
    'ko': 'Coreano',
    'ja': 'Japonés',
    'zh': 'Chino',
    'ru': 'Ruso',
    'ar': 'Árabe',
    'tr': 'Turco',
    'id': 'Indonesio',
    'uk': 'Ucraniano',
    'pl': 'Polaco',
    'nl': 'Neerlandés',
    'hi': 'Hindi',
    'vi': 'Vietnamita',
    'th': 'Tailandés',
}


def format_interview_language(raw_code):
    code = (raw_code or '').strip().replace('_', '-')[:24]
    if not code:
        return ''
    base = code.split('-')[0].lower()
    name = _INTERVIEW_LANG_NAMES.get(base)
    if name:
        return f"{name} ({code.lower()})"
    return code


def build_interview_staff_alert_payload(iv, already_member=False, is_resubmission=False):
    """Genera (mensaje_html, inline_keyboard) estandarizado para alertar al Staff (Web o Chat Bot)."""
    import html as py_html
    uid = int(iv['tg_id'])
    full_name = iv.get('full_name') or iv.get('username') or f"Usuario_{uid}"
    tg_username = iv.get('username') or f"ID {uid}"
    age = iv.get('age') or '-'
    role_choice = iv.get('role_choice', 'cliente')
    idol_name = iv.get('idol_name') or ''
    idol_group = iv.get('idol_group') or 'Solista'
    experience = iv.get('experience') or 'No especificada'
    source_where = iv.get('source_where') or 'No especificado'
    presentation = iv.get('presentation') or ''
    proof_note = iv.get('proof_note') or ''
    proof_image_data = iv.get('proof_image_data') or ''
    source_ch = "💬 Chat Bot" if iv.get('source_channel') == 'bot_chat' else "🌐 Formulario Web"

    signals = build_interview_verification_signals(iv)
    prio_flags = sorted(
        signals['flags'],
        key=lambda fl: {'red': 0, 'amber': 1, 'sky': 2, 'green': 3}.get(fl.get('tone'), 4),
    )
    sig_lines = "\n".join(f"  • {py_html.escape(f['text'])}" for f in prio_flags[:8])

    role_line = (
        f"✨ <b>Idol solicitada:</b> {py_html.escape(idol_name)} ({py_html.escape(idol_group)})"
        if role_choice == 'idol'
        else "🥂 <b>Rol elegido:</b> Cliente"
    )
    proof_line = f"\n📎 <b>Comprobante:</b> {py_html.escape(proof_note)}" if proof_note else ""
    if proof_image_data:
        proof_line += " (Captura adjunta visible en Panel Staff)"

    lang_lbl = (iv.get('language_label') or format_interview_language(iv.get('language_code'))).strip()
    tz_lbl = (iv.get('timezone_name') or '').strip()
    locale_parts = []
    if lang_lbl:
        locale_parts.append(f"🌐 <b>Idioma:</b> {py_html.escape(lang_lbl)}")
    if tz_lbl:
        locale_parts.append(f"🕒 <b>Zona horaria:</b> {py_html.escape(tz_lbl)}")
    locale_line = (" · ".join(locale_parts) + "\n") if locale_parts else ""

    if already_member:
        iv_header = "🔄 <b>Registro desde 0 (Miembro en grupo) — Celestia</b>"
    elif is_resubmission:
        iv_header = f"🔄 <b>Corrección / Reenvío de Entrevista ({source_ch}) — Celestia</b>"
    else:
        iv_header = f"📝 <b>Nueva Entrevista de Ingreso ({source_ch}) — Celestia</b>"

    staff_msg = (
        f"{iv_header}\n"
        f"────────────\n\n"
        f"🚦 <b>Semáforo:</b> <b>{signals['badge']}</b>\n"
        f"{sig_lines}\n\n"
        f"👤 <b>Usuario:</b> {py_html.escape(full_name)} ({py_html.escape(tg_username)})\n"
        f"🆔 <b>ID:</b> <code>{uid}</code> · 🎂 <b>Edad:</b> {py_html.escape(str(age))}\n"
        f"{locale_line}"
        f"{role_line}\n\n"
        f"🎭 <b>Experiencia:</b> {py_html.escape(experience)}\n"
        f"📍 <b>Origen:</b> {py_html.escape(source_where)}"
        f"{proof_line}\n\n"
        f"💬 <b>Presentación</b>\n"
        f"<blockquote><i>{py_html.escape(presentation)}</i></blockquote>"
    )
    kb = [
        [
            {'text': '✅ Aprobar Registro' if already_member else '✅ Aprobar e Invitar', 'callback_data': f"iv_approve:{uid}"},
            {'text': '💬 Pedir cambio', 'callback_data': f"iv_chg_menu:{uid}"},
        ],
        [
            {'text': '❌ Rechazar (elegir motivo)', 'callback_data': f"iv_rej_menu:{uid}"},
        ],
    ]
    return staff_msg, kb


def decode_data_url_to_image_file(data_url, filename_prefix='idol'):
    """Convierte un data:image/...;base64,... en un archivo Django listo para ImageField (optimizado a WebP si es posible)."""
    raw_str = (data_url or '').strip()
    if not raw_str.startswith('data:image/') or ';base64,' not in raw_str:
        return None
    try:
        header, b64_part = raw_str.split(';base64,', 1)
        mime = header[5:].lower().strip()
        ext_map = {
            'image/jpeg': 'jpg',
            'image/jpg': 'jpg',
            'image/png': 'png',
            'image/webp': 'webp',
        }
        ext = ext_map.get(mime, 'jpg')
        raw_bytes = base64.b64decode(b64_part, validate=False)
        if not raw_bytes or len(raw_bytes) > 600 * 1024:
            return None
        from django.core.files.base import ContentFile
        safe_prefix = re.sub(r'[^a-zA-Z0-9_-]+', '_', str(filename_prefix or 'idol'))[:32] or 'idol'
        cf = ContentFile(raw_bytes, name=f'{safe_prefix}_{uuid.uuid4().hex[:8]}.{ext}')
        try:
            from idols.views import optimize_uploaded_image
            return optimize_uploaded_image(cf, max_dimension=800, quality=80)
        except Exception:
            cf.seek(0)
            return cf
    except Exception:
        return None


def submit_interview(
    tg_id,
    username='',
    full_name='',
    age='',
    role_choice='cliente',
    experience='',
    idol_name='',
    idol_group='',
    source_where='',
    presentation='',
    proof_note='',
    proof_image_data='',
    idol_photo_data='',
    source_channel='web',
    language_code='',
    timezone_name='',
):
    uid = int(tg_id)
    prev = get_interview(uid) or {}
    attempts = int(prev.get('attempts_count') or 0) + 1
    rejections = int(prev.get('rejections_count') or 0)
    was_needs_changes = (prev.get('status') == 'needs_changes')

    role_clean = 'idol' if str(role_choice).strip().lower() == 'idol' else 'cliente'
    keep_proof_img = (proof_image_data or '').strip()[:120000]
    if keep_proof_img and not keep_proof_img.startswith('data:image/'):
        keep_proof_img = ''
    if not keep_proof_img and was_needs_changes and prev.get('proof_image_data'):
        keep_proof_img = prev.get('proof_image_data')

    keep_idol_photo = (idol_photo_data or '').strip()[:160000] if role_clean == 'idol' else ''
    if keep_idol_photo and not keep_idol_photo.startswith('data:image/'):
        keep_idol_photo = ''
    if role_clean == 'idol' and not keep_idol_photo and was_needs_changes and prev.get('idol_photo_data'):
        keep_idol_photo = prev.get('idol_photo_data')

    tg_chk = run_interview_tg_profile_check(uid, fallback_full_name=full_name or username)
    eff_full_name = (full_name or '').strip()[:80]
    if (not eff_full_name or eff_full_name.startswith(('Usuario_', 'Miembro_'))) and tg_chk.get('tg_full_name'):
        eff_full_name = tg_chk['tg_full_name'][:80]
    eff_username = (username or '').strip()[:64]
    if (not eff_username or eff_username.startswith(('Usuario_', 'Miembro_'))) and tg_chk.get('tg_username'):
        eff_username = tg_chk['tg_username'][:64]
    data = {
        'tg_id': uid,
        'username': eff_username,
        'full_name': eff_full_name,
        'age': str(age or '').strip()[:16],
        'role_choice': role_clean,
        'experience': (experience or '').strip()[:240],
        'idol_name': (idol_name or '').strip()[:60] if role_clean == 'idol' else '',
        'idol_group': (idol_group or '').strip()[:60] if role_clean == 'idol' else '',
        'idol_photo_data': keep_idol_photo,
        'source_where': (source_where or '').strip()[:200],
        'presentation': (presentation or '').strip()[:800],
        'proof_note': (proof_note or '').strip()[:240],
        'proof_image_data': keep_proof_img,
        'source_channel': 'bot_chat' if source_channel == 'bot_chat' else 'web',
        'language_code': (language_code or '').strip()[:24],
        'language_label': format_interview_language(language_code),
        'timezone_name': (timezone_name or '').strip()[:80],
        'status': 'pending',
        'staff_note': '',
        'reviewer': '',
        'invite_url': '',
        'auto_created_idol': '',
        'approved_at': '',
        'joined_group_at': '',
        'join_reminded_at': '',
        'cooldown_until': '',
        'attempts_count': attempts,
        'rejections_count': rejections,
        'was_resubmission': bool(was_needs_changes or attempts > 1),
        'tg_profile_check': tg_chk,
        'created_at': _now_iso(),
        'resolved_at': '',
    }
    _set_json(f"interview:{uid}", data)
    clear_iv_chat_session(uid)
    return data


def get_interview(tg_id):
    try:
        uid = int(tg_id)
    except (TypeError, ValueError):
        return None
    return _get_json(f"interview:{uid}", None)


def list_interviews(only_pending=False):
    items = []
    for row in KingdomSetting.objects.filter(key__startswith='interview:'):
        try:
            item = json.loads(row.value)
            if not isinstance(item, dict):
                continue
            if only_pending and item.get('status') != 'pending':
                continue
            items.append(item)
        except Exception:
            continue

    pending = [x for x in items if x.get('status') == 'pending']
    needs_chg = [x for x in items if x.get('status') == 'needs_changes']
    others = [x for x in items if x.get('status') not in ('pending', 'needs_changes')]
    pending.sort(key=lambda x: x.get('created_at', ''), reverse=True)
    needs_chg.sort(key=lambda x: x.get('resolved_at') or x.get('created_at', ''), reverse=True)
    others.sort(key=lambda x: x.get('resolved_at') or x.get('created_at', ''), reverse=True)
    all_items = pending + needs_chg + others

    # Bulk taken idols + active member lookup (0 N+1)
    taken_idols_by_owner = {}
    for idl in IdolProfile.objects.all().values('telegram_user_id', 'stage_name'):
        nm = (idl.get('stage_name') or '').strip().lower()
        if nm:
            taken_idols_by_owner[nm] = int(idl['telegram_user_id'])

    now = timezone.now()
    for it in all_items:
        uid = int(it.get('tg_id') or 0)
        taken_excl = {nm for nm, owner in taken_idols_by_owner.items() if owner != uid}
        sig = build_interview_verification_signals(it, all_interviews=all_items, taken_idols_lower=taken_excl)
        it['signals'] = sig
        it['account_age'] = sig['account_age']
        it['cooldown_info'] = get_interview_cooldown_info(it)

        # Seguimiento de ingreso post-aprobación
        it['joined_group'] = bool(it.get('joined_group_at'))
        it['hours_since_approved'] = 0
        if it.get('status') == 'approved':
            app_dt = _parse_iso(it.get('approved_at') or it.get('resolved_at'))
            if app_dt:
                it['hours_since_approved'] = max(0, int((now - app_dt).total_seconds() // 3600))
    return all_items


def resolve_interview(tg_id, status, reviewer='', staff_note='', invite_url='', extra_updates=None):
    iv = get_interview(tg_id)
    if not iv:
        return None
    iv['status'] = status
    iv['reviewer'] = str(reviewer or '').strip()[:64]
    iv['staff_note'] = str(staff_note or '').strip()[:300]
    if invite_url:
        iv['invite_url'] = invite_url
    if isinstance(extra_updates, dict):
        iv.update(extra_updates)
    iv['resolved_at'] = _now_iso()
    _set_json(f"interview:{int(tg_id)}", iv)
    return iv


def request_interview_changes_and_notify(tg_id, reviewer, staff_note=''):
    """Marca una entrevista como 'needs_changes' y notifica al aspirante para corregir sin perder sus datos."""
    import html as py_html
    from core.models import AdminAuditLog
    from core.telegram_notify import send_telegram_msg_result

    iv = get_interview(tg_id)
    if not iv:
        return None, False, 'No se encontró la entrevista solicitada.'

    uid = int(tg_id)
    note_clean = (staff_note or '').strip()[:300] or 'Por favor revisa y completa los datos indicados por el Staff.'
    iv = resolve_interview(
        uid,
        'needs_changes',
        reviewer=reviewer,
        staff_note=note_clean,
        extra_updates={'cooldown_until': ''},
    )
    try:
        AdminAuditLog.objects.create(
            admin_tg_id=int(reviewer) if str(reviewer).isdigit() else 0,
            action='CELESTIA_INTERVIEW_CHANGES_REQ',
            target_tg_id=uid,
            details=f"Pidió corrección en entrevista: {note_clean[:180]}",
        )
    except Exception:
        pass

    msg = (
        f"💬 <b>El Staff de Celestia te pide un pequeño ajuste en tu entrevista</b>\n\n"
        f"📝 <b>Indicación del Staff:</b>\n<i>{py_html.escape(note_clean)}</i>\n\n"
        f"✨ No necesitas empezar desde cero: tus respuestas anteriores se conservaron. "
        f"Elige abajo si prefieres corregirla en el formulario o aquí mismo en el chat:"
    )
    kb = [
        [{'text': '💬 Corregir aquí en el chat', 'callback_data': 'iv_chat_start'}],
        [{'text': '🌐 Corregir en formulario web', 'url': _bot_url('entrevista')}],
    ]
    send_telegram_msg_result(chat_id=uid, text=msg, inline_keyboard=kb)
    return iv, True, '💬 Solicitud de corrección enviada al postulante (sus datos se conservan).'


def approve_interview_and_provision(tg_id, reviewer, group_id=None, staff_note=''):
    from core.models import UserRole, UserProfile, AdminAuditLog
    from idols.models import IdolProfile
    from core.telegram_notify import (
        approve_chat_join_request,
        create_chat_invite_link,
        send_telegram_msg,
    )

    iv = get_interview(tg_id)
    if not iv:
        return None, False, 'No se encontró la entrevista solicitada.'

    uid = int(tg_id)
    role_choice = iv.get('role_choice', 'cliente')
    username = iv.get('username') or iv.get('full_name') or f'Miembro_{uid}'
    username_clean = username

    UserRole.objects.update_or_create(
        telegram_id=uid,
        defaults={'role': 'idol' if role_choice == 'idol' else 'cliente'},
    )
    UserProfile.objects.get_or_create(
        telegram_user_id=uid,
        defaults={'username': username_clean},
    )

    idol_registered_note = ''
    auto_created_idol = ''
    if role_choice == 'idol' and iv.get('idol_name'):
        stage_name = iv['idol_name'].strip()[:60]
        raw_group = (iv.get('idol_group') or '').strip()[:60]
        group_clean = '' if raw_group.lower() in ('solista', 'solo', 'ninguno', 'independiente', '') else raw_group
        display_group = group_clean or 'Solista'
        taken = IdolProfile.objects.filter(stage_name__iexact=stage_name).exclude(telegram_user_id=uid).exists()
        if not taken:
            photo_file = decode_data_url_to_image_file(iv.get('idol_photo_data', ''), filename_prefix=f'idol_{uid}')
            idol_defaults = {
                'group': group_clean,
                'bio': f'Idol aprobada por entrevista en Celestia ({display_group}).',
                'owner_username': username_clean,
            }
            if photo_file:
                idol_defaults['photo'] = photo_file
            idol_obj, created_idol = IdolProfile.objects.get_or_create(
                telegram_user_id=uid,
                stage_name=stage_name,
                defaults=idol_defaults,
            )
            if (not created_idol) and photo_file and not idol_obj.photo:
                idol_obj.photo = photo_file
                idol_obj.save(update_fields=['photo'])
            try:
                cur_cnt = IdolProfile.objects.filter(telegram_user_id=uid).count()
                clear_pending_release_for_slot(uid, cur_cnt)
            except Exception:
                pass
            auto_created_idol = stage_name
            if idol_obj.photo:
                idol_registered_note = f"\n✨ Tu idol <b>{stage_name} ({display_group})</b> ya quedó reservada a tu nombre con su foto."
            else:
                idol_registered_note = (
                    f"\n✨ Tu idol <b>{stage_name} ({display_group})</b> ya quedó reservada a tu nombre."
                    f"\n📷 <i>Puedes subir su foto gratis (sin gastar cambios) desde el Catálogo de Idols → «Foto (Gratis)».</i>"
                )
        else:
            idol_registered_note = f"\n⚠️ Nota: <b>{stage_name}</b> fue registrada por otra persona mientras tanto; elige otra disponible en la Lista de Idols al entrar."

    from core.telegram_auth import is_user_in_group, invalidate_member_cache
    invalidate_member_cache(uid)
    already_in_group = False
    try:
        already_in_group = is_user_in_group(uid)
    except Exception:
        already_in_group = False

    invite_url = iv.get('invite_url', '') or ''
    link_err_detail = ''
    if group_id and not already_in_group and not invite_url:
        try:
            approve_chat_join_request(group_id, uid)
        except Exception:
            pass
        try:
            link_res = create_chat_invite_link(
                group_id,
                f"Celestia {uid}",
                creates_join_request=False,
                member_limit=1,
            )
            if link_res.get('ok'):
                invite_url = (link_res.get('result') or {}).get('invite_link', '')
            else:
                link_err_detail = str(link_res.get('error') or 'sin permiso de crear enlaces')
        except Exception as _le:
            link_err_detail = str(_le)

    resolve_join_request(uid, 'approved')
    extra_up = {
        'approved_at': iv.get('approved_at') or _now_iso(),
        'auto_created_idol': auto_created_idol or iv.get('auto_created_idol', ''),
        'joined_group_at': _now_iso() if already_in_group else (iv.get('joined_group_at') or ''),
        'cooldown_until': '',
    }
    iv = resolve_interview(uid, 'approved', reviewer=reviewer, staff_note=staff_note, invite_url=invite_url, extra_updates=extra_up)

    try:
        AdminAuditLog.objects.create(
            admin_tg_id=int(reviewer) if str(reviewer).isdigit() else 0,
            action='CELESTIA_INTERVIEW_APPROVED',
            target_tg_id=uid,
            details=f"Entrevista aprobada ({role_choice}) {iv.get('idol_name', '')}".strip(),
        )
    except Exception:
        pass

    note_block = f"\n📝 Nota del Staff: <i>{staff_note}</i>" if staff_note else ""
    link_block = f"\n\n🔗 <b>Tu enlace personal de acceso (1 solo uso):</b>\n{invite_url}" if invite_url else ""
    if already_in_group:
        msg = (
            f"✦ <b>¡Tu registro en Celestia fue aprobado!</b> 🎉\n\n"
            f"Rol asignado: <b>{'Idol' if role_choice == 'idol' else 'Cliente'}</b>"
            f"{idol_registered_note}{note_block}\n\n"
            f"Ya tienes acceso completo al Portal y al Directorio de Idols de Celestia."
        )
    else:
        msg = (
            f"✦ <b>¡Tu entrevista en Celestia fue aprobada!</b> 🎉\n\n"
            f"Rol asignado: <b>{'Idol' if role_choice == 'idol' else 'Cliente'}</b>"
            f"{idol_registered_note}{note_block}{link_block}\n\n"
            f"¡Bienvenid@ oficialmente a Celestia!"
        )
    sent_ok = send_telegram_msg(
        uid,
        msg,
        button_text="✦ Entrar a Celestia" if invite_url else "🧭 Abrir Portal Celestia",
        button_url=invite_url if invite_url else _bot_url(),
        sync=True,
    )
    if invite_url:
        summary_msg = f"✅ Entrevista aprobada, rol activado y enlace de invitación generado ({invite_url})."
    elif already_in_group:
        summary_msg = "✅ Entrevista aprobada y rol activado (el usuario ya está dentro del grupo)."
    else:
        err_hint = f" [{link_err_detail}]" if link_err_detail else ""
        summary_msg = f"⚠️ Entrevista aprobada, pero Telegram no permitió generar el link del grupo{err_hint}. Pon a @CelestiaKpop_bot como Admin en el grupo con permiso «Invitar usuarios mediante enlace» y pulsa «🔄 Reenviar Link»."
    if not sent_ok:
        summary_msg += " · ⚠️ No se pudo entregar por mensaje privado porque esa cuenta aún no le ha escrito /start al bot (pero puede ver el link abriendo la Mini App o puedes copiárselo desde aquí)."
    return iv, True, summary_msg


def reject_interview_and_notify(tg_id, reviewer, group_id=None, staff_note=''):
    import html as py_html
    from core.models import AdminAuditLog
    from core.telegram_notify import decline_chat_join_request, send_telegram_msg

    iv = get_interview(tg_id)
    if not iv:
        return None, False, 'No se encontró la entrevista solicitada.'

    uid = int(tg_id)
    if group_id:
        try:
            decline_chat_join_request(group_id, uid)
        except Exception:
            pass

    cfg = get_interview_config()
    cd_hours = max(0, int(cfg.get('reject_cooldown_hours', 12) or 0))
    cd_until = (timezone.now() + timedelta(hours=cd_hours)).isoformat() if cd_hours > 0 else ''
    prev_rejs = _safe_int(iv.get('rejections_count'), 0)

    resolve_join_request(uid, 'declined')
    iv = resolve_interview(
        uid,
        'rejected',
        reviewer=reviewer,
        staff_note=staff_note,
        extra_updates={
            'rejections_count': prev_rejs + 1,
            'cooldown_until': cd_until,
        },
    )

    try:
        AdminAuditLog.objects.create(
            admin_tg_id=int(reviewer) if str(reviewer).isdigit() else 0,
            action='CELESTIA_INTERVIEW_REJECTED',
            target_tg_id=uid,
            details=f"Entrevista rechazada: {staff_note or 'Sin motivo especificado'}",
        )
    except Exception:
        pass

    reason_block = f"\n📝 <b>Motivo indicado por el Staff:</b> <i>{py_html.escape(staff_note)}</i>" if staff_note else ""
    cd_block = f"\n⏳ Podrás volver a postular en <b>{cd_hours} horas</b>." if cd_hours > 0 else "\nSi corriges los requisitos podrás volver a enviarla desde el bot."
    send_telegram_msg(
        uid,
        f"✦ <b>Actualización de tu entrevista en Celestia</b>\n\n"
        f"En esta ocasión tu solicitud de ingreso no fue aprobada.{reason_block}{cd_block}",
    )
    return iv, True, f"Entrevista rechazada y aspirante notificado{f' (espera {cd_hours}h)' if cd_hours > 0 else ''}."


def mark_interview_joined_group(tg_id):
    """Marca automáticamente que un miembro aprobado ya ingresó al grupo oficial."""
    iv = get_interview(tg_id)
    if not isinstance(iv, dict):
        return False
    if iv.get('status') == 'approved' and not iv.get('joined_group_at'):
        iv['joined_group_at'] = _now_iso()
        _set_json(f"interview:{int(tg_id)}", iv)
        return True
    return False


def remind_approved_interview_join(tg_id, actor_label='Staff'):
    """Envía recordatorio a un aprobado que aún no entra al grupo (o marca ingresado si ya entró)."""
    from core.telegram_auth import is_user_in_group
    from core.telegram_notify import send_telegram_msg

    iv = get_interview(tg_id)
    if not isinstance(iv, dict) or iv.get('status') != 'approved':
        return False, "No hay entrevista aprobada para este usuario."
    uid = int(tg_id)
    try:
        if is_user_in_group(uid):
            mark_interview_joined_group(uid)
            return True, "✅ Esta persona ya está dentro del grupo (estado actualizado)."
    except Exception:
        pass

    inv_url = (iv.get('invite_url') or '').strip()
    idol_txt = f" (y tu Idol <b>{iv.get('idol_name')}</b> reservada)" if iv.get('role_choice') == 'idol' and iv.get('idol_name') else ""
    msg = (
        f"⏰ <b>Recordatorio de Acceso — Celestia</b>\n\n"
        f"¡Tu entrevista fue aprobada{idol_txt}, pero todavía no te vemos dentro del grupo oficial!\n"
        + (f"\n🔗 <b>Tu enlace personal de acceso:</b>\n{inv_url}\n" if inv_url else "")
        + "\n<i>Si no ingresas pronto, el Staff podría revocar la invitación y liberar el cupo de Idol.</i>"
    )
    send_telegram_msg(
        uid,
        msg,
        button_text="✦ Entrar a Celestia" if inv_url else "🧭 Abrir Bot",
        button_url=inv_url if inv_url else _bot_url(),
    )
    iv['join_reminded_at'] = _now_iso()
    _set_json(f"interview:{uid}", iv)
    return True, f"🔔 Recordatorio enviado a {iv.get('username') or uid}."


def revoke_approved_interview_and_release(tg_id, reviewer, group_id=None, staff_note=''):
    """Revoca el enlace de invitación de un aprobado que no entró y libera su Idol reservada."""
    from core.models import AdminAuditLog
    from core.telegram_notify import revoke_chat_invite_link, send_telegram_msg

    iv = get_interview(tg_id)
    if not isinstance(iv, dict) or iv.get('status') != 'approved':
        return None, False, "Esta entrevista no está en estado aprobada."

    uid = int(tg_id)
    inv_url = (iv.get('invite_url') or '').strip()
    if group_id and inv_url:
        try:
            revoke_chat_invite_link(group_id, inv_url)
        except Exception:
            pass

    released_name = ''
    idol_to_free = (iv.get('auto_created_idol') or iv.get('idol_name') or '').strip()
    if idol_to_free:
        deleted_cnt, _ = IdolProfile.objects.filter(telegram_user_id=uid, stage_name__iexact=idol_to_free).delete()
        if deleted_cnt > 0:
            released_name = idol_to_free

    note_clean = (staff_note or '').strip() or 'Invitación revocada por no ingresar al grupo a tiempo.'
    iv = resolve_interview(
        uid,
        'revoked',
        reviewer=reviewer,
        staff_note=note_clean,
        extra_updates={'invite_url': ''},
    )
    invalidate_directory_cache()

    try:
        AdminAuditLog.objects.create(
            admin_tg_id=int(reviewer) if str(reviewer).isdigit() else 0,
            action='CELESTIA_INTERVIEW_REVOKED',
            target_tg_id=uid,
            details=f"Invitación revocada{f' e Idol «{released_name}» liberada' if released_name else ''}. {note_clean}",
        )
    except Exception:
        pass

    send_telegram_msg(
        uid,
        f"🚫 <b>Invitación a Celestia revocada</b>\n\n"
        f"Tu invitación personal fue revocada porque no se registró tu ingreso al grupo"
        + (f" y el cupo de <b>{released_name}</b> volvió a quedar libre" if released_name else "")
        + ".\nSi deseas intentarlo más adelante, podrás volver a enviar tu entrevista desde el bot.",
    )
    extra_lbl = f" e Idol «{released_name}» liberada" if released_name else ""
    return iv, True, f"🚫 Invitación revocada{extra_lbl}."


def run_interview_join_reminder_check():
    """
    Revisa entrevistas aprobadas que llevan >= join_remind_hours sin entrar al grupo:
    - Si ya entraron (via is_user_in_group), marca joined_group_at.
    - Si siguen sin entrar, les manda recordatorio DM y avisa al Staff una vez.
    """
    import html as py_html
    from core.telegram_auth import is_user_in_group
    from core.telegram_notify import send_telegram_msg

    cfg = get_interview_config()
    remind_hrs = max(4, int(cfg.get('join_remind_hours', 24) or 24))
    now = timezone.now()
    reminded_list = []

    for row in KingdomSetting.objects.filter(key__startswith='interview:'):
        try:
            iv = json.loads(row.value)
        except Exception:
            continue
        if not isinstance(iv, dict) or iv.get('status') != 'approved':
            continue
        if iv.get('joined_group_at') or iv.get('join_reminded_at'):
            continue
        app_dt = _parse_iso(iv.get('approved_at') or iv.get('resolved_at'))
        if not app_dt or (now - app_dt).total_seconds() < remind_hrs * 3600:
            continue
        uid = _safe_int(iv.get('tg_id'), 0)
        if not uid:
            continue
        try:
            if is_user_in_group(uid):
                mark_interview_joined_group(uid)
                continue
        except Exception:
            pass
        remind_approved_interview_join(uid, actor_label='Recordatorio Auto')
        reminded_list.append(iv)

    if reminded_list:
        lines = [
            f"⏳ <b>APROBADOS QUE AÚN NO ENTRAN AL GRUPO (+{remind_hrs}h)</b>",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        for iv in reminded_list[:10]:
            uname = py_html.escape(iv.get('username') or f"ID {iv.get('tg_id')}")
            idol_p = f" — Idol reservada: <b>{py_html.escape(iv.get('idol_name') or '')}</b>" if iv.get('role_choice') == 'idol' and iv.get('idol_name') else " — Cliente"
            lines.append(f"  • {uname}{idol_p}")
        lines.append("\n<i>Ya se les envió recordatorio por DM. Puedes revocar su invitación y liberar el cupo en Panel Staff → Entrevistas.</i>")
        msg_st = "\n".join(lines)
        for sid in get_all_staff_tg_ids():
            try:
                send_telegram_msg(chat_id=sid, text=msg_st)
            except Exception:
                pass
    return len(reminded_list)


def trigger_interview_join_reminder_bg():
    """Ejecuta run_interview_join_reminder_check en segundo plano como máximo cada 2 horas."""
    from django.core.cache import cache as _ivcache
    import threading
    if _ivcache.get('celestia_iv_join_rem_v1'):
        return
    _ivcache.set('celestia_iv_join_rem_v1', True, timeout=7200)

    def _run():
        try:
            run_interview_join_reminder_check()
        except Exception:
            pass

    try:
        threading.Thread(target=_run, daemon=True).start()
    except Exception:
        pass


# --- Estado temporal para Entrevista Guiada en el Chat del Bot (30 min TTL) ---

def get_iv_chat_session(tg_id):
    all_s = _get_json('celestia_iv_chat_state_v1', {})
    if not isinstance(all_s, dict):
        return None
    rec = all_s.get(str(int(tg_id)))
    if not isinstance(rec, dict):
        return None
    if (int(timezone.now().timestamp()) - int(rec.get('ts', 0))) >= 1800:
        all_s.pop(str(int(tg_id)), None)
        _set_json('celestia_iv_chat_state_v1', all_s)
        return None
    return dict(rec)


def save_iv_chat_session(tg_id, state_dict):
    all_s = _get_json('celestia_iv_chat_state_v1', {})
    if not isinstance(all_s, dict):
        all_s = {}
    now_ts = int(timezone.now().timestamp())
    all_s = {k: v for k, v in all_s.items() if isinstance(v, dict) and (now_ts - int(v.get('ts', 0))) < 1800}
    rec = dict(state_dict)
    rec['ts'] = now_ts
    all_s[str(int(tg_id))] = rec
    _set_json('celestia_iv_chat_state_v1', all_s)
    return rec


def clear_iv_chat_session(tg_id):
    all_s = _get_json('celestia_iv_chat_state_v1', {})
    if isinstance(all_s, dict) and str(int(tg_id)) in all_s:
        all_s.pop(str(int(tg_id)), None)
        _set_json('celestia_iv_chat_state_v1', all_s)


def delete_user_completely(target_tg_id, actor_tg_id=0):
    """Elimina todos los registros de un usuario en la BD y en Celestia (con protección de Admin)."""
    from core.models import UserRole, UserProfile, KingdomSetting, AdminAuditLog
    from idols.models import IdolProfile

    uid = int(target_tg_id)
    IdolProfile.objects.filter(telegram_user_id=uid).delete()
    UserProfile.objects.filter(telegram_user_id=uid).delete()
    UserRole.objects.filter(telegram_id=uid).delete()
    KingdomSetting.objects.filter(
        key__in=[
            f"activity:{uid}",
            f"dossier:{uid}",
            f"interview:{uid}",
            f"joinreq:{uid}",
            f"bday:{uid}",
            f"postmusic:{uid}",
            "celestia_daily_couple_current_v1",
        ]
    ).delete()
    try:
        AdminAuditLog.objects.create(
            admin_tg_id=int(actor_tg_id) if str(actor_tg_id).isdigit() else 0,
            action='DELETE_USER',
            target_tg_id=uid,
            details=f"Usuario {uid} eliminado completamente del sistema Celestia",
        )
    except Exception:
        pass
    return True


def full_reset_from_zero(actor_tg_id):
    """Borra TODOS los miembros, idols, actividad, colas y datos antiguos para empezar desde 0.
    Conserva únicamente la cuenta del Admin principal y la configuración de reglas/moderación de Celestia.
    Todos los demás usuarios (incluidos quienes ya estén dentro del grupo) deberán registrarse desde 0."""
    from core.models import UserRole, UserProfile, KingdomSetting, AdminAuditLog
    from idols.models import IdolProfile

    admin_id = int(actor_tg_id)

    IdolProfile.objects.all().delete()
    AdminAuditLog.objects.all().delete()
    UserRole.objects.all().delete()
    UserProfile.objects.all().delete()

    for prefix in ('ticket:', 'interview:', 'joinreq:', 'activity:', 'dossier:', 'invite:', 'bday:', 'postmusic:', 'confession:', 'ann:'):
        KingdomSetting.objects.filter(key__startswith=prefix).delete()
    KingdomSetting.objects.filter(key__in=[
        'celestia_stats_v1',
        'celestia_confession_seq',
        'celestia_daily_couple_current_v1',
        'celestia_dispatch_history_v1',
        'celestia_rp_interactions_v1',
        'broadcast_active',
        'broadcast_message',
        'upcoming_box_active',
        'feed_theme_active',
    ]).delete()

    UserRole.objects.create(telegram_id=admin_id, role='admin', staff_role='admin')
    UserProfile.objects.create(telegram_user_id=admin_id, username='@AdminCelestia')

    AdminAuditLog.objects.create(
        admin_tg_id=admin_id,
        action='CELESTIA_FULL_RESET_ZERO',
        details='Reinicio total desde 0 ejecutado: todos los miembros deben registrarse nuevamente.',
    )
    return True




# ==============================================================================
# 9. CUMPLEAÑOS DE MIEMBROS E IDOLS (CON FELICITACIÓN AUTOMÁTICA POR TOPIC)
# ==============================================================================

MONTH_NAMES_ES = {
    1: 'Ene', 2: 'Feb', 3: 'Mar', 4: 'Abr', 5: 'May', 6: 'Jun',
    7: 'Jul', 8: 'Ago', 9: 'Sep', 10: 'Oct', 11: 'Nov', 12: 'Dic',
}


def get_birthday_config():
    return _get_json('celestia_bday_cfg_v1', {
        'enabled': True,
        'topic_id': '',
        'last_auto_date': '',
    })


def save_birthday_config(enabled=True, topic_id=''):
    cfg = get_birthday_config()
    cfg['enabled'] = bool(enabled)
    clean_tid = str(topic_id or '').strip()
    cfg['topic_id'] = clean_tid if clean_tid.isdigit() else ''
    _set_json('celestia_bday_cfg_v1', cfg)
    return cfg


def get_birthday(tg_id):
    return _get_json(f"bday:{int(tg_id)}", None)


def save_birthday(tg_id, username, member_day=None, member_month=None, idol_name='', idol_day=None, idol_month=None):
    uid = int(tg_id)
    def _clean_dm(d, m):
        try:
            di, mi = int(d), int(m)
            if 1 <= mi <= 12 and 1 <= di <= 31:
                return di, mi
        except (TypeError, ValueError):
            pass
        return None, None

    md, mm = _clean_dm(member_day, member_month)
    id_d, id_m = _clean_dm(idol_day, idol_month)
    clean_idol = (idol_name or '').strip()[:60]
    if not clean_idol:
        id_d, id_m = None, None

    if not md and not id_d:
        delete_birthday(uid)
        return None

    data = {
        'tg_id': uid,
        'username': (username or f'Miembro_{uid}').strip()[:64],
        'member_day': md,
        'member_month': mm,
        'idol_name': clean_idol,
        'idol_day': id_d,
        'idol_month': id_m,
        'updated_at': _now_iso(),
    }
    _set_json(f"bday:{uid}", data)
    return data


def delete_birthday(tg_id):
    KingdomSetting.objects.filter(key=f"bday:{int(tg_id)}").delete()


def _days_until_birthday(day, month, today_date):
    import datetime as _dt
    year = today_date.year
    for y in (year, year + 1):
        try:
            cand = _dt.date(y, month, day)
        except ValueError:
            # 29 de febrero en año no bisiesto -> celebrar el 28 de febrero
            cand = _dt.date(y, 2, 28)
        diff = (cand - today_date).days
        if diff >= 0:
            return diff
    return 365


def list_upcoming_birthdays():
    """Devuelve lista unificada de cumpleaños (miembros e idols) ordenada por cercanía."""
    today = timezone.localtime().date()
    entries = []
    for row in KingdomSetting.objects.filter(key__startswith='bday:'):
        try:
            rec = json.loads(row.value)
        except Exception:
            continue
        uname = rec.get('username') or f"Miembro_{rec.get('tg_id')}"
        if rec.get('member_day') and rec.get('member_month'):
            d, m = int(rec['member_day']), int(rec['member_month'])
            dl = _days_until_birthday(d, m, today)
            entries.append({
                'kind': 'member',
                'tg_id': rec.get('tg_id'),
                'label': uname,
                'sublabel': 'Cumpleaños de Miembro',
                'day': d,
                'month': m,
                'date_text': f"{d:02d} {MONTH_NAMES_ES.get(m, m)}",
                'days_left': dl,
                'is_today': dl == 0,
            })
        if rec.get('idol_name') and rec.get('idol_day') and rec.get('idol_month'):
            d, m = int(rec['idol_day']), int(rec['idol_month'])
            dl = _days_until_birthday(d, m, today)
            entries.append({
                'kind': 'idol',
                'tg_id': rec.get('tg_id'),
                'label': rec['idol_name'],
                'sublabel': f"Idol de {uname}",
                'day': d,
                'month': m,
                'date_text': f"{d:02d} {MONTH_NAMES_ES.get(m, m)}",
                'days_left': dl,
                'is_today': dl == 0,
            })
    entries.sort(key=lambda x: (x['days_left'], x['label'].lower()))
    return entries


def get_todays_birthdays():
    return [b for b in list_upcoming_birthdays() if b['is_today']]


BDAY_CHEERS_KEY = 'celestia_bday_cheers_v1'

_MONTH_PARSE_MAP = {
    'ene': 1, 'enero': 1, 'jan': 1,
    'feb': 2, 'febrero': 2,
    'mar': 3, 'marzo': 3,
    'abr': 4, 'abril': 4, 'apr': 4,
    'may': 5, 'mayo': 5,
    'jun': 6, 'junio': 6,
    'jul': 7, 'julio': 7,
    'ago': 8, 'agosto': 8, 'aug': 8,
    'sep': 9, 'sept': 9, 'septiembre': 9, 'setiembre': 9,
    'oct': 10, 'octubre': 10,
    'nov': 11, 'noviembre': 11,
    'dic': 12, 'diciembre': 12, 'dec': 12,
}


def parse_chat_birthday_arg(raw_arg):
    """Parsea formatos DD/MM, DD-MM, DD.MM o 'DD mes' (ej. 15/08, 5 ago). Devuelve (day, month) o (None, None)."""
    import datetime as _dt
    s = (raw_arg or '').strip().lower()
    if not s:
        return None, None
    s = s.replace(' de ', ' ')
    m_num = re.match(r'^(\d{1,2})\s*[/\-\.\s]\s*(\d{1,2})(?:\s*[/\-\.]\s*\d{2,4})?$', s)
    d_val = None
    m_val = None
    if m_num:
        d_val, m_val = int(m_num.group(1)), int(m_num.group(2))
    else:
        m_txt = re.match(r'^(\d{1,2})\s+([a-záéíóúñ]+)$', s)
        if m_txt and m_txt.group(2) in _MONTH_PARSE_MAP:
            d_val = int(m_txt.group(1))
            m_val = _MONTH_PARSE_MAP[m_txt.group(2)]
    if not d_val or not m_val:
        return None, None
    try:
        # Año 2024 es bisiesto: permite 29/02 pero rechaza 30/02, 31/04, etc.
        _dt.date(2024, m_val, d_val)
    except ValueError:
        return None, None
    return d_val, m_val


def build_birthday_greeting_payload(entries, date_str=None, cheers_count=0):
    import html as _html
    d_key = str(date_str or timezone.localtime().strftime('%Y-%m-%d'))
    lines = ["🎂 <b>¡FELIZ CUMPLEAÑOS EN CELESTIA!</b> ✨\n"]
    for b in (entries or []):
        if b.get('kind') == 'idol':
            lines.append(f"🌟 <b>{_html.escape(b.get('label', ''))}</b> <i>({_html.escape(b.get('sublabel', ''))})</i> — {b.get('date_text', '')}")
        else:
            lines.append(f"🎉 <b>{_html.escape(b.get('label', ''))}</b> — {b.get('date_text', '')}")
    lines.append("\n🥂 ¡Todo el equipo y la comunidad de <b>Celestia</b> les desea un día increíble!")
    cnt = max(0, int(cheers_count or 0))
    if cnt > 0:
        lines.append(f"\n🎊 <i>{cnt} {'miembro felicitó' if cnt == 1 else 'miembros felicitaron'} hoy.</i>")
    btn_lbl = f"🎉 Felicitar ({cnt})" if cnt > 0 else "🎉 Felicitar"
    kb = [[{'text': btn_lbl, 'callback_data': f"bday_cheer:{d_key}"}]]
    return "\n".join(lines), kb


def toggle_birthday_cheer(date_str, voter_uid):
    """Registra/alterna la felicitación de un miembro en la tarjeta de cumpleaños de esa fecha."""
    uid_i = int(voter_uid or 0)
    d_key = str(date_str or timezone.localtime().strftime('%Y-%m-%d'))[:16]
    with _locked_setting_tx(BDAY_CHEERS_KEY):
        store_map = _get_json(BDAY_CHEERS_KEY, {})
        if not isinstance(store_map, dict):
            store_map = {}
        rec = store_map.get(d_key)
        if not isinstance(rec, dict) or not rec.get('entries'):
            return None, 0, False, "Esta tarjeta de cumpleaños ya es de una fecha anterior."
        cheers = [int(x) for x in (rec.get('cheers') or []) if str(x).isdigit()]
        if uid_i in cheers:
            cheers.remove(uid_i)
            added = False
        else:
            cheers.append(uid_i)
            added = True
        rec['cheers'] = cheers[-200:]
        store_map[d_key] = rec
        _set_json(BDAY_CHEERS_KEY, store_map)
        return list(rec['entries']), len(rec['cheers']), added, (
            "🎉 ¡Felicitaste a los cumpleañeros!" if added else "Retiraste tu felicitación."
        )


def send_birthday_greeting(group_id, entries, topic_id=None):
    from core.telegram_notify import send_telegram_msg
    if not group_id or not entries:
        return False
    today_str = timezone.localtime().strftime('%Y-%m-%d')
    cheers_cnt = 0
    with _locked_setting_tx(BDAY_CHEERS_KEY):
        store_map = _get_json(BDAY_CHEERS_KEY, {})
        if not isinstance(store_map, dict):
            store_map = {}
        prev = store_map.get(today_str) if isinstance(store_map.get(today_str), dict) else {}
        prev_cheers = [int(x) for x in (prev.get('cheers') or []) if str(x).isdigit()]
        store_map[today_str] = {
            'entries': [
                {
                    'kind': b.get('kind', 'member'),
                    'label': b.get('label', ''),
                    'sublabel': b.get('sublabel', ''),
                    'date_text': b.get('date_text', ''),
                }
                for b in entries[:25]
            ],
            'cheers': prev_cheers,
        }
        if len(store_map) > 14:
            for old_k in sorted(store_map.keys())[:-14]:
                store_map.pop(old_k, None)
        _set_json(BDAY_CHEERS_KEY, store_map)
        cheers_cnt = len(prev_cheers)

    txt_b, kb_b = build_birthday_greeting_payload(entries, date_str=today_str, cheers_count=cheers_cnt)
    tid = int(topic_id) if (topic_id and str(topic_id).isdigit()) else None
    send_telegram_msg(
        chat_id=group_id,
        text=txt_b,
        inline_keyboard=kb_b,
        message_thread_id=tid,
    )
    return True


def auto_check_and_celebrate_birthdays(group_id):
    """Se ejecuta pasivamente una vez al día con el tráfico del grupo (sin cron externo)."""
    from django.core.cache import cache
    if not group_id:
        return
    today_str = timezone.localtime().strftime('%Y-%m-%d')
    cache_key = f"celestia_bday_done_{today_str}"
    if cache.get(cache_key):
        return
    cfg = get_birthday_config()
    if not cfg.get('enabled', True):
        cache.set(cache_key, True, timeout=3600)
        return
    if cfg.get('last_auto_date') == today_str:
        cache.set(cache_key, True, timeout=43200)
        return

    todays = get_todays_birthdays()
    cfg['last_auto_date'] = today_str
    _set_json('celestia_bday_cfg_v1', cfg)
    cache.set(cache_key, True, timeout=43200)

    if todays:
        send_birthday_greeting(group_id, todays, topic_id=cfg.get('topic_id'))


# ==============================================================================
# 10. PLANTILLAS DE MENSAJES RÁPIDOS PARA EL STAFF (CON SOPORTE DE TOPICS)
# ==============================================================================

DEFAULT_QUICK_TEMPLATES = [
    {
        'id': 'tpl-reglas',
        'title': 'Recordatorio de Reglas Celestia',
        'text': '✦ <b>Recordatorio de Convivencia — Celestia</b>\n\nRecuerda mantener tu foto de perfil pública, nombre legible y avisar con <code>/hiatus</code> si vas a ausentarte varios días. ¡Gracias por mantener el buen ambiente!',
        'topic_id': '',
        'include_portal_btn': True,
    },
    {
        'id': 'tpl-dinamica',
        'title': 'Aviso de Dinámica / Evento',
        'text': '✨ <b>¡Nueva Dinámica en Celestia!</b> ✨\n\nEstaremos realizando una actividad especial hoy en el grupo. Revisa el topic correspondiente y anímate a participar.',
        'topic_id': '',
        'include_portal_btn': False,
    },
    {
        'id': 'tpl-noche',
        'title': 'Aviso de Pausa Nocturna',
        'text': '🌙 <b>Pausa Nocturna — Celestia</b>\n\nEl grupo entra en horario de descanso. Retomamos la actividad normal mañana. ¡Buenas noches a tod@s!',
        'topic_id': '',
        'include_portal_btn': False,
    },
]


def list_quick_templates():
    raw = KingdomSetting.get_val('celestia_templates_v1', '')
    if not raw:
        _set_json('celestia_templates_v1', DEFAULT_QUICK_TEMPLATES)
        return list(DEFAULT_QUICK_TEMPLATES)
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except Exception:
        return list(DEFAULT_QUICK_TEMPLATES)


def get_quick_template(tpl_id):
    for t in list_quick_templates():
        if t.get('id') == tpl_id:
            return t
    return None


def save_quick_template(title, text, topic_id='', include_portal_btn=False):
    items = list_quick_templates()
    clean_tid = str(topic_id or '').strip()
    new_item = {
        'id': f"tpl-{uuid.uuid4().hex[:6]}",
        'title': (title or 'Plantilla rápida').strip()[:80],
        'text': (text or '').strip()[:1500],
        'topic_id': clean_tid if clean_tid.isdigit() else '',
        'include_portal_btn': bool(include_portal_btn),
        'updated_at': _now_iso(),
    }
    items.insert(0, new_item)
    _set_json('celestia_templates_v1', items[:30])
    return new_item


def delete_quick_template(tpl_id):
    items = [t for t in list_quick_templates() if t.get('id') != tpl_id]
    _set_json('celestia_templates_v1', items)
    return True


# ==============================================================================
# 11. CONTADOR DE POSTS (#Ig, #Of, #Hot, #Antojo) Y MÚSICA (@DeezerMusicBot / @VoiceShazamBot)
# ==============================================================================

import re as _re

POST_HASHTAG_KEYS = ('ig', 'of', 'hot', 'antojo')
MUSIC_BOT_USERNAMES = ('deezermusicbot', 'voiceshazambot')

_HASHTAG_RE = _re.compile(
    r'(?<![\w#])#(instagram|insta|ig(?:\d+|_[a-z0-9_]+)?|onlyfans|only|of(?:\d+|_[a-z0-9_]+)?|cuartorojo|hot(?:\d+|_[a-z0-9_]+)?|antojitos?|antojos?)(?![a-zA-ZáéíóúñÁÉÍÓÚÑ])',
    _re.IGNORECASE,
)
_FEAT_SPLIT_RE = _re.compile(r'\s+(?:feat\.?|ft\.?|featuring|with)\s+|\s*[,;]\s*', _re.IGNORECASE)
POST_TOPICS_KEY = 'celestia_post_topics_v1'


_SMALL_CAPS_TRANS = str.maketrans({
    'ᴀ': 'a', 'ʙ': 'b', 'ᴄ': 'c', 'ᴅ': 'd', 'ᴇ': 'e', 'ꜰ': 'f', 'ɢ': 'g',
    'ʜ': 'h', 'ɪ': 'i', 'ᴊ': 'j', 'ᴋ': 'k', 'ʟ': 'l', 'ᴍ': 'm', 'ɴ': 'n',
    'ᴏ': 'o', 'ᴘ': 'p', 'ǫ': 'q', 'ʀ': 'r', 'ꜱ': 's', 'ᴛ': 't', 'ᴜ': 'u',
    'ᴠ': 'v', 'ᴡ': 'w', 'ʏ': 'y', 'ᴢ': 'z',
})


def _normalize_topic_text(raw_name):
    txt = str(raw_name or '').translate(_SMALL_CAPS_TRANS).strip().lower()
    txt = unicodedata.normalize('NFKD', txt)
    return ''.join(c for c in txt if not unicodedata.combining(c))


def detect_topic_tag_from_name(topic_name):
    """Infiere el tag oficial ('ig', 'of', 'hot', 'antojo') a partir del nombre del Tema/Topic en Telegram."""
    norm = _normalize_topic_text(topic_name)
    if not norm:
        return ''
    if any(x in norm for x in ('antojo', 'antojito', 'craving')):
        return 'antojo'
    if any(x in norm for x in ('onlyfans', 'only fans')) or _re.search(r'(?:^|[\s#|/·\-_])of(?:$|[\s\d|/·\-_])', norm):
        return 'of'
    if any(x in norm for x in ('instagram', 'insta')) or _re.search(r'(?:^|[\s#|/·\-_])ig(?:$|[\s\d|/·\-_])', norm):
        return 'ig'
    if any(x in norm for x in ('cuarto rojo', 'cuartorojo', 'red room', '+18', 'nsfw', 'spicy', 'picante')) or _re.search(r'(?:^|[\s#|/·\-_])hot(?:$|[\s\d|/·\-_])', norm):
        return 'hot'
    return ''


def _default_post_topics_cfg():
    return {
        'manual': {'ig': '', 'of': '', 'hot': '', 'antojo': ''},
        'by_thread': {},
    }


def get_post_topics_config():
    raw = _get_json(POST_TOPICS_KEY, _default_post_topics_cfg())
    if not isinstance(raw, dict):
        raw = _default_post_topics_cfg()
    manual_raw = raw.get('manual') if isinstance(raw.get('manual'), dict) else {}
    manual = {}
    for k in POST_HASHTAG_KEYS:
        v = str(manual_raw.get(k) or '').strip()
        manual[k] = v if v.isdigit() and int(v) > 0 else ''
    by_thread = raw.get('by_thread') if isinstance(raw.get('by_thread'), dict) else {}
    auto_detected = {k: [] for k in POST_HASHTAG_KEYS}
    for thr_k, info in by_thread.items():
        if not isinstance(info, dict):
            continue
        t = str(info.get('tag') or '').strip().lower()
        if t in auto_detected:
            auto_detected[t].append({
                'key': thr_k,
                'thread_id': str(info.get('thread_id') or ''),
                'name': str(info.get('name') or ''),
                'updated_at': str(info.get('updated_at') or ''),
            })
    return {
        'manual': manual,
        'by_thread': by_thread,
        'auto_detected': auto_detected,
        'topic_ig_id': manual['ig'],
        'topic_of_id': manual['of'],
        'topic_hot_id': manual['hot'],
        'topic_antojo_id': manual['antojo'],
    }


def save_post_topics_config(topic_ig_id=None, topic_of_id=None, topic_hot_id=None, topic_antojo_id=None):
    with _locked_setting_tx(POST_TOPICS_KEY):
        raw = _get_json(POST_TOPICS_KEY, _default_post_topics_cfg())
        if not isinstance(raw, dict):
            raw = _default_post_topics_cfg()
        manual = dict(raw.get('manual') or {})
        updates = {
            'ig': topic_ig_id,
            'of': topic_of_id,
            'hot': topic_hot_id,
            'antojo': topic_antojo_id,
        }
        for k, v in updates.items():
            if v is not None:
                vs = str(v).strip()
                manual[k] = vs if (vs.isdigit() and int(vs) > 0) else ''
        raw['manual'] = manual
        _set_json(POST_TOPICS_KEY, raw)
    return get_post_topics_config()


def remember_forum_topic_tag(chat_id, thread_id, topic_name='', explicit_tag=''):
    """Guarda automáticamente el ID de un Tema/Topic (#Ig/#Of/#Hot/#Antojo) al verlo en Telegram."""
    try:
        tid_int = int(thread_id or 0)
    except (TypeError, ValueError):
        tid_int = 0
    if tid_int <= 0:
        return ''
    tag = str(explicit_tag or '').strip().lower()
    if tag not in POST_HASHTAG_KEYS:
        tag = detect_topic_tag_from_name(topic_name)
    if tag not in POST_HASHTAG_KEYS:
        return ''
    cid_str = str(chat_id or '0').strip()
    t_key = f"{cid_str}:{tid_int}"
    with _locked_setting_tx(POST_TOPICS_KEY):
        raw = _get_json(POST_TOPICS_KEY, _default_post_topics_cfg())
        if not isinstance(raw, dict):
            raw = _default_post_topics_cfg()
        bt = dict(raw.get('by_thread') or {})
        bt[t_key] = {
            'chat_id': cid_str,
            'thread_id': str(tid_int),
            'tag': tag,
            'name': str(topic_name or '')[:80],
            'updated_at': _now_iso(),
        }
        if len(bt) > 60:
            bt_items = sorted(bt.items(), key=lambda kv: str((kv[1] or {}).get('updated_at') or ''), reverse=True)[:60]
            bt = dict(bt_items)
        raw['by_thread'] = bt
        _set_json(POST_TOPICS_KEY, raw)
    return tag


def get_forum_topic_tag(chat_id, thread_id, topic_name=''):
    """Resuelve si un message_thread_id pertenece a #Ig, #Of, #Hot o #Antojo."""
    try:
        tid_int = int(thread_id or 0)
    except (TypeError, ValueError):
        tid_int = 0
    if tid_int > 0:
        cfg = get_post_topics_config()
        tid_str = str(tid_int)
        for k in POST_HASHTAG_KEYS:
            if cfg['manual'].get(k) == tid_str:
                return k
        by_thr = cfg.get('by_thread') or {}
        cid_str = str(chat_id or '0').strip()
        direct = by_thr.get(f"{cid_str}:{tid_str}")
        if isinstance(direct, dict) and direct.get('tag') in POST_HASHTAG_KEYS:
            return direct['tag']
        for info in by_thr.values():
            if isinstance(info, dict) and str(info.get('thread_id') or '') == tid_str and info.get('tag') in POST_HASHTAG_KEYS:
                return info['tag']
    if topic_name:
        return detect_topic_tag_from_name(topic_name)
    return ''


def _default_post_music(tg_id):
    return {
        'tg_id': int(tg_id),
        'username': '',
        'first_name': '',
        'week_key': _current_week_key(),
        'month_key': _current_act_month_key(),
        'posts_total': {'ig': 0, 'of': 0, 'hot': 0, 'antojo': 0},
        'posts_month': {'ig': 0, 'of': 0, 'hot': 0, 'antojo': 0},
        'posts_week': {'ig': 0, 'of': 0, 'hot': 0, 'antojo': 0},
        'recent_dedup': [],
        'artists': {},
        'songs': {},
        'total_plays': 0,
        'manual_groups': [],
        'manual_song': '',
        'last_song': None,
        'updated_at': _now_iso(),
    }


def _load_post_music(tg_id):
    uid = int(tg_id)
    rec = _get_json(f'postmusic:{uid}', _default_post_music(uid))
    week_key = _current_week_key()
    month_key = _current_act_month_key()
    prev_week_key = rec.get('week_key')
    prev_posts_week = dict(rec.get('posts_week') or {}) if isinstance(rec.get('posts_week'), dict) else {}
    prev_month_key = rec.get('month_key')
    prev_posts_month = dict(rec.get('posts_month') or {}) if isinstance(rec.get('posts_month'), dict) else {}
    upd_dt = _parse_iso(rec.get('updated_at'))
    upd_in_cur_month = bool(upd_dt and _month_key_for_dt(upd_dt) == month_key)

    if prev_week_key != week_key:
        rec['week_key'] = week_key
        rec['posts_week'] = {'ig': 0, 'of': 0, 'hot': 0, 'antojo': 0}
    if prev_month_key != month_key:
        prev_m_sum = sum(int(prev_posts_month.get(k, 0) or 0) for k in POST_HASHTAG_KEYS)
        prev_w_sum = sum(int(prev_posts_week.get(k, 0) or 0) for k in POST_HASHTAG_KEYS)
        if not prev_month_key and prev_m_sum > 0 and upd_in_cur_month:
            rec['posts_month'] = {k: int(prev_posts_month.get(k, 0) or 0) for k in POST_HASHTAG_KEYS}
        elif not prev_month_key and prev_week_key == week_key and prev_w_sum > 0:
            rec['posts_month'] = {k: int(prev_posts_week.get(k, 0) or 0) for k in POST_HASHTAG_KEYS}
        elif not prev_month_key and upd_in_cur_month and prev_w_sum > 0:
            rec['posts_month'] = {k: int(prev_posts_week.get(k, 0) or 0) for k in POST_HASHTAG_KEYS}
        else:
            rec['posts_month'] = {'ig': 0, 'of': 0, 'hot': 0, 'antojo': 0}
        rec['month_key'] = month_key
    for bucket in ('posts_total', 'posts_month', 'posts_week'):
        b = rec.get(bucket)
        if not isinstance(b, dict):
            b = {}
        for k in POST_HASHTAG_KEYS:
            b[k] = int(b.get(k, 0))
        rec[bucket] = b
    if not isinstance(rec.get('recent_dedup'), list):
        rec['recent_dedup'] = []
    if not isinstance(rec.get('artists'), dict):
        rec['artists'] = {}
    if not isinstance(rec.get('songs'), dict):
        rec['songs'] = {}
    if not isinstance(rec.get('manual_groups'), list):
        rec['manual_groups'] = []
    rec['total_plays'] = int(rec.get('total_plays', 0))
    return rec


def _save_post_music(tg_id, rec):
    rec['updated_at'] = _now_iso()
    if len(rec.get('recent_dedup', [])) > 80:
        rec['recent_dedup'] = rec['recent_dedup'][-80:]
    # Conservar hasta 120 artistas y 180 canciones más escuchadas para mantener JSON compacto
    if len(rec.get('artists', {})) > 120:
        top_a = sorted(rec['artists'].items(), key=lambda kv: int(kv[1].get('count', 0)), reverse=True)[:120]
        rec['artists'] = dict(top_a)
    if len(rec.get('songs', {})) > 180:
        top_s = sorted(rec['songs'].items(), key=lambda kv: int(kv[1].get('count', 0)), reverse=True)[:180]
        rec['songs'] = dict(top_s)
    _set_json(f'postmusic:{int(tg_id)}', rec)
    return rec


def extract_post_hashtags(raw_text):
    if not raw_text:
        return []
    norm_txt = _normalize_topic_text(raw_text)
    found = []
    for match in _HASHTAG_RE.findall(norm_txt):
        low = match.lower()
        if low.startswith(('ig', 'insta')):
            norm = 'ig'
        elif low.startswith(('of', 'only')):
            norm = 'of'
        elif low.startswith('hot') or low == 'cuartorojo':
            norm = 'hot'
        elif low.startswith('antoj'):
            norm = 'antojo'
        else:
            norm = ''
        if norm in POST_HASHTAG_KEYS and norm not in found:
            found.append(norm)
    return found


_COLAB_HASHTAG_RE = _re.compile(r'(?<![\w#])#(colab|collab|antojocolab|colaboracion)\b', _re.IGNORECASE)


def extract_colab_hashtag_flag(raw_text):
    """Devuelve True si el texto contiene #Colab / #AntojoColab / #Colaboracion."""
    if not raw_text:
        return False
    return bool(_COLAB_HASHTAG_RE.search(_normalize_topic_text(raw_text)))


def resolve_colab_partners_from_message(msg, author_uid, max_partners=6):
    """Resuelve TODAS las Idols elegibles mencionadas (@usuario, text_mention o reply real) en un mensaje #Colab.
    Devuelve lista de tuplas [(partner_uid, partner_label), ...] sin duplicados y excluyendo al autor.
    """
    if not isinstance(msg, dict) or not author_uid:
        return []
    uid_a = int(author_uid)
    raw_txt = str(msg.get('text') or msg.get('caption') or '')
    ents = (msg.get('entities') or []) + (msg.get('caption_entities') or [])
    candidates = []
    mentioned_usernames = []

    for ent in ents:
        if not isinstance(ent, dict):
            continue
        et = ent.get('type')
        if et == 'text_mention' and isinstance(ent.get('user'), dict):
            u = ent['user']
            if not u.get('is_bot') and u.get('id'):
                lbl = f"@{u['username']}" if u.get('username') else (u.get('first_name') or f"Idol_{u['id']}")
                candidates.append((int(u['id']), lbl))
        elif et == 'mention':
            try:
                off = int(ent.get('offset', 0))
                ln = int(ent.get('length', 0))
                slice_u = raw_txt[off:off + ln]
                if slice_u.startswith('@'):
                    uname = slice_u.lstrip('@').strip().lower()
                    if uname and uname not in mentioned_usernames:
                        mentioned_usernames.append(uname)
            except Exception:
                pass

    for m in _re.findall(r'@([A-Za-z0-9_]{3,64})', raw_txt):
        ml = m.lower()
        if ml not in mentioned_usernames:
            mentioned_usernames.append(ml)

    from core import stars_store as _ss

    if mentioned_usernames:
        from idols.models import IdolProfile
        # Guardar TODOS los UIDs que tengan cada @username (por si un @ viejo quedó en una cuenta secundaria)
        uname_cands = {}
        idol_owner_uids = set()
        for idl in IdolProfile.objects.all():
            i_uid = int(idl.telegram_user_id)
            idol_owner_uids.add(i_uid)
            ou = (getattr(idl, 'owner_username', '') or '').strip().lstrip('@').lower()
            if ou:
                uname_cands.setdefault(ou, set()).add(i_uid)
        for up in UserProfile.objects.all():
            un = (getattr(up, 'username', '') or '').strip().lstrip('@').lower()
            if un:
                uname_cands.setdefault(un, set()).add(int(up.telegram_user_id))

        # Respaldo y fechas de última actividad real para desempatar @usuarios repetidos/reciclados
        last_seen_map = {}
        try:
            for row in KingdomSetting.objects.filter(key__startswith='activity:'):
                try:
                    rec = json.loads(row.value)
                    act_uid = int(rec.get('tg_id') or 0)
                    if act_uid:
                        dt_ls = _parse_iso(rec.get('last_seen'))
                        if dt_ls is not None:
                            last_seen_map[act_uid] = dt_ls.timestamp()
                        act_u = (rec.get('username') or '').strip().lstrip('@').lower()
                        if act_u:
                            uname_cands.setdefault(act_u, set()).add(act_uid)
                except Exception:
                    continue
        except Exception:
            pass

        for uname in mentioned_usernames:
            pool = uname_cands.get(uname)
            if not pool:
                continue
            # Elegir primero solo Idols elegibles (excluyendo al autor), y ante empate la más activa con IdolProfile
            eligible_pool = [cid for cid in pool if cid and cid != uid_a and _ss.is_eligible_idol(cid)]
            if not eligible_pool:
                continue
            eligible_pool.sort(
                key=lambda cid: (
                    1 if cid in idol_owner_uids else 0,
                    last_seen_map.get(cid, 0.0),
                ),
                reverse=True,
            )
            candidates.append((int(eligible_pool[0]), f"@{uname}"))

    # Fallback: si responde a un mensaje real de otra Idol (ignorando el mensaje raíz del Tema en supergrupos con Topics)
    rep = msg.get('reply_to_message')
    if isinstance(rep, dict) and isinstance(rep.get('from'), dict):
        is_topic_root = bool(
            rep.get('forum_topic_created')
            or rep.get('forum_topic_edited')
            or (msg.get('message_thread_id') and int(rep.get('message_id') or 0) == int(msg.get('message_thread_id') or 0))
        )
        if not is_topic_root:
            ru = rep['from']
            if not ru.get('is_bot') and ru.get('id'):
                rlbl = f"@{ru['username']}" if ru.get('username') else (ru.get('first_name') or f"Idol_{ru['id']}")
                candidates.append((int(ru['id']), rlbl))

    seen_uids = set()
    resolved = []
    limit = max(1, int(max_partners or 6))
    for cid, clbl in candidates:
        if not cid or cid == uid_a or cid in seen_uids:
            continue
        if _ss.is_eligible_idol(cid):
            seen_uids.add(cid)
            resolved.append((int(cid), clbl))
            if len(resolved) >= limit:
                break
    return resolved


def resolve_colab_partner_from_message(msg, author_uid):
    """Resuelve (partner_uid, partner_label) de la primera Idol mencionada (@usuario o reply) en el mensaje."""
    partners = resolve_colab_partners_from_message(msg, author_uid, max_partners=1)
    if partners:
        return partners[0]
    return 0, ''


def record_hashtag_posts(tg_id, raw_text='', media_group_id='', msg_id=None, username='', first_name='', fallback_tags=None):
    """Cuenta posts por hashtag (#Ig, #Of, #Hot, #Antojo) o Tema oficial con candado transaccional."""
    if not tg_id:
        return []
    tags = extract_post_hashtags(raw_text) if raw_text else []
    if not tags and fallback_tags:
        for ft in fallback_tags:
            ft_l = str(ft or '').strip().lower()
            if ft_l in POST_HASHTAG_KEYS and ft_l not in tags:
                tags.append(ft_l)
    if not tags:
        return []

    uid = int(tg_id)
    mg = str(media_group_id or '').strip()
    mid = str(msg_id or '').strip()

    with _locked_setting_tx(f'postmusic:{uid}'):
        rec = _load_post_music(uid)
        if username:
            rec['username'] = username if username.startswith('@') else f'@{username}'
        if first_name:
            rec['first_name'] = first_name[:60]

        dedup_list = rec['recent_dedup']
        counted = []
        for tag in tags:
            mg_token = f'mg:{mg}:{tag}' if mg else ''
            msg_token = f'msg:{mid}:{tag}' if mid else ''
            if (mg_token and mg_token in dedup_list) or (msg_token and msg_token in dedup_list):
                continue
            rec['posts_total'][tag] = int(rec['posts_total'].get(tag, 0)) + 1
            rec['posts_month'][tag] = int(rec['posts_month'].get(tag, 0)) + 1
            rec['posts_week'][tag] = int(rec['posts_week'].get(tag, 0)) + 1
            if mg_token:
                dedup_list.append(mg_token)
            if msg_token:
                dedup_list.append(msg_token)
            counted.append(tag)

        if counted:
            _save_post_music(uid, rec)
        return counted


def _clean_music_piece(val):
    if not val:
        return ''
    s = str(val).strip()
    s = _re.sub(r'\.(mp3|m4a|flac|ogg|wav|opus)$', '', s, flags=_re.IGNORECASE)
    s = _re.sub(r'@[A-Za-z0-9_]+', '', s)
    s = _re.sub(r'https?://\S+', '', s)
    s = _re.sub(r'\s+', ' ', s).strip(' -–—|•·:')
    return s[:90]


def _normalize_primary_artist(artist_raw):
    cleaned = _clean_music_piece(artist_raw)
    if not cleaned:
        return ''
    parts = [p.strip() for p in _FEAT_SPLIT_RE.split(cleaned) if p.strip()]
    primary = parts[0] if parts else cleaned
    return primary[:60]


def _parse_music_from_bot_text(raw_text):
    """Extrae (artist, title) de tarjetas de texto de @VoiceShazamBot o @DeezerMusicBot."""
    if not raw_text:
        return '', ''
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    artist = ''
    title = ''

    for ln in lines:
        low = ln.lower()
        if any(skip in low for skip in ('shazam.com', 'deezer.com', 'spotify.com', 'youtu.be', 'youtube.com', 'escucha en', 'listen on', 'descarga', 'powered by')):
            continue
        m_title = _re.match(r'^(?:[🎵🎶🎧🎼]|track|song|título|titulo|canci[oó]n)\s*[:\-–—]?\s*(.+)$', ln, _re.IGNORECASE)
        if m_title and not title:
            cand = _clean_music_piece(m_title.group(1))
            if cand and len(cand) >= 2:
                title = cand
                continue
        m_artist = _re.match(r'^(?:[👤🎤👥🎙️]|artist|artista|by|por|grupo|banda)\s*[:\-–—]?\s*(.+)$', ln, _re.IGNORECASE)
        if m_artist and not artist:
            cand = _clean_music_piece(m_artist.group(1))
            if cand and len(cand) >= 2:
                artist = cand
                continue

    if artist and title:
        return artist, title

    # Formato típico en una sola línea: 'Artist - Song Title' o 'Artist — Song Title'
    for ln in lines[:4]:
        low = ln.lower()
        if low.startswith('/') or 'http' in low or len(ln) > 140:
            continue
        for sep in (' — ', ' – ', ' - '):
            if sep in ln:
                left, right = ln.split(sep, 1)
                a = _clean_music_piece(left.lstrip('🎵🎶🎧🎼🔥✨ '))
                t = _clean_music_piece(right)
                if a and t and len(a) >= 2 and len(t) >= 2:
                    return a, t
    return artist, title


def extract_music_event_from_message(msg):
    """Detecta música compartida vía @DeezerMusicBot, @VoiceShazamBot o archivos de audio en Telegram.
    Devuelve dict {'tg_id', 'username', 'first_name', 'artist', 'title', 'source'} o None."""
    if not isinstance(msg, dict):
        return None

    sender = msg.get('from') or {}
    sender_is_bot = bool(sender.get('is_bot'))
    sender_bot_uname = (sender.get('username') or '').lower()
    via_bot_uname = ((msg.get('via_bot') or {}).get('username') or '').lower()
    audio = msg.get('audio') or {}
    raw_text = (msg.get('text') or msg.get('caption') or '').strip()

    target_user = None
    source = 'audio'

    # Caso 1: Usuario humano usa @DeezerMusicBot / @VoiceShazamBot inline o envía un archivo de audio
    if not sender_is_bot and sender.get('id'):
        if via_bot_uname in MUSIC_BOT_USERNAMES:
            target_user = sender
            source = 'deezer' if 'deezer' in via_bot_uname else 'shazam'
        elif audio:
            target_user = sender
            source = 'audio'
        else:
            return None
    # Caso 2: @VoiceShazamBot o @DeezerMusicBot responde dentro del grupo al mensaje de un usuario
    elif sender_is_bot and sender_bot_uname in MUSIC_BOT_USERNAMES:
        reply_from = (msg.get('reply_to_message') or {}).get('from') or {}
        if reply_from.get('id') and not reply_from.get('is_bot'):
            target_user = reply_from
            source = 'shazam' if 'shazam' in sender_bot_uname else 'deezer'
        else:
            return None
    else:
        return None

    artist = _clean_music_piece(audio.get('performer') or '')
    title = _clean_music_piece(audio.get('title') or '')

    if (not artist or not title) and audio.get('file_name'):
        fn = _clean_music_piece(audio.get('file_name'))
        for sep in (' - ', ' — ', ' – '):
            if sep in fn:
                left, right = fn.split(sep, 1)
                if not artist:
                    artist = _clean_music_piece(left)
                if not title:
                    title = _clean_music_piece(right)
                break

    if (not artist or not title) and raw_text:
        p_artist, p_title = _parse_music_from_bot_text(raw_text)
        if not artist and p_artist:
            artist = p_artist
        if not title and p_title:
            title = p_title

    if not artist and not title:
        return None
    if not artist:
        artist = 'Artista Desconocido'
    if not title:
        title = artist

    return {
        'tg_id': int(target_user['id']),
        'username': target_user.get('username') or '',
        'first_name': target_user.get('first_name') or 'Miembro',
        'artist': artist,
        'title': title,
        'source': source,
    }


def record_music_play(tg_id, artist, title, source='deezer', msg_id=None, username='', first_name=''):
    """Registra una reproducción detectada en Telegram para el perfil musical del miembro."""
    if not tg_id or not (artist or title):
        return False
    uid = int(tg_id)
    with _locked_setting_tx(f'postmusic:{uid}'):
        rec = _load_post_music(uid)
        if username:
            rec['username'] = username if username.startswith('@') else f'@{username}'
        if first_name:
            rec['first_name'] = first_name[:60]

        mid = str(msg_id or '').strip()
        if mid:
            tok = f'song:{mid}'
            if tok in rec['recent_dedup']:
                return False
            rec['recent_dedup'].append(tok)

        clean_artist = _clean_music_piece(artist) or 'Artista Desconocido'
        primary_artist = _normalize_primary_artist(clean_artist) or clean_artist
        clean_title = _clean_music_piece(title) or clean_artist

        a_key = primary_artist.lower()
        if a_key != 'artista desconocido':
            entry_a = rec['artists'].get(a_key) or {'name': primary_artist, 'count': 0}
            entry_a['name'] = primary_artist
            entry_a['count'] = int(entry_a.get('count', 0)) + 1
            rec['artists'][a_key] = entry_a

        s_key = f'{primary_artist.lower()}::{clean_title.lower()}'
        entry_s = rec['songs'].get(s_key) or {
            'title': clean_title,
            'artist': clean_artist,
            'count': 0,
            'source': source,
        }
        entry_s['title'] = clean_title
        entry_s['artist'] = clean_artist
        entry_s['count'] = int(entry_s.get('count', 0)) + 1
        entry_s['source'] = source
        rec['songs'][s_key] = entry_s

        rec['total_plays'] = int(rec.get('total_plays', 0)) + 1
        rec['last_song'] = {
            'title': clean_title,
            'artist': clean_artist,
            'source': source,
            'at': _now_iso(),
        }
        _save_post_music(uid, rec)
        return True


def save_manual_music_prefs(tg_id, groups_text='', song_text=''):
    rec = _load_post_music(tg_id)
    raw_groups = [g.strip()[:50] for g in _re.split(r'[,\r\n]+', groups_text or '') if g.strip()]
    dedup_groups = []
    seen = set()
    for g in raw_groups:
        if g.lower() not in seen:
            seen.add(g.lower())
            dedup_groups.append(g)
        if len(dedup_groups) >= 5:
            break
    rec['manual_groups'] = dedup_groups
    rec['manual_song'] = (song_text or '').strip()[:100]
    _save_post_music(tg_id, rec)
    return rec


def clear_auto_music_stats(tg_id):
    rec = _load_post_music(tg_id)
    rec['artists'] = {}
    rec['songs'] = {}
    rec['total_plays'] = 0
    rec['last_song'] = None
    _save_post_music(tg_id, rec)
    return rec


def clear_hashtag_post_stats(tg_id):
    uid = int(tg_id)
    wk = _current_week_key()
    mk = _current_act_month_key()
    base_wp = int(_get_wallet_week_posts_map(wk).get(uid, 0) or 0)
    base_mp = int(_get_wallet_month_posts_map(mk).get(uid, 0) or 0)
    with _locked_setting_tx(f'postmusic:{uid}'):
        rec = _load_post_music(uid)
        rec['posts_total'] = {k: 0 for k in POST_HASHTAG_KEYS}
        rec['posts_month'] = {k: 0 for k in POST_HASHTAG_KEYS}
        rec['posts_week'] = {k: 0 for k in POST_HASHTAG_KEYS}
        rec['recent_dedup'] = [t for t in (rec.get('recent_dedup') or []) if not str(t).startswith(('mg:', 'msg:'))]
        rec['cleared_week_key'] = wk
        rec['wallet_posts_baseline'] = base_wp
        rec['cleared_month_key'] = mk
        rec['wallet_month_posts_baseline'] = base_mp
        _save_post_music(uid, rec)
        return rec


def staff_adjust_hashtag_posts(target_tg_id, tag='ig', delta=1, actor_tg_id=0, actor_label='', note=''):
    """Suma o ajusta manualmente posts de la semana/mes para una Idol (retroactivo o corrección Staff)."""
    uid = int(target_tg_id or 0)
    if not uid:
        return None
    norm_tag = str(tag or 'ig').strip().lower()
    if norm_tag not in POST_HASHTAG_KEYS:
        norm_tag = 'ig'
    try:
        chg = int(delta)
    except (TypeError, ValueError):
        chg = 1
    if chg == 0:
        return None

    wk = _current_week_key()
    mk = _current_act_month_key()
    cur_wp = int(_get_wallet_week_posts_map(wk).get(uid, 0) or 0) if chg < 0 else 0
    cur_mp = int(_get_wallet_month_posts_map(mk).get(uid, 0) or 0) if chg < 0 else 0
    with _locked_setting_tx(f'postmusic:{uid}'):
        rec = _load_post_music(uid)
        for bucket in ('posts_week', 'posts_month', 'posts_total'):
            cur = int(rec[bucket].get(norm_tag, 0) or 0)
            rec[bucket][norm_tag] = max(0, cur + chg)
        if chg < 0:
            rec['cleared_week_key'] = wk
            rec['wallet_posts_baseline'] = cur_wp
            rec['cleared_month_key'] = mk
            rec['wallet_month_posts_baseline'] = cur_mp
        _save_post_music(uid, rec)

    if chg > 0:
        try:
            record_group_activity(uid, is_group_msg=False)
        except Exception:
            pass

    try:
        AdminAuditLog.objects.create(
            admin_tg_id=int(actor_tg_id or 0),
            action='ADJUST_POST_COUNT',
            target_tg_id=uid,
            details=f"{'+' if chg > 0 else ''}{chg} post(s) #{norm_tag.capitalize()}" + (f" · {note}" if note else ""),
        )
    except Exception:
        pass
    return rec


def _effective_wallet_week_posts(rec, wallet_pv, week_key):
    wp_v = int(wallet_pv or 0)
    if wp_v <= 0:
        return 0
    if isinstance(rec, dict) and rec.get('cleared_week_key') == week_key:
        base = int(rec.get('wallet_posts_baseline', 0) or 0)
        return max(0, wp_v - base)
    return wp_v


def _effective_wallet_month_posts(rec, wallet_mpv, month_key):
    mp_v = int(wallet_mpv or 0)
    if mp_v <= 0:
        return 0
    if isinstance(rec, dict) and rec.get('cleared_month_key') == month_key:
        base = int(rec.get('wallet_month_posts_baseline', 0) or 0)
        return max(0, mp_v - base)
    return mp_v


def _get_wallet_week_posts_map(week_key=None):
    wk = week_key or _current_week_key()
    raw = _get_json('celestia_stars_wallets_v1', {})
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k_uid, w in raw.items():
        if not str(k_uid).isdigit() or not isinstance(w, dict):
            continue
        if w.get('week_key') != wk:
            continue
        wc = w.get('week_counts') if isinstance(w.get('week_counts'), dict) else {}
        pv = int(wc.get('posts_valid', 0) or 0)
        if pv > 0:
            out[int(k_uid)] = pv
    return out


def _get_wallet_month_posts_map(month_key=None):
    mk = month_key or _current_act_month_key()
    wk = _current_week_key()
    raw = _get_json('celestia_stars_wallets_v1', {})
    if not isinstance(raw, dict):
        return {}
    mm = mk.split('-', 1)[1] if '-' in mk else ''
    out = {}
    for k_uid, w in raw.items():
        if not str(k_uid).isdigit() or not isinstance(w, dict):
            continue
        w_mk = w.get('month_key') or ''
        mc = w.get('month_counts') if (w_mk == mk and isinstance(w.get('month_counts'), dict)) else {}
        mpv = int(mc.get('posts_valid', 0) or 0)
        if w.get('week_key') == wk:
            wc = w.get('week_counts') if isinstance(w.get('week_counts'), dict) else {}
            mpv = max(mpv, int(wc.get('posts_valid', 0) or 0))
        if w_mk == mk:
            hist_cnt = 0
            for h in (w.get('history') or []):
                if not isinstance(h, dict):
                    continue
                lbl = str(h.get('label') or '')
                if not lbl.startswith(('Post publicado', 'Antojo #Colab')):
                    continue
                h_mk = str(h.get('month_key') or '')
                if h_mk:
                    if h_mk == mk:
                        hist_cnt += 1
                elif mm:
                    d_str = str(h.get('date') or '').strip()
                    if f"/{mm} " in d_str or d_str.endswith(f"/{mm}"):
                        hist_cnt += 1
            mpv = max(mpv, hist_cnt)
        if mpv > 0:
            out[int(k_uid)] = mpv
    return out


def get_member_profile_summary(tg_id):
    """Devuelve resumen listo para /perfil y para el Portal (posts por hashtag + top música)."""
    uid = int(tg_id)
    rec = _load_post_music(uid)
    top_artists = sorted(
        rec['artists'].values(),
        key=lambda x: (-int(x.get('count', 0)), x.get('name', '').lower())
    )[:5]
    top_songs = sorted(
        rec['songs'].values(),
        key=lambda x: (-int(x.get('count', 0)), x.get('title', '').lower())
    )[:5]

    max_artist_count = int(top_artists[0]['count']) if top_artists else 1
    for item in top_artists:
        item['pct'] = max(12, min(100, int(round((int(item.get('count', 0)) / max(1, max_artist_count)) * 100))))

    posts_total = dict(rec['posts_total'])
    posts_month = dict(rec['posts_month'])
    posts_week = dict(rec['posts_week'])
    total_posts_all = sum(int(posts_total.get(k, 0)) for k in POST_HASHTAG_KEYS)
    month_posts_all = sum(int(posts_month.get(k, 0)) for k in POST_HASHTAG_KEYS)
    week_posts_all = sum(int(posts_week.get(k, 0)) for k in POST_HASHTAG_KEYS)

    week_key = _current_week_key()
    month_key = _current_act_month_key()
    w_pv = _effective_wallet_week_posts(rec, _get_wallet_week_posts_map(week_key).get(uid, 0), week_key)
    if w_pv > week_posts_all:
        diff = w_pv - week_posts_all
        posts_week['ig'] = int(posts_week.get('ig', 0)) + diff
        posts_month['ig'] = int(posts_month.get('ig', 0)) + diff
        posts_total['ig'] = int(posts_total.get('ig', 0)) + diff
        week_posts_all = w_pv
        month_posts_all += diff
        total_posts_all += diff

    m_pv = _effective_wallet_month_posts(rec, _get_wallet_month_posts_map(month_key).get(uid, 0), month_key)
    if m_pv > month_posts_all:
        m_diff = m_pv - month_posts_all
        posts_month['ig'] = int(posts_month.get('ig', 0)) + m_diff
        posts_total['ig'] = int(posts_total.get('ig', 0)) + m_diff
        month_posts_all = m_pv
        total_posts_all += m_diff

    return {
        'tg_id': uid,
        'posts_total': posts_total,
        'posts_month': posts_month,
        'posts_week': posts_week,
        'total_posts_all': total_posts_all,
        'month_posts_all': month_posts_all,
        'week_posts_all': week_posts_all,
        'top_artists': top_artists,
        'top_song': top_songs[0] if top_songs else None,
        'top_songs': top_songs,
        'total_plays': int(rec.get('total_plays', 0)),
        'last_song': rec.get('last_song'),
        'manual_groups': rec.get('manual_groups') or [],
        'manual_groups_csv': ', '.join(rec.get('manual_groups') or []),
        'manual_song': rec.get('manual_song') or '',
    }


def get_all_post_music_map():
    """Carga en UNA sola consulta SQL los posts por hashtag y gustos musicales de todos los miembros."""
    week_key = _current_week_key()
    month_key = _current_act_month_key()
    wallet_week_posts = _get_wallet_week_posts_map(week_key)
    wallet_month_posts = _get_wallet_month_posts_map(month_key)
    result = {}
    for row in KingdomSetting.objects.filter(key__startswith='postmusic:'):
        try:
            uid = int(row.key.split(':', 1)[1])
            rec = json.loads(row.value)
        except Exception:
            continue
        posts_total = dict(rec.get('posts_total') or {k: 0 for k in POST_HASHTAG_KEYS})
        raw_pw = dict(rec.get('posts_week') or {}) if isinstance(rec.get('posts_week'), dict) else {}
        raw_pm = dict(rec.get('posts_month') or {}) if isinstance(rec.get('posts_month'), dict) else {}
        upd_dt = _parse_iso(rec.get('updated_at'))
        upd_in_cur_month = bool(upd_dt and _month_key_for_dt(upd_dt) == month_key)

        posts_week = dict(raw_pw) if rec.get('week_key') == week_key else {k: 0 for k in POST_HASHTAG_KEYS}
        if rec.get('month_key') == month_key and raw_pm:
            posts_month = dict(raw_pm)
        elif not rec.get('month_key') and sum(int(raw_pm.get(k, 0) or 0) for k in POST_HASHTAG_KEYS) > 0 and upd_in_cur_month:
            posts_month = {k: int(raw_pm.get(k, 0) or 0) for k in POST_HASHTAG_KEYS}
        elif not rec.get('month_key') and (rec.get('week_key') == week_key or upd_in_cur_month):
            posts_month = {k: int(raw_pw.get(k, 0) or 0) for k in POST_HASHTAG_KEYS}
        else:
            posts_month = {k: 0 for k in POST_HASHTAG_KEYS}

        w_posts = sum(int(posts_week.get(k, 0)) for k in POST_HASHTAG_KEYS)
        m_posts = sum(int(posts_month.get(k, 0)) for k in POST_HASHTAG_KEYS)
        t_posts = sum(int(posts_total.get(k, 0)) for k in POST_HASHTAG_KEYS)
        wp_v = _effective_wallet_week_posts(rec, wallet_week_posts.get(uid, 0), week_key)
        if wp_v > w_posts:
            diff = wp_v - w_posts
            posts_week['ig'] = int(posts_week.get('ig', 0)) + diff
            posts_month['ig'] = int(posts_month.get('ig', 0)) + diff
            posts_total['ig'] = int(posts_total.get('ig', 0)) + diff
            w_posts = wp_v
            m_posts += diff
            t_posts += diff

        mp_v = _effective_wallet_month_posts(rec, wallet_month_posts.get(uid, 0), month_key)
        if mp_v > m_posts:
            m_diff = mp_v - m_posts
            posts_month['ig'] = int(posts_month.get('ig', 0)) + m_diff
            posts_total['ig'] = int(posts_total.get('ig', 0)) + m_diff
            m_posts = mp_v
            t_posts += m_diff

        artists_dict = rec.get('artists') or {}
        songs_dict = rec.get('songs') or {}
        top_artist = ''
        if artists_dict:
            best_a = max(artists_dict.values(), key=lambda x: int(x.get('count', 0)))
            top_artist = best_a.get('name', '')
        top_song = ''
        if songs_dict:
            best_s = max(songs_dict.values(), key=lambda x: int(x.get('count', 0)))
            top_song = best_s.get('title', '')
        manual_groups_list = rec.get('manual_groups') or []
        manual_groups_csv = ', '.join(manual_groups_list) if isinstance(manual_groups_list, list) else str(manual_groups_list or '')
        manual_song = rec.get('manual_song') or ''
        result[uid] = {
            'posts_total': posts_total,
            'posts_month': posts_month,
            'posts_week': posts_week,
            'total_posts': t_posts,
            'month_posts': m_posts,
            'week_posts': w_posts,
            'fav_artist': top_artist or manual_groups_csv,
            'fav_track': top_song or manual_song,
        }
    wallet_only_uids = set(wallet_week_posts.keys()) | set(wallet_month_posts.keys())
    for uid_w in wallet_only_uids:
        if uid_w not in result:
            wp_v = int(wallet_week_posts.get(uid_w, 0) or 0)
            mp_v = max(wp_v, int(wallet_month_posts.get(uid_w, 0) or 0))
            if mp_v > 0:
                result[uid_w] = {
                    'posts_total': {'ig': mp_v, 'of': 0, 'hot': 0, 'antojo': 0},
                    'posts_month': {'ig': mp_v, 'of': 0, 'hot': 0, 'antojo': 0},
                    'posts_week': {'ig': wp_v, 'of': 0, 'hot': 0, 'antojo': 0},
                    'total_posts': mp_v,
                    'month_posts': mp_v,
                    'week_posts': wp_v,
                    'fav_artist': '',
                    'fav_track': '',
                }
    return result




# ==============================================================================
# 12. RANKING SEMANAL, CONFESIONES ANÓNIMAS Y DINÁMICAS DE ROL (/reto /verdad /ship)
# ==============================================================================

def get_weekly_leaderboard(limit=10):
    """
    Calcula los Rankings de Celestia combinando:
    - Publicaciones por hashtag de la semana (#Ig, #Of, #Hot, #Antojo)
    - Top de mensajes en el grupo: Semanal (lunes), Mensual (día 1) y General (sin límite)
    - Personajes Idol asociados al miembro
    """
    from django.core.cache import cache as _lbcache
    _lb_key = f'celestia_weekly_lb_v2:{limit}'
    _cached_lb = _lbcache.get(_lb_key)
    if _cached_lb is not None:
        return _cached_lb
    from core.models import UserProfile, UserRole
    from idols.models import IdolProfile

    week_key = _current_week_key()
    month_key = _current_act_month_key()
    month_label = _format_month_label_es(month_key)
    profiles_map = {p.telegram_user_id: p for p in UserProfile.objects.all()}
    roles_map = {r.telegram_id: r for r in UserRole.objects.all()}
    idols_by_tg = {}
    for idl in IdolProfile.objects.all().order_by('stage_name'):
        idols_by_tg.setdefault(idl.telegram_user_id, []).append(
            f"{idl.stage_name} ({idl.group})" if idl.group else idl.stage_name
        )

    post_map = {}
    for row in KingdomSetting.objects.filter(key__startswith='postmusic:'):
        try:
            uid = int(row.key.split(':', 1)[1])
            rec = json.loads(row.value)
            pw = rec.get('posts_week') if rec.get('week_key') == week_key else {k: 0 for k in POST_HASHTAG_KEYS}
            pt = rec.get('posts_total') or {k: 0 for k in POST_HASHTAG_KEYS}
            post_map[uid] = {'week': pw, 'total': pt}
        except Exception:
            continue

    act_map = {}
    for row in KingdomSetting.objects.filter(key__startswith='activity:'):
        try:
            rec = json.loads(row.value)
            uid = int(rec.get('tg_id'))
            act_map[uid] = rec
        except Exception:
            continue

    candidate_ids = set(roles_map.keys()) | set(idols_by_tg.keys())

    top_posts = []
    top_chat_week = []
    top_chat_month = []
    top_chat_total = []

    for uid in candidate_ids:
        prof = profiles_map.get(uid)
        act = act_map.get(uid, {})
        raw_u = (act.get('username') or '').strip()
        if raw_u and not raw_u.startswith('@'):
            raw_u = f"@{raw_u}"
        handle = (
            (prof.username if prof and prof.username else '')
            or raw_u
            or act.get('first_name')
            or f"Miembro_{str(uid)[-4:]}"
        )
        idol_list = idols_by_tg.get(uid, [])
        idol_label = ', '.join(idol_list) if idol_list else ''

        pm = post_map.get(uid, {'week': {k: 0 for k in POST_HASHTAG_KEYS}, 'total': {k: 0 for k in POST_HASHTAG_KEYS}})
        pw = pm['week']
        pt = pm['total']
        w_ig = int(pw.get('ig', 0))
        w_of = int(pw.get('of', 0))
        w_hot = int(pw.get('hot', 0))
        w_ant = int(pw.get('antojo', 0))
        w_sum = w_ig + w_of + w_hot + w_ant
        t_sum = sum(int(pt.get(k, 0)) for k in POST_HASHTAG_KEYS)

        msg_w = int(act.get('msg_week', 0)) if act.get('week_key') == week_key else 0
        msg_m = _effective_msg_month(act, week_key=week_key, month_key=month_key)
        msg_t = int(act.get('msg_total', 0))

        if w_sum > 0 or t_sum > 0:
            top_posts.append({
                'tg_id': uid,
                'handle': handle,
                'idol_label': idol_label,
                'week_total': w_sum,
                'all_total': t_sum,
                'ig': w_ig,
                'of': w_of,
                'hot': w_hot,
                'antojo': w_ant,
            })

        row_chat = {
            'tg_id': uid,
            'handle': handle,
            'idol_label': idol_label,
            'msg_week': msg_w,
            'msg_month': msg_m,
            'msg_total': msg_t,
        }
        if msg_w > 0:
            top_chat_week.append(row_chat)
        if msg_m > 0:
            top_chat_month.append(row_chat)
        if msg_t > 0:
            top_chat_total.append(row_chat)

    top_posts.sort(key=lambda x: (-x['week_total'], -x['all_total'], x['handle'].lower()))
    top_chat_week.sort(key=lambda x: (-x['msg_week'], -x['msg_month'], -x['msg_total'], x['handle'].lower()))
    top_chat_month.sort(key=lambda x: (-x['msg_month'], -x['msg_total'], x['handle'].lower()))
    top_chat_total.sort(key=lambda x: (-x['msg_total'], -x['msg_month'], x['handle'].lower()))

    _lb_res = {
        'week_key': week_key,
        'month_key': month_key,
        'month_label': month_label,
        'top_posts': top_posts[:limit],
        'top_chat': top_chat_week[:limit],
        'top_chat_week': top_chat_week[:limit],
        'top_chat_month': top_chat_month[:limit],
        'top_chat_total': top_chat_total[:limit],
    }
    _lbcache.set(_lb_key, _lb_res, timeout=25)
    return _lb_res


def build_ranking_message_payload(period='week', limit=10, app_btn_url=''):
    """Construye la tarjeta HTML + teclado interactivo para Top Semanal, Mensual, General y Posts."""
    import html as py_html
    p_clean = str(period or 'week').strip().lower()
    if p_clean not in ('week', 'month', 'total', 'posts'):
        p_clean = 'week'
    lb = get_weekly_leaderboard(limit=limit)
    medals = ['🥇', '🥈', '🥉', '4️⃣', '5️⃣', '6️⃣', '7️⃣', '8️⃣', '9️⃣', '🔟']
    sep = "────────────"

    if p_clean == 'posts':
        lines = [
            f"📸 <b>TOP PUBLICACIONES — CELESTIA ({lb['week_key']})</b>",
            sep,
            "<i>#Ig · #Of · #Hot · #Antojo (esta semana)</i>",
            "",
        ]
        items = lb.get('top_posts') or []
        if items:
            for idx, item in enumerate(items[:limit]):
                m_icon = medals[idx] if idx < len(medals) else f"{idx+1}."
                idl_txt = f" — <i>{py_html.escape(item['idol_label'])}</i>" if item.get('idol_label') else ""
                lines.append(
                    f"{m_icon} <b>{py_html.escape(item['handle'])}</b>{idl_txt}\n"
                    f"    ✨ <b>{item['week_total']} sem</b> <i>(total: {item['all_total']})</i> · "
                    f"📸{item['ig']} 💎{item['of']} 🔥{item['hot']} 🍓{item['antojo']}"
                )
        else:
            lines.append("<i>Aún no hay publicaciones registradas con hashtags esta semana.</i>")
    elif p_clean == 'month':
        lines = [
            f"🗓️ <b>TOP MENSAJES MENSUAL — {py_html.escape(lb['month_label'].upper())}</b>",
            sep,
            "<i>Se reinicia automáticamente el día 1 de cada mes.</i>",
            "",
        ]
        items = lb.get('top_chat_month') or []
        if items:
            for idx, item in enumerate(items[:limit]):
                m_icon = medals[idx] if idx < len(medals) else f"{idx+1}."
                idl_txt = f" ({py_html.escape(item['idol_label'])})" if item.get('idol_label') else ""
                lines.append(
                    f"{m_icon} <b>{py_html.escape(item['handle'])}</b>{idl_txt} — "
                    f"<b>{item['msg_month']} msgs</b> <i>(sem: {item['msg_week']} · total: {item['msg_total']})</i>"
                )
        else:
            lines.append("<i>Sin mensajes registrados este mes todavía.</i>")
    elif p_clean == 'total':
        lines = [
            "🏆 <b>TOP MENSAJES GENERAL — HISTÓRICO SIN LÍMITE</b>",
            sep,
            "<i>Acumulado histórico permanente (nunca se reinicia).</i>",
            "",
        ]
        items = lb.get('top_chat_total') or []
        if items:
            for idx, item in enumerate(items[:limit]):
                m_icon = medals[idx] if idx < len(medals) else f"{idx+1}."
                idl_txt = f" ({py_html.escape(item['idol_label'])})" if item.get('idol_label') else ""
                lines.append(
                    f"{m_icon} <b>{py_html.escape(item['handle'])}</b>{idl_txt} — "
                    f"<b>{item['msg_total']} msgs</b> <i>(mes: {item['msg_month']} · sem: {item['msg_week']})</i>"
                )
        else:
            lines.append("<i>Sin mensajes históricos registrados todavía.</i>")
    else:
        lines = [
            f"📅 <b>TOP MENSAJES SEMANAL — CELESTIA ({lb['week_key']})</b>",
            sep,
            "<i>Se reinicia automáticamente cada lunes.</i>",
            "",
        ]
        items = lb.get('top_chat_week') or []
        if items:
            for idx, item in enumerate(items[:limit]):
                m_icon = medals[idx] if idx < len(medals) else f"{idx+1}."
                idl_txt = f" ({py_html.escape(item['idol_label'])})" if item.get('idol_label') else ""
                lines.append(
                    f"{m_icon} <b>{py_html.escape(item['handle'])}</b>{idl_txt} — "
                    f"<b>{item['msg_week']} msgs</b> <i>(mes: {item['msg_month']} · total: {item['msg_total']})</i>"
                )
        else:
            lines.append("<i>Sin mensajes registrados esta semana todavía.</i>")

    def _lbl(code, text):
        return f"• {text} •" if p_clean == code else text

    kb = [
        [
            {'text': _lbl('week', '📅 Semana'), 'callback_data': 'top_tab:week'},
            {'text': _lbl('month', '🗓️ Mes'), 'callback_data': 'top_tab:month'},
            {'text': _lbl('total', '🏆 General'), 'callback_data': 'top_tab:total'},
        ],
        [
            {'text': _lbl('posts', '📸 Top Posts Idols'), 'callback_data': 'top_tab:posts'},
        ],
    ]
    if app_btn_url:
        kb[1].append({'text': '✨ Ver en App', 'url': app_btn_url})
    return "\n".join(lines), kb


def create_confession(sender_tg_id, text, target_to='', is_anonymous=True, sender_handle=''):
    """Guarda una confesión o carta (anónima o firmada) en Celestia."""
    seq = int(KingdomSetting.get_val('celestia_confession_seq', '0') or '0') + 1
    KingdomSetting.set_val('celestia_confession_seq', str(seq))
    item = {
        'id': seq,
        'tg_id': int(sender_tg_id) if str(sender_tg_id).isdigit() else 0,
        'sender_handle': '' if is_anonymous else (sender_handle or '').strip()[:64],
        'is_anonymous': bool(is_anonymous),
        'target_to': (target_to or '').strip()[:80],
        'text': (text or '').strip()[:700],
        'created_at': _now_iso(),
    }
    _set_json(f"confession:{seq:05d}", item)
    return item


def list_confessions(limit=25):
    items = []
    for row in KingdomSetting.objects.filter(key__startswith='confession:'):
        try:
            items.append(json.loads(row.value))
        except Exception:
            continue
    items.sort(key=lambda x: int(x.get('id', 0)), reverse=True)
    return items[:limit]


ROLEPLAY_RETOS_BY_LEVEL = {
    'suave': [
        "Subir una publicación #Ig mostrando qué está haciendo tu personaje en este exacto momento.",
        "Dedicarle una canción con @DeezerMusicBot a la primera persona que responda a este mensaje.",
        "Publicar un #Antojo confesando el gusto culposo o cita ideal de tu personaje.",
        "Compartir con @VoiceShazamBot o @DeezerMusicBot la canción que define el mood de tu personaje hoy.",
        "Confesar en rol cuál fue tu primera impresión del personaje que tienes justo arriba en el chat.",
        "Mandar un halago sincero en rol a alguien que no sea tu pareja o dúo habitual.",
    ],
    'picante': [
        "Enviar una nota o mensaje en rol coqueteando sutilmente con la última persona que habló en el chat.",
        "Subir un post #Of o #Hot con una indirecta para alguien del grupo sin decir su nombre.",
        "Escribir en 3 líneas cómo reaccionaría tu Idol si se quedara encerrada/o en un ascensor con la persona de arriba.",
        "Mandar una confesión anónima con /confesar dedicada a alguien del grupo.",
        "Hacer una historia o post #Ig etiquetando a otro personaje del grupo e invitándolo a salir esta noche.",
        "Susurrar en rol una frase que haga sonrojar a la primera persona que reaccione a este mensaje.",
    ],
    'extremo': [
        "Usar /seducir o /acorralar con la última persona que escribió en el chat y sostener la escena por 2 mensajes.",
        "Publicar un #Hot o #Antojo confesando la fantasía de rol más atrevida que todavía no te animas a pedir.",
        "Proponerle una cita secreta a medianoche a alguien del chat mencionándolo directamente (sin rodeos).",
        "Escribir un mensaje de voz o párrafo en rol describiendo un encuentro prohibido tras bambalinas en Celestia.",
        "Hacer /ship con tu crush secreto del grupo en público y si sale +70%, invitarlo a abrir rol.",
        "Confesar en el chat a qué dos personas del grupo te llevarías a una suite VIP sin mirar atrás.",
    ],
}

ROLEPLAY_VERDADES_BY_LEVEL = {
    'suave': [
        "¿Con qué Idol o miembro de Celestia tendría tu personaje una cita secreta a medianoche?",
        "Si tu personaje tuviera que elegir a alguien del chat como su cómplice para escaparse de su agencia, ¿a quién elegiría?",
        "¿Qué canción del grupo describiría la tensión entre tu personaje y la última persona con la que roleó?",
        "Si tu personaje pudiera leerle la mente a una sola persona de Celestia por 5 minutos, ¿a quién elegiría?",
        "¿Cuál ha sido el momento o interacción favorita de tu personaje desde que entró a Celestia?",
        "¿A qué personaje del grupo le pedirías ayuda a las 3 AM sin dudarlo?",
    ],
    'picante': [
        "¿Cuál es el secreto más grande que tu personaje aún no le ha contado a nadie en el grupo?",
        "¿Qué publicación #Hot o #Of del grupo le llamó más la atención a tu personaje esta semana?",
        "¿Tu personaje se enamoraría primero por atracción o por peligro? ¿Y de quién del grupo sospecharía?",
        "Del 1 al 10, ¿qué tan celoso/a es tu personaje cuando alguien más le comenta los posts a su interés?",
        "¿Qué haría tu personaje si recibiera una confesión anónima en el buzón de Celestia esta noche?",
        "¿Con quién del grupo tienes pendiente un rol que sabes que terminaría subiendo la temperatura?",
    ],
    'extremo': [
        "Si tuvieras que pasar 24 horas encerrado/a en el Cuarto Rojo con alguien del chat, ¿a quién elegirías y por qué?",
        "¿Cuál ha sido el rol más intenso o inolvidable que has tenido en Celestia hasta hoy?",
        "Nombra a la persona del grupo con la que tu personaje rompería todas las reglas de su agencia sin pensarlo.",
        "¿Alguna vez mandaste un #Antojo o #Hot esperando que alguien específico del grupo lo leyera? Di su inicial.",
        "Si Dispatch filtrara una foto comprometedora tuya mañana, ¿con quién del grupo preferirías que te atraparan?",
        "¿Qué es lo primero que haría tu personaje si su crush del grupo tocara a la puerta de su suite a medianoche?",
    ],
}

ROLEPLAY_RETOS = [p for arr in ROLEPLAY_RETOS_BY_LEVEL.values() for p in arr]
ROLEPLAY_VERDADES = [p for arr in ROLEPLAY_VERDADES_BY_LEVEL.values() for p in arr]

SHIP_SCENARIOS = [
    "Se cruzan en el backstage después de un show y ninguno quiere ser el primero en irse.",
    "Una lluvia inesperada en Seúl los obliga a compartir paraguas y un café a medianoche.",
    "Quedan atrapados en el elevador VIP del hotel justo antes de una gala de Celestia.",
    "Intercambian miradas durante toda la fiesta hasta que se escapan juntos a la terraza.",
    "Dispatch los fotografía saliendo del mismo estudio a las 2:00 AM y tienen que fingir que solo ensayaban.",
    "Una apuesta en el chat termina en una cita secreta que ninguno quiere admitir que disfrutó.",
]


def get_random_roleplay_prompt(kind='reto', level='all'):
    import random as _rnd
    lvl = str(level or 'all').strip().lower()
    src_map = ROLEPLAY_VERDADES_BY_LEVEL if kind == 'verdad' else ROLEPLAY_RETOS_BY_LEVEL
    if lvl in src_map:
        return _rnd.choice(src_map[lvl])
    pool = ROLEPLAY_VERDADES if kind == 'verdad' else ROLEPLAY_RETOS
    return _rnd.choice(pool)


def build_ship_name(name_a, name_b):
    """Genera un nombre combinado divertido tipo ship K-Pop a partir de dos nombres o handles."""
    def _clean_core(raw):
        s = re.sub(r'\([^)]*\)', '', str(raw or '')).split('·')[0].strip().lstrip('@')
        s = re.sub(r'[^A-Za-z0-9áéíóúñÁÉÍÓÚÑ]+', '', s)
        return s or 'Celestia'

    ca = _clean_core(name_a)
    cb = _clean_core(name_b)
    cut_a = max(2, min(len(ca), (len(ca) + 1) // 2))
    cut_b = max(1, len(cb) // 2)
    part_a = ca[:cut_a]
    part_b = cb[cut_b:] if len(cb) > 2 else cb
    combo = (part_a + part_b).strip()
    if len(combo) < 3:
        combo = (ca[:3] + cb[-3:]).strip()
    return combo[0].upper() + combo[1:].lower() if combo else 'CelestiaShip'


def calculate_ship_compatibility(name_a, name_b):
    """Calcula compatibilidad determinista por semana, nombre de ship y escenario sugerido."""
    import hashlib as _hl
    a = (name_a or 'Persona A').strip()
    b = (name_b or 'Persona B').strip()
    pair_sorted = sorted([a.lower(), b.lower()])
    seed_str = f"{pair_sorted[0]}::{pair_sorted[1]}::{_current_week_key()}"
    digest = _hl.sha256(seed_str.encode('utf-8')).hexdigest()
    pct = 35 + (int(digest[:6], 16) % 66)  # 35% a 100%

    filled = max(1, min(10, int(round(pct / 10))))
    bar = "💖" * filled + "🖤" * (10 - filled)

    if pct >= 90:
        verdict = "🔥 Destino escrito en las estrellas: química explosiva e imposible de ocultar en Celestia."
    elif pct >= 75:
        verdict = "💘 Tensión magnética: miradas en los pasillos, canciones dedicadas y citas clandestinas."
    elif pct >= 55:
        verdict = "✨ Conexión intrigante: empiezan como amigos o rivales, pero una chispa cambia todo."
    else:
        verdict = "🌙 Amor-odio peligroso: polos opuestos que chocan, pero no pueden dejar de mirarse."

    scen_idx = int(digest[6:10], 16) % len(SHIP_SCENARIOS)
    return {
        'name_a': a,
        'name_b': b,
        'ship_name': build_ship_name(a, b),
        'pct': pct,
        'bar': bar,
        'verdict': verdict,
        'scenario': SHIP_SCENARIOS[scen_idx],
    }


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


def get_access_denied_context(tg_id):
    from django.conf import settings as _s
    interview_link = getattr(_s, 'TELEGRAM_INTERVIEW_GROUP_URL', 'https://t.me/')
    interview_status = ''
    approved_invite_url = ''
    try:
        uid = int(tg_id)
        iv = get_interview(uid)
        if iv:
            interview_status = iv.get('status', '')
            approved_invite_url = iv.get('invite_url', '') or ''
            if interview_status == 'approved' and not approved_invite_url:
                gid_cfg = getattr(_s, 'TELEGRAM_GROUP_ID', None)
                if gid_cfg:
                    from core.telegram_notify import create_chat_invite_link as _mk_inv
                    lres = _mk_inv(gid_cfg, f"Celestia {uid}", creates_join_request=False, member_limit=1)
                    if lres.get('ok'):
                        approved_invite_url = (lres.get('result') or {}).get('invite_link', '')
                        if approved_invite_url:
                            resolve_interview(
                                uid,
                                'approved',
                                reviewer=iv.get('reviewer', ''),
                                staff_note=iv.get('staff_note', ''),
                                invite_url=approved_invite_url,
                            )
    except Exception:
        pass
    return {
        'tg_id': tg_id,
        'interview_url': interview_link,
        'interview_status': interview_status,
        'approved_invite_url': approved_invite_url,
        'hide_bottom_nav': True,
    }



# ==============================================================================
# 13. PAREJA DEL DÍA AUTOMÁTICA Y JUEGOS RANDOM DE CELESTIA
# ==============================================================================

DEFAULT_DAILY_COUPLE_CONFIG = {
    'enabled': True,
    'target_hour': '14:00',
    'topic_id': '',
    'last_auto_date': '',
}

DAILY_COUPLE_SCENARIOS = [
    "Cita clandestina a medianoche a orillas del río Han con café caliente y miradas que lo dicen todo.",
    "Exclusiva de Dispatch: fueron captados saliendo juntos del mismo camerino tras el ensayo general.",
    "Atrapados bajo la lluvia en Itaewon compartiendo un solo paraguas y un auricular cada uno.",
    "Cena privada en un rooftop de Gangnam: empezaron discutiendo en rol y terminaron a centímetros de besarse.",
    "Encerrados por accidente en el estudio de grabación: 2 horas a solas, luces bajas y tensión al 100%.",
    "Encuentro secreto en el Cuarto Rojo de Celestia: miradas cómplices y una promesa que nadie más conoce.",
    "Viaje improvisado de fin de semana a la isla de Jeju escapándose de sus agencias.",
    "Reto de miradas en plena fiesta VIP de Celestia que terminó a solas en el balcón.",
    "Compartiendo mesa en un bar oculto de Hongdae después de cruzarse toda la semana en el grupo.",
    "Sesión de fotos en pareja donde la química traspasó la cámara y dejó a todo el staff en silencio.",
]

DAILY_COUPLE_MISSIONS = [
    "Misión del día: Dedicarse una canción en el grupo con @DeezerMusicBot o responderse un mensaje en rol.",
    "Misión del día: Subir o dedicarse un #Ig o #Antojo etiquetando a su pareja del día.",
    "Misión del día: Escribir en el chat cuál sería su primera frase si se encontraran hoy a solas.",
    "Misión del día: Lanzarse un /reto o /verdad mutuamente en el grupo hoy.",
    "Misión del día: Mandarse una indirecta en el chat o en el buzón de /confesar.",
]

SPIN_BOTTLE_ACTIONS = [
    "darle un beso robado en rol o confesar qué es lo más atractivo de su personaje.",
    "dedicarle la próxima canción que ponga en el grupo o un post #Antojo.",
    "invitarle una cita nocturna en rol y describir en 2 líneas a dónde irían.",
    "hacerle una pregunta sin censura que la otra persona debe responder con la verdad.",
    "susurrarle al oído en rol algo que nadie más en Celestia debería escuchar.",
    "compartir una habitación en la próxima dinámica del grupo sin quejarse.",
    "confesar del 1 al 10 cuánta tensión habría si sus personajes se quedaran a solas.",
    "bailar una pieza lenta o un tema sensual juntos en medio de la pista de Celestia.",
]

DUEL_CATEGORIES = [
    ("Duelo de Tensión Visual en la Alfombra Roja", "miradas que cortan la respiración frente a las cámaras"),
    ("Batalla de Seducción en el Cuarto Rojo", "quién hace perder el control primero sin tocarse"),
    ("Duelo de Carisma en el Escenario Principal", "presencia escénica, baile y dominio total del público"),
    ("Reto de Resistencia a la Tentación", "quién aguanta más tiempo sin caer en la provocación del otro"),
    ("Competencia de Cita Perfecta en Seúl", "quién organiza la noche más inolvidable y peligrosa"),
    ("Duelo de Indirectas y Coqueteo Sutil", "quién deja sin palabras al otro con una sola frase"),
]

WEDDING_DESTINATIONS = [
    "una suite privada frente al mar en la isla de Jeju 🏝️",
    "un penthouse iluminado en el corazón de Gangnam 🥂",
    "un viaje nocturno por Tokio y Kioto bajo los cerezos 🌸",
    "una cabaña secreta en las montañas con chimenea y jacuzzi 🍷",
    "un yate privado recorriendo la costa de Busan a medianoche 🛥️",
    "una escapada VIP a París con reserva secreta para dos 🗼",
]

ORACLE_RESPONSES = [
    ("🔥 Sí rotundo", 96, "Las estrellas de Celestia y la tensión acumulada dicen que es inevitable. Va a pasar antes de lo que imaginas."),
    ("💘 Todo apunta a que sí", 84, "Hay miradas y señales claras. Si das el primer paso hoy, la respuesta será positiva."),
    ("✨ Muy probable, pero con peligro", 78, "La química está ahí, aunque ninguno de los dos quiera admitirlo en público todavía."),
    ("🌙 Secreto a voces", 72, "En el grupo ya varios lo sospechan... solo falta que alguien rompa el hielo esta noche."),
    ("🎲 Depende de tu próximo movimiento", 55, "El destino está 50/50: una confesión o un #Antojo a tiempo puede inclinar la balanza a tu favor."),
    ("🕵️ Misterio sin resolver", 45, "Hay demasiadas distracciones alrededor. Espera a que caiga la noche y vuelve a intentarlo."),
    ("⚡ Tensión prohibida", 64, "No debería pasar según las reglas... pero precisamente por eso ambos lo están pensando."),
    ("❄️ Por ahora no", 22, "El orgullo o la timidez están bloqueando el camino hoy. Mejor provocar un poco antes de lanzarte."),
    ("📸 Alerta de Dispatch", 88, "No solo va a pasar: los paparazzi de Celestia ya están preparando el titular de primera plana."),
    ("🎬 Escena de película", 91, "Se viene un rol inolvidable esta semana. Solo falta que alguien toque «Solicitar Rol» primero."),
    ("🥀 Drama en puerta", 68, "Habrá celos, indirectas en #Ig y una reconciliación todavía más intensa después."),
    ("🥂 Brindis asegurado", 82, "El universo VIP está de tu lado hoy: aprovecha el impulso y manda ese mensaje privado."),
    ("🔮 Giro inesperado", 59, "La persona que menos esperas va a sorprenderte en el chat antes de que termine el día."),
    ("💎 Puro magnetismo", 94, "Ni las agencias podrían frenar esta química. Si lo intentas hoy, sales ganando."),
]


def get_daily_couple_config():
    cfg = _get_json('celestia_daily_couple_cfg_v1', None)
    if not isinstance(cfg, dict):
        return dict(DEFAULT_DAILY_COUPLE_CONFIG)
    merged = dict(DEFAULT_DAILY_COUPLE_CONFIG)
    merged.update(cfg)
    return merged


def save_daily_couple_config(enabled=True, target_hour='14:00', topic_id=''):
    cfg = get_daily_couple_config()
    cfg['enabled'] = bool(enabled)
    raw_hr = (target_hour or '14:00').strip()
    try:
        parts = raw_hr.split(':')
        hh = max(0, min(23, int(parts[0])))
        mm = max(0, min(59, int(parts[1]))) if len(parts) > 1 else 0
        cfg['target_hour'] = f"{hh:02d}:{mm:02d}"
    except Exception:
        cfg['target_hour'] = '14:00'
    clean_tid = str(topic_id or '').strip()
    cfg['topic_id'] = clean_tid if clean_tid.isdigit() else ''
    _set_json('celestia_daily_couple_cfg_v1', cfg)
    return cfg


def get_group_participants_pool():
    """Obtiene la lista de miembros/Idols reales del grupo para sorteos y juegos random."""
    from core.models import UserProfile, UserRole
    from idols.models import IdolProfile

    profiles_map = {p.telegram_user_id: p for p in UserProfile.objects.all()}
    roles_map = {r.telegram_id: r for r in UserRole.objects.all() if not r.is_banned}
    idols_by_tg = {}
    all_idols_records = list(IdolProfile.objects.all().order_by('stage_name'))
    for idl in all_idols_records:
        label = f"{idl.stage_name} ({idl.group})" if idl.group else idl.stage_name
        idols_by_tg.setdefault(idl.telegram_user_id, []).append(label)

    act_map = {}
    for row in KingdomSetting.objects.filter(key__startswith='activity:'):
        try:
            rec = json.loads(row.value)
            uid = int(rec.get('tg_id'))
            act_map[uid] = rec
        except Exception:
            continue

    candidate_ids = set(roles_map.keys()) | set(idols_by_tg.keys())
    now_dt = timezone.now()
    active_cutoff = now_dt - timedelta(days=7)
    pool = []
    for uid in candidate_ids:
        r_obj = roles_map.get(uid)
        if r_obj is None and UserRole.objects.filter(telegram_id=uid, is_banned=True).exists():
            continue
        prof = profiles_map.get(uid)
        act = act_map.get(uid, {})
        handle = (
            (prof.username if prof and prof.username else '')
            or (act.get('username') if act.get('username') else '')
            or act.get('first_name')
            or f"Miembro_{str(uid)[-4:]}"
        )
        if handle and not handle.startswith('@') and not handle.startswith('Miembro_') and not handle.startswith('Noble_'):
            if not (' ' in handle):
                handle = f"@{handle}"
        idol_list = idols_by_tg.get(uid, [])
        idol_label = ', '.join(idol_list) if idol_list else ''
        if idol_label and handle:
            display = f"{idol_label} · {handle}"
            short_display = f"{idol_list[0]} ({handle})"
        elif idol_label:
            display = idol_label
            short_display = idol_list[0]
        else:
            display = handle
            short_display = handle
        last_dt = _parse_iso(act.get('last_msg_at')) or _parse_iso(act.get('last_seen'))
        is_recent = bool(
            (last_dt and last_dt >= active_cutoff)
            or int(act.get('msg_week') or 0) > 0
        )
        pool.append({
            'tg_id': uid,
            'handle': handle,
            'idol_label': idol_label,
            'display': display,
            'short': short_display,
            'is_active_recent': is_recent,
        })

    # Si un usuario tiene varias Idols o hay pocos usuarios únicos, expandir con Idols registradas individuales si hace falta para juegos de 2-3 personas
    if len(pool) < 3:
        existing_displays = {p['short'] for p in pool}
        for idl in all_idols_records:
            lbl = f"{idl.stage_name} ({idl.group})" if idl.group else idl.stage_name
            if lbl not in existing_displays:
                pool.append({
                    'tg_id': idl.telegram_user_id,
                    'handle': idl.get_display_owner(),
                    'idol_label': lbl,
                    'display': f"{lbl} · {idl.get_display_owner()}",
                    'short': lbl,
                    'is_active_recent': False,
                })
                existing_displays.add(lbl)

    return pool


def get_or_draw_daily_couple(force_new=False):
    """Obtiene la Pareja del Día actual o sortea una nueva si es un nuevo día (o si force_new=True)."""
    import random as _rnd
    today_str = timezone.localtime().strftime('%Y-%m-%d')
    current = _get_json('celestia_daily_couple_current_v1', None)
    if not force_new and isinstance(current, dict) and current.get('date') == today_str and current.get('person_a') and current.get('person_b'):
        return current

    picked = _pick_random_members(2, prefer_active=True)
    if len(picked) >= 2:
        p_a, p_b = picked[0], picked[1]
    elif len(picked) == 1:
        p_a = picked[0]
        p_b = {
            'tg_id': 0,
            'handle': '@AdmiradorSecreto',
            'idol_label': 'Crush Misterioso de Celestia',
            'display': 'Crush Misterioso de Celestia',
            'short': 'Crush Misterioso de Celestia',
        }
    else:
        p_a = {'tg_id': 0, 'handle': '@IdolA', 'idol_label': '', 'display': 'Idol Misteriosa A', 'short': 'Idol Misteriosa A'}
        p_b = {'tg_id': 0, 'handle': '@IdolB', 'idol_label': '', 'display': 'Idol Misteriosa B', 'short': 'Idol Misteriosa B'}

    pct = _rnd.randint(72, 100)
    filled = max(1, min(10, int(round(pct / 10))))
    bar = "💘" * filled + "🖤" * (10 - filled)
    scenario = _rnd.choice(DAILY_COUPLE_SCENARIOS)
    mission = _rnd.choice(DAILY_COUPLE_MISSIONS)

    couple = {
        'date': today_str,
        'date_pretty': timezone.localtime().strftime('%d/%m/%Y'),
        'person_a': p_a,
        'person_b': p_b,
        'pct': pct,
        'bar': bar,
        'scenario': scenario,
        'mission': mission,
        'blessings': [],
        'drawn_at': _now_iso(),
    }
    _set_json('celestia_daily_couple_current_v1', couple)
    return couple


def format_daily_couple_message(couple, is_auto=False):
    import html as _html
    pa = couple.get('person_a') or {}
    pb = couple.get('person_b') or {}
    name_a = _html.escape(pa.get('display') or pa.get('short') or 'Miembro A')
    name_b = _html.escape(pb.get('display') or pb.get('short') or 'Miembro B')
    bless_n = len(couple.get('blessings') or [])
    bless_line = f"\n❤️ <i>{bless_n} {'persona bendijo' if bless_n == 1 else 'personas bendijeron'} esta pareja hoy.</i>" if bless_n > 0 else ""
    header = "💘 <b>¡PAREJA OFICIAL DEL DÍA EN CELESTIA!</b> ✨" if is_auto else "💘 <b>PAREJA DEL DÍA — CELESTIA</b> ✨"
    return (
        f"{header}\n"
        f"📅 <i>{_html.escape(couple.get('date_pretty', couple.get('date', '')))}</i>\n"
        f"────────────\n\n"
        f"🌟 <b>{name_a}</b>\n"
        f"      💞  ×  💞\n"
        f"🌟 <b>{name_b}</b>\n\n"
        f"🔥 <b>Química del día:</b> <b>{couple.get('pct', 90)}%</b>\n"
        f"{couple.get('bar', '💘💘💘💘💘💘💘💘💘🖤')}\n\n"
        f"🎬 <b>Escenario de Rol</b>\n"
        f"<blockquote><i>«{_html.escape(couple.get('scenario', ''))}»</i></blockquote>\n\n"
        f"🎯 <b>{_html.escape(couple.get('mission', ''))}</b>{bless_line}"
    )


def build_daily_couple_payload(couple, is_auto=False):
    """Devuelve (texto_html, inline_keyboard) para la Pareja del Día con botón ❤️ Bendecir."""
    txt = format_daily_couple_message(couple, is_auto=is_auto)
    bless_n = len(couple.get('blessings') or [])
    d_key = str(couple.get('date') or timezone.localtime().strftime('%Y-%m-%d'))
    lbl = f"❤️ Bendecir pareja ({bless_n})" if bless_n > 0 else "❤️ Bendecir pareja"
    kb = [[{'text': lbl, 'callback_data': f"sg:dc:bless:{d_key}"}]]
    return txt, kb


def bless_daily_couple(voter_uid, target_date=None):
    """Registra/alterna la bendición de un miembro a la Pareja del Día actual."""
    uid_i = int(voter_uid or 0)
    with _locked_setting_tx('celestia_daily_couple_current_v1'):
        couple = _get_json('celestia_daily_couple_current_v1', None)
        if not isinstance(couple, dict):
            return None, False, "No hay Pareja del Día activa."
        if target_date and couple.get('date') != str(target_date):
            return couple, False, "Esta Pareja del Día ya es de una fecha anterior."
        bless = [int(x) for x in (couple.get('blessings') or []) if str(x).isdigit()]
        if uid_i in bless:
            bless.remove(uid_i)
            added = False
        else:
            bless.append(uid_i)
            added = True
        couple['blessings'] = bless[-120:]
        _set_json('celestia_daily_couple_current_v1', couple)
        return couple, added, ("❤️ ¡Bendijiste a la Pareja del Día!" if added else "Retiraste tu voto.")


def send_daily_couple_announcement(group_id, force_new=False, topic_id=None):
    from core.telegram_notify import send_telegram_msg
    if not group_id:
        return None, False
    cfg = get_daily_couple_config()
    couple = get_or_draw_daily_couple(force_new=force_new)
    use_topic = topic_id if topic_id is not None else cfg.get('topic_id', '')
    tid = int(use_topic) if (use_topic and str(use_topic).isdigit()) else None

    msg_html, kb_dc = build_daily_couple_payload(couple, is_auto=True)
    ok = send_telegram_msg(
        chat_id=group_id,
        text=msg_html,
        inline_keyboard=kb_dc,
        message_thread_id=tid,
        sync=True,
    )
    today_str = timezone.localtime().strftime('%Y-%m-%d')
    cfg['last_auto_date'] = today_str
    _set_json('celestia_daily_couple_cfg_v1', cfg)
    return couple, bool(ok)


def auto_check_and_announce_daily_couple(group_id):
    """Revisa pasivamente con la actividad del grupo si ya llegó la hora programada para anunciar la Pareja del Día."""
    from django.core.cache import cache
    if not group_id:
        return
    now_local = timezone.localtime()
    today_str = now_local.strftime('%Y-%m-%d')
    done_cache_key = f"celestia_daily_couple_done_{today_str}"
    if cache.get(done_cache_key):
        return

    cfg = get_daily_couple_config()
    if not cfg.get('enabled', True):
        cache.set(done_cache_key, True, timeout=1800)
        return
    if cfg.get('last_auto_date') == today_str:
        cache.set(done_cache_key, True, timeout=43200)
        return

    target_hour = (cfg.get('target_hour') or '14:00').strip()
    now_hm = now_local.strftime('%H:%M')
    if now_hm < target_hour:
        cache.set(done_cache_key, True, timeout=300)
        return

    # Ya es la hora configurada o posterior y aún no se ha anunciado hoy -> sortear y anunciar
    cache.set(done_cache_key, True, timeout=43200)
    send_daily_couple_announcement(group_id, force_new=False, topic_id=cfg.get('topic_id'))


def _pick_random_members(count=2, exclude_tg_id=None, prefer_active=True):
    """Elige miembros al azar priorizando siempre a quienes tuvieron actividad real en los últimos 7 días."""
    import random as _rnd
    pool = get_group_participants_pool()
    if exclude_tg_id is not None:
        filtered = [p for p in pool if str(p.get('tg_id')) != str(exclude_tg_id)]
        if len(filtered) >= count:
            pool = filtered
    if prefer_active and pool:
        active_pool = [p for p in pool if p.get('is_active_recent')]
        if len(active_pool) >= count:
            return _rnd.sample(active_pool, count)
        if active_pool:
            chosen = list(active_pool)
            _rnd.shuffle(chosen)
            chosen_ids = {str(p.get('tg_id')) + ':' + str(p.get('short')) for p in chosen}
            rest = [p for p in pool if (str(p.get('tg_id')) + ':' + str(p.get('short'))) not in chosen_ids]
            need = count - len(chosen)
            if len(rest) >= need:
                chosen.extend(_rnd.sample(rest, need))
                return chosen[:count]
            chosen.extend(rest)
            pool = chosen
    if len(pool) >= count:
        return _rnd.sample(pool, count)
    fallbacks = [
        {'tg_id': 0, 'handle': '@IdolMisteriosa', 'display': 'Karina (aespa) · Idol Invitada', 'short': 'Karina (aespa)'},
        {'tg_id': 0, 'handle': '@CrushSecreto', 'display': 'Wonyoung (IVE) · Idol Invitada', 'short': 'Wonyoung (IVE)'},
        {'tg_id': 0, 'handle': '@VIPCelestia', 'display': 'Jennie (BLACKPINK) · Idol Invitada', 'short': 'Jennie (BLACKPINK)'},
    ]
    combined = list(pool)
    for fb in fallbacks:
        if len(combined) >= count:
            break
        combined.append(fb)
    return combined[:count]


def generate_instant_match(requester_label=None, requester_tg_id=None, random_pair=False):
    """Empareja al usuario con alguien activo al azar del grupo (o a 2 personas al azar) con una cita sorpresa."""
    import random as _rnd
    uid_a = int(requester_tg_id or 0)
    uid_b = 0
    if random_pair or not requester_label:
        pair = _pick_random_members(2, prefer_active=True)
        name_a = pair[0]['display']
        uid_a = int(pair[0].get('tg_id') or 0)
        name_b = pair[1]['display']
        uid_b = int(pair[1].get('tg_id') or 0)
    else:
        partner = _pick_random_members(1, exclude_tg_id=requester_tg_id, prefer_active=True)[0]
        name_a = requester_label
        name_b = partner['display']
        uid_b = int(partner.get('tg_id') or 0)
    scenario = _rnd.choice(DAILY_COUPLE_SCENARIOS)
    pct = _rnd.randint(60, 100)
    return {
        'name_a': name_a,
        'name_b': name_b,
        'uid_a': uid_a,
        'uid_b': uid_b,
        'pct': pct,
        'scenario': scenario,
    }


def generate_kmb_trio(exclude_tg_id=None):
    """Elige 3 miembros/Idols activos al azar del grupo para el juego Beso, Boda o Bloqueo (/kmb)."""
    trio = _pick_random_members(3, exclude_tg_id=exclude_tg_id, prefer_active=True)
    return [p['display'] for p in trio]


def generate_spin_bottle(requester_label, requester_tg_id=None):
    """Gira la botella y elige a un miembro activo al azar del grupo con una acción o reto rápido."""
    import random as _rnd
    target = _pick_random_members(1, exclude_tg_id=requester_tg_id, prefer_active=True)[0]
    action = _rnd.choice(SPIN_BOTTLE_ACTIONS)
    return {
        'from': requester_label,
        'from_uid': int(requester_tg_id or 0),
        'target': target['display'],
        'target_uid': int(target.get('tg_id') or 0),
        'action': action,
    }


def generate_random_wedding(name_a=None, name_b=None, requester_tg_id=None):
    """Genera un acta de boda simbólica/rol entre 2 miembros del grupo con padrino y luna de miel."""
    import random as _rnd
    picked = _pick_random_members(3, exclude_tg_id=None)
    bride_a = (name_a or '').strip() or picked[0]['display']
    bride_b = (name_b or '').strip() or (picked[1]['display'] if len(picked) > 1 else 'Crush de Celestia')
    witness = picked[2]['display'] if len(picked) > 2 else picked[0]['display']
    honeymoon = _rnd.choice(WEDDING_DESTINATIONS)
    duration = _rnd.choice([
        "Eterno (hasta que un escándalo de Dispatch los separe)",
        "Intenso y pasional — luna de miel de 48 horas sin salir de la suite",
        "Matrimonio por contrato que termina en amor real en menos de una semana",
        "Peligrosamente adictivo: todo el grupo hablará de esta boda",
    ])
    return {
        'name_a': bride_a,
        'name_b': bride_b,
        'witness': witness,
        'honeymoon': honeymoon,
        'forecast': duration,
    }


def generate_random_duel(name_a=None, name_b=None):
    """Enfrenta a 2 miembros/Idols al azar en una categoría de rol y decide quién gana."""
    import random as _rnd
    picked = _pick_random_members(2)
    fighter_a = (name_a or '').strip() or picked[0]['display']
    fighter_b = (name_b or '').strip() or picked[1]['display']
    title, desc = _rnd.choice(DUEL_CATEGORIES)
    score_a = _rnd.randint(70, 99)
    score_b = _rnd.randint(70, 99)
    if score_a == score_b:
        score_a += 1
    winner = fighter_a if score_a > score_b else fighter_b
    return {
        'name_a': fighter_a,
        'name_b': fighter_b,
        'title': title,
        'desc': desc,
        'score_a': score_a,
        'score_b': score_b,
        'winner': winner,
    }


def consult_celestia_oracle(question_text=''):
    """Responde una pregunta de destino con el Oráculo de Celestia."""
    import random as _rnd
    label, prob, detail = _rnd.choice(ORACLE_RESPONSES)
    return {
        'question': (question_text or '¿Qué me depara el destino hoy en Celestia?').strip()[:220],
        'verdict': label,
        'probability': prob,
        'detail': detail,
    }


def estimate_telegram_account_age(tg_id):
    """
    Estima la fecha de creación y antigüedad de una cuenta de Telegram a partir de su ID numérico secuencial
    (mismo método que usan @creationdatebot, Rose y Group Help).
    """
    try:
        uid = int(tg_id)
    except (TypeError, ValueError):
        return {
            'approx_date': 'Desconocida',
            'age_label': 'Sin datos',
            'risk': 'unknown',
            'badge_text': 'Antigüedad desconocida',
        }

    # Hitos históricos de asignación secuencial de IDs de Telegram
    if uid < 150_000_000:
        approx = '2013 – 2015'
        age = '+9 años'
        risk = 'trusted'
    elif uid < 350_000_000:
        approx = '2016 – 2017'
        age = '~7-8 años'
        risk = 'trusted'
    elif uid < 800_000_000:
        approx = '2018 – mediados 2019'
        age = '~6-7 años'
        risk = 'trusted'
    elif uid < 1_300_000_000:
        approx = 'Finales 2019 – 2020'
        age = '~5 años'
        risk = 'trusted'
    elif uid < 1_900_000_000:
        approx = '2021'
        age = '~4 años'
        risk = 'trusted'
    elif uid < 5_400_000_000:
        approx = 'Principios – mediados 2022'
        age = '~3-4 años'
        risk = 'trusted'
    elif uid < 6_000_000_000:
        approx = 'Finales 2022 – inicios 2023'
        age = '~3 años'
        risk = 'trusted'
    elif uid < 6_750_000_000:
        approx = 'Mediados – finales 2023'
        age = '~2 años'
        risk = 'trusted'
    elif uid < 7_450_000_000:
        approx = '2024'
        age = '~1-2 años'
        risk = 'normal'
    elif uid < 7_950_000_000:
        approx = 'Inicios – mediados 2025'
        age = '~8-12 meses'
        risk = 'normal'
    elif uid < 8_350_000_000:
        approx = 'Finales 2025 – inicios 2026'
        age = 'Reciente (pocos meses)'
        risk = 'recent'
    else:
        approx = 'Cuenta muy nueva (recién creada)'
        age = 'Muy reciente (< 1-2 meses)'
        risk = 'new_alert'

    if risk == 'new_alert':
        badge = f"⚠️ Cuenta muy nueva ({approx})"
    elif risk == 'recent':
        badge = f"🟡 Cuenta reciente ({approx} · {age})"
    else:
        badge = f"✅ Cuenta antigua ({approx} · {age})"

    return {
        'approx_date': approx,
        'age_label': age,
        'risk': risk,
        'badge_text': badge,
    }


# ==============================================================================
# 14. DISPATCH CELESTIA (BOLETÍN DE EXCLUSIVAS, PAPARAZZI Y RUMORES DE ROL)
# ==============================================================================

DEFAULT_DISPATCH_CONFIG = {
    'enabled': True,
    'target_hour': '21:00',
    'topic_id': '',
    'last_auto_date': '',
}

DISPATCH_EXCLUSIVES = [
    "📸 <b>Captados a las 02:15 AM:</b> Los paparazzis de Dispatch fotografiaron a <b>{a}</b> y <b>{b}</b> saliendo por la puerta trasera del Cuarto Rojo con miradas cómplices y subiendo al mismo vehículo.",
    "🚨 <b>Visita nocturna en Hannam-dong:</b> <b>{a}</b> fue visto/a entrando en secreto al penthouse de <b>{b}</b> con gorra negra, dos copas y sin guardaespaldas. Las luces se apagaron minutos después.",
    "🔥 <b>Puerta cerrada en el camerino:</b> Testigos del staff aseguran que <b>{a}</b> y <b>{b}</b> se encerraron en el camerino VIP tras la última dinámica del grupo y nadie pudo abrir durante 40 minutos.",
    "💋 <b>Cita clandestina en Itaewon:</b> <b>{a}</b> y <b>{b}</b> compartieron una mesa reservada al fondo de un bar oculto. Hubo manos entrelazadas bajo la mesa y susurros a centímetros de distancia.",
    "⚡ <b>Tensión en los pasillos:</b> Lo que parecía una discusión entre <b>{a}</b> y <b>{b}</b> detrás del escenario terminó con ambos acorralados contra la pared lejos de las cámaras.",
    "💎 <b>Dedicatoria filtrada:</b> Fuentes cercanas revelaron que el último post <code>#Hot</code> / <code>#Of</code> en Celestia tenía como destinatario directo un mensaje privado entre <b>{a}</b> y <b>{b}</b>.",
    "🌙 <b>Escapada de medianoche:</b> El auto de <b>{a}</b> fue captado recogiendo a <b>{b}</b> frente a su agencia rumbo a un hotel boutique frente al río Han.",
    "🍾 <b>Desaparición en la fiesta VIP:</b> Durante la reunión nocturna de Celestia, <b>{a}</b> y <b>{b}</b> desaparecieron hacia la terraza privada y regresaron media hora después evitando cruzar miradas en público.",
    "🎧 <b>Secreto en el estudio:</b> <b>{a}</b> y <b>{b}</b> reservaron el estudio de grabación toda la madrugada, pero según los técnicos no se grabó ni una sola pista musical.",
    "✈️ <b>Reserva para dos en Jeju:</b> Dispatch descubrió dos boletos en primera clase bajo seudónimos que coinciden exactamente con las agendas de <b>{a}</b> y <b>{b}</b> para este fin de semana.",
]

DISPATCH_AGENCY_STATEMENTS = [
    "Ambas agencias declararon: «Solo se reunieron para practicar un guion a altas horas de la noche», pero nadie en Celestia les cree.",
    "La agencia emitió un comunicado urgente: «Es parte de su vida privada, pedimos no difundir las fotografías del estacionamiento».",
    "Representantes oficiales guardaron silencio absoluto tras publicarse las pruebas fotográficas de la madrugada.",
    "Comunicado exprés: «Solo son buenos amigos dentro de Celestia», aunque testigos confirman que llevan días buscándose.",
    "Las acciones de ambas agencias se dispararon tras hacerse viral el hashtag del escándalo en todo el grupo.",
]


def get_dispatch_config():
    cfg = _get_json('celestia_dispatch_cfg_v1', None)
    if not isinstance(cfg, dict):
        return dict(DEFAULT_DISPATCH_CONFIG)
    merged = dict(DEFAULT_DISPATCH_CONFIG)
    merged.update(cfg)
    return merged


def save_dispatch_config(enabled=True, target_hour='21:00', topic_id=''):
    cfg = get_dispatch_config()
    cfg['enabled'] = bool(enabled)
    raw_hr = (target_hour or '21:00').strip()
    try:
        parts = raw_hr.split(':')
        hh = max(0, min(23, int(parts[0])))
        mm = max(0, min(59, int(parts[1]))) if len(parts) > 1 else 0
        cfg['target_hour'] = f"{hh:02d}:{mm:02d}"
    except Exception:
        cfg['target_hour'] = '21:00'
    clean_tid = str(topic_id or '').strip()
    cfg['topic_id'] = clean_tid if clean_tid.isdigit() else ''
    _set_json('celestia_dispatch_cfg_v1', cfg)
    return cfg


def generate_dispatch_exclusive(name_a=None, name_b=None, custom_text='', save_history=True):
    """Genera una exclusiva de rol estilo Dispatch Korea entre 2 miembros del grupo (o con texto personalizado)."""
    import random as _rnd
    import html as _html

    picked = _pick_random_members(2)
    raw_a = (name_a or '').strip() or picked[0]['display']
    raw_b = (name_b or '').strip() or (picked[1]['display'] if len(picked) > 1 else 'Idol Misteriosa')

    safe_a = _html.escape(raw_a)
    safe_b = _html.escape(raw_b)

    if custom_text and custom_text.strip():
        headline_html = f"📸 <b>EXCLUSIVA DE ÚLTIMA HORA:</b> {_html.escape(custom_text.strip()[:600])}"
    else:
        tpl = _rnd.choice(DISPATCH_EXCLUSIVES)
        headline_html = tpl.format(a=safe_a, b=safe_b)

    statement = _rnd.choice(DISPATCH_AGENCY_STATEMENTS)
    scandal_lvl = _rnd.randint(78, 100)
    issue_num = _rnd.randint(104, 999)

    item = {
        'issue': issue_num,
        'name_a': raw_a,
        'name_b': raw_b,
        'headline_html': headline_html,
        'agency_statement': statement,
        'scandal_pct': scandal_lvl,
        'created_at': _now_iso(),
        'date_pretty': timezone.localtime().strftime('%d/%m/%Y · %H:%M'),
    }

    if save_history:
        history = _get_json('celestia_dispatch_history_v1', [])
        if not isinstance(history, list):
            history = []
        history.insert(0, item)
        _set_json('celestia_dispatch_history_v1', history[:15])

    return item


def format_dispatch_message(item):
    import html as _html
    return (
        f"📰 <b>DISPATCH CELESTIA · EXCLUSIVA #{item.get('issue', 101)}</b> 🚨\n"
        f"────────────\n\n"
        f"{item.get('headline_html', '')}\n\n"
        f"🎙️ <b>Respuesta de las Agencias</b>\n"
        f"<blockquote><i>«{_html.escape(item.get('agency_statement', ''))}»</i></blockquote>\n\n"
        f"🔥 <b>Nivel de Escándalo:</b> <b>{item.get('scandal_pct', 92)}%</b> · <i>#DispatchCelestia</i>"
    )


def send_dispatch_to_group(group_id, name_a=None, name_b=None, custom_text='', topic_id=None):
    from core.telegram_notify import send_telegram_msg
    if not group_id:
        return None, False
    cfg = get_dispatch_config()
    game_dp = create_dispatch_game(name_a=name_a, name_b=name_b, custom_text=custom_text, save_history=True)
    use_topic = topic_id if topic_id is not None else cfg.get('topic_id', '')
    tid = int(use_topic) if (use_topic and str(use_topic).isdigit()) else None
    msg_html, kb_dp = render_dispatch_game_payload(game_dp)
    ok = send_telegram_msg(
        chat_id=group_id,
        text=msg_html,
        inline_keyboard=kb_dp,
        message_thread_id=tid,
        sync=True,
    )
    today_str = timezone.localtime().strftime('%Y-%m-%d')
    cfg['last_auto_date'] = today_str
    _set_json('celestia_dispatch_cfg_v1', cfg)
    return game_dp.get('item') or game_dp, bool(ok)


# ==============================================================================
# MOTOR DE JUEGOS SOCIALES INTERACTIVOS EN TELEGRAM (BOTONES + PERSISTENCIA)
# ==============================================================================

SOCIAL_GAMES_KEY = 'celestia_social_games_v1'
SOCIAL_GAMES_SEQ_KEY = 'celestia_social_games_seq_v1'
TOP_SHIPS_KEY = 'celestia_top_ships_v1'
MARRIAGES_KEY = 'celestia_marriages_v1'
DUEL_STATS_KEY = 'celestia_duel_stats_v1'


def check_social_game_cooldown(game_tag, uid, cooldown_sec=6):
    """Anti-spam suave para botones de re-tirada en juegos del grupo. Devuelve (allowed_bool, wait_sec)."""
    from django.core.cache import cache as _sgc
    now_ts = timezone.now().timestamp()
    key = f"celestia_sg_cd_{game_tag}_{int(uid or 0)}"
    prev = _sgc.get(key)
    if prev:
        rem = int(cooldown_sec - (now_ts - float(prev)))
        if rem > 0:
            return False, rem
    _sgc.set(key, now_ts, timeout=max(5, int(cooldown_sec) + 2))
    return True, 0


def _create_social_game(kind, data):
    with _locked_setting_tx(SOCIAL_GAMES_KEY):
        store_map = _get_json(SOCIAL_GAMES_KEY, {})
        if not isinstance(store_map, dict):
            store_map = {}
        seq = int(_get_json(SOCIAL_GAMES_SEQ_KEY, 0) or 0) + 1
        _set_json(SOCIAL_GAMES_SEQ_KEY, seq)
        rec = dict(data or {})
        rec['id'] = seq
        rec['kind'] = kind
        rec['ts'] = int(timezone.now().timestamp())
        store_map[str(seq)] = rec
        if len(store_map) > 90:
            ordered = sorted(store_map.items(), key=lambda kv: int((kv[1] or {}).get('ts', 0)), reverse=True)[:90]
            store_map = dict(ordered)
        _set_json(SOCIAL_GAMES_KEY, store_map)
        return rec


def get_social_game(gid):
    store_map = _get_json(SOCIAL_GAMES_KEY, {})
    if not isinstance(store_map, dict):
        return None
    rec = store_map.get(str(gid))
    return dict(rec) if isinstance(rec, dict) else None


def _mutate_social_game(gid, mutator):
    with _locked_setting_tx(SOCIAL_GAMES_KEY):
        store_map = _get_json(SOCIAL_GAMES_KEY, {})
        if not isinstance(store_map, dict):
            return None, "Esta partida ya expiró."
        rec = store_map.get(str(gid))
        if not isinstance(rec, dict):
            return None, "Esta partida ya expiró o es muy antigua."
        res, err = mutator(rec)
        if err:
            return None, err
        rec['ts'] = int(timezone.now().timestamp())
        store_map[str(gid)] = rec
        _set_json(SOCIAL_GAMES_KEY, store_map)
        return dict(rec), ''


# --- 1. /ship interactivo + /topships ---

def _record_weekly_ship_entry(ship_res, votes_count=0):
    wk = _current_week_key()
    pair_k = "::".join(sorted([ship_res['name_a'].strip().lower(), ship_res['name_b'].strip().lower()]))
    with _locked_setting_tx(TOP_SHIPS_KEY):
        data = _get_json(TOP_SHIPS_KEY, {})
        if not isinstance(data, dict) or data.get('week_key') != wk:
            data = {'week_key': wk, 'pairs': {}}
        pairs = data.get('pairs') if isinstance(data.get('pairs'), dict) else {}
        existing = pairs.get(pair_k) if isinstance(pairs.get(pair_k), dict) else {}
        cur_votes = max(int(existing.get('votes', 0)), int(votes_count or 0))
        pairs[pair_k] = {
            'name_a': ship_res['name_a'],
            'name_b': ship_res['name_b'],
            'ship_name': ship_res.get('ship_name') or build_ship_name(ship_res['name_a'], ship_res['name_b']),
            'pct': int(ship_res['pct']),
            'votes': cur_votes,
        }
        if len(pairs) > 60:
            top_p = sorted(pairs.items(), key=lambda kv: (-int(kv[1].get('pct', 0)), -int(kv[1].get('votes', 0))))[:60]
            pairs = dict(top_p)
        data['pairs'] = pairs
        _set_json(TOP_SHIPS_KEY, data)


def create_ship_game(name_a, name_b, creator_uid=0):
    res = calculate_ship_compatibility(name_a, name_b)
    _record_weekly_ship_entry(res, votes_count=0)
    return _create_social_game('ship', {
        'name_a': res['name_a'],
        'name_b': res['name_b'],
        'ship_name': res['ship_name'],
        'pct': res['pct'],
        'bar': res['bar'],
        'verdict': res['verdict'],
        'scenario': res['scenario'],
        'votes': [],
        'creator_uid': int(creator_uid or 0),
    })


def vote_ship_game(gid, voter_uid):
    uid_i = int(voter_uid or 0)
    added_flag = [False]

    def _mut(rec):
        if rec.get('kind') != 'ship':
            return None, "Partida inválida."
        votes = [int(x) for x in (rec.get('votes') or []) if str(x).isdigit()]
        if uid_i in votes:
            votes.remove(uid_i)
            added_flag[0] = False
        else:
            votes.append(uid_i)
            added_flag[0] = True
        rec['votes'] = votes[-120:]
        return rec, ''

    rec, err = _mutate_social_game(gid, _mut)
    if err:
        return None, False, err
    _record_weekly_ship_entry(rec, votes_count=len(rec.get('votes') or []))
    return rec, added_flag[0], ("❤️ ¡Voto sumado al Ship!" if added_flag[0] else "Retiraste tu apoyo del Ship.")


def render_ship_game_payload(g):
    import html as _html
    gid = g['id']
    votes_n = len(g.get('votes') or [])
    fans_line = f"\n❤️ <i>{votes_n} {'fan apoya' if votes_n == 1 else 'fans apoyan'} este ship.</i>" if votes_n > 0 else ""
    txt = (
        f"💘 <b>RADAR DE SHIPPEO — CELESTIA</b>\n"
        f"────────────\n\n"
        f"✨ <b>{_html.escape(g['name_a'])}</b>  ×  <b>{_html.escape(g['name_b'])}</b>\n"
        f"🏷️ <b>Ship:</b> <b>«{_html.escape(g.get('ship_name') or 'CelestiaShip')}»</b>\n\n"
        f"📊 <b>Compatibilidad:</b> <b>{g['pct']}%</b>\n"
        f"{g['bar']}\n\n"
        f"<blockquote><i>{_html.escape(g['verdict'])}</i></blockquote>\n"
        f"🎬 <i>Escena sugerida: {_html.escape(g.get('scenario') or '')}</i>{fans_line}"
    )
    vote_lbl = f"❤️ Apoyar Ship ({votes_n})" if votes_n > 0 else "❤️ Apoyar Ship"
    kb = [
        [
            {'text': vote_lbl, 'callback_data': f"sg:ship:v:{gid}"},
            {'text': '📰 Sacar Dispatch', 'callback_data': f"sg:ship:dp:{gid}"},
        ],
        [
            {'text': '🏆 Top Ships de la semana', 'callback_data': "sg:ship:top:0"},
        ],
    ]
    return txt, kb


def build_top_ships_payload(limit=10):
    import html as _html
    wk = _current_week_key()
    data = _get_json(TOP_SHIPS_KEY, {})
    pairs = (data.get('pairs') or {}) if (isinstance(data, dict) and data.get('week_key') == wk) else {}
    rows = [v for v in pairs.values() if isinstance(v, dict)]
    rows.sort(key=lambda r: (-int(r.get('pct', 0)), -int(r.get('votes', 0)), str(r.get('ship_name', '')).lower()))
    medals = ['🥇', '🥈', '🥉', '4️⃣', '5️⃣', '6️⃣', '7️⃣', '8️⃣', '9️⃣', '🔟']
    lines = [
        "🏆 <b>TOP SHIPS DE LA SEMANA — CELESTIA</b> 💘",
        "────────────",
    ]
    if rows:
        for idx, r in enumerate(rows[:limit]):
            m_ic = medals[idx] if idx < len(medals) else f"{idx+1}."
            v_str = f" · ❤️ {r['votes']}" if int(r.get('votes', 0)) > 0 else ""
            lines.append(
                f"{m_ic} <b>«{_html.escape(r.get('ship_name', ''))}»</b> — <b>{r.get('pct', 0)}%</b>{v_str}\n"
                f"    <i>{_html.escape(r.get('name_a', ''))} × {_html.escape(r.get('name_b', ''))}</i>"
            )
    else:
        lines.append("<i>Todavía no se han descubierto ships esta semana. ¡Prueba <code>/ship @alguien</code>!</i>")
    return "\n".join(lines), []


# --- 2. /dispatch interactivo (reacciones + confirmar/desmentir) ---

def create_dispatch_game(name_a=None, name_b=None, uid_a=0, uid_b=0, custom_text='', save_history=True):
    ua = int(uid_a or 0)
    ub = int(uid_b or 0)
    na = (name_a or '').strip()
    nb = (name_b or '').strip()
    if not na or not nb:
        picked = _pick_random_members(2, prefer_active=True)
        if not na:
            na = picked[0]['display']
            ua = int(picked[0].get('tg_id') or 0)
        if not nb:
            p2 = picked[1] if len(picked) > 1 else picked[0]
            nb = p2['display']
            ub = int(p2.get('tg_id') or 0)
    item = generate_dispatch_exclusive(name_a=na, name_b=nb, custom_text=custom_text, save_history=save_history)
    return _create_social_game('dispatch', {
        'item': item,
        'uid_a': ua,
        'uid_b': ub,
        'status': 'rumor',       # rumor | confirmed | denied
        'status_by': '',
        'reacts': {'knew': [], 'drama': [], 'fake': []},
    })


def react_dispatch_game(gid, voter_uid, react_key):
    uid_i = int(voter_uid or 0)
    rk = str(react_key or '').strip().lower()
    if rk not in ('knew', 'drama', 'fake'):
        return None, "Reacción inválida."

    toast_out = [""]

    def _mut(rec):
        if rec.get('kind') != 'dispatch':
            return None, "Exclusiva inválida."
        reacts = rec.get('reacts') if isinstance(rec.get('reacts'), dict) else {}
        for k in ('knew', 'drama', 'fake'):
            reacts[k] = [int(x) for x in (reacts.get(k) or []) if str(x).isdigit()]
        already = uid_i in reacts[rk]
        for k in ('knew', 'drama', 'fake'):
            if uid_i in reacts[k]:
                reacts[k].remove(uid_i)
        if not already:
            reacts[rk].append(uid_i)
            reacts[rk] = reacts[rk][-120:]
            lbl_map = {'knew': '😱 ¡Lo sabía!', 'drama': '🍿 Drama puro', 'fake': '💔 Falso'}
            toast_out[0] = f"Reaccionaste: {lbl_map[rk]}"
        else:
            toast_out[0] = "Reacción retirada."
        rec['reacts'] = reacts
        return rec, ''

    rec, err = _mutate_social_game(gid, _mut)
    if err:
        return None, err
    return rec, toast_out[0]


def set_dispatch_game_status(gid, actor_uid, actor_label, new_status, is_staff=False):
    uid_i = int(actor_uid or 0)
    st_new = 'confirmed' if new_status == 'confirmed' else 'denied'

    def _mut(rec):
        if rec.get('kind') != 'dispatch':
            return None, "Exclusiva inválida."
        if rec.get('status') in ('confirmed', 'denied'):
            return None, "Los protagonistas ya respondieron a esta exclusiva."
        ua = int(rec.get('uid_a') or 0)
        ub = int(rec.get('uid_b') or 0)
        # Si conocemos los IDs de los implicados, solo ellos (o Staff) pueden confirmar/desmentir
        if (ua > 0 or ub > 0) and uid_i not in (ua, ub) and not is_staff:
            return None, "Solo los protagonistas de la exclusiva pueden confirmar o desmentir este rumor."
        rec['status'] = st_new
        rec['status_by'] = str(actor_label or 'Protagonista')[:60]
        return rec, ''

    rec, err = _mutate_social_game(gid, _mut)
    if err:
        return None, err
    return rec, ''


def render_dispatch_game_payload(g):
    import html as _html
    gid = g['id']
    item = g.get('item') or {}
    base_txt = format_dispatch_message(item)
    st = g.get('status', 'rumor')
    by_s = _html.escape(g.get('status_by') or '')
    if st == 'confirmed':
        base_txt += f"\n\n💘 <b>¡ÚLTIMA HORA: CONFIRMADO EN VIVO!</b> <i>({by_s} admitió el romance ante todo Celestia 🔥)</i>"
    elif st == 'denied':
        base_txt += f"\n\n🙅 <b>DESMENTIDO OFICIAL:</b> <i>{by_s} negó todo... pero nadie en el grupo les cree 👀</i>"

    reacts = g.get('reacts') or {}
    n_knew = len(reacts.get('knew') or [])
    n_drama = len(reacts.get('drama') or [])
    n_fake = len(reacts.get('fake') or [])

    kb = [[
        {'text': f"😱 Lo sabía ({n_knew})" if n_knew else "😱 Lo sabía", 'callback_data': f"sg:dp:r:{gid}:knew"},
        {'text': f"🍿 Drama ({n_drama})" if n_drama else "🍿 Drama", 'callback_data': f"sg:dp:r:{gid}:drama"},
        {'text': f"💔 Falso ({n_fake})" if n_fake else "💔 Falso", 'callback_data': f"sg:dp:r:{gid}:fake"},
    ]]
    if st == 'rumor':
        kb.append([
            {'text': '💘 Confirmar romance', 'callback_data': f"sg:dp:st:{gid}:confirmed"},
            {'text': '🙅 Desmentir rumor', 'callback_data': f"sg:dp:st:{gid}:denied"},
        ])
    kb.append([{'text': '📰 Otra exclusiva', 'callback_data': f"sg:dp:new:{gid}"}])
    return base_txt, kb


# --- 3. /kmb interactivo (2 toques -> Beso, Boda y Bloqueo automático) ---

def create_kmb_game(owner_uid, owner_label):
    trio = generate_kmb_trio(exclude_tg_id=owner_uid)
    return _create_social_game('kmb', {
        'owner_uid': int(owner_uid or 0),
        'owner_label': str(owner_label or 'Miembro')[:60],
        'trio': trio[:3],
        'kiss_idx': None,
        'marry_idx': None,
        'block_idx': None,
    })


def pick_kmb_game(gid, actor_uid, idx):
    uid_i = int(actor_uid or 0)
    try:
        idx_i = int(idx)
    except (TypeError, ValueError):
        return None, "Opción inválida."

    def _mut(rec):
        if rec.get('kind') != 'kmb':
            return None, "Partida inválida."
        if int(rec.get('owner_uid') or 0) and uid_i != int(rec['owner_uid']):
            return None, "Solo quien lanzó este /kmb puede elegir. Toca «Nuevo turno» cuando termine o escribe /kmb."
        if idx_i not in (0, 1, 2):
            return None, "Opción inválida."
        if rec.get('kiss_idx') is None:
            rec['kiss_idx'] = idx_i
        elif rec.get('marry_idx') is None:
            if idx_i == rec['kiss_idx']:
                return None, "Ya elegiste a esa persona para Beso. Elige otra para Boda."
            rec['marry_idx'] = idx_i
            rem = [i for i in (0, 1, 2) if i not in (rec['kiss_idx'], rec['marry_idx'])]
            rec['block_idx'] = rem[0] if rem else None
        else:
            return None, "Este turno de Beso · Boda · Bloqueo ya está completo."
        return rec, ''

    return _mutate_social_game(gid, _mut)


def render_kmb_game_payload(g):
    import html as _html
    gid = g['id']
    trio = g.get('trio') or ['Opción 1', 'Opción 2', 'Opción 3']
    owner_s = _html.escape(g.get('owner_label') or 'Miembro')
    ki = g.get('kiss_idx')
    mi = g.get('marry_idx')
    bi = g.get('block_idx')

    if ki is not None and mi is not None and bi is not None:
        txt = (
            f"💋 <b>BESO · BODA · BLOQUEO — VEREDICTO</b>\n"
            f"────────────\n\n"
            f"👤 <b>Decisión de:</b> <b>{owner_s}</b>\n\n"
            f"<blockquote>💋 <b>Beso:</b> {_html.escape(trio[ki])}\n"
            f"💍 <b>Boda:</b> {_html.escape(trio[mi])}\n"
            f"🚫 <b>Bloqueo:</b> {_html.escape(trio[bi])}</blockquote>\n\n"
            f"🔥 <i>¿Alguien se ofendió con ese bloqueo? 👀</i>"
        )
        kb = [[{'text': '🔄 Nuevo turno (mi turno)', 'callback_data': f"sg:kmb:new:{gid}"}]]
        return txt, kb

    step_txt = "Paso 1/2: elige a quién le das <b>💋 BESO</b>:" if ki is None else f"💋 Beso elegido: <b>{_html.escape(trio[ki])}</b>\nPaso 2/2: elige con quién te <b>💍 CASAS</b> <i>(el último queda bloqueado)</i>:"
    txt = (
        f"💋 <b>BESO · BODA · BLOQUEO</b>\n"
        f"────────────\n\n"
        f"👤 <b>Turno de:</b> <b>{owner_s}</b>\n\n"
        f"<blockquote>1️⃣ <b>{_html.escape(trio[0])}</b>\n"
        f"2️⃣ <b>{_html.escape(trio[1])}</b>\n"
        f"3️⃣ <b>{_html.escape(trio[2])}</b></blockquote>\n\n"
        f"👇 {step_txt}"
    )
    prefix = "💋 Beso: " if ki is None else "💍 Boda: "
    kb = []
    for i, name in enumerate(trio):
        if i == ki:
            continue
        short_n = name.split('·')[0].strip()[:26]
        kb.append([{'text': f"{prefix}{short_n}", 'callback_data': f"sg:kmb:p:{gid}:{i}"}])
    return txt, kb


# --- 4. /boda con aceptación real + /parejas + /divorcio + /perfil ---

def _load_marriages():
    raw = _get_json(MARRIAGES_KEY, {})
    return raw if isinstance(raw, dict) else {}


def get_user_marriage(tg_id):
    """Devuelve el matrimonio simbólico activo del usuario (o None)."""
    uid_i = int(tg_id or 0)
    if uid_i <= 0:
        return None
    for m in _load_marriages().values():
        if not isinstance(m, dict):
            continue
        if int(m.get('uid_a') or 0) == uid_i:
            return {
                'partner_uid': int(m.get('uid_b') or 0),
                'partner_name': m.get('name_b') or 'Pareja',
                'date_pretty': m.get('date_pretty') or '',
                'honeymoon': m.get('honeymoon') or '',
                'raw': m,
            }
        if int(m.get('uid_b') or 0) == uid_i:
            return {
                'partner_uid': int(m.get('uid_a') or 0),
                'partner_name': m.get('name_a') or 'Pareja',
                'date_pretty': m.get('date_pretty') or '',
                'honeymoon': m.get('honeymoon') or '',
                'raw': m,
            }
    return None


def list_all_marriages(limit=25):
    rows = [m for m in _load_marriages().values() if isinstance(m, dict)]
    rows.sort(key=lambda x: str(x.get('married_at') or ''), reverse=True)
    return rows[:limit]


def divorce_user_marriage(tg_id, actor_label=''):
    """Disuelve el matrimonio simbólico activo del usuario y devuelve (marriage_dict, '')."""
    uid_i = int(tg_id or 0)
    with _locked_setting_tx(MARRIAGES_KEY):
        m_map = _load_marriages()
        found_k = None
        found_m = None
        for k, m in m_map.items():
            if isinstance(m, dict) and uid_i in (int(m.get('uid_a') or 0), int(m.get('uid_b') or 0)):
                found_k = k
                found_m = dict(m)
                break
        if not found_k:
            return None, "No tienes ningún matrimonio registrado en Celestia ahora mismo."
        del m_map[found_k]
        _set_json(MARRIAGES_KEY, m_map)
        return found_m, ''


def create_wedding_game(proposer_uid, proposer_label, target_uid=0, target_label='', name_a=None, name_b=None):
    w_res = generate_random_wedding(name_a=name_a or proposer_label if target_uid else name_a, name_b=name_b or target_label if target_uid else name_b, requester_tg_id=proposer_uid)
    is_proposal = bool(int(proposer_uid or 0) > 0 and int(target_uid or 0) > 0 and int(proposer_uid) != int(target_uid))
    return _create_social_game('wedding', {
        'proposer_uid': int(proposer_uid or 0),
        'target_uid': int(target_uid or 0),
        'name_a': w_res['name_a'],
        'name_b': w_res['name_b'],
        'witness': w_res['witness'],
        'honeymoon': w_res['honeymoon'],
        'forecast': w_res['forecast'],
        'status': 'pending' if is_proposal else 'instant',
        'cheers': [],
    })


def respond_wedding_game(gid, actor_uid, accept=True):
    uid_i = int(actor_uid or 0)
    snap = get_social_game(gid)
    if not snap or snap.get('kind') != 'wedding':
        return None, "Esta propuesta de boda ya expiró."
    if snap.get('status') != 'pending':
        return None, "Esta boda ya fue respondida."
    t_uid = int(snap.get('target_uid') or 0)
    p_uid = int(snap.get('proposer_uid') or 0)
    if t_uid and uid_i != t_uid:
        return None, "Solo la persona a quien le propusieron matrimonio puede responder."

    if accept:
        if get_user_marriage(p_uid):
            return None, f"{snap['name_a']} ya está casad@ en Celestia. Debe usar /divorcio primero."
        if get_user_marriage(t_uid):
            return None, "Ya tienes un matrimonio activo en Celestia. Usa /divorcio primero si quieres casarte de nuevo."

    def _mut(rec):
        if rec.get('status') != 'pending':
            return None, "Esta boda ya fue respondida."
        rec['status'] = 'accepted' if accept else 'fled'
        return rec, ''

    rec, err = _mutate_social_game(gid, _mut)
    if err:
        return None, err

    if accept and p_uid > 0 and t_uid > 0:
        pair_k = f"{min(p_uid, t_uid)}_{max(p_uid, t_uid)}"
        with _locked_setting_tx(MARRIAGES_KEY):
            m_map = _load_marriages()
            # Evitar bigamia en caso de race condition
            for m in m_map.values():
                if isinstance(m, dict) and (p_uid in (m.get('uid_a'), m.get('uid_b')) or t_uid in (m.get('uid_a'), m.get('uid_b'))):
                    return rec, ''
            m_map[pair_k] = {
                'uid_a': p_uid,
                'name_a': rec['name_a'],
                'uid_b': t_uid,
                'name_b': rec['name_b'],
                'witness': rec['witness'],
                'honeymoon': rec['honeymoon'],
                'forecast': rec['forecast'],
                'married_at': _now_iso(),
                'date_pretty': timezone.localtime().strftime('%d/%m/%Y'),
            }
            _set_json(MARRIAGES_KEY, m_map)
    return rec, ''


def cheer_wedding_game(gid, voter_uid):
    uid_i = int(voter_uid or 0)
    added = [False]

    def _mut(rec):
        if rec.get('kind') != 'wedding':
            return None, "Boda inválida."
        cheers = [int(x) for x in (rec.get('cheers') or []) if str(x).isdigit()]
        if uid_i in cheers:
            cheers.remove(uid_i)
            added[0] = False
        else:
            cheers.append(uid_i)
            added[0] = True
        rec['cheers'] = cheers[-120:]
        return rec, ''

    rec, err = _mutate_social_game(gid, _mut)
    if err:
        return None, err
    return rec, ("🎉 ¡Felicitaste a los recién casados!" if added[0] else "Retiraste tu felicitación.")


def render_wedding_game_payload(g):
    import html as _html
    gid = g['id']
    st = g.get('status', 'instant')
    na = _html.escape(g.get('name_a') or 'Novia/o A')
    nb = _html.escape(g.get('name_b') or 'Novia/o B')
    t_uid = int(g.get('target_uid') or 0)
    nb_mention = f'<a href="tg://user?id={t_uid}">{nb}</a>' if (t_uid > 0 and st == 'pending') else nb

    if st == 'pending':
        txt = (
            f"💍 <b>PROPUESTA DE MATRIMONIO — CELESTIA</b> ✨\n"
            f"────────────\n\n"
            f"🌹 <b>{na}</b> se arrodilla frente a <b>{nb_mention}</b> con un anillo de diamantes...\n\n"
            f"<blockquote><i>«¿Aceptas casarte conmigo oficialmente en Celestia?»</i></blockquote>\n\n"
            f"🥂 <b>Testigo:</b> {_html.escape(g.get('witness') or '')}\n"
            f"✈️ <b>Luna de miel:</b> {_html.escape(g.get('honeymoon') or '')}"
        )
        kb = [[
            {'text': '💍 ¡Sí, acepto!', 'callback_data': f"sg:wed:acc:{gid}"},
            {'text': '🏃 Huir del altar', 'callback_data': f"sg:wed:rej:{gid}"},
        ]]
        return txt, kb

    if st == 'fled':
        txt = (
            f"🏃💨 <b>¡ESCÁNDALO EN EL ALTAR DE CELESTIA!</b>\n"
            f"────────────\n\n"
            f"💔 <b>{nb}</b> salió corriendo y dejó plantad@ a <b>{na}</b> frente a todos los invitados...\n"
            f"<i>Los paparazzi de Dispatch ya vienen en camino 📸</i>"
        )
        return txt, []

    cheers_n = len(g.get('cheers') or [])
    cheer_line = f"\n🎉 <i>{cheers_n} {'invitado brindó' if cheers_n == 1 else 'invitados brindaron'} por esta boda.</i>" if cheers_n > 0 else ""
    reg_note = "\n✨ <i>Matrimonio oficial registrado en /perfil y /parejas (usa /divorcio para separarte).</i>" if st == 'accepted' else ""
    txt = (
        f"💍 <b>ACTA DE BODA OFICIAL — CELESTIA</b> ✨\n"
        f"────────────\n\n"
        f"👰🤵 <b>Recién casados</b>\n"
        f"<blockquote>❤️ <b>{na}</b>\n"
        f"❤️ <b>{nb}</b></blockquote>\n\n"
        f"🥂 <b>Testigo:</b> {_html.escape(g.get('witness') or '')}\n"
        f"✈️ <b>Luna de miel:</b> {_html.escape(g.get('honeymoon') or '')}\n"
        f"🔮 <b>Pronóstico:</b> <i>{_html.escape(g.get('forecast') or '')}</i>"
        f"{reg_note}{cheer_line}"
    )
    btn_lbl = f"🥂 Felicitar ({cheers_n})" if cheers_n > 0 else "🥂 Felicitar pareja"
    kb = [[{'text': btn_lbl, 'callback_data': f"sg:wed:ch:{gid}"}]]
    return txt, kb


# --- 5. /duelo con votación en vivo del grupo + marcador histórico ---

def create_duel_game(name_a=None, name_b=None, uid_a=0, uid_b=0, creator_uid=0):
    import random as _rnd
    ua = int(uid_a or 0)
    ub = int(uid_b or 0)
    na = (name_a or '').strip()
    nb = (name_b or '').strip()
    if not na or not nb:
        picked = _pick_random_members(2, prefer_active=True)
        if not na:
            na = picked[0]['display']
            ua = int(picked[0].get('tg_id') or 0)
        if not nb:
            p2 = picked[1] if len(picked) > 1 else picked[0]
            nb = p2['display']
            ub = int(p2.get('tg_id') or 0)
    title, desc = _rnd.choice(DUEL_CATEGORIES)
    return _create_social_game('duel', {
        'name_a': na,
        'name_b': nb,
        'uid_a': ua,
        'uid_b': ub,
        'creator_uid': int(creator_uid or 0),
        'title': title,
        'desc': desc,
        'votes_a': [],
        'votes_b': [],
        'status': 'open',
        'winner': '',
        'winner_wins': 0,
        'opened_ts': int(timezone.now().timestamp()),
    })


def vote_duel_game(gid, voter_uid, side):
    uid_i = int(voter_uid or 0)
    sd = 'a' if side == 'a' else 'b'
    toast_out = [""]

    def _mut(rec):
        if rec.get('kind') != 'duel':
            return None, "Duelo inválido."
        if rec.get('status') != 'open':
            return None, "Este duelo ya finalizó."
        va = [int(x) for x in (rec.get('votes_a') or []) if str(x).isdigit()]
        vb = [int(x) for x in (rec.get('votes_b') or []) if str(x).isdigit()]
        if sd == 'a':
            if uid_i in vb:
                vb.remove(uid_i)
            if uid_i in va:
                va.remove(uid_i)
                toast_out[0] = "Retiraste tu voto."
            else:
                va.append(uid_i)
                toast_out[0] = f"🔥 Votaste por {rec['name_a'][:28]}!"
        else:
            if uid_i in va:
                va.remove(uid_i)
            if uid_i in vb:
                vb.remove(uid_i)
                toast_out[0] = "Retiraste tu voto."
            else:
                vb.append(uid_i)
                toast_out[0] = f"⚡ Votaste por {rec['name_b'][:28]}!"
        rec['votes_a'] = va[-120:]
        rec['votes_b'] = vb[-120:]
        return rec, ''

    rec, err = _mutate_social_game(gid, _mut)
    if err:
        return None, err
    return rec, toast_out[0]


def finish_duel_game(gid, actor_uid, is_staff=False):
    import random as _rnd
    uid_i = int(actor_uid or 0)
    now_ts = int(timezone.now().timestamp())

    def _mut(rec):
        if rec.get('kind') != 'duel':
            return None, "Duelo inválido."
        if rec.get('status') != 'open':
            return None, "Este duelo ya finalizó."
        elapsed = now_ts - int(rec.get('opened_ts') or 0)
        allowed_uids = {int(rec.get('uid_a') or 0), int(rec.get('uid_b') or 0), int(rec.get('creator_uid') or 0)} - {0}
        if not is_staff and uid_i not in allowed_uids and elapsed < 45:
            return None, f"Espera {45 - elapsed}s o que cierre uno de los duelistas."
        va = len(rec.get('votes_a') or [])
        vb = len(rec.get('votes_b') or [])
        if va > vb:
            win_side = 'a'
        elif vb > va:
            win_side = 'b'
        else:
            win_side = _rnd.choice(['a', 'b'])
        rec['status'] = 'closed'
        rec['win_side'] = win_side
        rec['winner'] = rec['name_a'] if win_side == 'a' else rec['name_b']
        rec['tie_break'] = (va == vb)
        return rec, ''

    rec, err = _mutate_social_game(gid, _mut)
    if err:
        return None, err

    # Registrar victoria/derrota en historial persistente de duelos
    win_side = rec.get('win_side', 'a')
    w_key = str(rec['uid_a']) if (win_side == 'a' and rec.get('uid_a')) else (str(rec['uid_b']) if (win_side == 'b' and rec.get('uid_b')) else rec['winner'].lower())
    l_name = rec['name_b'] if win_side == 'a' else rec['name_a']
    l_key = str(rec['uid_b']) if (win_side == 'a' and rec.get('uid_b')) else (str(rec['uid_a']) if (win_side == 'b' and rec.get('uid_a')) else l_name.lower())
    winner_wins = 1
    with _locked_setting_tx(DUEL_STATS_KEY):
        ds = _get_json(DUEL_STATS_KEY, {})
        if not isinstance(ds, dict):
            ds = {}
        wr = dict(ds.get(w_key) or {'label': rec['winner'], 'wins': 0, 'losses': 0})
        wr['label'] = rec['winner'][:60]
        wr['wins'] = int(wr.get('wins', 0)) + 1
        winner_wins = wr['wins']
        ds[w_key] = wr
        lr = dict(ds.get(l_key) or {'label': l_name, 'wins': 0, 'losses': 0})
        lr['label'] = l_name[:60]
        lr['losses'] = int(lr.get('losses', 0)) + 1
        ds[l_key] = lr
        _set_json(DUEL_STATS_KEY, ds)

    rec['winner_wins'] = winner_wins
    return rec, ''


def get_user_duel_stats(tg_id, handle=''):
    """Devuelve {'wins': int, 'losses': int} del historial de duelos para /perfil."""
    ds = _get_json(DUEL_STATS_KEY, {})
    if not isinstance(ds, dict):
        return {'wins': 0, 'losses': 0}
    row = ds.get(str(int(tg_id or 0)))
    if not isinstance(row, dict) and handle:
        row = ds.get(str(handle).strip().lower())
    if not isinstance(row, dict):
        return {'wins': 0, 'losses': 0}
    return {
        'wins': max(0, int(row.get('wins') or 0)),
        'losses': max(0, int(row.get('losses') or 0)),
    }


def render_duel_game_payload(g):
    import html as _html
    gid = g['id']
    na = _html.escape(g.get('name_a') or 'Rival A')
    nb = _html.escape(g.get('name_b') or 'Rival B')
    sa = (g.get('name_a') or 'A').split('·')[0].strip()[:20]
    sb = (g.get('name_b') or 'B').split('·')[0].strip()[:20]
    va = len(g.get('votes_a') or [])
    vb = len(g.get('votes_b') or [])

    if g.get('status') == 'closed':
        tie_note = " <i>(desempate del jurado Celestia)</i>" if g.get('tie_break') else ""
        wins_n = int(g.get('winner_wins') or 0)
        wins_tail = f" · 🏆 {wins_n} {'victoria' if wins_n == 1 else 'victorias'}" if wins_n > 0 else ""
        txt = (
            f"⚔️ <b>{_html.escape(g.get('title', 'DUELO').upper())} — FINALIZADO</b>\n"
            f"<i>{_html.escape(g.get('desc') or '')}</i>\n"
            f"────────────\n\n"
            f"<blockquote>🔥 <b>{na}</b> — <b>{va} votos</b>\n"
            f"⚡ <b>{nb}</b> — <b>{vb} votos</b></blockquote>\n\n"
            f"👑 <b>Victoria para:</b> <b>{_html.escape(g.get('winner') or '')}</b>{tie_note}{wins_tail}"
        )
        kb = [[{'text': '🔥 Revancha', 'callback_data': f"sg:duel:re:{gid}"}]]
        return txt, kb

    txt = (
        f"⚔️ <b>{_html.escape(g.get('title', 'DUELO').upper())}</b>\n"
        f"<i>{_html.escape(g.get('desc') or '')}</i>\n"
        f"────────────\n\n"
        f"<blockquote>🔥 <b>{na}</b> — <b>{va} votos</b>\n"
        f"⚡ <b>{nb}</b> — <b>{vb} votos</b></blockquote>\n\n"
        f"🗳️ <i>¡Vota en vivo por tu favorito! Cuando estén listos, pulsa <b>Cerrar y ver ganador</b>.</i>"
    )
    kb = [
        [
            {'text': f"🔥 {sa} ({va})", 'callback_data': f"sg:duel:v:{gid}:a"},
            {'text': f"⚡ {sb} ({vb})", 'callback_data': f"sg:duel:v:{gid}:b"},
        ],
        [
            {'text': '🏁 Cerrar y ver ganador', 'callback_data': f"sg:duel:end:{gid}"},
        ],
    ]
    return txt, kb


# --- 6. /reto y /verdad interactivos con niveles (Suave / Picante / Extremo) ---

def create_rv_game(kind, target_label, target_uid=0, level='picante', creator_uid=0):
    k = 'verdad' if kind == 'verdad' else 'reto'
    lvl = level if level in ('suave', 'picante', 'extremo') else 'picante'
    prompt = get_random_roleplay_prompt(k, level=lvl)
    return _create_social_game('rv', {
        'rv_kind': k,
        'target_label': str(target_label or 'Miembro')[:60],
        'target_uid': int(target_uid or 0),
        'creator_uid': int(creator_uid or 0),
        'level': lvl,
        'prompt': prompt,
        'done_by': '',
    })


def roll_rv_game(gid, new_level=None, new_target_label=None):
    def _mut(rec):
        if rec.get('kind') != 'rv':
            return None, "Tarjeta inválida."
        lvl = new_level if new_level in ('suave', 'picante', 'extremo') else rec.get('level', 'picante')
        rec['level'] = lvl
        rec['done_by'] = ''
        if new_target_label:
            rec['target_label'] = str(new_target_label)[:60]
        old_p = rec.get('prompt', '')
        new_p = get_random_roleplay_prompt(rec['rv_kind'], level=lvl)
        for _ in range(3):
            if new_p != old_p:
                break
            new_p = get_random_roleplay_prompt(rec['rv_kind'], level=lvl)
        rec['prompt'] = new_p
        return rec, ''
    return _mutate_social_game(gid, _mut)


def mark_rv_game_done(gid, actor_label):
    def _mut(rec):
        if rec.get('kind') != 'rv':
            return None, "Tarjeta inválida."
        rec['done_by'] = str(actor_label or 'Miembro')[:60]
        return rec, ''
    return _mutate_social_game(gid, _mut)


def render_rv_game_payload(g):
    import html as _html
    gid = g['id']
    is_v = (g.get('rv_kind') == 'verdad')
    lvl = g.get('level', 'picante')
    lvl_meta = {
        'suave': '😇 Suave',
        'picante': '😏 Picante',
        'extremo': '🔥 Extremo',
    }
    hdr = "🔮 <b>VERDAD DE ROL — CELESTIA</b>" if is_v else "🎲 <b>RETO DE ROL — CELESTIA</b>"
    ic = "💬" if is_v else "🔥"
    done_by = g.get('done_by') or ''
    done_line = f"\n\n✅ <b>¡Cumplido por {_html.escape(done_by)}!</b> 🎉" if done_by else ""
    txt = (
        f"{hdr} <i>({lvl_meta.get(lvl, '😏 Picante')})</i>\n"
        f"────────────\n\n"
        f"👤 <b>Para:</b> <b>{_html.escape(g.get('target_label') or 'Miembro')}</b>\n\n"
        f"<blockquote>{ic} {_html.escape(g.get('prompt') or '')}</blockquote>"
        f"{done_line}"
    )

    def _lv_btn(code, lbl):
        txt_b = f"• {lbl} •" if lvl == code else lbl
        return {'text': txt_b, 'callback_data': f"sg:rv:l:{gid}:{code}"}

    kb = [
        [
            _lv_btn('suave', '😇 Suave'),
            _lv_btn('picante', '😏 Picante'),
            _lv_btn('extremo', '🔥 Extremo'),
        ],
        [
            {'text': '✅ ¡Cumplido!', 'callback_data': f"sg:rv:ok:{gid}"},
            {'text': '🔁 Otra verdad' if is_v else '🔁 Otro reto', 'callback_data': f"sg:rv:nx:{gid}"},
        ],
    ]
    return txt, kb


# --- 6b. /botella en cadena ---

def create_bottle_game(from_label, from_uid=0):
    res = generate_spin_bottle(from_label, requester_tg_id=from_uid)
    return _create_social_game('bottle', {
        'from': res['from'],
        'from_uid': res['from_uid'],
        'target': res['target'],
        'target_uid': res['target_uid'],
        'action': res['action'],
        'done_by': '',
    })


def mark_bottle_done(gid, actor_label):
    def _mut(rec):
        if rec.get('kind') != 'bottle':
            return None, "Partida inválida."
        rec['done_by'] = str(actor_label or 'Miembro')[:60]
        return rec, ''
    return _mutate_social_game(gid, _mut)


def render_bottle_game_payload(g):
    import html as _html
    gid = g['id']
    done_by = g.get('done_by') or ''
    done_line = f"\n\n✅ <b>¡Penitencia cumplida por {_html.escape(done_by)}!</b> 🔥" if done_by else ""
    txt = (
        f"🍾 <b>LA BOTELLA DE CELESTIA</b>\n"
        f"────────────\n\n"
        f"🔄 <b>{_html.escape(g.get('from') or 'Miembro')}</b> giró la botella...\n"
        f"👉 Apunta hacia: <b>{_html.escape(g.get('target') or 'Miembro')}</b>\n\n"
        f"🔥 <b>Penitencia</b>\n"
        f"<blockquote><i>Debes {_html.escape(g.get('action') or '')}</i></blockquote>"
        f"{done_line}"
    )
    kb = [[
        {'text': '✅ Cumplida', 'callback_data': f"sg:bot:ok:{gid}"},
        {'text': '🔄 Girar botella', 'callback_data': f"sg:bot:sp:{gid}"},
    ]]
    return txt, kb


# --- 7. /match interactivo ---

def create_match_game(requester_label=None, requester_tg_id=None, random_pair=False):
    res = generate_instant_match(requester_label=requester_label, requester_tg_id=requester_tg_id, random_pair=random_pair)
    return _create_social_game('match', {
        'name_a': res['name_a'],
        'name_b': res['name_b'],
        'uid_a': res['uid_a'],
        'uid_b': res['uid_b'],
        'pct': res['pct'],
        'scenario': res['scenario'],
        'likes': [],
        'rp_proposed': False,
    })


def like_match_game(gid, voter_uid):
    uid_i = int(voter_uid or 0)
    added = [False]

    def _mut(rec):
        if rec.get('kind') != 'match':
            return None, "Match inválido."
        likes = [int(x) for x in (rec.get('likes') or []) if str(x).isdigit()]
        if uid_i in likes:
            likes.remove(uid_i)
            added[0] = False
        else:
            likes.append(uid_i)
            added[0] = True
        rec['likes'] = likes[-120:]
        return rec, ''

    rec, err = _mutate_social_game(gid, _mut)
    if err:
        return None, err
    return rec, ("❤️ ¡Apoyaste este Match!" if added[0] else "Retiraste tu apoyo.")


def render_match_game_payload(g):
    import html as _html
    gid = g['id']
    likes_n = len(g.get('likes') or [])
    likes_line = f"\n❤️ <i>A {likes_n} {'persona le' if likes_n == 1 else 'personas les'} encanta esta pareja.</i>" if likes_n > 0 else ""
    txt = (
        f"🥂 <b>MATCH SORPRESA — CELESTIA</b>\n"
        f"────────────\n\n"
        f"✨ <b>{_html.escape(g['name_a'])}</b>\n"
        f"      💘  ×  💘\n"
        f"✨ <b>{_html.escape(g['name_b'])}</b>\n\n"
        f"🔥 <b>Química:</b> <b>{g['pct']}%</b>\n\n"
        f"🎬 <b>Cita asignada</b>\n"
        f"<blockquote><i>«{_html.escape(g['scenario'])}»</i></blockquote>"
        f"{likes_line}"
    )
    like_lbl = f"❤️ Shippear ({likes_n})" if likes_n > 0 else "❤️ Shippear"
    kb = [[
        {'text': like_lbl, 'callback_data': f"sg:mat:lk:{gid}"},
        {'text': '🎲 Otro Match', 'callback_data': f"sg:mat:new:{gid}"},
    ]]
    return txt, kb


# --- 8. /oraculo interactivo ---

def create_oracle_game(asker_label, question_text='', asker_uid=0):
    res = consult_celestia_oracle(question_text)
    return _create_social_game('oracle', {
        'asker_label': str(asker_label or 'Miembro')[:60],
        'asker_uid': int(asker_uid or 0),
        'question': res['question'],
        'verdict': res['verdict'],
        'probability': res['probability'],
        'detail': res['detail'],
    })


def reroll_oracle_game(gid, new_asker_label=None):
    def _mut(rec):
        if rec.get('kind') != 'oracle':
            return None, "Oráculo inválido."
        old_v = rec.get('verdict', '')
        res = consult_celestia_oracle(rec.get('question', ''))
        for _ in range(3):
            if res['verdict'] != old_v:
                break
            res = consult_celestia_oracle(rec.get('question', ''))
        if new_asker_label:
            rec['asker_label'] = str(new_asker_label)[:60]
        rec['verdict'] = res['verdict']
        rec['probability'] = res['probability']
        rec['detail'] = res['detail']
        return rec, ''
    return _mutate_social_game(gid, _mut)


def render_oracle_game_payload(g):
    import html as _html
    gid = g['id']
    txt = (
        f"🔮 <b>ORÁCULO DE CELESTIA</b>\n"
        f"────────────\n\n"
        f"👤 <b>Consulta de:</b> <b>{_html.escape(g.get('asker_label') or 'Miembro')}</b>\n"
        f"<blockquote>❓ <i>«{_html.escape(g.get('question') or '')}»</i></blockquote>\n\n"
        f"✨ <b>Respuesta:</b> <b>{_html.escape(g.get('verdict') or '')}</b> <i>({g.get('probability', 50)}%)</i>\n"
        f"💬 <i>{_html.escape(g.get('detail') or '')}</i>"
    )
    kb = [[{'text': '🔮 Otra señal del destino', 'callback_data': f"sg:ora:ag:{gid}"}]]
    return txt, kb


def auto_check_and_publish_dispatch(group_id):
    """Publica pasivamente una exclusiva diaria de Dispatch Celestia cuando se alcanza la hora configurada."""
    from django.core.cache import cache
    if not group_id:
        return
    now_local = timezone.localtime()
    today_str = now_local.strftime('%Y-%m-%d')
    done_key = f"celestia_dispatch_done_{today_str}"
    if cache.get(done_key):
        return

    cfg = get_dispatch_config()
    if not cfg.get('enabled', True):
        cache.set(done_key, True, timeout=1800)
        return
    if cfg.get('last_auto_date') == today_str:
        cache.set(done_key, True, timeout=43200)
        return

    target_hour = (cfg.get('target_hour') or '21:00').strip()
    if now_local.strftime('%H:%M') < target_hour:
        cache.set(done_key, True, timeout=300)
        return

    cache.set(done_key, True, timeout=43200)
    send_dispatch_to_group(group_id, topic_id=cfg.get('topic_id'))


# ==============================================================================
# 15. ACCIONES DE CONTACTO EN ROL CON GIFS ANIMADOS Y CONTADOR POR PAREJA
# ==============================================================================

DEFAULT_RP_ACTION_GIFS = {
    'besar': [
        "https://nekos.best/api/v2/kiss/eb798cf3-6d89-4c01-913b-bc2bc0014797.gif",
        "https://nekos.best/api/v2/kiss/de8b5bde-dba5-437e-98a4-a48123f9809c.gif",
        "https://nekos.best/api/v2/kiss/650d229e-5ddc-48d5-9868-63c6e4bcb1d7.gif",
        "https://nekos.best/api/v2/kiss/c12fcf42-6c27-42c6-a77f-28011187ab0c.gif",
        "https://nekos.best/api/v2/kiss/4c73b228-5c50-44ef-974e-1d98ad87db4b.gif",
        "https://nekos.best/api/v2/kiss/2017ea77-e18c-4829-9c35-ed2f9d831fb0.gif",
    ],
    'morder': [
        "https://nekos.best/api/v2/bite/d8cecef7-fa9e-404f-8349-15275c616699.gif",
        "https://nekos.best/api/v2/bite/ab505265-86c0-40e2-92ea-29250323f9fa.gif",
        "https://nekos.best/api/v2/bite/48ec2f3c-6488-4505-b4fa-e3d702dd2913.gif",
        "https://nekos.best/api/v2/bite/4240dcc5-3ce3-46f8-9a8a-74b9b479706b.gif",
        "https://nekos.best/api/v2/bite/5ff15901-a4fb-4d2f-bf61-97ad62d1e53e.gif",
        "https://nekos.best/api/v2/bite/fff040c2-40fa-4672-8514-9120929a3c26.gif",
    ],
    'abrazar': [
        "https://nekos.best/api/v2/hug/77ddc5f7-d8b8-44e9-9aee-a88532c4b051.gif",
        "https://nekos.best/api/v2/hug/f6861773-08f0-4410-82cd-431711b2e2de.gif",
        "https://nekos.best/api/v2/hug/28ba71e1-376d-4d4d-af5b-3aa3ba70943e.gif",
        "https://nekos.best/api/v2/hug/b979d171-f9ab-4eda-a002-6da7371ddd6b.gif",
        "https://nekos.best/api/v2/hug/4a7024b7-2ccd-4f3b-b1f3-790a71bfd5b7.gif",
        "https://nekos.best/api/v2/hug/a393a6e2-eb56-4ca2-b3bc-8c5d7978c0ce.gif",
    ],
    'acorralar': [
        "https://nekos.best/api/v2/cuddle/1680b626-35e6-4c89-bc9e-2d50d7635e0b.gif",
        "https://nekos.best/api/v2/cuddle/0b19923a-614e-4164-8eb7-06d6c7a443f3.gif",
        "https://nekos.best/api/v2/cuddle/ef3544a8-ad2e-4948-94f7-91e1f8f16c2f.gif",
        "https://nekos.best/api/v2/cuddle/e22412d7-ea85-473d-bee7-50ae93ef772e.gif",
        "https://nekos.best/api/v2/cuddle/ec5a8977-27e5-4992-b9b5-c1ad49bafbef.gif",
        "https://nekos.best/api/v2/cuddle/ce07f8a8-7f0a-4fa9-acfa-ccbb696f8789.gif",
    ],
    'seducir': [
        "https://nekos.best/api/v2/wink/40864322-9a4c-4bbc-a45a-a3e9bb7535b2.gif",
        "https://nekos.best/api/v2/wink/9e7a1492-4977-44e7-8f14-2f5c2018c329.gif",
        "https://nekos.best/api/v2/wink/ee7684f0-8399-442f-a3ca-ebfefe13fe47.gif",
        "https://nekos.best/api/v2/wink/52c33ccd-778b-4d60-9985-bb139100e162.gif",
        "https://nekos.best/api/v2/wink/b663bd2c-591e-462d-9510-c7bc4e62b8c3.gif",
        "https://nekos.best/api/v2/wink/645e5e46-bc92-4edf-a880-8708f1c079d7.gif",
    ],
    'susurrar': [
        "https://nekos.best/api/v2/blush/9c327c6b-1f63-4166-9c31-8e769e135df0.gif",
        "https://nekos.best/api/v2/blush/0d28e986-3a7a-4b39-8236-ea5506efd9c4.gif",
        "https://nekos.best/api/v2/blush/183665c5-c6f7-49dd-b414-7b85aaceaa72.gif",
        "https://nekos.best/api/v2/blush/50b11542-3d86-4368-af3c-1aa060cfcb72.gif",
        "https://nekos.best/api/v2/blush/7d662f0c-8425-4981-acb7-4392f2002c90.gif",
        "https://nekos.best/api/v2/blush/4f55c3ab-dce6-44b7-91a0-7d574752d611.gif",
    ],
    'nalgada': [
        "https://nekos.best/api/v2/slap/cf0981e5-9ae8-47cd-ae0d-aab04b22f63c.gif",
        "https://nekos.best/api/v2/slap/ba438394-0f02-4d41-8caf-8fcd560888b8.gif",
        "https://nekos.best/api/v2/slap/2cba47d6-f9c3-482a-9cb8-bfa3cc19d95c.gif",
        "https://nekos.best/api/v2/slap/cfd8f518-1d3a-4d68-a49f-3eb662fd4881.gif",
        "https://nekos.best/api/v2/slap/5ee5af7b-e12b-4640-ad92-9ec28905420f.gif",
        "https://nekos.best/api/v2/slap/4d0cca54-0382-4435-b8c7-15d0394b520d.gif",
    ],
    'acariciar': [
        "https://nekos.best/api/v2/pat/1c39d234-48b0-48e5-8c27-58677f61a212.gif",
        "https://nekos.best/api/v2/pat/ded6ce33-3122-40b1-b89d-1e3a4243cb59.gif",
        "https://nekos.best/api/v2/pat/64570c80-f7fc-4e41-99f2-6c1ac6c2a1c1.gif",
        "https://nekos.best/api/v2/pat/58c8f54e-463f-457b-b5ec-5a87217c3150.gif",
        "https://nekos.best/api/v2/pat/b9346ef0-c2f2-41e2-ba5a-926e64820db8.gif",
        "https://nekos.best/api/v2/pat/5d8db724-cc71-4283-9679-8b332daa9583.gif",
    ],
}

RP_INTERACTION_CATALOG = {
    'besar': {
        'label': '💋 Besar (/besar)',
        'title': '💋 BESO EN ROL — CELESTIA',
        'api_cat': 'kiss',
        'noun_singular': 'beso',
        'noun_plural': 'besos',
        'templates': [
            "<b>{a}</b> acorta la distancia sin previo aviso, toma a <b>{b}</b> del mentón y le roba un beso lento y profundo que deja el ambiente ardiendo.",
            "En medio de las miradas del grupo, <b>{a}</b> atrae a <b>{b}</b> por la cintura y une sus labios en un beso intenso imposible de ignorar.",
            "<b>{a}</b> arrincona suavemente a <b>{b}</b> lejos del ruido y le da un beso cargado de tensión acumulada.",
            "Con una sonrisa peligrosa, <b>{a}</b> se acerca al rostro de <b>{b}</b> y le deja un beso lento en la comisura de los labios antes de besarle de lleno.",
            "<b>{a}</b> sostiene la mirada de <b>{b}</b> por unos segundos y rompe la tensión con un beso apasionado que detiene el reloj en Celestia.",
        ],
    },
    'morder': {
        'label': '🔥 Morder (/morder)',
        'title': '🔥 MORDISCO EN ROL — CELESTIA',
        'api_cat': 'bite',
        'noun_singular': 'mordisco',
        'noun_plural': 'mordiscos',
        'templates': [
            "<b>{a}</b> se inclina hacia el cuello de <b>{b}</b> y le deja un mordisco lento y provocador que le eriza la piel.",
            "Entre un beso y un susurro, <b>{a}</b> muerde suavemente el labio inferior de <b>{b}</b> con una mirada desafiante.",
            "<b>{a}</b> se acerca por detrás a <b>{b}</b>, aparta su cabello y deja una marca sutil con un mordisco en su hombro.",
            "Sin quitarle los ojos de encima, <b>{a}</b> atrapa el labio de <b>{b}</b> en un mordisco juguetón y peligroso.",
        ],
    },
    'abrazar': {
        'label': '🫂 Abrazar (/abrazar)',
        'title': '🫂 ABRAZO EN ROL — CELESTIA',
        'api_cat': 'hug',
        'noun_singular': 'abrazo',
        'noun_plural': 'abrazos',
        'templates': [
            "<b>{a}</b> rodea a <b>{b}</b> con sus brazos en un abrazo cálido y protector, negándose a soltarle.",
            "<b>{a}</b> abraza a <b>{b}</b> por la espalda, apoyando el mentón en su hombro mientras le susurra al oído.",
            "Después de todo el caos del día, <b>{a}</b> atrae a <b>{b}</b> contra su pecho en un abrazo largo que lo dice todo sin palabras.",
            "<b>{a}</b> envuelve a <b>{b}</b> por la cintura y le sostiene cerca, sintiendo el latido acelerado de ambos.",
        ],
    },
    'acorralar': {
        'label': '⚡ Acorralar (/acorralar)',
        'title': '⚡ ACORRALAD@ EN ROL — CELESTIA',
        'api_cat': 'cuddle',
        'noun_singular': 'acorralada',
        'noun_plural': 'acorraladas',
        'templates': [
            "<b>{a}</b> apoya una mano en la pared junto al rostro de <b>{b}</b>, acorralándole sin dejarle escapatoria y respirando a centímetros de sus labios.",
            "En un rincón oscuro del pasillo, <b>{a}</b> cierra el paso a <b>{b}</b> contra la puerta y le sostiene la mirada con tensión pura.",
            "<b>{a}</b> da un paso al frente hasta dejar a <b>{b}</b> contra la pared, invadiendo su espacio personal con una sonrisa cómplice.",
            "Sin decir una sola palabra, <b>{a}</b> bloquea la salida de <b>{b}</b> con ambos brazos y se inclina peligrosamente cerca.",
        ],
    },
    'seducir': {
        'label': '🍷 Seducir (/seducir)',
        'title': '🍷 SEDUCCIÓN EN ROL — CELESTIA',
        'api_cat': 'wink',
        'noun_singular': 'provocación',
        'noun_plural': 'provocaciones',
        'templates': [
            "<b>{a}</b> recorre con la mirada a <b>{b}</b>, se acerca despacio con una copa en la mano y le dedica una sonrisa que promete peligro esta noche.",
            "<b>{a}</b> roza sutilmente los dedos de <b>{b}</b> al pasar a su lado y le lanza una mirada capaz de encender el Cuarto Rojo.",
            "Con voz baja y pausada, <b>{a}</b> le dice a <b>{b}</b> exactamente lo que harían si se quedaran diez minutos a solas.",
            "<b>{a}</b> juega con la tensión del momento, acercándose al oído de <b>{b}</b> para dejarle una provocación directa que le hace perder la concentración.",
        ],
    },
    'susurrar': {
        'label': '🌙 Susurrar (/susurrar)',
        'title': '🌙 SUSURRO AL OÍDO — CELESTIA',
        'api_cat': 'blush',
        'noun_singular': 'susurro',
        'noun_plural': 'susurros',
        'templates': [
            "<b>{a}</b> roza con sus labios la oreja de <b>{b}</b> y le susurra una confesión en voz baja que solo ellos dos pueden escuchar.",
            "Acercándose por detrás, <b>{a}</b> le susurra al oído a <b>{b}</b> una propuesta indecente para cuando termine la noche en Celestia.",
            "<b>{a}</b> aprovecha que nadie está mirando para inclinarse hacia <b>{b}</b> y susurrarle un secreto que le deja temblando.",
        ],
    },
    'nalgada': {
        'label': '🍑 Nalgada (/nalgada)',
        'title': '🍑 NALGADA EN ROL — CELESTIA',
        'api_cat': 'slap',
        'noun_singular': 'nalgada',
        'noun_plural': 'nalgadas',
        'templates': [
            "<b>{a}</b> pasa junto a <b>{b}</b> y le da una nalgada rápida y descarada con una sonrisa cómplice.",
            "Sin previo aviso, <b>{a}</b> atrae a <b>{b}</b> hacia sí y le deja una nalgada juguetona que hace voltear a medio Celestia.",
            "<b>{a}</b> le sostiene la mirada a <b>{b}</b> y marca territorio con una nalgada firme que sube la temperatura al instante.",
        ],
    },
    'acariciar': {
        'label': '✨ Acariciar (/acariciar)',
        'title': '✨ CARICIA EN ROL — CELESTIA',
        'api_cat': 'pat',
        'noun_singular': 'caricia',
        'noun_plural': 'caricias',
        'templates': [
            "<b>{a}</b> desliza sus dedos suavemente por la mejilla y el cuello de <b>{b}</b>, mirándole con complicidad.",
            "<b>{a}</b> acaricia el cabello de <b>{b}</b> con ternura mientras se acerca lentamente a su rostro.",
            "Con un toque delicado pero intenso, <b>{a}</b> recorre la mano y la cintura de <b>{b}</b> sin apartar la vista.",
        ],
    },
}


def get_custom_rp_gifs():
    """Devuelve el diccionario {action_key: [file_id_or_url, ...]} guardado por el Staff."""
    raw = _get_json('celestia_rp_gifs_v1', {})
    if not isinstance(raw, dict):
        raw = {}
    cleaned = {}
    for k in RP_INTERACTION_CATALOG.keys():
        lst = raw.get(k)
        cleaned[k] = [str(x).strip() for x in lst if str(x).strip()] if isinstance(lst, list) else []
    return cleaned


def add_custom_rp_gif(action_key, gif_ref):
    """Agrega un file_id de Telegram o URL de GIF personalizado para una acción."""
    key = (action_key or '').strip().lower()
    ref = (gif_ref or '').strip()
    if key not in RP_INTERACTION_CATALOG or not ref:
        return 0
    all_gifs = get_custom_rp_gifs()
    cur = all_gifs.get(key, [])
    if ref not in cur:
        cur.append(ref)
    if len(cur) > 40:
        cur = cur[-40:]
    all_gifs[key] = cur
    _set_json('celestia_rp_gifs_v1', all_gifs)
    return len(cur)


def clear_custom_rp_gifs(action_key=None):
    """Limpia los GIFs personalizados de una acción específica o de todas."""
    if not action_key or action_key == 'all':
        _set_json('celestia_rp_gifs_v1', {})
        return
    all_gifs = get_custom_rp_gifs()
    key = action_key.strip().lower()
    if key in all_gifs:
        all_gifs[key] = []
        _set_json('celestia_rp_gifs_v1', all_gifs)


def get_rp_gif_catalog_summary():
    """Devuelve resumen por acción para el Panel Staff (cuántos GIFs propios y cuántos integrados)."""
    custom = get_custom_rp_gifs()
    rows = []
    for k, spec in RP_INTERACTION_CATALOG.items():
        c_list = custom.get(k, [])
        d_list = DEFAULT_RP_ACTION_GIFS.get(k, [])
        rows.append({
            'key': k,
            'label': spec.get('label', k.title()),
            'custom_count': len(c_list),
            'default_count': len(d_list),
        })
    return rows


def pick_rp_action_gif(action_key):
    """Elige un GIF animado para la acción (prioriza GIFs personalizados del Staff; si no hay, usa pool/API en vivo)."""
    import random as _rnd
    import urllib.request as _ureq
    import json as _json

    key = action_key if action_key in RP_INTERACTION_CATALOG else 'besar'
    defaults = DEFAULT_RP_ACTION_GIFS.get(key) or DEFAULT_RP_ACTION_GIFS['besar']
    fallback_gif = _rnd.choice(defaults)

    custom_list = get_custom_rp_gifs().get(key, [])
    if custom_list:
        return _rnd.choice(custom_list), fallback_gif

    api_cat = RP_INTERACTION_CATALOG[key].get('api_cat', 'kiss')
    try:
        req = _ureq.Request(
            f"https://nekos.best/api/v2/{api_cat}",
            headers={'User-Agent': 'CelestiaBot/1.0'},
        )
        with _ureq.urlopen(req, timeout=2.2) as resp:
            payload = _json.loads(resp.read().decode('utf-8'))
            results = payload.get('results') or []
            if results and results[0].get('url'):
                return results[0]['url'], fallback_gif
    except Exception:
        pass

    return fallback_gif, fallback_gif


def execute_rp_interaction(action_key, actor_label, target_label):
    """Genera la narración en rol, elige el GIF animado y actualiza el contador persistente entre esa pareja."""
    import random as _rnd
    import html as _html

    key = action_key if action_key in RP_INTERACTION_CATALOG else 'besar'
    spec = RP_INTERACTION_CATALOG[key]
    a_clean = (actor_label or 'Miembro A').strip()[:60]
    b_clean = (target_label or 'Miembro B').strip()[:60]

    pair_ids = sorted([a_clean.lower(), b_clean.lower()])
    pair_key = f"{pair_ids[0]}::{pair_ids[1]}"

    stats_all = _get_json('celestia_rp_interactions_v1', {})
    if not isinstance(stats_all, dict):
        stats_all = {}
    pair_rec = stats_all.get(pair_key)
    if not isinstance(pair_rec, dict):
        pair_rec = {'total': 0, 'by_action': {}}

    by_act = pair_rec.get('by_action') if isinstance(pair_rec.get('by_action'), dict) else {}
    act_count = int(by_act.get(key, 0)) + 1
    by_act[key] = act_count
    total_count = int(pair_rec.get('total', 0)) + 1
    pair_rec['by_action'] = by_act
    pair_rec['total'] = total_count
    stats_all[pair_key] = pair_rec
    if len(stats_all) > 300:
        first_k = next(iter(stats_all))
        stats_all.pop(first_k, None)
    _set_json('celestia_rp_interactions_v1', stats_all)

    tpl = _rnd.choice(spec['templates'])
    narrative_html = tpl.format(a=_html.escape(a_clean), b=_html.escape(b_clean))
    noun = spec['noun_singular'] if act_count == 1 else spec['noun_plural']
    gif_url, fallback_gif_url = pick_rp_action_gif(key)

    return {
        'title': spec['title'],
        'narrative_html': narrative_html,
        'action_count': act_count,
        'action_noun': noun,
        'total_count': total_count,
        'gif_url': gif_url,
        'fallback_gif_url': fallback_gif_url,
    }


# ==============================================================================
# 16. DIRECTORIO PÚBLICO DE MIEMBROS («QUIÉN ES QUIÉN EN CELESTIA»)
# ==============================================================================

def get_public_members_directory():
    """Devuelve el directorio público de miembros registrados (optimizado sin N+1 + caché breve)."""
    from django.core.cache import cache as _dcache
    cached = _dcache.get('celestia_public_dir_v1')
    if cached is not None:
        return cached

    ADMIN_ID_STR = '7474444797'
    profiles_map = {p.telegram_user_id: p for p in UserProfile.objects.all()}
    all_roles = list(UserRole.objects.all())
    banned_ids = {r.telegram_id for r in all_roles if r.is_banned}
    roles_map = {r.telegram_id: r for r in all_roles if not r.is_banned}

    idols_by_tg = {}
    for idl in IdolProfile.objects.all().order_by('stage_name'):
        lbl = f"{idl.stage_name} ({idl.group})" if idl.group else idl.stage_name
        idols_by_tg.setdefault(idl.telegram_user_id, []).append(lbl)

    activities = {m['tg_id']: m for m in get_all_member_activities(idols_by_tg=idols_by_tg)}
    post_music_map = get_all_post_music_map()
    all_identities = _get_json('celestia_identity_history_v1', {})
    if not isinstance(all_identities, dict):
        all_identities = {}

    candidate_ids = (set(roles_map.keys()) | set(idols_by_tg.keys())) - banned_ids
    zero_posts = {'ig': 0, 'of': 0, 'hot': 0, 'antojo': 0}

    directory = []
    for uid in candidate_ids:
        r_obj = roles_map.get(uid)
        prof = profiles_map.get(uid)
        act = activities.get(uid, {})
        handle = (
            act.get('username')
            or (prof.username if prof and prof.username else '')
            or f"Miembro_{str(uid)[-4:]}"
        )
        if handle and not handle.startswith('@') and not handle.startswith('Miembro_') and not handle.startswith('Noble_'):
            if ' ' not in handle:
                handle = f"@{handle}"

        idol_list = idols_by_tg.get(uid, [])
        is_u_admin = (str(uid) == ADMIN_ID_STR) or bool(r_obj and r_obj.is_admin)
        is_u_mod = (not is_u_admin) and bool(r_obj and r_obj.is_moderator)
        is_u_idol = bool(idol_list) or bool(r_obj and r_obj.role == 'idol')
        is_u_client = bool(r_obj and r_obj.role in ('cliente', 'client', 'vip')) and not is_u_idol

        role_parts = []
        if is_u_admin:
            role_parts.append("👑 Admin")
        elif is_u_mod:
            role_parts.append("🛡️ Staff")
        if is_u_idol:
            role_parts.append("🎀 Idol")
        elif is_u_client:
            role_parts.append("💎 Cliente")
        role_label = " · ".join(role_parts) if role_parts else "✨ Miembro"

        pm = post_music_map.get(uid)
        pt = pm['posts_total'] if pm else zero_posts
        total_posts = pm['total_posts'] if pm else 0
        fav_artist = pm['fav_artist'] if pm else ''
        fav_track = pm['fav_track'] if pm else ''

        id_rec = all_identities.get(str(uid)) or {}
        prev_handles = [
            h for h in (id_rec.get('previous_handles') or [])
            if h and h.lower() != (handle or '').lower()
        ]
        directory.append({
            'tg_id': uid,
            'handle': handle,
            'previous_handles': prev_handles,
            'previous_handles_str': ', '.join(prev_handles),
            'role_label': role_label,
            'is_admin': is_u_admin,
            'is_mod': is_u_mod,
            'is_idol': is_u_idol,
            'idols': idol_list,
            'idols_str': ', '.join(idol_list),
            'status': act.get('status', 'active'),
            'status_label': act.get('status_label', 'Activo'),
            'msg_week': int(act.get('msg_week', 0)),
            'msg_month': int(act.get('msg_month', 0)),
            'msg_total': int(act.get('msg_total', 0)),
            'posts_total': pt,
            'total_posts': total_posts,
            'fav_artist': fav_artist,
            'fav_track': fav_track,
        })

    directory.sort(key=lambda x: (not x['is_admin'], not x['is_mod'], not x['is_idol'], -x['total_posts'], -x['msg_week'], x['handle'].lower()))
    _dcache.set('celestia_public_dir_v1', directory, timeout=20)
    return directory


# ==============================================================================
# 17. DETECTOR DE CAMBIOS DE @USUARIO Y NOMBRE («HISTORIAL DE IDENTIDAD»)
# ==============================================================================

def _normalize_real_handle(raw_username):
    u = (raw_username or '').strip()
    if not u:
        return ''
    u_no_at = u.lstrip('@').strip()
    if not u_no_at or ' ' in u_no_at or u_no_at.isdigit():
        return ''
    low = u_no_at.lower()
    if low.startswith(('miembro_', 'noble_', 'usuario_')):
        return ''
    return f"@{u_no_at}"


def track_member_identity(tg_id, username='', first_name=''):
    """
    Detecta y guarda automáticamente cualquier cambio de @username o nombre de un miembro
    para que nadie pueda ocultarse cambiándose el @usuario.
    """
    if not tg_id:
        return None
    uid_str = str(int(tg_id))
    clean_handle = _normalize_real_handle(username)
    clean_name = (first_name or '').strip()[:60]
    if clean_name.lower() in ('miembro', 'usuario', 'noble') or clean_name.lower().startswith(('miembro_', 'noble_', 'usuario_')):
        clean_name = ''

    if not clean_handle and not clean_name:
        return None

    from django.core.cache import cache as _icache
    _id_sig = f"{clean_handle}|{clean_name}"
    _id_ckey = f"celestia_id_seen_{uid_str}"
    if _icache.get(_id_ckey) == _id_sig:
        return None

    with _locked_setting_tx('celestia_identity_history_v1'):
        return _track_member_identity_locked(uid_str, int(tg_id), clean_handle, clean_name, _icache, _id_ckey, _id_sig)


def _track_member_identity_locked(uid_str, tg_id_int, clean_handle, clean_name, _icache, _id_ckey, _id_sig):
    tg_id = tg_id_int
    all_identities = _get_json('celestia_identity_history_v1', {})
    if not isinstance(all_identities, dict):
        all_identities = {}

    rec = all_identities.get(uid_str)
    now_str = timezone.localtime(timezone.now()).strftime('%d/%m/%Y %H:%M')
    changed_event = None

    if not isinstance(rec, dict):
        rec = {
            'tg_id': int(tg_id),
            'current_username': clean_handle,
            'current_name': clean_name,
            'previous_handles': [],
            'previous_names': [],
            'history': [],
            'updated_at': now_str,
        }
        all_identities[uid_str] = rec
        _set_json('celestia_identity_history_v1', all_identities)
        _icache.set(_id_ckey, _id_sig, timeout=1800)
        return None

    prev_u = rec.get('current_username') or ''
    prev_n = rec.get('current_name') or ''
    prev_handles = list(rec.get('previous_handles') or [])
    prev_names = list(rec.get('previous_names') or [])
    hist = list(rec.get('history') or [])
    dirty = False

    if clean_handle:
        if prev_u and prev_u.lower() != clean_handle.lower():
            if not any(h.lower() == prev_u.lower() for h in prev_handles):
                prev_handles.insert(0, prev_u)
            prev_handles = [h for h in prev_handles if h.lower() != clean_handle.lower()][:12]
            ev = {
                'kind': 'username',
                'old': prev_u,
                'new': clean_handle,
                'date': now_str,
            }
            hist.insert(0, ev)
            changed_event = ev
            dirty = True
        elif not prev_u:
            dirty = True
        rec['current_username'] = clean_handle

    if clean_name:
        if prev_n and prev_n.lower() != clean_name.lower():
            if not any(n.lower() == prev_n.lower() for n in prev_names):
                prev_names.insert(0, prev_n)
            prev_names = [n for n in prev_names if n.lower() != clean_name.lower()][:12]
            ev_n = {
                'kind': 'name',
                'old': prev_n,
                'new': clean_name,
                'date': now_str,
            }
            hist.insert(0, ev_n)
            if not changed_event:
                changed_event = ev_n
            dirty = True
        elif not prev_n:
            dirty = True
        rec['current_name'] = clean_name

    if dirty:
        rec['previous_handles'] = prev_handles[:12]
        rec['previous_names'] = prev_names[:12]
        rec['history'] = hist[:20]
        rec['updated_at'] = now_str
        all_identities[uid_str] = rec
        _set_json('celestia_identity_history_v1', all_identities)

    _icache.set(_id_ckey, _id_sig, timeout=1800)
    return changed_event


def get_member_identity_history(tg_id):
    if not tg_id:
        return {'current_username': '', 'current_name': '', 'previous_handles': [], 'previous_names': [], 'history': []}
    all_identities = _get_json('celestia_identity_history_v1', {})
    if not isinstance(all_identities, dict):
        all_identities = {}
    rec = all_identities.get(str(int(tg_id))) or {}
    return {
        'current_username': rec.get('current_username') or '',
        'current_name': rec.get('current_name') or '',
        'previous_handles': list(rec.get('previous_handles') or []),
        'previous_names': list(rec.get('previous_names') or []),
        'history': list(rec.get('history') or []),
    }


def find_member_identity_by_query(query_text):
    """
    Busca a un miembro por su @usuario actual, un @usuario ANTIGUO que haya usado antes,
    el nombre de su Idol, su nombre o su ID numérico.
    """
    q = (query_text or '').strip()
    if not q:
        return None
    q_low = q.lower()
    q_no_at = q_low.lstrip('@')

    all_identities = _get_json('celestia_identity_history_v1', {})
    if not isinstance(all_identities, dict):
        all_identities = {}

    matched_uid = None
    if q_no_at.isdigit():
        matched_uid = int(q_no_at)

    # 1. Buscar en el historial de identidades (actuales y antiguos @usuarios / nombres)
    if not matched_uid:
        for uid_str, rec in all_identities.items():
            if not str(uid_str).isdigit() or not isinstance(rec, dict):
                continue
            cur_u = (rec.get('current_username') or '').lower().lstrip('@')
            if cur_u and cur_u == q_no_at:
                matched_uid = int(uid_str)
                break
            for old_h in (rec.get('previous_handles') or []):
                if old_h.lower().lstrip('@') == q_no_at:
                    matched_uid = int(uid_str)
                    break
            if matched_uid:
                break

    # 2. Buscar en UserProfile e IdolProfile
    if not matched_uid:
        for p in UserProfile.objects.all():
            pu = (p.username or '').lower().lstrip('@')
            if pu and (pu == q_no_at or q_no_at in pu):
                matched_uid = p.telegram_user_id
                break

    if not matched_uid:
        idl = IdolProfile.objects.filter(stage_name__icontains=q_no_at).first()
        if idl:
            matched_uid = idl.telegram_user_id

    if not matched_uid:
        for uid_str, rec in all_identities.items():
            if not str(uid_str).isdigit() or not isinstance(rec, dict):
                continue
            cur_n = (rec.get('current_name') or '').lower()
            if cur_n and q_no_at in cur_n:
                matched_uid = int(uid_str)
                break
            for old_n in (rec.get('previous_names') or []):
                if q_no_at in old_n.lower():
                    matched_uid = int(uid_str)
                    break
            if matched_uid:
                break

    if not matched_uid:
        return None

    return build_member_identity_card(matched_uid)


def build_member_identity_card(tg_id):
    """Construye la ficha completa de identidad e historial de @usuario/nombres de un miembro."""
    uid = int(tg_id)
    prof = UserProfile.objects.filter(telegram_user_id=uid).first()
    role_obj = UserRole.objects.filter(telegram_id=uid).first()
    act = get_member_activity(uid)
    hist_data = get_member_identity_history(uid)
    idols = [
        f"{i.stage_name} ({i.group})" if i.group else i.stage_name
        for i in IdolProfile.objects.filter(telegram_user_id=uid).order_by('stage_name')
    ]

    cur_handle = (
        hist_data.get('current_username')
        or _normalize_real_handle(act.get('username'))
        or _normalize_real_handle(prof.username if prof else '')
        or (prof.username if prof and prof.username else f"Miembro_{str(uid)[-4:]}")
    )
    cur_name = hist_data.get('current_name') or act.get('first_name') or ''

    role_label = "✨ Miembro"
    if str(uid) == '7474444797' or (role_obj and role_obj.is_admin):
        role_label = "👑 Admin"
    elif role_obj and role_obj.is_moderator:
        role_label = "🛡️ Staff"
    elif idols or (role_obj and role_obj.role == 'idol'):
        role_label = "🎀 Idol"
    elif role_obj and role_obj.role in ('cliente', 'client', 'vip'):
        role_label = "💎 Cliente"

    prev_handles = [h for h in hist_data.get('previous_handles', []) if h.lower() != cur_handle.lower()]
    prev_names = [n for n in hist_data.get('previous_names', []) if n.lower() != cur_name.lower()]

    return {
        'tg_id': uid,
        'handle': cur_handle,
        'first_name': cur_name,
        'role_label': role_label,
        'idols': idols,
        'idols_str': ', '.join(idols),
        'account_age': estimate_telegram_account_age(uid),
        'previous_handles': prev_handles,
        'previous_names': prev_names,
        'history': hist_data.get('history', []),
    }


# ==============================================================================
# 18. BUZÓN «PREGÚNTAME LO QUE QUIERAS» ESTILO CURIOUSCAT / ASK (/preguntar)
# ==============================================================================

def _list_all_ask_items():
    items = _get_json('celestia_ask_box_v1', [])
    return items if isinstance(items, list) else []


def create_ask_question(target_tg_id, target_label, asker_tg_id, asker_label, question_text, is_anonymous=True):
    """Crea una nueva pregunta en el buzón Ask de un miembro."""
    q_clean = (question_text or '').strip()[:500]
    if not q_clean or not target_tg_id:
        return None
    items = _list_all_ask_items()
    seq = int(_get_json('celestia_ask_seq_v1', 0) or 0) + 1
    _set_json('celestia_ask_seq_v1', seq)

    now_str = timezone.localtime(timezone.now()).strftime('%d/%m %H:%M')
    item = {
        'id': seq,
        'target_tg_id': int(target_tg_id),
        'target_label': (target_label or f"Miembro_{str(target_tg_id)[-4:]}").strip()[:80],
        'asker_tg_id': int(asker_tg_id) if asker_tg_id else 0,
        'asker_label': (asker_label or 'Anónimo').strip()[:80],
        'is_anonymous': bool(is_anonymous),
        'question': q_clean,
        'answer': '',
        'status': 'pending',
        'created_at': now_str,
        'answered_at': '',
    }
    items.insert(0, item)
    if len(items) > 250:
        items = items[:250]
    _set_json('celestia_ask_box_v1', items)
    return item


def answer_ask_question(question_id, responder_tg_id, answer_text, is_mod=False):
    """Guarda la respuesta a una pregunta del buzón Ask y devuelve el objeto actualizado."""
    ans_clean = (answer_text or '').strip()[:700]
    if not ans_clean:
        return None, "Escribe una respuesta válida."
    try:
        qid = int(question_id)
        uid = int(responder_tg_id)
    except (ValueError, TypeError):
        return None, "ID de pregunta inválido."

    items = _list_all_ask_items()
    found = None
    for it in items:
        if int(it.get('id', 0)) == qid:
            if int(it.get('target_tg_id', 0)) != uid and not is_mod:
                return None, "Solo la persona destinataria puede responder esta pregunta."
            it['answer'] = ans_clean
            it['status'] = 'answered'
            it['answered_at'] = timezone.localtime(timezone.now()).strftime('%d/%m %H:%M')
            found = it
            break

    if not found:
        return None, f"No se encontró la pregunta #{qid}."

    _set_json('celestia_ask_box_v1', items)
    return found, "OK"


def delete_ask_question(question_id, actor_tg_id, is_mod=False):
    """Elimina o ignora una pregunta del buzón Ask."""
    try:
        qid = int(question_id)
        uid = int(actor_tg_id)
    except (ValueError, TypeError):
        return False
    items = _list_all_ask_items()
    new_items = []
    removed = False
    for it in items:
        if int(it.get('id', 0)) == qid:
            if int(it.get('target_tg_id', 0)) == uid or int(it.get('asker_tg_id', 0)) == uid or is_mod:
                removed = True
                continue
        new_items.append(it)
    if removed:
        _set_json('celestia_ask_box_v1', new_items)
    return removed


def get_ask_box_data(tg_id):
    """Devuelve las preguntas pendientes para el usuario y el muro público de preguntas respondidas."""
    uid = int(tg_id) if tg_id else 0
    items = _list_all_ask_items()
    pending_for_me = [
        it for it in items
        if int(it.get('target_tg_id', 0)) == uid and it.get('status') == 'pending'
    ]
    public_answered = [
        it for it in items
        if it.get('status') == 'answered' and it.get('answer')
    ][:40]
    return {
        'pending_for_me': pending_for_me,
        'pending_count': len(pending_for_me),
        'public_answered': public_answered,
    }



# ==============================================================================
# 19. CONTROL MENSUAL DE CAMBIOS DE IDOL (MÁXIMO 3 CAMBIOS POR MES CALENDARIO)
# ==============================================================================

IDOL_MONTHLY_CHANGE_LIMIT = 3

_SPANISH_MONTHS = {
    1: 'Enero', 2: 'Febrero', 3: 'Marzo', 4: 'Abril',
    5: 'Mayo', 6: 'Junio', 7: 'Julio', 8: 'Agosto',
    9: 'Septiembre', 10: 'Octubre', 11: 'Noviembre', 12: 'Diciembre',
}


def _current_month_key():
    now = timezone.localtime(timezone.now())
    return now.strftime('%Y-%m')


def _next_month_reset_label():
    now = timezone.localtime(timezone.now())
    next_m = 1 if now.month == 12 else (now.month + 1)
    return f"1 de {_SPANISH_MONTHS.get(next_m, 'mes siguiente')}"


def _extract_released_slots(rec):
    """
    Devuelve la lista ordenada de niveles de cupo (1, 2, ...) liberados voluntariamente este mes.
    Compatibilidad: registros antiguos que solo tenían pending_release_swaps se tratan como cupo 1
    para nunca penalizar injustamente la creación de una Idol secundaria (cupo 2).
    """
    if not isinstance(rec, dict):
        return []
    raw_slots = rec.get('released_slots')
    if isinstance(raw_slots, list):
        cleaned = []
        for s in raw_slots[:5]:
            try:
                val = int(s)
                if val >= 1:
                    cleaned.append(val)
            except (TypeError, ValueError):
                continue
        return cleaned
    legacy_cnt = max(0, min(5, int(rec.get('pending_release_swaps', 0) or 0)))
    return [1] * legacy_cnt


def _consume_matching_released_slot(slots_list, target_slot):
    """
    Consume el cupo liberado más pequeño que cubra `target_slot` (s >= target_slot).
    Devuelve (nueva_lista, consumido_bool).
    """
    t_slot = max(1, int(target_slot or 1))
    slots = list(slots_list or [])
    matching_idx = None
    matching_val = None
    for idx, val in enumerate(slots):
        if val >= t_slot and (matching_val is None or val < matching_val):
            matching_val = val
            matching_idx = idx
    if matching_idx is None:
        return slots, False
    slots.pop(matching_idx)
    return slots, True


def get_idol_change_quota(tg_id):
    """
    Devuelve el estado mensual de cambios de Idol para un usuario:
    used (0..3+), limit (3), remaining, pending_release_swaps, released_slots, month_key, next_reset, history.
    Se reinicia automáticamente el día 1 de cada mes.
    """
    uid_str = str(int(tg_id)) if tg_id else '0'
    m_key = _current_month_key()
    all_q = _get_json('celestia_idol_changes_v1', {})
    if not isinstance(all_q, dict):
        all_q = {}

    rec = all_q.get(uid_str)
    if not isinstance(rec, dict) or rec.get('month_key') != m_key:
        rec = {
            'month_key': m_key,
            'used': 0,
            'pending_release_swaps': 0,
            'released_slots': [],
            'history': [],
        }

    used = int(rec.get('used', 0))
    bonus_changes = max(0, int(rec.get('bonus_changes', 0)))
    effective_limit = IDOL_MONTHLY_CHANGE_LIMIT + bonus_changes
    released_slots = _extract_released_slots(rec)
    pending_swaps = len(released_slots)
    remaining = max(0, effective_limit - used)
    now = timezone.localtime(timezone.now())

    return {
        'month_key': m_key,
        'month_name': _SPANISH_MONTHS.get(now.month, m_key),
        'used': used,
        'bonus_changes': bonus_changes,
        'limit': effective_limit,
        'remaining': remaining,
        'can_change': remaining > 0,
        'pending_release_swaps': pending_swaps,
        'released_slots': released_slots,
        'last_released_name': (rec.get('last_released_name') or '')[:60],
        'next_reset': _next_month_reset_label(),
        'history': list(rec.get('history') or []),
    }


def normalize_idol_compare_name(name):
    """Normaliza nombres artísticos quitando acentos, espacios y símbolos para detectar la misma Idol."""
    raw = unicodedata.normalize('NFKD', str(name or '').strip())
    no_accents = ''.join(ch for ch in raw if not unicodedata.combining(ch))
    return re.sub(r'[^a-z0-9]+', '', no_accents.lower())


def _idol_name_tokens(name):
    raw = unicodedata.normalize('NFKD', str(name or '').strip())
    no_accents = ''.join(ch for ch in raw if not unicodedata.combining(ch)).lower()
    return [t for t in re.split(r'[^a-z0-9]+', no_accents) if t]


def is_same_idol_identity(old_name, new_name):
    """
    Determina si dos nombres corresponden a la misma Idol (por ejemplo, corrección de mayúsculas,
    acentos, espacios o añadir/quitar apellido como 'Jennie' <-> 'Jennie Kim' o 'Wonyoung' <-> 'Jang Wonyoung').
    Evita descontar cambios mensuales por simples correcciones de ficha o subida de foto.
    """
    a = normalize_idol_compare_name(old_name)
    b = normalize_idol_compare_name(new_name)
    if not a or not b:
        return False
    if a == b:
        return True
    ta = set(_idol_name_tokens(old_name))
    tb = set(_idol_name_tokens(new_name))
    if ta and tb and (ta.issubset(tb) or tb.issubset(ta)):
        shared = ta.intersection(tb)
        if any(len(tok) >= 3 for tok in shared):
            return True
    return False


def is_same_as_last_released_idol(tg_id, new_stage_name):
    """Devuelve True si el usuario está volviendo a registrar la misma Idol que liberó este mes."""
    if not new_stage_name:
        return False
    try:
        uid_str = str(int(tg_id))
    except (TypeError, ValueError):
        return False
    m_key = _current_month_key()
    all_q = _get_json('celestia_idol_changes_v1', {})
    if not isinstance(all_q, dict):
        return False
    rec = all_q.get(uid_str)
    if not isinstance(rec, dict) or rec.get('month_key') != m_key:
        return False
    candidates = []
    if rec.get('last_released_name'):
        candidates.append(rec.get('last_released_name'))
    for nm in (rec.get('released_names') or []):
        if nm:
            candidates.append(nm)
    return any(is_same_idol_identity(cand, new_stage_name) for cand in candidates)


def clear_same_idol_self_release(tg_id, stage_name, target_slot=1):
    """
    Limpia el cupo liberado pendiente SIN descontar ningún cambio mensual cuando la usuaria
    vuelve a registrar exactamente la misma Idol que había liberado (por ejemplo, para añadir foto).
    """
    try:
        uid_str = str(int(tg_id))
    except (TypeError, ValueError):
        return False
    m_key = _current_month_key()
    all_q = _get_json('celestia_idol_changes_v1', {})
    if not isinstance(all_q, dict):
        return False
    rec = all_q.get(uid_str)
    if not isinstance(rec, dict) or rec.get('month_key') != m_key:
        return False
    slots = _extract_released_slots(rec)
    new_slots, consumed = _consume_matching_released_slot(slots, target_slot)
    changed = bool(consumed)
    if consumed:
        rec['released_slots'] = new_slots
        rec['pending_release_swaps'] = len(new_slots)
    rel_names = [n for n in (rec.get('released_names') or []) if n]
    new_rel_names = []
    removed_one = False
    for nm in rel_names:
        if (not removed_one) and is_same_idol_identity(nm, stage_name):
            removed_one = True
            changed = True
            continue
        new_rel_names.append(nm)
    if removed_one:
        rec['released_names'] = new_rel_names
    if rec.get('last_released_name') and is_same_idol_identity(rec.get('last_released_name'), stage_name):
        rec['last_released_name'] = new_rel_names[-1] if new_rel_names else ''
        changed = True
    if changed:
        all_q[uid_str] = rec
        _set_json('celestia_idol_changes_v1', all_q)
    return changed


def will_register_count_as_swap(tg_id, current_idol_count):
    """
    Indica si registrar una nueva Idol estando con `current_idol_count` Idols activas
    cuenta como 1 cambio mensual (solo si el usuario liberó voluntariamente ese mismo
    nivel de cupo o superior este mes). Agregar una 2ª Idol (cupo secundario nuevo)
    cuando solo se liberó un cupo #1 NUNCA descuenta cambios.
    """
    target_slot = max(1, int(current_idol_count or 0) + 1)
    q = get_idol_change_quota(tg_id)
    return any(s >= target_slot for s in q.get('released_slots', []))


def clear_pending_release_for_slot(tg_id, new_idol_count=1):
    """
    Limpia un cupo liberado pendiente cuando una Idol se asigna por Staff o registro directo,
    evitando que quede un swap pendiente fantasma que luego descuente al añadir una 2ª Idol.
    """
    uid_str = str(int(tg_id))
    m_key = _current_month_key()
    all_q = _get_json('celestia_idol_changes_v1', {})
    if not isinstance(all_q, dict):
        return False
    rec = all_q.get(uid_str)
    if not isinstance(rec, dict) or rec.get('month_key') != m_key:
        return False
    slots = _extract_released_slots(rec)
    if not slots:
        return False
    new_slots, consumed = _consume_matching_released_slot(slots, new_idol_count)
    if consumed:
        rec['released_slots'] = new_slots
        rec['pending_release_swaps'] = len(new_slots)
        all_q[uid_str] = rec
        _set_json('celestia_idol_changes_v1', all_q)
    return consumed


def record_idol_change_usage(tg_id, old_name, new_name, consume_pending_release=False, target_slot=1):
    """Consume 1 de los 3 cambios mensuales de Idol permitidos y guarda el historial del mes."""
    uid_str = str(int(tg_id))
    m_key = _current_month_key()
    all_q = _get_json('celestia_idol_changes_v1', {})
    if not isinstance(all_q, dict):
        all_q = {}

    rec = all_q.get(uid_str)
    if not isinstance(rec, dict) or rec.get('month_key') != m_key:
        rec = {
            'month_key': m_key,
            'used': 0,
            'pending_release_swaps': 0,
            'released_slots': [],
            'history': [],
        }

    rec['used'] = int(rec.get('used', 0)) + 1
    slots = _extract_released_slots(rec)
    if consume_pending_release and slots:
        slots, _ = _consume_matching_released_slot(slots, target_slot)
    rec['released_slots'] = slots
    rec['pending_release_swaps'] = len(slots)

    display_old = old_name or 'Cupo liberado'
    if display_old == 'Cupo liberado' and rec.get('last_released_name'):
        display_old = f"Cupo liberado ({rec['last_released_name']})"

    hist = list(rec.get('history') or [])
    hist.insert(0, {
        'old': display_old[:60],
        'new': (new_name or '')[:60],
        'date': timezone.localtime(timezone.now()).strftime('%d/%m %H:%M'),
    })
    rec['history'] = hist[:10]
    all_q[uid_str] = rec
    _set_json('celestia_idol_changes_v1', all_q)
    return get_idol_change_quota(tg_id)


def mark_idol_self_release(tg_id, released_name='', slots_before=1):
    """
    Marca que el usuario liberó voluntariamente una Idol este mes (guardando cuántos cupos
    tenía activos antes de liberar). Si vuelve a ocupar ese mismo nivel de cupo este mes,
    contará como 1 cambio mensual; pero expandir a una 2ª Idol nueva nunca descontará cambios.
    """
    uid_str = str(int(tg_id))
    m_key = _current_month_key()
    all_q = _get_json('celestia_idol_changes_v1', {})
    if not isinstance(all_q, dict):
        all_q = {}

    rec = all_q.get(uid_str)
    if not isinstance(rec, dict) or rec.get('month_key') != m_key:
        rec = {
            'month_key': m_key,
            'used': 0,
            'pending_release_swaps': 0,
            'released_slots': [],
            'history': [],
        }

    slots = _extract_released_slots(rec)
    if len(slots) < 5:
        slots.append(max(1, int(slots_before or 1)))
    rec['released_slots'] = slots
    rec['pending_release_swaps'] = len(slots)
    if released_name:
        rec['last_released_name'] = released_name[:60]
        rel_names = list(rec.get('released_names') or [])
        rel_names.append(released_name[:60])
        rec['released_names'] = rel_names[-5:]
    all_q[uid_str] = rec
    _set_json('celestia_idol_changes_v1', all_q)
    return rec


def grant_bonus_idol_changes(tg_id, amount=1):
    """Suma cambios de Idol extra al límite mensual actual (canje de Estrellas o regalo Staff)."""
    uid_str = str(int(tg_id))
    m_key = _current_month_key()
    add_n = max(1, int(amount or 1))
    with _locked_setting_tx('celestia_idol_changes_v1'):
        all_q = _get_json('celestia_idol_changes_v1', {})
        if not isinstance(all_q, dict):
            all_q = {}
        rec = all_q.get(uid_str)
        if not isinstance(rec, dict) or rec.get('month_key') != m_key:
            rec = {
                'month_key': m_key,
                'used': 0,
                'bonus_changes': 0,
                'pending_release_swaps': 0,
                'released_slots': [],
                'history': [],
            }
        rec['bonus_changes'] = int(rec.get('bonus_changes', 0)) + add_n
        all_q[uid_str] = rec
        _set_json('celestia_idol_changes_v1', all_q)
    return get_idol_change_quota(tg_id)


def refund_idol_change_quota(tg_id, amount=1):
    """Permite al Admin/Staff devolver 1 (o más) cambios mensuales al miembro sin borrar el resto."""
    uid_str = str(int(tg_id))
    m_key = _current_month_key()
    all_q = _get_json('celestia_idol_changes_v1', {})
    if not isinstance(all_q, dict):
        return get_idol_change_quota(tg_id)
    rec = all_q.get(uid_str)
    if not isinstance(rec, dict) or rec.get('month_key') != m_key:
        return get_idol_change_quota(tg_id)
    rec['used'] = max(0, int(rec.get('used', 0)) - max(1, int(amount or 1)))
    rec['released_slots'] = []
    rec['pending_release_swaps'] = 0
    all_q[uid_str] = rec
    _set_json('celestia_idol_changes_v1', all_q)
    return get_idol_change_quota(tg_id)


def reset_idol_change_quota(tg_id):
    """Permite al Admin/Staff reiniciar el contador mensual de cambios de Idol de un miembro."""
    uid_str = str(int(tg_id))
    all_q = _get_json('celestia_idol_changes_v1', {})
    if isinstance(all_q, dict) and uid_str in all_q:
        all_q.pop(uid_str, None)
        _set_json('celestia_idol_changes_v1', all_q)
    return True


def get_idol_activity_notices():
    """Devuelve el mapa {str(tg_id): {sent_at, count, note, by}} de avisos de actividad enviados a Idols."""
    raw = _get_json('celestia_idol_warnings_v1', {})
    return raw if isinstance(raw, dict) else {}


def record_idol_activity_notice(target_tg_id, sent_by='Staff', note='', idol_names=''):
    """Registra la fecha y cantidad de avisos de inactividad enviados a una Idol para visibilidad del Staff."""
    uid_str = str(int(target_tg_id))
    all_n = get_idol_activity_notices()
    prev = all_n.get(uid_str) if isinstance(all_n.get(uid_str), dict) else {}
    now_str = timezone.localtime(timezone.now()).strftime('%d/%m %H:%M')
    all_n[uid_str] = {
        'sent_at': now_str,
        'sent_at_iso': _now_iso(),
        'count': int(prev.get('count', 0)) + 1,
        'by': (sent_by or 'Staff')[:50],
        'note': (note or '')[:140],
        'idols': (idol_names or '')[:100],
    }
    _set_json('celestia_idol_warnings_v1', all_n)
    return all_n[uid_str]


# ==============================================================================
# 20. SINCRONIZACIÓN DE BOTONES MULTI-ADMIN (SOLICITUDES DE INGRESO Y ENTREVISTAS)
# ==============================================================================

def _staff_sync_key(sync_key):
    clean = str(sync_key or '').strip()[:120]
    return f"staff_sync:{clean}"


def get_staff_alert_state(sync_key):
    """Devuelve el estado guardado de una alerta enviada al Staff (mensajes y si ya fue resuelta)."""
    rec = _get_json(_staff_sync_key(sync_key), None)
    if not isinstance(rec, dict):
        return None
    return rec


def get_all_staff_tg_ids():
    """Devuelve el conjunto de IDs de Telegram de todos los Administradores y Moderadores."""
    staff_ids = {7474444797}
    try:
        for r in UserRole.objects.all():
            if r.is_admin or r.is_moderator:
                staff_ids.add(int(r.telegram_id))
    except Exception:
        pass
    return sorted(staff_ids)


def _compose_resolved_alert_text(original_text, status_line, actor_label, resolved_time=''):
    base = (original_text or '').strip()
    # Quitar la línea vieja de invitación a pulsar botones si existe
    lines = [
        ln for ln in base.splitlines()
        if 'puedes aprobar o rechazar directo aquí' not in ln.lower()
    ]
    clean_base = "\n".join(lines).strip()
    time_part = f" · {resolved_time}" if resolved_time else ""
    footer = f"━━━━━━━━━━━━━━━━━━━━\n<b>{status_line}</b>\n🛡️ <b>Gestionado por:</b> {actor_label}{time_part}"
    if clean_base:
        return f"{clean_base}\n\n{footer}"
    return footer


def notify_staff_synced(sync_key, text, inline_keyboard=None, button_text=None, button_url=None, staff_ids=None):
    """
    Envía una tarjeta con botones a TODOS los Admins/Staff en segundo plano (0 lag),
    guardando el (chat_id, message_id) de cada Admin para que cuando CUALQUIERA apruebe
    o rechace, los botones de TODOS los demás Admins se actualicen automáticamente.
    """
    import threading
    from core.telegram_notify import send_telegram_msg_result, edit_message_text

    target_staff = list(staff_ids) if staff_ids else get_all_staff_tg_ids()
    skey = _staff_sync_key(sync_key)
    initial_rec = {
        'sync_key': str(sync_key),
        'original_text': text,
        'messages': [],
        'resolved': False,
        'status_line': '',
        'actor_label': '',
        'resolved_time': '',
        'created_at': _now_iso(),
    }
    _set_json(skey, initial_rec)

    def _dispatch():
        sent_refs = []
        for sid in target_staff:
            try:
                url_for_sid = button_url.format(tg_id=sid) if (button_url and '{tg_id}' in button_url) else button_url
                res = send_telegram_msg_result(
                    chat_id=sid,
                    text=text,
                    button_text=button_text,
                    button_url=url_for_sid,
                    inline_keyboard=inline_keyboard,
                )
                if isinstance(res, dict) and res.get('ok'):
                    mid = (res.get('result') or {}).get('message_id')
                    if mid:
                        sent_refs.append({'chat_id': int(sid), 'message_id': int(mid)})
            except Exception:
                continue

        if not sent_refs:
            return

        # Releer por si un Admin ya resolvió la solicitud mientras se enviaba a los demás
        cur = _get_json(skey, initial_rec) or initial_rec
        existing_pairs = {(int(m['chat_id']), int(m['message_id'])) for m in (cur.get('messages') or []) if isinstance(m, dict) and m.get('chat_id') and m.get('message_id')}
        merged = list(cur.get('messages') or [])
        for ref in sent_refs:
            pair = (ref['chat_id'], ref['message_id'])
            if pair not in existing_pairs:
                merged.append(ref)
                existing_pairs.add(pair)
        cur['messages'] = merged
        if not cur.get('original_text'):
            cur['original_text'] = text
        _set_json(skey, cur)

        # Si ya había sido resuelta durante el envío, actualizar al instante los mensajes recién enviados
        if cur.get('resolved'):
            final_txt = _compose_resolved_alert_text(
                cur.get('original_text', text),
                cur.get('status_line', '✅ Gestionada'),
                cur.get('actor_label', 'Staff'),
                cur.get('resolved_time', ''),
            )
            for ref in sent_refs:
                try:
                    edit_message_text(ref['chat_id'], ref['message_id'], final_txt, inline_keyboard=[])
                except Exception:
                    pass

    try:
        threading.Thread(target=_dispatch, daemon=True).start()
    except Exception:
        _dispatch()


def sync_resolve_staff_alerts(sync_key, status_line, actor_label, fallback_text='', current_chat_id=None, current_message_id=None):
    """
    Marca la solicitud como resuelta y edita los mensajes de TODOS los Admins/Staff
    quitando los botones de Aprobar/Rechazar y mostrando quién la atendió.
    """
    import threading
    from core.telegram_notify import edit_message_text

    skey = _staff_sync_key(sync_key)
    now_hm = timezone.localtime().strftime('%d/%m %H:%M')
    rec = _get_json(skey, None)
    if not isinstance(rec, dict):
        rec = {
            'sync_key': str(sync_key),
            'original_text': fallback_text or '',
            'messages': [],
        }

    msgs = list(rec.get('messages') or [])
    if current_chat_id and current_message_id:
        pair_cur = (int(current_chat_id), int(current_message_id))
        if not any(int(m.get('chat_id', 0)) == pair_cur[0] and int(m.get('message_id', 0)) == pair_cur[1] for m in msgs):
            msgs.append({'chat_id': pair_cur[0], 'message_id': pair_cur[1]})

    rec['messages'] = msgs
    rec['resolved'] = True
    rec['status_line'] = status_line
    rec['actor_label'] = actor_label
    rec['resolved_time'] = now_hm
    _set_json(skey, rec)

    final_txt = _compose_resolved_alert_text(
        rec.get('original_text') or fallback_text,
        status_line,
        actor_label,
        now_hm,
    )

    # 1. Editar de inmediato el mensaje del Admin que tocó el botón (respuesta instantánea)
    if current_chat_id and current_message_id:
        try:
            edit_message_text(int(current_chat_id), int(current_message_id), final_txt, inline_keyboard=[])
        except Exception:
            pass

    # 2. Editar los mensajes de TODOS los demás Admins en segundo plano
    other_msgs = [
        m for m in msgs
        if not (
            current_chat_id and current_message_id
            and int(m.get('chat_id', 0)) == int(current_chat_id)
            and int(m.get('message_id', 0)) == int(current_message_id)
        )
    ]
    if other_msgs:
        def _sync_others():
            for m in other_msgs:
                try:
                    edit_message_text(int(m['chat_id']), int(m['message_id']), final_txt, inline_keyboard=[])
                except Exception:
                    pass
        try:
            threading.Thread(target=_sync_others, daemon=True).start()
        except Exception:
            _sync_others()

    return final_txt


# ==============================================================================
# 21. SISTEMA DE CITAS, TIEMPO DE ROL, RESEÑAS, /BUSCOROL Y AUTO-CIERRE
# ==============================================================================

DEFAULT_RP_TOPIC_CONFIG = {
    'chat_id': None,
    'topic_id': None,
    'topic_name': '',
    'min_minutes_to_rate': 5,
    'auto_expire_available_hours': 4,
    'active_remind_hours': 4,
    'auto_close_active_hours': 6,
}


def get_rp_topic_config():
    cfg = _get_json('celestia_rp_topic_cfg_v1', None)
    if not isinstance(cfg, dict):
        return dict(DEFAULT_RP_TOPIC_CONFIG)
    merged = dict(DEFAULT_RP_TOPIC_CONFIG)
    merged.update(cfg)
    return merged


def save_rp_topic_config(
    chat_id=None,
    topic_id=None,
    topic_name=None,
    min_minutes_to_rate=None,
    auto_expire_available_hours=None,
    active_remind_hours=None,
    auto_close_active_hours=None,
    clear_topic=False,
):
    cfg = get_rp_topic_config()
    if clear_topic:
        cfg['topic_id'] = None
        cfg['chat_id'] = None
        cfg['topic_name'] = ''
    else:
        if chat_id is not None:
            cfg['chat_id'] = str(chat_id)
        if topic_id is not None:
            cfg['topic_id'] = int(topic_id) if str(topic_id).isdigit() and int(topic_id) > 0 else None
        if topic_name is not None:
            cfg['topic_name'] = str(topic_name).strip()[:80]
    if min_minutes_to_rate is not None:
        try:
            cfg['min_minutes_to_rate'] = max(0, min(60, int(min_minutes_to_rate)))
        except (ValueError, TypeError):
            pass
    if auto_expire_available_hours is not None:
        try:
            cfg['auto_expire_available_hours'] = max(1, min(24, int(auto_expire_available_hours)))
        except (ValueError, TypeError):
            pass
    if active_remind_hours is not None:
        try:
            cfg['active_remind_hours'] = max(1, min(12, int(active_remind_hours)))
        except (ValueError, TypeError):
            pass
    if auto_close_active_hours is not None:
        try:
            cfg['auto_close_active_hours'] = max(2, min(24, int(auto_close_active_hours)))
        except (ValueError, TypeError):
            pass
    if int(cfg.get('auto_close_active_hours', 6)) <= int(cfg.get('active_remind_hours', 4)):
        cfg['auto_close_active_hours'] = min(24, int(cfg.get('active_remind_hours', 4)) + 1)
    _set_json('celestia_rp_topic_cfg_v1', cfg)
    return cfg


def format_rp_duration(seconds):
    secs = max(0, int(seconds or 0))
    if secs < 60:
        return f"{secs}s"
    total_mins = secs // 60
    hrs = total_mins // 60
    mins = total_mins % 60
    if hrs <= 0:
        return f"{mins} min"
    if mins == 0:
        return f"{hrs}h"
    return f"{hrs}h {mins:02d}m"


def format_rp_minutes(total_minutes):
    mins = max(0, int(round(total_minutes or 0)))
    if mins == 0:
        return "0m"
    hrs = mins // 60
    rem = mins % 60
    if hrs <= 0:
        return f"{rem}m"
    if rem == 0:
        return f"{hrs}h"
    return f"{hrs}h {rem:02d}m"


def _rp_atomic(fn):
    """Serializa todas las transiciones de citas/rol para evitar colisiones por toques simultáneos."""
    from functools import wraps as _wraps
    @_wraps(fn)
    def _wrapped(*args, **kwargs):
        with _locked_setting_tx('celestia_rp_sessions_v1'):
            return fn(*args, **kwargs)
    return _wrapped


def _rp_check_user_eligible(uid, require_not_hiatus=False):
    """Verifica que el usuario no esté baneado y (opcionalmente) no esté en Hiatus activo."""
    try:
        ur = UserRole.objects.filter(telegram_id=int(uid)).first()
        if ur and ur.is_banned:
            return False, "Tu cuenta está restringida en Celestia y no puede usar citas de rol."
    except Exception:
        pass
    if require_not_hiatus:
        try:
            prof = UserProfile.objects.filter(telegram_user_id=int(uid)).first()
            if prof and prof.is_shield_active:
                return False, "Estás en Hiatus activo 🌙. Usa /volvi primero si ya regresaste para rolear."
        except Exception:
            pass
    return True, ''


def _rp_find_user_busy_session(sessions, uid, statuses=('requested', 'accepted', 'in_progress'), exclude_sid=None):
    """Devuelve otra sesión activa donde el usuario ya participa (como Idol o como Cliente)."""
    uid_i = int(uid)
    for k, s in sessions.items():
        if not isinstance(s, dict):
            continue
        if exclude_sid is not None and str(s.get('id', k)) == str(exclude_sid):
            continue
        if s.get('status') not in statuses:
            continue
        if int(s.get('idol_tg_id') or 0) == uid_i or int(s.get('client_tg_id') or 0) == uid_i:
            return s
    return None


def _rp_req_cooldown_remaining(session_id, uid):
    from django.core.cache import cache as _rpc
    import time as _t
    exp = _rpc.get(f"celestia_rp_req_cd_{session_id}_{int(uid)}")
    if not exp:
        return 0
    rem = int(round(float(exp) - _t.time()))
    return max(0, rem)


def _rp_set_req_cooldown(session_id, uid, seconds=25):
    from django.core.cache import cache as _rpc
    import time as _t
    _rpc.set(f"celestia_rp_req_cd_{session_id}_{int(uid)}", _t.time() + seconds, timeout=seconds + 5)


def check_rp_double_tap_confirm(action_tag, session_id, uid, window_sec=12):
    """Devuelve True si ya hubo un primer toque reciente (confirmado); False si es el primer toque."""
    from django.core.cache import cache as _rpc
    key = f"celestia_rp_confirm_{action_tag}_{session_id}_{int(uid)}"
    if _rpc.get(key):
        _rpc.delete(key)
        return True
    _rpc.set(key, True, timeout=window_sec)
    return False


def _load_rp_sessions():
    raw = _get_json('celestia_rp_sessions_v1', {})
    return raw if isinstance(raw, dict) else {}


def _save_rp_sessions(sessions_dict):
    active_statuses = ('seeking', 'available', 'requested', 'accepted', 'in_progress', 'completed')
    if len(sessions_dict) > 260:
        active_items = {k: v for k, v in sessions_dict.items() if isinstance(v, dict) and v.get('status') in active_statuses}
        closed_items = sorted(
            [(k, v) for k, v in sessions_dict.items() if k not in active_items and isinstance(v, dict)],
            key=lambda kv: int(kv[1].get('id', 0)),
            reverse=True,
        )[:200]
        pruned = dict(active_items)
        for k, v in closed_items:
            pruned[k] = v
        sessions_dict = pruned
    _set_json('celestia_rp_sessions_v1', sessions_dict)


def snooze_rp_session_reminder(session_id, actor_tg_id, hours=3, is_staff=False):
    """Pospone el recordatorio automático de un rol activo durante N horas cuando siguen jugando."""
    sid_str = str(int(session_id))
    uid_i = int(actor_tg_id or 0)
    with _locked_setting_tx('celestia_rp_sessions_v1'):
        sessions = _load_rp_sessions()
        sess = sessions.get(sid_str)
        if not isinstance(sess, dict):
            return None, "Esta sesión de rol ya no existe."
        if sess.get('status') != 'in_progress':
            return None, "Este rol ya no está activo."
        allowed = {
            int(sess.get('idol_tg_id') or 0),
            int(sess.get('client_tg_id') or 0),
            int(sess.get('duo_partner_uid') or 0),
        } - {0}
        if not is_staff and uid_i not in allowed:
            return None, "Solo los participantes del rol pueden confirmar esto."
        sess['reminder_snoozed_until'] = (timezone.now() + timedelta(hours=max(1, int(hours or 3)))).isoformat()
        sessions[sid_str] = sess
        _save_rp_sessions(sessions)
        return dict(sess), ''


def check_and_remind_long_rp_sessions(hours_threshold=3):
    """Envía recordatorio suave por DM a Idol y Cliente si un rol lleva >= hours_threshold horas abierto sin cerrarse."""
    from core.telegram_notify import send_telegram_msg
    import html as _h

    now = timezone.now()
    thresh_sec = max(1800, int(hours_threshold or 3) * 3600)
    to_notify = []

    with _locked_setting_tx('celestia_rp_sessions_v1'):
        sessions = _load_rp_sessions()
        changed = False
        for sid_k, sess in sessions.items():
            if not isinstance(sess, dict) or sess.get('status') != 'in_progress':
                continue
            rem_cnt = int(sess.get('reminder_count') or 0)
            if rem_cnt >= 3:
                continue
            st_dt = _parse_iso(sess.get('started_at'))
            if not st_dt:
                continue
            elapsed = (now - st_dt).total_seconds()
            if elapsed < thresh_sec:
                continue
            snooze_dt = _parse_iso(sess.get('reminder_snoozed_until'))
            if snooze_dt and now < snooze_dt:
                continue
            last_rem_dt = _parse_iso(sess.get('last_reminder_at'))
            if last_rem_dt and (now - last_rem_dt).total_seconds() < thresh_sec:
                continue

            sess['last_reminder_at'] = _now_iso()
            sess['reminder_count'] = rem_cnt + 1
            sessions[sid_k] = sess
            changed = True
            to_notify.append((dict(sess), int(elapsed), st_dt))
        if changed:
            _save_rp_sessions(sessions)

    sent_total = 0
    for sess, elapsed_s, st_dt in to_notify:
        sid = sess.get('id')
        el_lbl = format_rp_duration(elapsed_s)
        st_hm = timezone.localtime(st_dt).strftime('%H:%M')
        idol_n = _h.escape(sess.get('idol_name') or 'Idol')
        idol_h = _h.escape(sess.get('idol_handle') or '')
        cli_h = _h.escape(sess.get('client_handle') or 'Cliente')
        msg_txt = (
            f"⏱️ <b>Recordatorio suave — Rol #{sid} abierto</b>\n\n"
            f"🎀 <b>Idol:</b> {idol_n} ({idol_h})\n"
            f"🥂 <b>Cliente:</b> {cli_h}\n"
            f"🕒 <b>Tiempo corriendo:</b> <b>{el_lbl}</b> <i>(desde las {st_hm})</i>\n\n"
            f"<i>¿Siguen en rol o se les olvidó cerrarlo? Elige una opción abajo:</i>"
        )
        kb = [
            [
                {'text': '⏹️ Finalizar Rol', 'callback_data': f'rp_end:{sid}'},
                {'text': '💬 Seguimos en rol', 'callback_data': f'rp_keep:{sid}'},
            ],
            [
                {'text': '🚫 No ocurrió (anular)', 'callback_data': f'rp_void:{sid}'},
            ],
        ]
        recipients = {
            int(sess.get('idol_tg_id') or 0),
            int(sess.get('client_tg_id') or 0),
            int(sess.get('duo_partner_uid') or 0),
        } - {0}
        for r_uid in recipients:
            send_telegram_msg(chat_id=r_uid, text=msg_txt, inline_keyboard=kb)
            sent_total += 1
    return sent_total


def trigger_rp_long_session_check_bg():
    """Revisa roles activos olvidados (>3h) en segundo plano como máximo cada 15 min."""
    from django.core.cache import cache as _rpc
    import threading
    if _rpc.get('celestia_rp_long_rem_chk_v1'):
        return
    _rpc.set('celestia_rp_long_rem_chk_v1', True, timeout=900)
    def _run():
        try:
            check_and_remind_long_rp_sessions(hours_threshold=3)
        except Exception:
            pass
    try:
        threading.Thread(target=_run, daemon=True).start()
    except Exception:
        pass


def _load_rp_stats_raw():
    raw = _get_json('celestia_rp_stats_v1', {})
    return raw if isinstance(raw, dict) else {}


def _save_rp_stats_raw(stats_dict):
    _set_json('celestia_rp_stats_v1', stats_dict)


def _default_rp_user_stat():
    return {
        'idol_sessions': 0,
        'idol_minutes': 0,
        'idol_week_minutes': 0,
        'idol_week_sessions': 0,
        'idol_month_minutes': 0,
        'idol_month_sessions': 0,
        'week_key': _current_week_key(),
        'month_key': _current_act_month_key(),
        'ratings_sum': 0,
        'ratings_count': 0,
        'last_ratings': [],
        'recent_reviews': [],
        'by_idol': {},
        'client_sessions': 0,
        'client_minutes': 0,
        'client_week_minutes': 0,
        'client_month_sessions': 0,
        'client_month_minutes': 0,
        'last_rp_at': '',
    }


def _week_key_for_dt(dt):
    try:
        loc = timezone.localtime(dt)
    except Exception:
        loc = dt
    iso = loc.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _month_key_for_dt(dt):
    try:
        loc = timezone.localtime(dt)
    except Exception:
        loc = dt
    return loc.strftime('%Y-%m')


def _get_wallet_week_rp_map(week_key=None):
    wk = week_key or _current_week_key()
    raw = _get_json('celestia_stars_wallets_v1', {})
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k_uid, w in raw.items():
        if not str(k_uid).isdigit() or not isinstance(w, dict):
            continue
        if w.get('week_key') != wk:
            continue
        wc = w.get('week_counts') if isinstance(w.get('week_counts'), dict) else {}
        rv = int(wc.get('rp_valid', 0) or 0)
        if rv > 0:
            out[int(k_uid)] = rv
    return out


def _build_rp_session_floors_map(wk=None, mk=None, sessions=None):
    """
    Calcula pisos seguros de estadísticas de rol directamente desde celestia_rp_sessions_v1
    (incluye estados 'completed' y 'rated', además de duo_partner_uid y client_tg_id).
    """
    cur_wk = wk or _current_week_key()
    cur_mk = mk or _current_act_month_key()
    src = sessions if isinstance(sessions, dict) else (_load_rp_sessions() or {})
    floors = {}

    def _slot(uid_val):
        uid_i = int(uid_val or 0)
        if uid_i not in floors:
            floors[uid_i] = {
                'idol_sessions': 0,
                'idol_minutes': 0,
                'idol_week_sessions': 0,
                'idol_week_minutes': 0,
                'idol_month_sessions': 0,
                'idol_month_minutes': 0,
                'client_sessions': 0,
                'client_minutes': 0,
                'client_week_minutes': 0,
                'client_month_sessions': 0,
                'client_month_minutes': 0,
                'ratings_count': 0,
                'ratings_sum': 0,
                'by_idol': {},
            }
        return floors[uid_i]

    for s in src.values():
        if not isinstance(s, dict) or s.get('status') not in ('completed', 'rated'):
            continue
        dt = _parse_iso(s.get('ended_at')) or _parse_iso(s.get('started_at')) or _parse_iso(s.get('created_at'))
        s_mk = _month_key_for_dt(dt) if dt is not None else ''
        s_wk = _week_key_for_dt(dt) if dt is not None else ''
        dur_secs = int(s.get('duration_seconds') or 0)
        dur_mins = int(s.get('duration_minutes') or 0)
        if not dur_mins and dur_secs >= 30:
            dur_mins = max(1, int(round(dur_secs / 60.0)))

        idol_uid = int(s.get('idol_tg_id') or 0)
        client_uid = int(s.get('client_tg_id') or 0)
        duo_uid = int(s.get('duo_partner_uid') or 0)
        stage_k = (s.get('idol_stage_name') or '').strip().lower()

        if idol_uid > 0:
            sl = _slot(idol_uid)
            sl['idol_sessions'] += 1
            sl['idol_minutes'] += dur_mins
            if s_wk == cur_wk:
                sl['idol_week_sessions'] += 1
                sl['idol_week_minutes'] += dur_mins
            if s_mk == cur_mk:
                sl['idol_month_sessions'] += 1
                sl['idol_month_minutes'] += dur_mins
            if s.get('rating') is not None:
                try:
                    rv = int(s.get('rating'))
                    if 1 <= rv <= 10:
                        sl['ratings_count'] += 1
                        sl['ratings_sum'] += rv
                except (TypeError, ValueError):
                    pass
            if stage_k:
                sub = sl['by_idol'].setdefault(stage_k, {
                    'sessions': 0,
                    'minutes': 0,
                    'week_minutes': 0,
                    'month_sessions': 0,
                    'month_minutes': 0,
                })
                sub['sessions'] += 1
                sub['minutes'] += dur_mins
                if s_wk == cur_wk:
                    sub['week_minutes'] += dur_mins
                if s_mk == cur_mk:
                    sub['month_sessions'] += 1
                    sub['month_minutes'] += dur_mins

        if duo_uid > 0 and duo_uid != idol_uid and duo_uid != client_uid:
            dl = _slot(duo_uid)
            dl['idol_sessions'] += 1
            dl['idol_minutes'] += dur_mins
            if s_wk == cur_wk:
                dl['idol_week_sessions'] += 1
                dl['idol_week_minutes'] += dur_mins
            if s_mk == cur_mk:
                dl['idol_month_sessions'] += 1
                dl['idol_month_minutes'] += dur_mins

        if client_uid > 0 and client_uid != idol_uid and client_uid != duo_uid:
            cl = _slot(client_uid)
            cl['client_sessions'] += 1
            cl['client_minutes'] += dur_mins
            if s_wk == cur_wk:
                cl['client_week_minutes'] += dur_mins
            if s_mk == cur_mk:
                cl['client_month_sessions'] += 1
                cl['client_month_minutes'] += dur_mins

    return floors


def _count_completed_rp_sessions_by_idol_month(month_key=None):
    """Cuenta sesiones completadas/calificadas como Idol o Dúo en el mes dado desde celestia_rp_sessions_v1."""
    mk = month_key or _current_act_month_key()
    floors = _build_rp_session_floors_map(mk=mk)
    return {uid: fl['idol_month_sessions'] for uid, fl in floors.items() if fl['idol_month_sessions'] > 0}


def _enrich_rp_stat_row(raw_row, legacy_month_sessions=None, mk=None, wk=None, session_floor=None, wallet_week_rp=0):
    cur_wk = wk or _current_week_key()
    cur_mk = mk or _current_act_month_key()
    raw_dict = raw_row if isinstance(raw_row, dict) else {}
    raw_mk = raw_dict.get('month_key') or ''
    r = dict(_default_rp_user_stat())
    r.update(raw_dict)
    if r.get('week_key') != cur_wk:
        r['idol_week_minutes'] = 0
        r['idol_week_sessions'] = 0
        r['client_week_minutes'] = 0
    if raw_mk == cur_mk:
        idol_msess = int(raw_dict.get('idol_month_sessions', 0) or 0)
        idol_mmins = int(raw_dict.get('idol_month_minutes', 0) or 0)
        client_msess = int(raw_dict.get('client_month_sessions', 0) or 0)
        client_mmins = int(raw_dict.get('client_month_minutes', 0) or 0)
    elif not raw_mk and legacy_month_sessions is not None:
        idol_msess = max(0, int(legacy_month_sessions or 0))
        idol_mmins = 0
        client_msess = 0
        client_mmins = 0
    else:
        idol_msess = 0
        idol_mmins = 0
        client_msess = 0
        client_mmins = 0

    idol_sess = int(r.get('idol_sessions', 0) or 0)
    idol_mins = int(r.get('idol_minutes', 0) or 0)
    idol_wsess = int(r.get('idol_week_sessions', 0) or 0)
    idol_wmins = int(r.get('idol_week_minutes', 0) or 0)
    client_sess = int(r.get('client_sessions', 0) or 0)
    client_mins = int(r.get('client_minutes', 0) or 0)
    client_wmins = int(r.get('client_week_minutes', 0) or 0)
    cnt = int(r.get('ratings_count', 0) or 0)
    rsum = int(r.get('ratings_sum', 0) or 0)

    fl = session_floor if isinstance(session_floor, dict) else None
    if fl:
        idol_sess = max(idol_sess, int(fl.get('idol_sessions', 0) or 0))
        idol_mins = max(idol_mins, int(fl.get('idol_minutes', 0) or 0))
        idol_wsess = max(idol_wsess, int(fl.get('idol_week_sessions', 0) or 0))
        idol_wmins = max(idol_wmins, int(fl.get('idol_week_minutes', 0) or 0))
        idol_msess = max(idol_msess, int(fl.get('idol_month_sessions', 0) or 0))
        idol_mmins = max(idol_mmins, int(fl.get('idol_month_minutes', 0) or 0))
        client_sess = max(client_sess, int(fl.get('client_sessions', 0) or 0))
        client_mins = max(client_mins, int(fl.get('client_minutes', 0) or 0))
        client_wmins = max(client_wmins, int(fl.get('client_week_minutes', 0) or 0))
        client_msess = max(client_msess, int(fl.get('client_month_sessions', 0) or 0))
        client_mmins = max(client_mmins, int(fl.get('client_month_minutes', 0) or 0))
        if int(fl.get('ratings_count', 0) or 0) > cnt:
            cnt = int(fl.get('ratings_count', 0) or 0)
            rsum = int(fl.get('ratings_sum', 0) or 0)

    wrp = max(0, int(wallet_week_rp or 0))
    if wrp > 0:
        idol_wsess = max(idol_wsess, wrp)
        idol_msess = max(idol_msess, wrp)
        idol_sess = max(idol_sess, wrp)

    avg = round(rsum / cnt, 1) if cnt > 0 else None

    by_idol_enriched = {}
    raw_by_idol = r.get('by_idol') if isinstance(r.get('by_idol'), dict) else {}
    fl_by_idol = (fl.get('by_idol') if fl and isinstance(fl.get('by_idol'), dict) else {})
    all_stage_keys = set(k.lower() for k in raw_by_idol.keys()) | set(fl_by_idol.keys())
    raw_by_idol_low = {str(k).lower(): v for k, v in raw_by_idol.items() if isinstance(v, dict)}
    for k_low in all_stage_keys:
        sub = raw_by_idol_low.get(k_low) or {}
        fsub = fl_by_idol.get(k_low) or {}
        scnt = int(sub.get('ratings_count', 0) or 0)
        ssum = int(sub.get('ratings_sum', 0) or 0)
        savg = round(ssum / scnt, 1) if scnt > 0 else None
        ssess = max(int(sub.get('sessions', 0) or 0), int(fsub.get('sessions', 0) or 0))
        smins = max(int(sub.get('minutes', 0) or 0), int(fsub.get('minutes', 0) or 0))
        swmins = max(
            int(sub.get('week_minutes', 0) or 0) if sub.get('week_key') == cur_wk else 0,
            int(fsub.get('week_minutes', 0) or 0),
        )
        sm_sess = max(
            int(sub.get('month_sessions', 0) or 0) if sub.get('month_key') == cur_mk else 0,
            int(fsub.get('month_sessions', 0) or 0),
        )
        sm_mins = max(
            int(sub.get('month_minutes', 0) or 0) if sub.get('month_key') == cur_mk else 0,
            int(fsub.get('month_minutes', 0) or 0),
        )
        by_idol_enriched[k_low] = {
            'sessions': ssess,
            'minutes': smins,
            'hours_str': format_rp_minutes(smins),
            'week_minutes': swmins,
            'week_hours_str': format_rp_minutes(swmins),
            'month_sessions': sm_sess,
            'month_minutes': sm_mins,
            'ratings_count': scnt,
            'avg_rating': savg,
            'avg_rating_str': f"{savg:.1f}/10" if savg is not None else "Sin notas",
            'recent_reviews': list(sub.get('recent_reviews') or [])[:6],
        }

    return {
        'idol_sessions': idol_sess,
        'idol_minutes': idol_mins,
        'idol_hours_str': format_rp_minutes(idol_mins),
        'idol_week_minutes': idol_wmins,
        'idol_week_hours_str': format_rp_minutes(idol_wmins),
        'idol_week_sessions': idol_wsess,
        'idol_month_sessions': idol_msess,
        'idol_month_minutes': idol_mmins,
        'idol_month_hours_str': format_rp_minutes(idol_mmins),
        'ratings_count': cnt,
        'ratings_sum': rsum,
        'avg_rating': avg,
        'avg_rating_str': f"{avg:.1f}/10" if avg is not None else "Sin notas",
        'last_ratings': list(r.get('last_ratings') or [])[:10],
        'recent_reviews': list(r.get('recent_reviews') or [])[:8],
        'by_idol': by_idol_enriched,
        'client_sessions': client_sess,
        'client_minutes': client_mins,
        'client_hours_str': format_rp_minutes(client_mins),
        'client_week_minutes': client_wmins,
        'client_week_hours_str': format_rp_minutes(client_wmins),
        'client_month_sessions': client_msess,
        'client_month_minutes': client_mmins,
        'last_rp_at': r.get('last_rp_at') or '',
    }


def get_rp_user_stats(tg_id):
    uid = int(tg_id)
    wk = _current_week_key()
    mk = _current_act_month_key()
    stats = _load_rp_stats_raw()
    raw_row = stats.get(str(uid))
    floors = _build_rp_session_floors_map(wk=wk, mk=mk)
    fl = floors.get(uid)
    wallet_week_rp = _get_wallet_week_rp_map(wk).get(uid, 0)
    legacy_cnt = fl['idol_month_sessions'] if fl else 0
    return _enrich_rp_stat_row(
        raw_row,
        legacy_month_sessions=legacy_cnt,
        mk=mk,
        wk=wk,
        session_floor=fl,
        wallet_week_rp=wallet_week_rp,
    )


def get_all_rp_stats_map():
    """Carga en UNA sola consulta las estadísticas de rol, reseñas y calificaciones conciliadas con las sesiones reales."""
    wk = _current_week_key()
    mk = _current_act_month_key()
    stats = _load_rp_stats_raw()
    floors = _build_rp_session_floors_map(wk=wk, mk=mk)
    wallet_rp_map = _get_wallet_week_rp_map(wk)
    all_uids = set()
    for k in stats.keys():
        if str(k).isdigit():
            all_uids.add(int(k))
    all_uids.update(floors.keys())
    all_uids.update(wallet_rp_map.keys())
    out = {}
    for uid in all_uids:
        fl = floors.get(uid)
        out[uid] = _enrich_rp_stat_row(
            stats.get(str(uid)),
            legacy_month_sessions=(fl['idol_month_sessions'] if fl else 0),
            mk=mk,
            wk=wk,
            session_floor=fl,
            wallet_week_rp=wallet_rp_map.get(uid, 0),
        )
    return out


def get_rp_session(session_id):
    sessions = _load_rp_sessions()
    rec = sessions.get(str(session_id))
    return dict(rec) if isinstance(rec, dict) else None


def render_rp_card_payload(session, idol_stats_override=None):
    """Genera (texto_html, inline_keyboard) para cualquier tarjeta de Cita/Rol o /buscorol."""
    import html as py_html
    sid = session['id']
    st = session.get('status', 'available')
    idol_name = py_html.escape(session.get('idol_name') or 'Idol')
    idol_handle = py_html.escape(session.get('idol_handle') or '')
    client_handle = py_html.escape(session.get('client_handle') or '')
    note_raw = (session.get('note') or '').strip()
    note_block = f"\n\n<blockquote>📝 <i>«{py_html.escape(note_raw)}»</i></blockquote>" if note_raw else ""

    if st == 'seeking':
        txt = (
            f"🔍 <b>CLIENTE BUSCA ROL</b> <i>(#{sid})</i>\n"
            f"────────────\n\n"
            f"🥂 <b>Cliente:</b> <b>{client_handle}</b>"
            f"{note_block}\n\n"
            f"🎀 <i>¿Eres Idol y te interesa esta trama? Toca <b>Me interesa</b> para aceptar la cita.</i>"
        )
        kb = [
            [{'text': '✨ Me interesa (Idols)', 'callback_data': f'rp_claim_seek:{sid}'}],
            [{'text': '🔕 Cancelar búsqueda', 'callback_data': f'rp_cancel:{sid}'}],
        ]
        return txt, kb

    if st == 'available':
        ist = idol_stats_override
        if ist is None and session.get('idol_tg_id'):
            ist = get_rp_user_stats(session['idol_tg_id'])
        stage_k = (session.get('idol_stage_name') or '').strip().lower()
        sub_st = (ist or {}).get('by_idol', {}).get(stage_k) if stage_k else None
        if sub_st and sub_st.get('ratings_count', 0) > 0:
            rating_line = f"⭐ <b>{sub_st['avg_rating_str']}</b> ({sub_st['ratings_count']} notas) · ⏱️ {sub_st['hours_str']}"
        elif ist and ist.get('ratings_count', 0) > 0:
            rating_line = f"⭐ <b>{ist['avg_rating_str']}</b> ({ist['ratings_count']} notas) · ⏱️ {ist['idol_hours_str']}"
        else:
            rating_line = "✨ <i>Nueva en el tablero de citas</i>"

        ad_style_key = (session.get('ad_style') or 'classic').strip().lower()
        st_meta = RP_AD_STYLES.get(ad_style_key, RP_AD_STYLES['classic'])
        custom_title = (session.get('ad_title') or '').strip()
        custom_phrase = (session.get('ad_phrase') or '').strip()
        custom_genres = (session.get('ad_genres') or '').strip()
        custom_sched = (session.get('ad_schedule') or '').strip()

        if custom_title:
            header_line = f"{st_meta['badge']} <b>{py_html.escape(custom_title)}</b> <i>(#{sid})</i>"
        else:
            header_line = f"{st_meta['header']} <b>(#{sid})</b>"

        meta_extra = []
        if custom_genres:
            meta_extra.append(f"🎭 <b>Temáticas:</b> {py_html.escape(custom_genres)}")
        if custom_sched:
            meta_extra.append(f"⏰ <b>Horario:</b> {py_html.escape(custom_sched)}")

        quote_lines = []
        if custom_phrase:
            quote_lines.append(f"💬 <i>«{py_html.escape(custom_phrase)}»</i>")
        if note_raw and note_raw.lower() != custom_phrase.lower():
            quote_lines.append(f"📝 <b>Nota de hoy:</b> <i>«{py_html.escape(note_raw)}»</i>")

        meta_block = ("\n\n" + "\n".join(meta_extra)) if meta_extra else ""
        quote_block = ("\n\n<blockquote>" + "\n".join(quote_lines) + "</blockquote>") if quote_lines else ""
        duo_line = ""
        if session.get('duo_partner_uid'):
            dp_h = py_html.escape(session.get('duo_partner_handle') or 'Compañera')
            du_n = py_html.escape(session.get('duo_unit_name') or 'Dúo Oficial')
            duo_line = f"👯‍♀️ <b>Sub-unidad ({du_n}):</b> con {dp_h}\n"
        sep_line = st_meta['sep']
        txt = (
            f"{header_line}\n"
            f"{sep_line}\n\n"
            f"{st_meta['icon']} <b>Idol:</b> {idol_name} ({idol_handle})\n"
            f"{duo_line}"
            f"📊 {rating_line}"
            f"{meta_block}"
            f"{quote_block}\n\n"
            f"{st_meta['cta']}"
        )
        kb = [
            [{'text': '📩 Solicitar Rol', 'callback_data': f'rp_req:{sid}'}],
            [{'text': '🔕 Retirar disponibilidad', 'callback_data': f'rp_cancel:{sid}'}],
        ]
        return txt, kb

    if st == 'requested':
        txt = (
            f"📩 <b>SOLICITUD DE ROL PENDIENTE</b> <i>(#{sid})</i>\n"
            f"────────────\n\n"
            f"🎀 <b>Idol:</b> {idol_name} ({idol_handle})\n"
            f"🥂 <b>Solicita:</b> <b>{client_handle}</b>"
            f"{note_block}\n\n"
            f"⏳ <i>Esperando que <b>{idol_name}</b> acepte o rechace la cita...</i>"
        )
        kb = [
            [
                {'text': '✅ Aceptar Rol', 'callback_data': f'rp_acc:{sid}'},
                {'text': '❌ Rechazar', 'callback_data': f'rp_rej:{sid}'},
            ],
            [{'text': '↩️ Retirar solicitud', 'callback_data': f'rp_cancel:{sid}'}],
        ]
        return txt, kb

    if st == 'accepted':
        origin_tag = " · vía /buscorol" if session.get('origin') == 'seek' else ""
        txt = (
            f"✅ <b>ROL CONFIRMADO</b> <i>(#{sid}{origin_tag})</i>\n"
            f"────────────\n\n"
            f"🎀 <b>Idol:</b> {idol_name} ({idol_handle})\n"
            f"🥂 <b>Cliente:</b> <b>{client_handle}</b>"
            f"{note_block}\n\n"
            f"💬 <i>Escríbanse primero por privado. Pulsen <b>▶️ Iniciar Rol</b> solo cuando ambos ya estén hablando y listos.</i>"
        )
        kb = [[{'text': '▶️ Iniciar Rol', 'callback_data': f'rp_start:{sid}'}]]
        dm_row = []
        raw_ih = (session.get('idol_handle') or '').strip()
        raw_ch = (session.get('client_handle') or '').strip()
        if raw_ih.startswith('@') and len(raw_ih) > 3 and re.match(r'^@[A-Za-z0-9_]{3,40}$', raw_ih):
            dm_row.append({'text': f"💬 Chat con Idol", 'url': f"https://t.me/{raw_ih.lstrip('@')}"})
        if raw_ch.startswith('@') and len(raw_ch) > 3 and re.match(r'^@[A-Za-z0-9_]{3,40}$', raw_ch):
            dm_row.append({'text': f"💬 Chat con Cliente", 'url': f"https://t.me/{raw_ch.lstrip('@')}"})
        if dm_row:
            kb.append(dm_row)
        alt_choices = session.get('idol_alt_choices') or []
        if isinstance(alt_choices, list) and len(alt_choices) > 1:
            cur_stage = (session.get('idol_stage_name') or '').strip().lower()
            swap_row = []
            for idx, ch in enumerate(alt_choices[:2]):
                ch_stage = (ch.get('stage_name') or '').strip()
                if ch_stage and ch_stage.lower() != cur_stage:
                    swap_row.append({'text': f"🔄 Usar a {ch_stage[:22]}", 'callback_data': f'rp_swap_idol:{sid}:{idx}'})
            if swap_row:
                kb.append(swap_row)
        kb.append([{'text': '🚫 Cancelar cita', 'callback_data': f'rp_cancel:{sid}'}])
        return txt, kb

    if st == 'in_progress':
        started_lbl = ''
        elapsed_lbl = ''
        if session.get('started_at'):
            try:
                started_dt = _parse_iso(session['started_at'])
                if started_dt:
                    started_lbl = timezone.localtime(started_dt).strftime('%H:%M')
                    el_secs = max(0, int((timezone.now() - started_dt).total_seconds()))
                    if el_secs >= 60:
                        elapsed_lbl = format_rp_duration(el_secs)
            except Exception:
                started_lbl = ''
                elapsed_lbl = ''
        time_tail = f" · <b>Llevan {elapsed_lbl}</b>" if elapsed_lbl else " <i>(contando tiempo...)</i>"
        txt = (
            f"🔴 <b>EN ROL ACTIVO</b> <i>(#{sid})</i>\n"
            f"────────────\n\n"
            f"🎀 <b>Idol:</b> {idol_name} ({idol_handle})\n"
            f"🥂 <b>Cliente:</b> <b>{client_handle}</b>\n"
            f"⏱️ <b>Iniciado:</b> {started_lbl or 'Ahora'}{time_tail}"
            f"{note_block}\n\n"
            f"⏹️ <i>Al terminar, cualquiera de los dos toca <b>Finalizar Rol</b> (o escribe <code>/finrol</code>).</i>"
        )
        kb = [
            [
                {'text': '⏱️ Ver tiempo', 'callback_data': f'rp_ping:{sid}'},
                {'text': '⏹️ Finalizar Rol', 'callback_data': f'rp_end:{sid}'},
            ],
            [
                {'text': '🚫 No ocurrió (Anular)', 'callback_data': f'rp_void:{sid}'},
            ],
        ]
        return txt, kb

    if st == 'completed':
        dur_str = format_rp_duration(session.get('duration_seconds', 0))
        cfg_r = get_rp_topic_config()
        min_m = int(cfg_r.get('min_minutes_to_rate', 5) or 0)
        reason_line = ""
        if session.get('close_reason') == 'auto_closed':
            reason_line = "\n⏰ <i>Cerrado automáticamente por límite de horas activas.</i>"
        elif session.get('close_reason') == 'staff_forced':
            by_s = py_html.escape(session.get('closed_by') or 'Staff')
            reason_line = f"\n🛡️ <i>Cierre forzado por {by_s}.</i>"

        if session.get('can_rate', False):
            txt = (
                f"🏁 <b>ROL FINALIZADO</b> <i>(#{sid})</i>\n"
                f"────────────\n\n"
                f"🎀 <b>Idol:</b> {idol_name} ({idol_handle})\n"
                f"🥂 <b>Cliente:</b> <b>{client_handle}</b>\n"
                f"⏱️ <b>Duración:</b> <b>{dur_str}</b>{reason_line}\n\n"
                f"⭐ <b>{client_handle}</b>, califica tu rol del <b>1 al 10</b>:"
            )
            kb = [
                [{'text': str(n), 'callback_data': f'rp_rate:{sid}:{n}'} for n in range(1, 6)],
                [{'text': str(n), 'callback_data': f'rp_rate:{sid}:{n}'} for n in range(6, 11)],
                [{'text': '🚫 El rol no ocurrió (Anular sin calificar)', 'callback_data': f'rp_void:{sid}'}],
            ]
            return txt, kb
        txt = (
            f"🏁 <b>ROL FINALIZADO</b> <i>(#{sid})</i>\n"
            f"────────────\n\n"
            f"🎀 <b>Idol:</b> {idol_name} ({idol_handle})\n"
            f"🥂 <b>Cliente:</b> <b>{client_handle}</b>\n"
            f"⏱️ <b>Duración:</b> <b>{dur_str}</b>{reason_line}\n\n"
            f"<i>Se requieren al menos {min_m} min para habilitar calificación 1–10.</i>"
        )
        return txt, []

    if st == 'rated':
        dur_str = format_rp_duration(session.get('duration_seconds', 0))
        score = int(session.get('rating') or 0)
        ist = idol_stats_override
        if ist is None and session.get('idol_tg_id'):
            ist = get_rp_user_stats(session['idol_tg_id'])
        avg_str = ist.get('avg_rating_str', f'{score}/10') if ist else f'{score}/10'
        tot_r = ist.get('ratings_count', 1) if ist else 1
        review_raw = (session.get('review_text') or '').strip()
        review_block = f"\n\n<blockquote>💬 <i>«{py_html.escape(review_raw)}»</i></blockquote>" if review_raw else ""
        txt = (
            f"🌟 <b>ROL CALIFICADO</b> <i>(#{sid})</i>\n"
            f"────────────\n\n"
            f"🎀 <b>Idol:</b> {idol_name} ({idol_handle})\n"
            f"🥂 <b>Cliente:</b> <b>{client_handle}</b>\n"
            f"⏱️ <b>Duración:</b> <b>{dur_str}</b>\n\n"
            f"⭐ <b>Calificación:</b> <b>{score}/10</b>\n"
            f"📊 <b>Promedio de {idol_name}:</b> <b>{avg_str}</b> <i>({tot_r} notas)</i>"
            f"{review_block}"
        )
        kb = []
        if not review_raw:
            kb = [[{'text': '✍️ Añadir reseña corta (opcional)', 'callback_data': f'rp_review_btn:{sid}'}]]
        return txt, kb

    # cancelled / expired / staff_forced / not_held / staff_annulled
    close_reason = session.get('close_reason') or ''
    if close_reason == 'auto_expired':
        if session.get('origin') == 'seek' and not session.get('idol_tg_id'):
            txt = f"⏰ <b>Búsqueda de rol #{sid} expirada por inactividad</b>\n🥂 {client_handle} ya no figura en búsqueda."
        else:
            txt = f"⏰ <b>Disponibilidad #{sid} expirada por inactividad</b>\n🎀 {idol_name} ({idol_handle}) fue cerrada automáticamente."
    elif close_reason == 'not_held':
        pair_txt = f"🎀 {idol_name} × {client_handle}" if client_handle else f"🎀 {idol_name}"
        txt = (
            f"🚫 <b>Cita #{sid} anulada — El rol no ocurrió</b>\n"
            f"{pair_txt}\n"
            f"<i>Sin conteo de tiempo ni calificación.</i>"
        )
    elif close_reason == 'staff_annulled':
        by_s = py_html.escape(session.get('closed_by') or 'Staff')
        note_s = f"\n📝 <i>{py_html.escape(session['staff_close_note'])}</i>" if session.get('staff_close_note') else ""
        pair_txt = f"🎀 {idol_name} × {client_handle}" if client_handle else f"🎀 {idol_name}"
        txt = (
            f"🛡️ <b>Rol #{sid} anulado por {by_s}</b>\n"
            f"{pair_txt}{note_s}\n"
            f"<i>Calificación y conteo removidos del historial.</i>"
        )
    elif close_reason == 'staff_forced':
        by_s = py_html.escape(session.get('closed_by') or 'Staff')
        txt = f"🛡️ <b>Cita #{sid} cerrada por {by_s}</b>\n🎀 {idol_name} {f'× {client_handle}' if client_handle else ''}".strip()
    elif close_reason == 'member_left':
        txt = f"🔕 <b>Tarjeta de rol #{sid} cerrada automáticamente</b>\n<i>El participante abandonó el grupo oficial.</i>"
    elif session.get('origin') == 'seek' and not session.get('idol_tg_id'):
        txt = f"🔕 <b>Búsqueda de rol #{sid} cancelada</b>\n🥂 {client_handle} retiró su solicitud."
    else:
        txt = f"🔕 <b>Disponibilidad / Cita #{sid} cerrada</b>\n🎀 {idol_name} ({idol_handle}) ya no está disponible en esta tarjeta."
    return txt, []


# --- Multi-Idol Draft Picker for /disponible ---

def create_rp_idol_draft(tg_id, handle, note, idols_list, chat_id, topic_id=None):
    """Guarda un borrador temporal (15 min) para que una Idol con 2 personajes elija con cuál abrir /disponible."""
    drafts = _get_json('celestia_rp_drafts_v1', {})
    if not isinstance(drafts, dict):
        drafts = {}
    now_ts = int(timezone.now().timestamp())
    # Prune expired drafts (> 15 min)
    drafts = {k: v for k, v in drafts.items() if isinstance(v, dict) and (now_ts - int(v.get('ts', 0))) < 900}
    seq = int(_get_json('celestia_rp_draft_seq_v1', 0) or 0) + 1
    _set_json('celestia_rp_draft_seq_v1', seq)
    draft = {
        'id': seq,
        'tg_id': int(tg_id),
        'handle': str(handle or '')[:80],
        'note': (note or '').strip()[:160],
        'idols': idols_list[:4],
        'chat_id': int(chat_id) if chat_id else None,
        'topic_id': int(topic_id) if topic_id else None,
        'ts': now_ts,
    }
    drafts[str(seq)] = draft
    if len(drafts) > 40:
        keys_sorted = sorted(drafts.keys(), key=lambda x: int(drafts[x].get('ts', 0)), reverse=True)[:30]
        drafts = {k: drafts[k] for k in keys_sorted}
    _set_json('celestia_rp_drafts_v1', drafts)
    return draft


def consume_rp_idol_draft(draft_id, actor_tg_id):
    drafts = _get_json('celestia_rp_drafts_v1', {})
    if not isinstance(drafts, dict):
        return None, "Esta selección ya expiró. Escribe /disponible de nuevo."
    d = drafts.get(str(draft_id))
    if not isinstance(d, dict):
        return None, "Esta selección ya expiró. Escribe /disponible de nuevo."
    if int(d.get('tg_id', 0)) != int(actor_tg_id):
        return None, "Solo la dueña de este comando puede elegir su Idol."
    drafts.pop(str(draft_id), None)
    _set_json('celestia_rp_drafts_v1', drafts)
    return d, ''


def switch_rp_session_idol(session_id, actor_tg_id, choice_idx):
    """Permite a una Idol con 2 personajes cambiar qué personaje usará antes de pulsar Iniciar Rol."""
    sessions = _load_rp_sessions()
    s = sessions.get(str(session_id))
    if not isinstance(s, dict):
        return None, "Esta cita ya no existe."
    if s.get('status') != 'accepted':
        return None, "Solo puedes cambiar de personaje antes de iniciar el rol."
    if int(s.get('idol_tg_id', 0)) != int(actor_tg_id):
        return None, "Solo la Idol de esta cita puede cambiar su personaje."
    choices = s.get('idol_alt_choices') or []
    try:
        idx = int(choice_idx)
        chosen = choices[idx]
    except (ValueError, IndexError, TypeError):
        return None, "Personaje inválido."
    s['idol_stage_name'] = (chosen.get('stage_name') or '')[:60]
    s['idol_name'] = (chosen.get('label') or chosen.get('stage_name') or s.get('idol_name'))[:100]
    _save_rp_sessions(sessions)
    return dict(s), ''


def _expire_stale_rp_sessions(sessions):
    cfg = get_rp_topic_config()
    exp_hrs = max(1, int(cfg.get('auto_expire_available_hours', 4) or 4))
    close_hrs = max(2, int(cfg.get('auto_close_active_hours', 6) or 6))
    now = timezone.now()
    changed = False
    for sid, s in list(sessions.items()):
        if not isinstance(s, dict):
            continue
        st = s.get('status')
        if st in ('available', 'seeking'):
            dt = _parse_iso(s.get('created_at'))
            if dt and (now - dt).total_seconds() > exp_hrs * 3600:
                s['status'] = 'cancelled'
                s['close_reason'] = 'auto_expired'
                s['ended_at'] = _now_iso()
                changed = True
        elif st == 'requested':
            dt = _parse_iso(s.get('requested_at')) or _parse_iso(s.get('created_at'))
            if dt and (now - dt).total_seconds() > exp_hrs * 3600:
                s['status'] = 'cancelled'
                s['close_reason'] = 'auto_expired'
                s['ended_at'] = _now_iso()
                changed = True
        elif st == 'accepted':
            dt = _parse_iso(s.get('accepted_at')) or _parse_iso(s.get('created_at'))
            if dt and (now - dt).total_seconds() > exp_hrs * 3600:
                s['status'] = 'cancelled'
                s['close_reason'] = 'auto_expired'
                s['ended_at'] = _now_iso()
                changed = True
        elif st == 'in_progress':
            dt = _parse_iso(s.get('started_at'))
            if dt and (now - dt).total_seconds() > close_hrs * 3600:
                dur_mins = close_hrs * 60
                s['status'] = 'completed'
                s['close_reason'] = 'auto_closed'
                s['ended_at'] = _now_iso()
                s['duration_seconds'] = close_hrs * 3600
                s['can_rate'] = True
                if not s.get('stats_credited'):
                    s['stats_credited'] = True
                    try:
                        _credit_rp_session_stats(s, dur_mins)
                    except Exception:
                        pass
                changed = True
    return changed


def run_rp_auto_cleanup():
    """
    Revisa sesiones de rol colgadas/expiradas, envía recordatorios por DM antes de cerrar,
    actualiza las tarjetas reales en Telegram y cierra las vencidas automáticamente.
    """
    import html as py_html
    from .telegram_notify import send_telegram_msg, edit_message_text

    cfg = get_rp_topic_config()
    exp_hrs = max(1, int(cfg.get('auto_expire_available_hours', 4) or 4))
    remind_hrs = max(1, int(cfg.get('active_remind_hours', 4) or 4))
    close_hrs = max(remind_hrs + 1, int(cfg.get('auto_close_active_hours', 6) or 6))

    pending_card_updates = []
    pending_dms = []
    pending_star_awards = []

    with _locked_setting_tx('celestia_rp_sessions_v1'):
        sessions = _load_rp_sessions()
        now = timezone.now()
        changed = False
        stats_changed = False
        summary = {'expired': 0, 'reminded': 0, 'auto_closed': 0}

        for sid, s in list(sessions.items()):
            if not isinstance(s, dict):
                continue
            st = s.get('status')

            # 1. Expirar available / seeking / requested / accepted sin actividad
            if st in ('available', 'seeking', 'requested', 'accepted'):
                ref_iso = (
                    s.get('accepted_at') if st == 'accepted'
                    else s.get('requested_at') if st == 'requested'
                    else s.get('created_at')
                ) or s.get('created_at')
                dt = _parse_iso(ref_iso)
                if dt and (now - dt).total_seconds() >= exp_hrs * 3600:
                    prev_st = st
                    s['status'] = 'cancelled'
                    s['close_reason'] = 'auto_expired'
                    s['ended_at'] = _now_iso()
                    changed = True
                    summary['expired'] += 1
                    pending_card_updates.append(dict(s))
                    if prev_st == 'seeking' and s.get('client_tg_id'):
                        pending_dms.append((
                            s['client_tg_id'],
                            f"⏰ Tu búsqueda de rol <b>#{s['id']}</b> se cerró automáticamente tras {exp_hrs}h sin reclamo. Puedes abrir otra con <code>/buscorol</code> cuando quieras.",
                        ))
                    elif s.get('idol_tg_id'):
                        pending_dms.append((
                            s['idol_tg_id'],
                            f"⏰ Tu tarjeta de cita <b>#{s['id']}</b> ({py_html.escape(s.get('idol_name') or 'Idol')}) expiró automáticamente tras {exp_hrs}h sin iniciar rol. Usa <code>/disponible</code> cuando vuelvas a estar libre.",
                        ))
                    continue

            # 2. Recordar o auto-cerrar roles activos olvidados
            if st == 'in_progress':
                dt = _parse_iso(s.get('started_at'))
                if not dt:
                    continue
                elapsed_secs = (now - dt).total_seconds()
                if elapsed_secs >= close_hrs * 3600:
                    dur_secs = close_hrs * 3600
                    dur_mins = close_hrs * 60
                    min_m = int(cfg.get('min_minutes_to_rate', 5) or 0)
                    s['status'] = 'completed'
                    s['close_reason'] = 'auto_closed'
                    s['ended_at'] = _now_iso()
                    s['duration_seconds'] = dur_secs
                    s['can_rate'] = (dur_secs >= min_m * 60)
                    changed = True
                    stats_changed = True
                    summary['auto_closed'] += 1
                    if not s.get('stats_credited'):
                        s['stats_credited'] = True
                        _credit_rp_session_stats(s, dur_mins)
                    pending_star_awards.append(dict(s))
                    pending_card_updates.append(dict(s))
                    for uid_n in {int(s.get('idol_tg_id') or 0), int(s.get('duo_partner_uid') or 0), int(s.get('client_tg_id') or 0)}:
                        if uid_n:
                            pending_dms.append((
                                uid_n,
                                (
                                    f"⏰ El rol <b>#{s['id']}</b> ({py_html.escape(s.get('idol_name') or 'Idol')} × {py_html.escape(s.get('client_handle') or 'Cliente')}) "
                                    f"se cerró automáticamente al alcanzar el máximo de {close_hrs}h activas. "
                                    f"El cliente ya puede calificarlo (1–10) en la tarjeta del tema de Citas."
                                ),
                            ))
                elif elapsed_secs >= remind_hrs * 3600 and not s.get('reminded_at'):
                    s['reminded_at'] = _now_iso()
                    s['timer_refreshed_at'] = _now_iso()
                    changed = True
                    summary['reminded'] += 1
                    pending_card_updates.append(dict(s))
                    for uid_n in {int(s.get('idol_tg_id') or 0), int(s.get('duo_partner_uid') or 0), int(s.get('client_tg_id') or 0)}:
                        if uid_n:
                            pending_dms.append((
                                uid_n,
                                (
                                    f"⏰ <b>Recordatorio de Rol #{s['id']}</b>\n"
                                    f"Llevan más de <b>{remind_hrs}h</b> con el rol activo. "
                                    f"Si ya terminaron, toquen <b>⏹️ Finalizar Rol</b> en el tema de Citas o escriban <code>/finrol</code> "
                                    f"(se cerrará automáticamente al llegar a {close_hrs}h)."
                                ),
                            ))
                elif elapsed_secs >= 300:
                    last_ref_dt = _parse_iso(s.get('timer_refreshed_at')) or dt
                    if (now - last_ref_dt).total_seconds() >= 540:
                        s['timer_refreshed_at'] = _now_iso()
                        changed = True
                        pending_card_updates.append(dict(s))

        if changed:
            _save_rp_sessions(sessions)

    if stats_changed:
        invalidate_directory_cache()
    for s_aw in pending_star_awards:
        try:
            from core import stars_store
            stars_store.award_rp_completion_stars(s_aw)
        except Exception:
            pass
    for s_up in pending_card_updates:
        try:
            if s_up.get('chat_id') and s_up.get('message_id'):
                txt, kb = render_rp_card_payload(s_up)
                update_rp_card_message(s_up, text=txt, inline_keyboard=kb)
        except Exception:
            pass
    for uid_n, txt_dm in pending_dms:
        try:
            send_telegram_msg(chat_id=uid_n, text=txt_dm)
        except Exception:
            pass
    return summary


def trigger_rp_auto_cleanup_bg():
    """Ejecuta run_rp_auto_cleanup() en segundo plano como máximo cada 10 minutos."""
    from django.core.cache import cache as _rpcache
    import threading
    if _rpcache.get('celestia_rp_auto_cleanup_v1'):
        return
    _rpcache.set('celestia_rp_auto_cleanup_v1', True, timeout=600)

    def _run():
        try:
            run_rp_auto_cleanup()
        except Exception:
            pass

    try:
        threading.Thread(target=_run, daemon=True).start()
    except Exception:
        pass


def list_active_rp_sessions():
    sessions = _load_rp_sessions()
    if _expire_stale_rp_sessions(sessions):
        _save_rp_sessions(sessions)
    active_st = ('seeking', 'available', 'requested', 'accepted', 'in_progress')
    items = [s for s in sessions.values() if isinstance(s, dict) and s.get('status') in active_st]
    items.sort(key=lambda x: int(x.get('id', 0)), reverse=True)
    return items


def find_active_rp_session_for_user(tg_id, statuses=('in_progress', 'accepted', 'requested', 'available', 'seeking')):
    uid = int(tg_id)
    sessions = _load_rp_sessions()
    if _expire_stale_rp_sessions(sessions):
        _save_rp_sessions(sessions)
    for st in statuses:
        for s in sorted(sessions.values(), key=lambda x: int(x.get('id', 0)) if isinstance(x, dict) else 0, reverse=True):
            if not isinstance(s, dict) or s.get('status') != st:
                continue
            if int(s.get('idol_tg_id') or 0) == uid or int(s.get('duo_partner_uid') or 0) == uid or int(s.get('client_tg_id') or 0) == uid:
                return dict(s)
    return None


@_rp_atomic
def create_rp_availability(idol_tg_id, idol_handle, idol_name, note='', chat_id=None, topic_id=None, idol_stage_name='', duo_partner_uid=0, duo_partner_handle='', duo_unit_name=''):
    uid = int(idol_tg_id)
    ok_el, err_el = _rp_check_user_eligible(uid, require_not_hiatus=True)
    if not ok_el:
        return {'error': err_el}, 'blocked'
    sessions = _load_rp_sessions()
    if _expire_stale_rp_sessions(sessions):
        _save_rp_sessions(sessions)

    busy = _rp_find_user_busy_session(sessions, uid, statuses=('available', 'requested', 'accepted', 'in_progress'))
    if busy:
        return dict(busy), 'already_open'

    seq = int(_get_json('celestia_rp_seq_v1', 0) or 0) + 1
    _set_json('celestia_rp_seq_v1', seq)

    ad_cfg = get_rp_ad_config(uid, stage_name=idol_stage_name)
    session = {
        'id': seq,
        'origin': 'idol',
        'status': 'available',
        'idol_tg_id': uid,
        'idol_handle': str(idol_handle or f"Idol_{str(uid)[-4:]}")[:80],
        'idol_name': str(idol_name or idol_handle or 'Idol')[:100],
        'idol_stage_name': str(idol_stage_name or '').strip()[:60],
        'idol_alt_choices': [],
        'duo_partner_uid': int(duo_partner_uid or 0),
        'duo_partner_handle': str(duo_partner_handle or '')[:80],
        'duo_unit_name': str(duo_unit_name or '')[:60],
        'note': (note or '').strip()[:160],
        'ad_style': ad_cfg.get('style', 'classic'),
        'ad_title': ad_cfg.get('title', ''),
        'ad_phrase': ad_cfg.get('phrase', ''),
        'ad_genres': ad_cfg.get('genres', ''),
        'ad_schedule': ad_cfg.get('schedule', ''),
        'ad_media_type': ad_cfg.get('media_type', 'none'),
        'ad_media_ref': ad_cfg.get('media_ref', ''),
        'has_media': False,
        'client_tg_id': None,
        'client_handle': '',
        'chat_id': int(chat_id) if chat_id else None,
        'topic_id': int(topic_id) if topic_id else None,
        'message_id': None,
        'created_at': _now_iso(),
        'requested_at': None,
        'accepted_at': None,
        'started_at': None,
        'ended_at': None,
        'reminded_at': None,
        'close_reason': '',
        'closed_by': '',
        'duration_seconds': 0,
        'rating': None,
        'rated_at': None,
        'review_text': '',
        'reviewed_at': None,
        'can_rate': False,
    }
    sessions[str(seq)] = session
    _save_rp_sessions(sessions)
    return dict(session), 'created'


@_rp_atomic
def create_rp_seek_session(client_tg_id, client_handle, note='', chat_id=None, topic_id=None):
    """Permite a un Cliente publicar una búsqueda de rol (/buscorol) para que una Idol la tome."""
    uid = int(client_tg_id)
    ok_el, err_el = _rp_check_user_eligible(uid, require_not_hiatus=False)
    if not ok_el:
        return {'error': err_el}, 'blocked'
    sessions = _load_rp_sessions()
    if _expire_stale_rp_sessions(sessions):
        _save_rp_sessions(sessions)

    busy = _rp_find_user_busy_session(sessions, uid, statuses=('seeking', 'requested', 'accepted', 'in_progress'))
    if busy:
        return dict(busy), 'already_open'

    seq = int(_get_json('celestia_rp_seq_v1', 0) or 0) + 1
    _set_json('celestia_rp_seq_v1', seq)

    session = {
        'id': seq,
        'origin': 'seek',
        'status': 'seeking',
        'idol_tg_id': None,
        'idol_handle': '',
        'idol_name': '',
        'idol_stage_name': '',
        'idol_alt_choices': [],
        'note': (note or '').strip()[:160],
        'client_tg_id': uid,
        'client_handle': str(client_handle or f"Cliente_{str(uid)[-4:]}")[:80],
        'chat_id': int(chat_id) if chat_id else None,
        'topic_id': int(topic_id) if topic_id else None,
        'message_id': None,
        'created_at': _now_iso(),
        'requested_at': None,
        'accepted_at': None,
        'started_at': None,
        'ended_at': None,
        'reminded_at': None,
        'close_reason': '',
        'closed_by': '',
        'duration_seconds': 0,
        'rating': None,
        'rated_at': None,
        'review_text': '',
        'reviewed_at': None,
        'can_rate': False,
    }
    sessions[str(seq)] = session
    _save_rp_sessions(sessions)
    return dict(session), 'created'


@_rp_atomic
def claim_rp_seek_session(session_id, idol_tg_id, idol_handle, idol_choices):
    """Una Idol reclama una tarjeta /buscorol pasando la cita a estado 'accepted' lista para iniciar."""
    uid = int(idol_tg_id)
    ok_el, err_el = _rp_check_user_eligible(uid, require_not_hiatus=True)
    if not ok_el:
        return None, err_el
    sessions = _load_rp_sessions()
    busy_c = _rp_find_user_busy_session(sessions, uid, statuses=('requested', 'accepted', 'in_progress'), exclude_sid=session_id)
    if busy_c:
        return None, f"Ya tienes una solicitud o cita activa (#{busy_c['id']}). Termínala antes de tomar otra."
    if _expire_stale_rp_sessions(sessions):
        _save_rp_sessions(sessions)

    s = sessions.get(str(session_id))
    if not isinstance(s, dict):
        return None, "Esta búsqueda de rol ya no existe."
    if s.get('status') != 'seeking':
        return None, "Esta búsqueda ya fue tomada por otra Idol o cancelada."
    if int(s.get('client_tg_id') or 0) == uid:
        return None, "No puedes tomar tu propia búsqueda de rol."

    for other in sessions.values():
        if isinstance(other, dict) and int(other.get('idol_tg_id') or 0) == uid and other.get('status') in ('accepted', 'in_progress'):
            return None, f"Ya tienes una cita o rol activo (#{other['id']}). Finalízalo antes de tomar otro."

    if not idol_choices:
        return None, "Solo las Idols registradas pueden tomar una búsqueda de rol (usa /seridol si deseas debutar)."

    first_ch = idol_choices[0]
    s['status'] = 'accepted'
    s['idol_tg_id'] = uid
    s['idol_handle'] = str(idol_handle or f"Idol_{str(uid)[-4:]}")[:80]
    s['idol_name'] = str(first_ch.get('label') or first_ch.get('stage_name') or idol_handle)[:100]
    s['idol_stage_name'] = str(first_ch.get('stage_name') or '')[:60]
    s['idol_alt_choices'] = idol_choices[:3]
    s['accepted_at'] = _now_iso()
    _save_rp_sessions(sessions)
    return dict(s), ''


def attach_rp_session_message(session_id, message_id, has_media=None):
    sessions = _load_rp_sessions()
    s = sessions.get(str(session_id))
    if isinstance(s, dict) and message_id:
        s['message_id'] = int(message_id)
        if has_media is not None:
            s['has_media'] = bool(has_media)
        _save_rp_sessions(sessions)


def close_rp_sessions_on_member_leave(tg_id):
    """Cierra tarjetas abiertas (/disponible, /buscorol o citas activas) si un participante sale del grupo."""
    import html as py_html
    from core.telegram_notify import send_telegram_msg
    uid = int(tg_id)
    sessions = _load_rp_sessions()
    open_states = ('seeking', 'available', 'requested', 'accepted', 'in_progress')
    changed = False
    closed_list = []

    for s in sessions.values():
        if not isinstance(s, dict) or s.get('status') not in open_states:
            continue
        is_idol_part = int(s.get('idol_tg_id') or 0) == uid
        is_client_part = int(s.get('client_tg_id') or 0) == uid
        if not (is_idol_part or is_client_part):
            continue

        # Si solo era un cliente solicitando una Idol disponible y el cliente salió, devolvemos la Idol a disponible
        if is_client_part and not is_idol_part and s.get('status') == 'requested' and s.get('origin') != 'seek':
            s['status'] = 'available'
            s['client_tg_id'] = None
            s['client_handle'] = ''
            s['requested_at'] = None
            changed = True
            closed_list.append((dict(s), s.get('idol_tg_id'), 'reopened'))
            continue

        other_uid = s.get('client_tg_id') if is_idol_part else s.get('idol_tg_id')
        s['status'] = 'cancelled'
        s['close_reason'] = 'member_left'
        s['ended_at'] = _now_iso()
        changed = True
        closed_list.append((dict(s), other_uid, 'closed'))

    if changed:
        _save_rp_sessions(sessions)
        for s_snap, other_uid, mode in closed_list:
            try:
                txt, kb = render_rp_card_payload(s_snap)
                update_rp_card_message(s_snap, text=txt, inline_keyboard=kb)
            except Exception:
                pass
            if other_uid and int(other_uid) != uid:
                try:
                    if mode == 'reopened':
                        msg_dm = (
                            f"ℹ️ El cliente que solicitó tu tarjeta <b>#{s_snap['id']}</b> salió del grupo, "
                            f"así que tu disponibilidad volvió a estar <b>abierta</b> automáticamente."
                        )
                    else:
                        msg_dm = (
                            f"🔕 La cita de rol <b>#{s_snap['id']}</b> ({py_html.escape(s_snap.get('idol_name') or 'Celestia')}) "
                            f"fue cerrada automáticamente porque la otra persona abandonó el grupo."
                        )
                    send_telegram_msg(chat_id=other_uid, text=msg_dm)
                except Exception:
                    pass
    try:
        clear_rp_ad_wizard(uid)
    except Exception:
        pass
    return len(closed_list)


@_rp_atomic
def request_rp_session(session_id, client_tg_id, client_handle):
    uid = int(client_tg_id)
    ok_el, err_el = _rp_check_user_eligible(uid, require_not_hiatus=False)
    if not ok_el:
        return None, err_el
    cd_rem = _rp_req_cooldown_remaining(session_id, uid)
    if cd_rem > 0:
        return None, f"Espera {cd_rem}s antes de volver a solicitar en esta misma tarjeta."
    sessions = _load_rp_sessions()
    if _expire_stale_rp_sessions(sessions):
        _save_rp_sessions(sessions)
    s = sessions.get(str(session_id))
    if not isinstance(s, dict):
        return None, "Esta tarjeta de disponibilidad ya no existe."
    if s.get('status') != 'available':
        return None, "Esta Idol ya tiene una solicitud o está en rol en este momento."
    if int(s.get('idol_tg_id') or 0) == uid:
        return None, "No puedes solicitarte un rol a ti misma."
    busy = _rp_find_user_busy_session(sessions, uid, statuses=('requested', 'accepted', 'in_progress'), exclude_sid=session_id)
    if busy:
        return None, f"Ya tienes una solicitud o rol activo (#{busy['id']}). Finalízalo o retíralo primero."

    s['status'] = 'requested'
    s['client_tg_id'] = uid
    s['client_handle'] = str(client_handle or f"Cliente_{str(uid)[-4:]}")[:80]
    s['requested_at'] = _now_iso()
    _save_rp_sessions(sessions)
    return dict(s), ''


@_rp_atomic
def respond_rp_request(session_id, actor_tg_id, accept=True, is_staff=False):
    uid = int(actor_tg_id)
    sessions = _load_rp_sessions()
    s = sessions.get(str(session_id))
    if not isinstance(s, dict):
        return None, None, "Esta cita ya no existe."
    if s.get('status') != 'requested':
        return None, None, "Esta solicitud ya fue atendida o cancelada."
    if int(s.get('idol_tg_id') or 0) != uid and not is_staff:
        return None, None, "Solo la Idol dueña de esta tarjeta puede aceptar o rechazar."

    prev_client = {
        'tg_id': s.get('client_tg_id'),
        'handle': s.get('client_handle', ''),
    }
    if accept:
        s['status'] = 'accepted'
        s['accepted_at'] = _now_iso()
    else:
        if prev_client.get('tg_id'):
            _rp_set_req_cooldown(session_id, prev_client['tg_id'], seconds=25)
        s['status'] = 'available'
        s['client_tg_id'] = None
        s['client_handle'] = ''
        s['requested_at'] = None
    _save_rp_sessions(sessions)
    return dict(s), prev_client, ''


@_rp_atomic
def start_rp_session(session_id, actor_tg_id, is_staff=False):
    uid = int(actor_tg_id)
    sessions = _load_rp_sessions()
    s = sessions.get(str(session_id))
    if not isinstance(s, dict):
        return None, "Esta cita ya no existe."
    if s.get('status') != 'accepted':
        if s.get('status') == 'in_progress':
            return None, "Este rol ya está en curso."
        return None, "Este rol aún no está confirmado o ya terminó."
    if uid not in (int(s.get('idol_tg_id') or 0), int(s.get('client_tg_id') or 0)) and not is_staff:
        return None, "Solo la Idol o el Cliente de esta cita pueden iniciar el rol."

    s['status'] = 'in_progress'
    s['started_at'] = _now_iso()
    _save_rp_sessions(sessions)
    return dict(s), ''


def _credit_rp_session_stats(s, duration_mins):
    wk = _current_week_key()
    mk = _current_act_month_key()
    stats = _load_rp_stats_raw()
    idol_uid = int(s.get('idol_tg_id') or 0)
    duo_uid = int(s.get('duo_partner_uid') or 0)
    client_uid = int(s.get('client_tg_id') or 0)
    stage_k = (s.get('idol_stage_name') or '').strip().lower()

    def _bump_idol_row(target_uid, stage_key=''):
        raw_ir = stats.get(str(target_uid)) if isinstance(stats.get(str(target_uid)), dict) else {}
        prev_mk = raw_ir.get('month_key') or ''
        ir = dict(_default_rp_user_stat())
        ir.update(raw_ir)
        if ir.get('week_key') != wk:
            ir['idol_week_minutes'] = 0
            ir['idol_week_sessions'] = 0
            ir['client_week_minutes'] = 0
            ir['week_key'] = wk
        if prev_mk != mk:
            ir['idol_month_minutes'] = 0
            ir['idol_month_sessions'] = 0
            ir['month_key'] = mk
        ir['idol_sessions'] = int(ir.get('idol_sessions', 0)) + 1
        ir['idol_minutes'] = int(ir.get('idol_minutes', 0)) + duration_mins
        ir['idol_week_sessions'] = int(ir.get('idol_week_sessions', 0)) + 1
        ir['idol_week_minutes'] = int(ir.get('idol_week_minutes', 0)) + duration_mins
        ir['idol_month_sessions'] = int(ir.get('idol_month_sessions', 0)) + 1
        ir['idol_month_minutes'] = int(ir.get('idol_month_minutes', 0)) + duration_mins
        ir['last_rp_at'] = _now_iso()
        if stage_key:
            by_i = dict(ir.get('by_idol') or {})
            sub = dict(by_i.get(stage_key) or {})
            if sub.get('week_key') != wk:
                sub['week_minutes'] = 0
                sub['week_key'] = wk
            if sub.get('month_key') != mk:
                sub['month_sessions'] = 0
                sub['month_minutes'] = 0
                sub['month_key'] = mk
            sub['sessions'] = int(sub.get('sessions', 0)) + 1
            sub['minutes'] = int(sub.get('minutes', 0)) + duration_mins
            sub['week_minutes'] = int(sub.get('week_minutes', 0)) + duration_mins
            sub['month_sessions'] = int(sub.get('month_sessions', 0)) + 1
            sub['month_minutes'] = int(sub.get('month_minutes', 0)) + duration_mins
            by_i[stage_key] = sub
            ir['by_idol'] = by_i
        stats[str(target_uid)] = ir

    if idol_uid:
        _bump_idol_row(idol_uid, stage_key=stage_k)

    if duo_uid and duo_uid != idol_uid and duo_uid != client_uid:
        _bump_idol_row(duo_uid, stage_key='')

    if client_uid and client_uid != idol_uid and client_uid != duo_uid:
        raw_cr = stats.get(str(client_uid)) if isinstance(stats.get(str(client_uid)), dict) else {}
        cr = dict(_default_rp_user_stat())
        cr.update(raw_cr)
        if cr.get('week_key') != wk:
            cr['idol_week_minutes'] = 0
            cr['idol_week_sessions'] = 0
            cr['client_week_minutes'] = 0
            cr['week_key'] = wk
        if raw_cr.get('month_key') != mk:
            cr['idol_month_minutes'] = 0
            cr['idol_month_sessions'] = 0
            cr['client_month_sessions'] = 0
            cr['client_month_minutes'] = 0
            cr['month_key'] = mk
        cr['client_sessions'] = int(cr.get('client_sessions', 0)) + 1
        cr['client_minutes'] = int(cr.get('client_minutes', 0)) + duration_mins
        cr['client_week_minutes'] = int(cr.get('client_week_minutes', 0)) + duration_mins
        cr['client_month_sessions'] = int(cr.get('client_month_sessions', 0) or 0) + 1
        cr['client_month_minutes'] = int(cr.get('client_month_minutes', 0) or 0) + duration_mins
        cr['last_rp_at'] = _now_iso()
        stats[str(client_uid)] = cr

    _save_rp_stats_raw(stats)
    try:
        if idol_uid:
            record_group_activity(idol_uid, username=s.get('idol_handle', ''), is_group_msg=False)
        if duo_uid and duo_uid != idol_uid and duo_uid != client_uid:
            record_group_activity(duo_uid, username=s.get('duo_partner_handle', ''), is_group_msg=False)
        if client_uid:
            record_group_activity(client_uid, username=s.get('client_handle', ''), is_group_msg=False)
    except Exception:
        pass


def _rollback_rp_session_stats(s, prev_rating=None, was_credited=False):
    """Revierte de forma segura las estadísticas y/o calificación de una sesión anulada o marcada como no realizada."""
    if not isinstance(s, dict):
        return
    if not was_credited and prev_rating is None:
        return

    stats = _load_rp_stats_raw()
    idol_uid = int(s.get('idol_tg_id') or 0)
    duo_uid = int(s.get('duo_partner_uid') or 0)
    client_uid = int(s.get('client_tg_id') or 0)
    stage_k = (s.get('idol_stage_name') or '').strip().lower()
    sid_i = int(s.get('id') or 0)

    dur_secs = int(s.get('duration_seconds') or 0)
    dur_mins = int(s.get('duration_minutes') or 0)
    if not dur_mins and dur_secs >= 30:
        dur_mins = max(1, int(round(dur_secs / 60.0)))

    dt = _parse_iso(s.get('ended_at')) or _parse_iso(s.get('started_at')) or _parse_iso(s.get('created_at'))
    s_wk = _week_key_for_dt(dt) if dt is not None else _current_week_key()
    s_mk = _month_key_for_dt(dt) if dt is not None else _current_act_month_key()

    def _unbump_idol(target_uid, stage_key='', revert_rating=None):
        raw_ir = stats.get(str(target_uid))
        if not isinstance(raw_ir, dict):
            return
        ir = dict(_default_rp_user_stat())
        ir.update(raw_ir)
        if was_credited:
            ir['idol_sessions'] = max(0, int(ir.get('idol_sessions', 0)) - 1)
            ir['idol_minutes'] = max(0, int(ir.get('idol_minutes', 0)) - dur_mins)
            if ir.get('week_key') == s_wk:
                ir['idol_week_sessions'] = max(0, int(ir.get('idol_week_sessions', 0)) - 1)
                ir['idol_week_minutes'] = max(0, int(ir.get('idol_week_minutes', 0)) - dur_mins)
            if ir.get('month_key') == s_mk:
                ir['idol_month_sessions'] = max(0, int(ir.get('idol_month_sessions', 0)) - 1)
                ir['idol_month_minutes'] = max(0, int(ir.get('idol_month_minutes', 0)) - dur_mins)
        if revert_rating is not None:
            try:
                rv = int(revert_rating)
            except (TypeError, ValueError):
                rv = 0
            if rv > 0:
                new_cnt = max(0, int(ir.get('ratings_count', 0)) - 1)
                ir['ratings_count'] = new_cnt
                ir['ratings_sum'] = 0 if new_cnt == 0 else max(0, int(ir.get('ratings_sum', 0)) - rv)
                last_r = list(ir.get('last_ratings') or [])
                if rv in last_r:
                    last_r.remove(rv)
                ir['last_ratings'] = last_r[:20]
            ir['recent_reviews'] = [
                r for r in (ir.get('recent_reviews') or [])
                if not (isinstance(r, dict) and int(r.get('session_id', 0)) == sid_i)
            ][:12]
        if stage_key:
            by_i = dict(ir.get('by_idol') or {})
            if isinstance(by_i.get(stage_key), dict):
                sub = dict(by_i[stage_key])
                if was_credited:
                    sub['sessions'] = max(0, int(sub.get('sessions', 0)) - 1)
                    sub['minutes'] = max(0, int(sub.get('minutes', 0)) - dur_mins)
                    if sub.get('week_key') == s_wk:
                        sub['week_minutes'] = max(0, int(sub.get('week_minutes', 0)) - dur_mins)
                    if sub.get('month_key') == s_mk:
                        sub['month_sessions'] = max(0, int(sub.get('month_sessions', 0)) - 1)
                        sub['month_minutes'] = max(0, int(sub.get('month_minutes', 0)) - dur_mins)
                if revert_rating is not None:
                    try:
                        rv = int(revert_rating)
                    except (TypeError, ValueError):
                        rv = 0
                    if rv > 0:
                        scnt = max(0, int(sub.get('ratings_count', 0)) - 1)
                        sub['ratings_count'] = scnt
                        sub['ratings_sum'] = 0 if scnt == 0 else max(0, int(sub.get('ratings_sum', 0)) - rv)
                    sub['recent_reviews'] = [
                        r for r in (sub.get('recent_reviews') or [])
                        if not (isinstance(r, dict) and int(r.get('session_id', 0)) == sid_i)
                    ][:8]
                by_i[stage_key] = sub
                ir['by_idol'] = by_i
        stats[str(target_uid)] = ir

    if idol_uid:
        _unbump_idol(idol_uid, stage_key=stage_k, revert_rating=prev_rating)

    if duo_uid and duo_uid != idol_uid and duo_uid != client_uid and was_credited:
        _unbump_idol(duo_uid, stage_key='', revert_rating=None)

    if client_uid and client_uid != idol_uid and client_uid != duo_uid and was_credited:
        raw_cr = stats.get(str(client_uid))
        if isinstance(raw_cr, dict):
            cr = dict(_default_rp_user_stat())
            cr.update(raw_cr)
            cr['client_sessions'] = max(0, int(cr.get('client_sessions', 0)) - 1)
            cr['client_minutes'] = max(0, int(cr.get('client_minutes', 0)) - dur_mins)
            if cr.get('week_key') == s_wk:
                cr['client_week_minutes'] = max(0, int(cr.get('client_week_minutes', 0)) - dur_mins)
            if cr.get('month_key') == s_mk:
                cr['client_month_sessions'] = max(0, int(cr.get('client_month_sessions', 0) or 0) - 1)
                cr['client_month_minutes'] = max(0, int(cr.get('client_month_minutes', 0) or 0) - dur_mins)
            stats[str(client_uid)] = cr

    _save_rp_stats_raw(stats)


@_rp_atomic
def void_rp_session_not_held(session_id, actor_tg_id, is_staff=False):
    """Permite a los participantes (o Staff) anular una cita activa o recién cerrada cuando el rol nunca se realizó."""
    uid = int(actor_tg_id)
    sessions = _load_rp_sessions()
    s = sessions.get(str(session_id))
    if not isinstance(s, dict):
        return None, "Esta cita de rol ya no existe."
    st = s.get('status')
    if st == 'rated':
        return None, "Este rol ya fue calificado. Pide al Staff que use /anularrol si hubo un error."
    if st not in ('in_progress', 'completed'):
        return None, "Solo puedes marcar «No ocurrió» en un rol activo o pendiente de calificar."

    idol_uid = int(s.get('idol_tg_id') or 0)
    duo_uid = int(s.get('duo_partner_uid') or 0)
    client_uid = int(s.get('client_tg_id') or 0)
    if uid not in (idol_uid, duo_uid, client_uid) and not is_staff:
        return None, "Solo la Idol o el Cliente de esta cita (o el Staff) pueden anularla."

    if not check_rp_double_tap_confirm('void', session_id, uid, window_sec=15):
        return None, "⚠️ ¿El rol NO se realizó? Esto anulará la cita sin sumar tiempo ni abrir calificación. Toca «🚫 No ocurrió» otra vez en 15s para confirmar."

    was_credited = bool(s.get('stats_credited'))
    prev_rating = s.get('rating')
    s['status'] = 'cancelled'
    s['close_reason'] = 'not_held'
    s['can_rate'] = False
    s['rating'] = None
    s['review_text'] = ''
    s['stats_credited'] = False
    s['ended_at'] = _now_iso()
    s['voided_by_tg_id'] = uid
    _save_rp_sessions(sessions)

    if was_credited or prev_rating is not None:
        _rollback_rp_session_stats(s, prev_rating=prev_rating, was_credited=was_credited)
    invalidate_directory_cache()
    return dict(s), ''


@_rp_atomic
def finish_rp_session(session_id, actor_tg_id, is_staff=False):
    uid = int(actor_tg_id)
    sessions = _load_rp_sessions()
    s = sessions.get(str(session_id))
    if not isinstance(s, dict):
        return None, "Esta sesión de rol ya no existe."
    if s.get('status') != 'in_progress':
        if s.get('status') in ('completed', 'rated'):
            return None, "Este rol ya fue finalizado."
        return None, "Este rol todavía no ha iniciado."
    idol_uid = int(s.get('idol_tg_id') or 0)
    duo_uid = int(s.get('duo_partner_uid') or 0)
    client_uid = int(s.get('client_tg_id') or 0)
    if uid not in (idol_uid, duo_uid, client_uid) and not is_staff:
        return None, "Solo la Idol o el Cliente de esta sesión pueden finalizar el rol."

    now = timezone.now()
    started_dt = _parse_iso(s.get('started_at')) or now
    cfg = get_rp_topic_config()
    max_hrs = max(2, int(cfg.get('auto_close_active_hours', 6) or 6))
    duration_secs = max(1, int((now - started_dt).total_seconds()))
    if duration_secs < 120 and not is_staff:
        if not check_rp_double_tap_confirm('end', session_id, uid, window_sec=12):
            return None, "⚠️ Llevan menos de 2 min de rol. Si fue por error, ignóralo; para cerrar de verdad, toca ⏹️ Finalizar Rol otra vez en 12 seg."
    duration_secs = min(duration_secs, max_hrs * 3600)
    duration_mins = max(1, int(round(duration_secs / 60.0))) if duration_secs >= 30 else 0

    min_mins = int(cfg.get('min_minutes_to_rate', 5) or 0)
    can_rate = (duration_secs >= min_mins * 60)

    s['status'] = 'completed'
    s['ended_at'] = _now_iso()
    s['duration_seconds'] = duration_secs
    s['can_rate'] = can_rate
    already_credited = bool(s.get('stats_credited'))
    s['stats_credited'] = True
    _save_rp_sessions(sessions)

    if not already_credited:
        _credit_rp_session_stats(s, duration_mins)
    invalidate_directory_cache()
    try:
        from core import stars_store
        stars_store.award_rp_completion_stars(s)
    except Exception:
        pass
    return dict(s), ''


@_rp_atomic
def rate_rp_session(session_id, actor_tg_id, score):
    uid = int(actor_tg_id)
    try:
        sc = int(score)
    except (ValueError, TypeError):
        return None, None, "Calificación inválida."
    if sc < 1 or sc > 10:
        return None, None, "La calificación debe ser del 1 al 10."

    sessions = _load_rp_sessions()
    s = sessions.get(str(session_id))
    if not isinstance(s, dict):
        return None, None, "Esta sesión ya no existe."
    if s.get('status') == 'rated' or s.get('rating') is not None:
        return None, None, "Esta sesión de rol ya fue calificada."
    if s.get('status') != 'completed':
        return None, None, "Solo se puede calificar cuando el rol haya finalizado."
    if not s.get('can_rate', False):
        return None, None, "Este rol fue demasiado corto para habilitar calificación."
    if int(s.get('client_tg_id') or 0) != uid:
        return None, None, "Solo el Cliente que participó en este rol puede calificar."

    s['rating'] = sc
    s['status'] = 'rated'
    s['rated_at'] = _now_iso()
    _save_rp_sessions(sessions)

    idol_uid = int(s.get('idol_tg_id') or 0)
    stage_k = (s.get('idol_stage_name') or '').strip().lower()
    stats = _load_rp_stats_raw()
    ir = dict(_default_rp_user_stat())
    if isinstance(stats.get(str(idol_uid)), dict):
        ir.update(stats[str(idol_uid)])
    ir['ratings_sum'] = int(ir.get('ratings_sum', 0)) + sc
    ir['ratings_count'] = int(ir.get('ratings_count', 0)) + 1
    last_r = list(ir.get('last_ratings') or [])
    last_r.insert(0, sc)
    ir['last_ratings'] = last_r[:20]
    if stage_k:
        by_i = dict(ir.get('by_idol') or {})
        sub = dict(by_i.get(stage_k) or {})
        sub['ratings_sum'] = int(sub.get('ratings_sum', 0)) + sc
        sub['ratings_count'] = int(sub.get('ratings_count', 0)) + 1
        by_i[stage_k] = sub
        ir['by_idol'] = by_i
    stats[str(idol_uid)] = ir
    _save_rp_stats_raw(stats)
    invalidate_directory_cache()

    set_pending_rp_review(uid, s['id'])
    try:
        from core import stars_store
        stars_store.award_rp_rating_stars(s, sc)
    except Exception:
        pass
    return dict(s), _enrich_rp_stat_row(ir), ''


# --- Short Optional Reviews after 1-10 Rating ---

def set_pending_rp_review(client_tg_id, session_id):
    pending = _get_json('celestia_rp_pending_reviews_v1', {})
    if not isinstance(pending, dict):
        pending = {}
    now_ts = int(timezone.now().timestamp())
    pending = {k: v for k, v in pending.items() if isinstance(v, dict) and (now_ts - int(v.get('ts', 0))) < 1200}
    pending[str(int(client_tg_id))] = {'session_id': int(session_id), 'ts': now_ts}
    _set_json('celestia_rp_pending_reviews_v1', pending)


def get_pending_rp_review_session_id(client_tg_id):
    pending = _get_json('celestia_rp_pending_reviews_v1', {})
    if not isinstance(pending, dict):
        return None
    rec = pending.get(str(int(client_tg_id)))
    if not isinstance(rec, dict):
        return None
    if (int(timezone.now().timestamp()) - int(rec.get('ts', 0))) >= 1200:
        pending.pop(str(int(client_tg_id)), None)
        _set_json('celestia_rp_pending_reviews_v1', pending)
        return None
    return int(rec.get('session_id') or 0) or None


def clear_pending_rp_review(client_tg_id):
    pending = _get_json('celestia_rp_pending_reviews_v1', {})
    if isinstance(pending, dict) and str(int(client_tg_id)) in pending:
        pending.pop(str(int(client_tg_id)), None)
        _set_json('celestia_rp_pending_reviews_v1', pending)


@_rp_atomic
def add_rp_session_review(session_id, actor_tg_id, review_text):
    """Guarda una reseña corta opcional (máx 160 chars) en una sesión ya calificada."""
    uid = int(actor_tg_id)
    clean_txt = ' '.join((review_text or '').strip().split())[:160]
    if len(clean_txt) < 2:
        return None, "Escribe al menos unas palabras para tu reseña corta."

    sessions = _load_rp_sessions()
    s = sessions.get(str(session_id))
    if not isinstance(s, dict):
        return None, "Esa sesión de rol ya no existe."
    if s.get('status') != 'rated':
        return None, "Primero debes calificar el rol del 1 al 10 antes de dejar reseña."
    if int(s.get('client_tg_id') or 0) != uid:
        return None, "Solo el Cliente que participó en este rol puede escribir la reseña."

    s['review_text'] = clean_txt
    s['reviewed_at'] = _now_iso()
    _save_rp_sessions(sessions)
    clear_pending_rp_review(uid)

    idol_uid = int(s.get('idol_tg_id') or 0)
    stage_k = (s.get('idol_stage_name') or '').strip().lower()
    rev_entry = {
        'session_id': int(s['id']),
        'score': int(s.get('rating') or 0),
        'text': clean_txt,
        'client_handle': (s.get('client_handle') or 'Cliente')[:60],
        'idol_name': (s.get('idol_name') or 'Idol')[:80],
        'idol_stage_name': (s.get('idol_stage_name') or '')[:60],
        'date': timezone.localtime(timezone.now()).strftime('%d/%m'),
    }

    if idol_uid:
        stats = _load_rp_stats_raw()
        ir = dict(_default_rp_user_stat())
        if isinstance(stats.get(str(idol_uid)), dict):
            ir.update(stats[str(idol_uid)])
        revs = [r for r in (ir.get('recent_reviews') or []) if isinstance(r, dict) and int(r.get('session_id', 0)) != int(s['id'])]
        revs.insert(0, rev_entry)
        ir['recent_reviews'] = revs[:12]
        if stage_k:
            by_i = dict(ir.get('by_idol') or {})
            sub = dict(by_i.get(stage_k) or {})
            srevs = [r for r in (sub.get('recent_reviews') or []) if isinstance(r, dict) and int(r.get('session_id', 0)) != int(s['id'])]
            srevs.insert(0, rev_entry)
            sub['recent_reviews'] = srevs[:8]
            by_i[stage_k] = sub
            ir['by_idol'] = by_i
        stats[str(idol_uid)] = ir
        _save_rp_stats_raw(stats)
        invalidate_directory_cache()

    return dict(s), ''


@_rp_atomic
def cancel_rp_session(session_id, actor_tg_id, is_staff=False):
    uid = int(actor_tg_id)
    sessions = _load_rp_sessions()
    s = sessions.get(str(session_id))
    if not isinstance(s, dict):
        return None, 'error', "Esta tarjeta ya no existe."
    st = s.get('status')
    idol_uid = int(s.get('idol_tg_id') or 0)
    client_uid = int(s.get('client_tg_id') or 0)

    if st == 'seeking':
        if uid != client_uid and not is_staff:
            return None, 'error', "Solo el Cliente que publicó esta búsqueda o el Staff puede cancelarla."
        s['status'] = 'cancelled'
        s['close_reason'] = 'staff_forced' if (is_staff and uid != client_uid) else 'cancelled'
        s['ended_at'] = _now_iso()
        _save_rp_sessions(sessions)
        return dict(s), 'withdrawn', ''

    if st == 'available':
        if uid != idol_uid and not is_staff:
            return None, 'error', "Solo la Idol dueña de esta disponibilidad o el Staff puede retirarla."
        s['status'] = 'cancelled'
        s['close_reason'] = 'staff_forced' if (is_staff and uid != idol_uid) else 'cancelled'
        s['ended_at'] = _now_iso()
        _save_rp_sessions(sessions)
        return dict(s), 'withdrawn', ''

    if st == 'requested':
        if uid == client_uid:
            _rp_set_req_cooldown(session_id, uid, seconds=20)
            s['status'] = 'available'
            s['client_tg_id'] = None
            s['client_handle'] = ''
            s['requested_at'] = None
            _save_rp_sessions(sessions)
            return dict(s), 'client_retracted', ''
        if uid == idol_uid or is_staff:
            s['status'] = 'cancelled'
            s['close_reason'] = 'staff_forced' if (is_staff and uid != idol_uid) else 'cancelled'
            s['ended_at'] = _now_iso()
            _save_rp_sessions(sessions)
            return dict(s), 'cancelled', ''
        return None, 'error', "Solo los participantes o el Staff pueden cancelar esta solicitud."

    if st == 'accepted':
        if uid not in (idol_uid, client_uid) and not is_staff:
            return None, 'error', "Solo la Idol, el Cliente o el Staff pueden cancelar esta cita."
        if not is_staff and not check_rp_double_tap_confirm('cancel_acc', session_id, uid, window_sec=12):
            return None, 'confirm', "⚠️ Esta cita ya está confirmada. Toca 🚫 Cancelar cita otra vez en 12 seg para confirmar."
        s['status'] = 'cancelled'
        s['close_reason'] = 'staff_forced' if (is_staff and uid not in (idol_uid, client_uid)) else 'cancelled'
        s['ended_at'] = _now_iso()
        _save_rp_sessions(sessions)
        return dict(s), 'cancelled', ''

    return None, 'error', "Esta sesión ya no se puede cancelar en su estado actual."


def force_close_rp_session(session_id, staff_tg_id, staff_label='Staff', reason=''):
    """Permite al Staff forzar el cierre de cualquier cita/rol colgado desde el tema o Panel Staff."""
    from .telegram_notify import edit_message_text

    star_award_snap = None
    with _locked_setting_tx('celestia_rp_sessions_v1'):
        sessions = _load_rp_sessions()
        s = sessions.get(str(session_id))
        if not isinstance(s, dict):
            return None, "Esa cita ya no existe."
        st = s.get('status')
        if st in ('cancelled', 'rated'):
            return None, "Esta cita ya está cerrada."

        now = timezone.now()
        s['close_reason'] = 'staff_forced'
        s['closed_by'] = str(staff_label or 'Staff')[:60]
        if reason:
            s['staff_close_note'] = str(reason).strip()[:140]
        s['ended_at'] = _now_iso()

        if st == 'in_progress':
            started_dt = _parse_iso(s.get('started_at')) or now
            cfg = get_rp_topic_config()
            max_hrs = max(2, int(cfg.get('auto_close_active_hours', 6) or 6))
            dur_secs = min(max(1, int((now - started_dt).total_seconds())), max_hrs * 3600)
            dur_mins = max(1, int(round(dur_secs / 60.0))) if dur_secs >= 30 else 0
            min_m = int(cfg.get('min_minutes_to_rate', 5) or 0)
            s['status'] = 'completed'
            s['duration_seconds'] = dur_secs
            s['can_rate'] = (dur_secs >= min_m * 60)
            already_credited = bool(s.get('stats_credited'))
            s['stats_credited'] = True
            _save_rp_sessions(sessions)
            if not already_credited:
                _credit_rp_session_stats(s, dur_mins)
            star_award_snap = dict(s)
            invalidate_directory_cache()
        elif st == 'completed':
            s['status'] = 'cancelled'
            s['can_rate'] = False
            _save_rp_sessions(sessions)
        else:
            s['status'] = 'cancelled'
            _save_rp_sessions(sessions)
        s_snap = dict(s)

    if star_award_snap:
        try:
            from core import stars_store
            stars_store.award_rp_completion_stars(star_award_snap)
        except Exception:
            pass

    try:
        if s_snap.get('chat_id') and s_snap.get('message_id'):
            txt, kb = render_rp_card_payload(s_snap)
            edit_message_text(s_snap['chat_id'], s_snap['message_id'], txt, inline_keyboard=kb)
    except Exception:
        pass

    try:
        AdminAuditLog.objects.create(
            admin_tg_id=int(staff_tg_id),
            action='RP_FORCE_CLOSE',
            target_tg_id=int(s_snap.get('idol_tg_id') or s_snap.get('client_tg_id') or 0),
            details=f"Cierre forzado de cita #{s_snap['id']} ({s_snap.get('idol_name') or 'Búsqueda'} × {s_snap.get('client_handle') or '-'})."
            + (f" Motivo: {reason}" if reason else ""),
        )
    except Exception:
        pass

    return s_snap, ''


def annul_rp_session(session_id, staff_tg_id, staff_label='Staff', reason=''):
    """Permite al Staff anular una sesión de rol (incluso ya calificada), removiendo su nota/reseña y conteo."""
    with _locked_setting_tx('celestia_rp_sessions_v1'):
        sessions = _load_rp_sessions()
        s = sessions.get(str(session_id))
        if not isinstance(s, dict):
            return None, None, None, "Esa cita de rol no existe."
        st = s.get('status')
        if st == 'cancelled' and s.get('close_reason') == 'staff_annulled':
            return None, None, None, "Esta cita ya fue anulada por el Staff."
        if st == 'cancelled' and s.get('rating') is None and not s.get('stats_credited'):
            return None, None, None, "Esta cita ya estaba cerrada sin calificación ni conteo."

        prev_rating = s.get('rating')
        was_credited = bool(s.get('stats_credited'))
        prev_status = st

        s['status'] = 'cancelled'
        s['close_reason'] = 'staff_annulled'
        s['closed_by'] = str(staff_label or 'Staff')[:60]
        s['annulled_at'] = _now_iso()
        s['annulled_by'] = str(staff_label or 'Staff')[:60]
        if prev_rating is not None:
            s['annulled_prev_rating'] = prev_rating
        s['annulled_prev_status'] = prev_status
        if reason:
            s['staff_close_note'] = str(reason).strip()[:140]
        s['can_rate'] = False
        s['rating'] = None
        s['review_text'] = ''
        s['stats_credited'] = False
        if not s.get('ended_at'):
            s['ended_at'] = _now_iso()
        _save_rp_sessions(sessions)

        if was_credited or prev_rating is not None:
            _rollback_rp_session_stats(s, prev_rating=prev_rating, was_credited=was_credited)
        invalidate_directory_cache()
        s_snap = dict(s)

    try:
        update_rp_card_message(s_snap)
    except Exception:
        pass

    idol_stats = None
    try:
        if s_snap.get('idol_tg_id'):
            idol_stats = get_rp_user_stats(s_snap['idol_tg_id'])
    except Exception:
        idol_stats = None

    try:
        AdminAuditLog.objects.create(
            admin_tg_id=int(staff_tg_id),
            action='RP_ANNUL_SESSION',
            target_tg_id=int(s_snap.get('idol_tg_id') or s_snap.get('client_tg_id') or 0),
            details=(
                f"Rol #{s_snap['id']} anulado ({s_snap.get('idol_name') or 'Búsqueda'} × {s_snap.get('client_handle') or '-'})"
                + (f" · Nota eliminada: {prev_rating}/10" if prev_rating is not None else "")
                + (f" · Motivo: {reason}" if reason else "")
            ),
        )
    except Exception:
        pass

    return s_snap, prev_rating, idol_stats, ''


def search_rp_sessions(query='', status_filter='', rating_filter='', limit=40):
    """Historial filtrable de citas y roles para Panel Staff (por Idol, Cliente, estado y calificación/reseña)."""
    sessions = _load_rp_sessions()
    if _expire_stale_rp_sessions(sessions):
        _save_rp_sessions(sessions)

    q = (query or '').strip().lower()
    st_f = (status_filter or '').strip().lower()
    rt_f = (rating_filter or '').strip().lower()

    status_meta = {
        'seeking': ('🔍 Buscando rol', 'sky'),
        'available': ('🟢 Disponible', 'emerald'),
        'requested': ('📩 Solicitado', 'amber'),
        'accepted': ('🟡 Confirmado', 'amber'),
        'in_progress': ('🔴 En rol', 'rose'),
        'completed': ('🏁 Sin calificar', 'slate'),
        'rated': ('🌟 Calificado', 'fuchsia'),
        'cancelled': ('🔕 Cerrada', 'slate'),
    }

    rows = []
    for s in sessions.values():
        if not isinstance(s, dict):
            continue
        st = s.get('status', '')
        if st_f == 'active' and st not in ('seeking', 'available', 'requested', 'accepted', 'in_progress'):
            continue
        elif st_f == 'completed' and st not in ('completed', 'rated'):
            continue
        elif st_f == 'cancelled' and st != 'cancelled':
            continue
        elif st_f == 'forced' and s.get('close_reason') not in ('staff_forced', 'staff_annulled', 'not_held', 'auto_closed', 'auto_expired'):
            continue
        elif st_f and st_f not in ('all', 'active', 'completed', 'cancelled', 'forced') and st != st_f:
            continue

        rating_val = s.get('rating')
        if rt_f == 'with_review' and not (s.get('review_text') or '').strip():
            continue
        elif rt_f == 'low' and (rating_val is None or int(rating_val) > 5):
            continue
        elif rt_f == 'high' and (rating_val is None or int(rating_val) < 8):
            continue

        if q:
            hay = " ".join([
                str(s.get('id', '')),
                str(s.get('idol_name') or ''),
                str(s.get('idol_handle') or ''),
                str(s.get('idol_tg_id') or ''),
                str(s.get('client_handle') or ''),
                str(s.get('client_tg_id') or ''),
                str(s.get('note') or ''),
                str(s.get('review_text') or ''),
            ]).lower()
            if q not in hay:
                continue

        dt_str = ''
        dt_obj = _parse_iso(s.get('started_at') or s.get('created_at'))
        if dt_obj:
            try:
                dt_str = timezone.localtime(dt_obj).strftime('%d/%m %H:%M')
            except Exception:
                dt_str = ''

        lbl, tone = status_meta.get(st, (st, 'slate'))
        rows.append({
            'id': int(s.get('id', 0)),
            'status': st,
            'status_label': lbl,
            'status_tone': tone,
            'is_active': st in ('seeking', 'available', 'requested', 'accepted', 'in_progress'),
            'can_annul': st in ('in_progress', 'completed', 'rated'),
            'origin': s.get('origin') or 'idol',
            'idol_name': s.get('idol_name') or '—',
            'idol_handle': s.get('idol_handle') or '',
            'idol_tg_id': s.get('idol_tg_id'),
            'client_handle': s.get('client_handle') or '—',
            'client_tg_id': s.get('client_tg_id'),
            'note': s.get('note') or '',
            'duration_str': format_rp_duration(s.get('duration_seconds', 0)) if s.get('duration_seconds') else '—',
            'rating': rating_val,
            'review_text': s.get('review_text') or '',
            'close_reason': s.get('close_reason') or '',
            'closed_by': s.get('closed_by') or '',
            'staff_close_note': s.get('staff_close_note') or '',
            'annulled_prev_rating': s.get('annulled_prev_rating'),
            'date_label': dt_str,
        })

    rows.sort(key=lambda x: x['id'], reverse=True)
    return rows[:max(1, int(limit or 40))]


def get_rp_leaderboard(limit=10):
    stats_map = get_all_rp_stats_map()
    profiles_map = {p.telegram_user_id: p for p in UserProfile.objects.all()}
    idols_by_tg = {}
    for idl in IdolProfile.objects.all().order_by('stage_name'):
        lbl = f"{idl.stage_name} ({idl.group})" if idl.group else idl.stage_name
        idols_by_tg.setdefault(idl.telegram_user_id, []).append(lbl)

    rated_rows = []
    hours_rows = []
    for uid, st in stats_map.items():
        prof = profiles_map.get(uid)
        handle = (prof.username if prof and prof.username else f"Miembro_{str(uid)[-4:]}")
        if handle and not handle.startswith('@') and not handle.startswith('Miembro_') and ' ' not in handle:
            handle = f"@{handle}"
        idol_str = ', '.join(idols_by_tg.get(uid, []))
        display_name = idol_str or handle
        if st['ratings_count'] > 0:
            rated_rows.append({
                'tg_id': uid,
                'display_name': display_name,
                'handle': handle,
                'avg_rating': st['avg_rating'],
                'avg_rating_str': st['avg_rating_str'],
                'ratings_count': st['ratings_count'],
                'idol_hours_str': st['idol_hours_str'],
                'idol_minutes': st['idol_minutes'],
            })
        if st['idol_minutes'] > 0 or st['idol_sessions'] > 0:
            hours_rows.append({
                'tg_id': uid,
                'display_name': display_name,
                'handle': handle,
                'idol_minutes': st['idol_minutes'],
                'idol_hours_str': st['idol_hours_str'],
                'idol_sessions': st['idol_sessions'],
                'avg_rating_str': st['avg_rating_str'],
            })

    rated_rows.sort(key=lambda x: (-x['avg_rating'], -x['ratings_count'], -x['idol_minutes'], x['display_name'].lower()))
    hours_rows.sort(key=lambda x: (-x['idol_minutes'], -x['idol_sessions'], x['display_name'].lower()))
    return {
        'top_rated': rated_rows[:limit],
        'top_hours': hours_rows[:limit],
    }


# ==============================================================================
# 22. AVISO AUTOMÁTICO DE INACTIVIDAD DE IDOLS ANTES DE LIBERAR CUPO (STAFF)
# ==============================================================================

DEFAULT_INACTIVITY_AUTO_CONFIG = {
    'enabled': False,
    'warn_days': 7,
    'grace_hours': 24,
    'cooldown_days': 3,
    'enforce_quota': True,
    'min_posts_week': 2,
    'min_roles_month': 2,
    'newcomer_grace_days': 5,
    'weekly_preventive_dm': True,
    'weekly_digest_staff_dm': True,
    'notify_idol_dm': True,
    'notify_staff_dm': True,
    'skip_staff': True,
    'last_run_at': '',
    'last_staff_digest_at': '',
    'last_preventive_week': '',
    'last_sunday_digest_week': '',
    'last_run_summary': '',
}


def get_inactivity_auto_config():
    cfg = _get_json('celestia_inactivity_auto_cfg_v1', None)
    if not isinstance(cfg, dict):
        return dict(DEFAULT_INACTIVITY_AUTO_CONFIG)
    merged = dict(DEFAULT_INACTIVITY_AUTO_CONFIG)
    merged.update(cfg)
    return merged


def save_inactivity_auto_config(
    enabled=None,
    warn_days=None,
    grace_hours=None,
    cooldown_days=None,
    enforce_quota=None,
    min_posts_week=None,
    min_roles_month=None,
    newcomer_grace_days=None,
    weekly_preventive_dm=None,
    weekly_digest_staff_dm=None,
    notify_idol_dm=None,
    notify_staff_dm=None,
    skip_staff=None,
):
    cfg = get_inactivity_auto_config()
    if enabled is not None:
        cfg['enabled'] = bool(enabled)
    if warn_days is not None:
        try:
            cfg['warn_days'] = max(2, min(30, int(warn_days)))
        except (ValueError, TypeError):
            pass
    if grace_hours is not None:
        try:
            cfg['grace_hours'] = max(6, min(72, int(grace_hours)))
        except (ValueError, TypeError):
            pass
    if cooldown_days is not None:
        try:
            cfg['cooldown_days'] = max(1, min(14, int(cooldown_days)))
        except (ValueError, TypeError):
            pass
    if enforce_quota is not None:
        cfg['enforce_quota'] = bool(enforce_quota)
    if min_posts_week is not None:
        try:
            cfg['min_posts_week'] = max(1, min(20, int(min_posts_week)))
        except (ValueError, TypeError):
            pass
    if min_roles_month is not None:
        try:
            cfg['min_roles_month'] = max(1, min(20, int(min_roles_month)))
        except (ValueError, TypeError):
            pass
    if newcomer_grace_days is not None:
        try:
            cfg['newcomer_grace_days'] = max(1, min(14, int(newcomer_grace_days)))
        except (ValueError, TypeError):
            pass
    if weekly_preventive_dm is not None:
        cfg['weekly_preventive_dm'] = bool(weekly_preventive_dm)
    if weekly_digest_staff_dm is not None:
        cfg['weekly_digest_staff_dm'] = bool(weekly_digest_staff_dm)
    if notify_idol_dm is not None:
        cfg['notify_idol_dm'] = bool(notify_idol_dm)
    if notify_staff_dm is not None:
        cfg['notify_staff_dm'] = bool(notify_staff_dm)
    if skip_staff is not None:
        cfg['skip_staff'] = bool(skip_staff)
    _set_json('celestia_inactivity_auto_cfg_v1', cfg)
    return cfg


def evaluate_idol_retention_quota(
    posts_week=0,
    rp_month_sessions=0,
    is_hiatus=False,
    min_posts_week=None,
    min_roles_month=None,
):
    """
    Regla oficial de retención de cupo de Idol:
    Conserva su Idol si cumple >= min_posts_week (2) posts con hashtag en la semana
    O >= min_roles_month (2) roles completados en el mes (o tiene Hiatus vigente).
    """
    if min_posts_week is None or min_roles_month is None:
        cfg = get_inactivity_auto_config()
        if min_posts_week is None:
            min_posts_week = int(cfg.get('min_posts_week', 2) or 2)
        if min_roles_month is None:
            min_roles_month = int(cfg.get('min_roles_month', 2) or 2)
    req_posts = max(1, int(min_posts_week or 2))
    req_roles = max(1, int(min_roles_month or 2))
    pw = max(0, int(posts_week or 0))
    rm = max(0, int(rp_month_sessions or 0))
    hiatus = bool(is_hiatus)

    posts_ok = (pw >= req_posts)
    roles_ok = (rm >= req_roles)
    compliant = bool(hiatus or posts_ok or roles_ok)
    missing_posts = max(0, req_posts - pw)
    missing_roles = max(0, req_roles - rm)

    if hiatus:
        badge = '🌙 Hiatus vigente'
        reason = 'Permiso de Hiatus activo (cupo protegido)'
        tone = 'sky'
    elif posts_ok and roles_ok:
        badge = '✅ Meta completa'
        reason = f"Cumple ambos mínimos ({pw}/{req_posts} posts sem · {rm}/{req_roles} roles mes)"
        tone = 'emerald'
    elif posts_ok:
        badge = '✅ Meta semanal OK'
        reason = f"Cumplió el mínimo semanal ({pw}/{req_posts} posts esta semana)"
        tone = 'emerald'
    elif roles_ok:
        badge = '✅ Meta mensual OK'
        reason = f"Cumplió el mínimo mensual ({rm}/{req_roles} roles este mes)"
        tone = 'emerald'
    else:
        badge = '⚠️ Sin meta Idol'
        reason = f"Falta {missing_posts} post(s) esta sem. o {missing_roles} rol(es) este mes"
        tone = 'rose'

    posts_pct = min(100, int(round((pw / req_posts) * 100)))
    roles_pct = min(100, int(round((rm / req_roles) * 100)))

    return {
        'posts_week': pw,
        'rp_month_sessions': rm,
        'min_posts_week': req_posts,
        'min_roles_month': req_roles,
        'posts_ok': posts_ok,
        'roles_ok': roles_ok,
        'is_hiatus': hiatus,
        'compliant': compliant,
        'missing_posts': missing_posts,
        'missing_roles': missing_roles,
        'posts_pct': posts_pct,
        'roles_pct': roles_pct,
        'status_badge': badge,
        'reason_text': reason,
        'tone': tone,
        'progress_text': f"{pw}/{req_posts} posts sem · {rm}/{req_roles} roles mes",
    }


def get_idol_retention_status(tg_id):
    """Obtiene el estado de cumplimiento semanal/mensual de una Idol por Telegram ID."""
    uid = int(tg_id)
    pm = get_member_profile_summary(uid)
    rp = get_rp_user_stats(uid)
    prof = UserProfile.objects.filter(telegram_user_id=uid).first()
    is_hiatus = bool(prof and prof.is_shield_active)
    cfg = get_inactivity_auto_config()
    return evaluate_idol_retention_quota(
        posts_week=int(pm.get('week_posts_all', 0) or 0),
        rp_month_sessions=int(rp.get('idol_month_sessions', 0) or 0),
        is_hiatus=is_hiatus,
        min_posts_week=int(cfg.get('min_posts_week', 2) or 2),
        min_roles_month=int(cfg.get('min_roles_month', 2) or 2),
    )


def run_inactivity_auto_alert_check(force=False, actor_label='Sistema Auto'):
    """
    Revisa Idols que no cumplen la meta mínima (2 posts/semana O 2 roles/mes) o llevan >= warn_days sin actividad (salvo Hiatus vigente) y:
    1) Envía DM automático con plazo de gracia (grace_hours) para completar sus posts/roles o pedir /hiatus.
    2) Si ya fue avisada y pasaron grace_hours sin cumplir ni reactivarse, la incluye en la lista de cupo vencido.
    3) Envía resumen privado a los Admins/Staff (si notify_staff_dm).
    """
    import html as py_html
    from .telegram_notify import send_telegram_msg

    cfg = get_inactivity_auto_config()
    if not force and not cfg.get('enabled', False):
        return {'ran': False, 'warned': 0, 'grace_expired': 0, 'checked': 0}

    warn_days = max(2, int(cfg.get('warn_days', 7) or 7))
    grace_hours = max(6, int(cfg.get('grace_hours', 24) or 24))
    cooldown_days = max(1, int(cfg.get('cooldown_days', 3) or 3))
    enforce_quota = bool(cfg.get('enforce_quota', True))
    min_posts_week = max(1, int(cfg.get('min_posts_week', 2) or 2))
    min_roles_month = max(1, int(cfg.get('min_roles_month', 2) or 2))
    newcomer_grace_days = max(1, int(cfg.get('newcomer_grace_days', 5) or 5))
    notify_idol_dm = bool(cfg.get('notify_idol_dm', True))
    notify_staff_dm = bool(cfg.get('notify_staff_dm', True))
    skip_staff = bool(cfg.get('skip_staff', True))

    now = timezone.now()
    staff_ids = set(get_all_staff_tg_ids()) if skip_staff else set()

    # Hiatus activos en bulk
    hiatus_uids = set()
    try:
        for hm in list_active_hiatus_members():
            hiatus_uids.add(int(hm.get('tg_id', 0)))
    except Exception:
        pass

    # Agrupar Idols por dueño
    idols_by_owner = {}
    for idl in IdolProfile.objects.all().order_by('stage_name'):
        uid = int(idl.telegram_user_id)
        idols_by_owner.setdefault(uid, []).append(idl)

    if not idols_by_owner:
        return {'ran': True, 'warned': 0, 'grace_expired': 0, 'checked': 0, 'newcomers_skipped': 0}

    # Actividad, posts y roles en bulk
    act_keys = [f"activity:{uid}" for uid in idols_by_owner.keys()]
    act_map = {}
    for ks in KingdomSetting.objects.filter(key__in=act_keys):
        try:
            act_map[ks.key] = json.loads(ks.value)
        except Exception:
            pass

    pm_map = get_all_post_music_map()
    rp_map = get_all_rp_stats_map()
    notices_map = get_idol_activity_notices()
    profiles_map = {p.telegram_user_id: p for p in UserProfile.objects.filter(telegram_user_id__in=list(idols_by_owner.keys()))}
    roles_map = {r.telegram_id: r for r in UserRole.objects.filter(telegram_id__in=list(idols_by_owner.keys()))}

    newly_warned = []
    grace_expired = []
    newcomers_skipped = 0

    for uid, idol_objs in idols_by_owner.items():
        if uid in hiatus_uids:
            continue
        if skip_staff and uid in staff_ids:
            continue

        act = act_map.get(f"activity:{uid}") or {}
        last_seen_dt = _parse_iso(act.get('last_seen'))
        ref_dates = [getattr(o, 'created_at', None) for o in idol_objs if getattr(o, 'created_at', None)]
        earliest_debut_dt = min(ref_dates) if ref_dates else None
        latest_debut_dt = max(ref_dates) if ref_dates else None
        if last_seen_dt is None:
            last_seen_dt = latest_debut_dt
        if last_seen_dt is None:
            days_inactive = warn_days
        else:
            days_inactive = max(0, int((now - last_seen_dt).total_seconds() // 86400))

        # Protección de recién ingreso (#7)
        role_o = roles_map.get(uid)
        join_cands = [d for d in (_parse_iso(act.get('first_seen')), getattr(role_o, 'created_at', None), earliest_debut_dt) if d is not None]
        joined_dt = min(join_cands) if join_cands else earliest_debut_dt
        days_since_join = max(0, int((now - joined_dt).total_seconds() // 86400)) if joined_dt else warn_days
        if days_since_join < newcomer_grace_days:
            newcomers_skipped += 1
            continue

        days_since_debut = max(0, int((now - latest_debut_dt).total_seconds() // 86400)) if latest_debut_dt else warn_days

        pm_row = pm_map.get(uid) or {}
        rp_row = rp_map.get(uid) or {}
        posts_week = int(pm_row.get('week_posts', 0) or 0)
        rp_month = int(rp_row.get('idol_month_sessions', 0) or 0)
        quota = evaluate_idol_retention_quota(
            posts_week=posts_week,
            rp_month_sessions=rp_month,
            is_hiatus=False,
            min_posts_week=min_posts_week,
            min_roles_month=min_roles_month,
        )

        if enforce_quota:
            if quota['compliant']:
                continue
            if days_since_debut < warn_days and days_inactive < warn_days:
                continue
        else:
            if days_inactive < warn_days:
                continue

        prof = profiles_map.get(uid)
        handle = (prof.username if prof and prof.username else (idol_objs[0].owner_username or f"Miembro_{str(uid)[-4:]}"))
        if handle and not handle.startswith('@') and not handle.startswith('Miembro_') and ' ' not in handle:
            handle = f"@{handle}"
        idol_names_str = ", ".join(o.stage_name for o in idol_objs)

        prev_notice = notices_map.get(str(uid)) if isinstance(notices_map, dict) else None
        prev_dt = _parse_notice_dt(prev_notice)

        if prev_dt is not None:
            hrs_since_notice = (now - prev_dt).total_seconds() / 3600.0
            if hrs_since_notice >= grace_hours and (not enforce_quota or not quota['compliant']):
                notice_is_after_activity = (last_seen_dt is None) or (prev_dt >= last_seen_dt)
                if notice_is_after_activity or (enforce_quota and not quota['compliant']):
                    grace_expired.append({
                        'tg_id': uid,
                        'handle': handle,
                        'idols': idol_names_str,
                        'days_inactive': days_inactive,
                        'hrs_since_notice': int(hrs_since_notice),
                        'progress_text': quota['progress_text'],
                    })
            if hrs_since_notice < cooldown_days * 24:
                continue

        note_auto = (
            f"Aviso automático ({quota['progress_text']} · {days_inactive}d inactiva · plazo {grace_hours}h)"
        )
        dm_sent = False
        if notify_idol_dm:
            try:
                send_telegram_msg(
                    chat_id=uid,
                    text=(
                        f"🌟 <b>Recordatorio de Meta de Idol — Celestia</b>\n\n"
                        f"Hola {py_html.escape(handle)}, revisamos el cumplimiento de tu(s) Idol(s): <b>{py_html.escape(idol_names_str)}</b>.\n\n"
                        f"📊 <b>Tu progreso actual:</b> <code>{py_html.escape(quota['progress_text'])}</code>\n"
                        f"📌 <b>Mínimo para conservar tu Idol:</b> al menos <b>{min_posts_week} posts con hashtag</b> en la semana <i>(#Ig, #Of, #Hot o #Antojo)</i> <b>o</b> <b>{min_roles_month} roles completados</b> en el mes.\n\n"
                        f"⏳ Tienes un plazo de <b>{grace_hours} horas</b> para completar tu meta o activar <code>/hiatus [días] [motivo]</code> antes de que el Staff revise la liberación de tu cupo."
                    ),
                )
                dm_sent = True
            except Exception:
                dm_sent = False

        record_idol_activity_notice(uid, sent_by=actor_label, note=note_auto, idol_names=idol_names_str)
        newly_warned.append({
            'tg_id': uid,
            'handle': handle,
            'idols': idol_names_str,
            'days_inactive': days_inactive,
            'progress_text': quota['progress_text'],
            'dm_sent': dm_sent,
        })

    # Notificar resumen al Staff (máx 1 vez cada 12h salvo force=True)
    last_digest_dt = _parse_iso(cfg.get('last_staff_digest_at'))
    can_send_digest = force or (last_digest_dt is None) or ((now - last_digest_dt).total_seconds() >= 12 * 3600)

    if notify_staff_dm and can_send_digest and (newly_warned or grace_expired):
        lines = [
            "📡 <b>RADAR DE RETENCIÓN DE IDOLS — CELESTIA</b>",
            f"<i>Regla: mín. {min_posts_week} posts/sem o {min_roles_month} roles/mes</i>",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        if grace_expired:
            lines.append(f"🚨 <b>PLAZO DE {grace_hours}h VENCIDO (listas para liberar cupo):</b>")
            for g in grace_expired[:12]:
                lines.append(
                    f"  • <b>{py_html.escape(g['idols'])}</b> ({py_html.escape(g['handle'])}) — {py_html.escape(g['progress_text'])} · {g['days_inactive']}d (avisada hace {g['hrs_since_notice']}h)"
                )
        if newly_warned:
            if grace_expired:
                lines.append("")
            lines.append(f"📩 <b>AVISADAS HOY (plazo {grace_hours}h):</b>")
            for w in newly_warned[:12]:
                lines.append(
                    f"  • <b>{py_html.escape(w['idols'])}</b> ({py_html.escape(w['handle'])}) — {py_html.escape(w['progress_text'])} · {w['days_inactive']}d"
                )
        lines.append("\n<i>Revisa el Radar en Panel Staff → Idols para liberar cupos si corresponde.</i>")
        msg_staff = "\n".join(lines)
        for sid_admin in get_all_staff_tg_ids():
            try:
                send_telegram_msg(chat_id=sid_admin, text=msg_staff)
            except Exception:
                pass
        cfg['last_staff_digest_at'] = _now_iso()

    cfg['last_run_at'] = _now_iso()
    cfg['last_run_summary'] = f"{len(newly_warned)} avisada(s), {len(grace_expired)} plazo vencido"
    _set_json('celestia_inactivity_auto_cfg_v1', cfg)

    return {
        'ran': True,
        'checked': len(idols_by_owner),
        'warned': len(newly_warned),
        'grace_expired': len(grace_expired),
        'newcomers_skipped': newcomers_skipped,
    }


def _compute_weekly_metrics_for_week(target_week_key=None):
    """Calcula métricas semanales (mensajes, reacciones, posts de Idols, roles completados y % meta Idols)."""
    now_loc = timezone.localtime(timezone.now())
    wk = target_week_key or _week_key_for_dt(now_loc)
    is_cur = (wk == _week_key_for_dt(now_loc))

    stats = _get_json('celestia_stats_v1', {'days': {}, 'reactions': {}})
    days_dict = stats.get('days') if isinstance(stats.get('days'), dict) else {}
    react_dict = stats.get('reactions') if isinstance(stats.get('reactions'), dict) else {}

    msgs_cnt = 0
    reacts_cnt = 0
    for dk, val in days_dict.items():
        try:
            d_obj = datetime.strptime(str(dk), '%Y-%m-%d').date()
            iso = d_obj.isocalendar()
            if f"{iso[0]}-W{iso[1]:02d}" == wk:
                msgs_cnt += int(val or 0)
        except Exception:
            continue
    for dk, val in react_dict.items():
        try:
            d_obj = datetime.strptime(str(dk), '%Y-%m-%d').date()
            iso = d_obj.isocalendar()
            if f"{iso[0]}-W{iso[1]:02d}" == wk:
                reacts_cnt += int(val or 0)
        except Exception:
            continue

    roles_cnt = 0
    try:
        for s in (_load_rp_sessions() or {}).values():
            if not isinstance(s, dict) or s.get('status') not in ('completed', 'rated'):
                continue
            dt_s = _parse_iso(s.get('ended_at')) or _parse_iso(s.get('started_at')) or _parse_iso(s.get('created_at'))
            if dt_s is not None and _week_key_for_dt(dt_s) == wk:
                roles_cnt += 1
    except Exception:
        pass

    posts_cnt = 0
    compliance_pct = 0
    active_members_cnt = 0
    if is_cur:
        try:
            pm_map = get_all_post_music_map()
            posts_cnt = sum(int((v or {}).get('week_posts', 0) or 0) for v in pm_map.values())
        except Exception:
            pm_map = {}
        try:
            warn_data = build_weekly_posts_warning_list(skip_staff=False, cooldown_hours=24)
            eval_total = max(0, int(warn_data.get('total_owners', 0)) - len(warn_data.get('hiatus', [])) - len(warn_data.get('newcomers', [])))
            ok_owners = max(0, eval_total - len(warn_data.get('urgent', [])))
            compliance_pct = int(round((ok_owners / eval_total) * 100)) if eval_total > 0 else 100
        except Exception:
            compliance_pct = 0
        try:
            for row in KingdomSetting.objects.filter(key__startswith='activity:'):
                rec = json.loads(row.value)
                if rec.get('week_key') == wk and (int(rec.get('msg_week', 0) or 0) > 0 or int(rec.get('react_week', 0) or 0) > 0):
                    active_members_cnt += 1
        except Exception:
            pass

    return {
        'week_key': wk,
        'msgs': msgs_cnt,
        'reactions': reacts_cnt,
        'posts': posts_cnt,
        'roles': roles_cnt,
        'compliance_pct': compliance_pct,
        'active_members': active_members_cnt,
        'updated_at': _now_iso(),
    }


def record_weekly_snapshot(target_week_key=None):
    """Guarda o actualiza el snapshot semanal en celestia_weekly_snapshots_v1 (conserva últimas 12 semanas)."""
    now_loc = timezone.localtime(timezone.now())
    wk = target_week_key or _week_key_for_dt(now_loc)
    is_cur = (wk == _week_key_for_dt(now_loc))
    metrics = _compute_weekly_metrics_for_week(wk)
    with _locked_setting_tx('celestia_weekly_snapshots_v1'):
        snaps = _get_json('celestia_weekly_snapshots_v1', {})
        if not isinstance(snaps, dict):
            snaps = {}
        existing = snaps.get(wk) if isinstance(snaps.get(wk), dict) else {}
        if not is_cur and existing:
            metrics['posts'] = max(int(metrics.get('posts', 0) or 0), int(existing.get('posts', 0) or 0))
            metrics['compliance_pct'] = int(existing.get('compliance_pct', metrics.get('compliance_pct', 0)) or 0)
            metrics['active_members'] = max(int(metrics.get('active_members', 0) or 0), int(existing.get('active_members', 0) or 0))
        snaps[wk] = metrics
        if len(snaps) > 12:
            for old_w in sorted(snaps.keys())[:-12]:
                snaps.pop(old_w, None)
        _set_json('celestia_weekly_snapshots_v1', snaps)
    return metrics


def get_weekly_trend_summary():
    """Compara la semana actual contra la semana anterior usando snapshots y celestia_stats_v1 (#8)."""
    now_loc = timezone.localtime(timezone.now())
    cur_wk = _week_key_for_dt(now_loc)
    prev_dt = now_loc - timedelta(days=7)
    prev_wk = _week_key_for_dt(prev_dt)

    cur_m = _compute_weekly_metrics_for_week(cur_wk)
    snaps = _get_json('celestia_weekly_snapshots_v1', {})
    if not isinstance(snaps, dict):
        snaps = {}
    prev_snap = snaps.get(prev_wk) if isinstance(snaps.get(prev_wk), dict) else None
    prev_calc = _compute_weekly_metrics_for_week(prev_wk)
    prev_m = {
        'week_key': prev_wk,
        'msgs': max(int(prev_calc.get('msgs', 0) or 0), int((prev_snap or {}).get('msgs', 0) or 0)),
        'reactions': max(int(prev_calc.get('reactions', 0) or 0), int((prev_snap or {}).get('reactions', 0) or 0)),
        'posts': int((prev_snap or {}).get('posts', 0) or 0),
        'roles': max(int(prev_calc.get('roles', 0) or 0), int((prev_snap or {}).get('roles', 0) or 0)),
        'compliance_pct': int((prev_snap or {}).get('compliance_pct', 0) or 0),
    }

    def _diff_item(cur_val, prev_val, is_pct=False):
        c = int(cur_val or 0)
        p = int(prev_val or 0)
        delta = c - p
        if p > 0 and not is_pct:
            pct = int(round((delta / p) * 100))
            delta_str = f"+{pct}%" if pct > 0 else (f"{pct}%" if pct < 0 else "=")
        elif delta > 0:
            delta_str = f"+{delta}{' pts' if is_pct else ''}"
        elif delta < 0:
            delta_str = f"{delta}{' pts' if is_pct else ''}"
        else:
            delta_str = "="
        trend = 'up' if delta > 0 else ('down' if delta < 0 else 'flat')
        return {
            'current': c,
            'prev': p,
            'delta': delta,
            'delta_str': delta_str,
            'trend': trend,
        }

    return {
        'current_week': cur_wk,
        'prev_week': prev_wk,
        'has_prev_data': bool(prev_m['msgs'] or prev_m['roles'] or prev_m['posts'] or prev_m['reactions']),
        'msgs': _diff_item(cur_m['msgs'], prev_m['msgs']),
        'reactions': _diff_item(cur_m['reactions'], prev_m['reactions']),
        'posts': _diff_item(cur_m['posts'], prev_m['posts']),
        'roles': _diff_item(cur_m['roles'], prev_m['roles']),
        'compliance': _diff_item(cur_m['compliance_pct'], prev_m['compliance_pct'], is_pct=True),
    }


WEEKLY_DIGEST_SNAP_KEY = 'celestia_weekly_digest_snap_v1'


def build_weekly_digest_payload(cur_wk=None, now_override=None, app_url='', staff_uid=0):
    """
    Construye (texto_html, inline_keyboard) del resumen semanal de actividad para Admins y Staff por DM,
    listando TODAS las Idols que no cumplieron los posts semanales (tanto sin meta como cubiertas por roles).
    """
    import html as py_html
    from django.conf import settings as _dj_settings

    now_loc = timezone.localtime(now_override or timezone.now())
    wk_key = cur_wk or _week_key_for_dt(now_loc)
    trend = get_weekly_trend_summary()
    wdata = build_weekly_posts_warning_list(
        skip_staff=False,
        cooldown_hours=24,
    )
    min_p = int(wdata.get('min_posts_week', 2) or 2)
    min_r = int(wdata.get('min_roles_month', 2) or 2)
    urgent_list = wdata.get('urgent') or []
    roles_ok_list = wdata.get('roles_ok') or []
    hiatus_list = wdata.get('hiatus') or []
    newcomer_list = wdata.get('newcomers') or []
    posts_ok_cnt = int(wdata.get('compliant_count', 0) or 0)
    total_missing_posts = len(urgent_list) + len(roles_ok_list)

    lines = [
        f"📊 <b>RESUMEN SEMANAL DE ACTIVIDAD — CELESTIA ({py_html.escape(wk_key)})</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"💬 <b>Mensajes chat:</b> {trend['msgs']['current']} <i>({trend['msgs']['delta_str']} vs sem. ant.)</i>",
        f"👍 <b>Reacciones grupo:</b> {trend['reactions']['current']} <i>({trend['reactions']['delta_str']})</i>",
        f"📸 <b>Posts de Idols:</b> {trend['posts']['current']} <i>({trend['posts']['delta_str']})</i>",
        f"🎭 <b>Roles completados:</b> {trend['roles']['current']} <i>({trend['roles']['delta_str']})</i>",
        f"🎯 <b>Cumplimiento Idols:</b> <b>{trend['compliance']['current']}%</b> <i>({trend['compliance']['delta_str']})</i>",
        f"📌 <b>Meta semanal:</b> {min_p} posts (#Ig/#Of/#Hot/#Antojo) o {min_r} roles/mes",
        f"   └ ✅ {posts_ok_cnt} con posts OK · ⚠️ {len(urgent_list)} sin meta · 🎭 {len(roles_ok_list)} solo roles · 🌙 {len(hiatus_list)} Hiatus · 🌱 {len(newcomer_list)} nuevas",
    ]

    def _fmt_idol_lines(rows, max_items=40):
        out = []
        for idx_r, u_row in enumerate(rows[:max_items], 1):
            uid_r = int(u_row.get('tg_id') or 0)
            m_lbl = py_html.escape(u_row.get('mention_label') or u_row.get('display_name') or f"ID {uid_r}")
            id_nm = py_html.escape(u_row.get('idol_names') or '')
            pw_r = int(u_row.get('posts_week', 0) or 0)
            rm_r = int(u_row.get('rp_month_sessions', 0) or 0)
            out.append(
                f"{idx_r}. <a href=\"tg://user?id={uid_r}\"><b>{m_lbl}</b></a> ({id_nm}) — <b>{pw_r}/{min_p}</b> posts · {rm_r}/{min_r} roles"
            )
        if len(rows) > max_items:
            out.append(f"<i>... y {len(rows) - max_items} más (ver lista interactiva abajo).</i>")
        return out

    if urgent_list:
        lines.append(f"\n⚠️ <b>Idols SIN posts semanales ni meta de roles ({len(urgent_list)}):</b>")
        u_lines = _fmt_idol_lines(urgent_list, max_items=35)
        if len(u_lines) > 5:
            lines.append("<blockquote expandable>" + "\n".join(u_lines) + "</blockquote>")
        else:
            lines.extend(u_lines)

    if roles_ok_list:
        lines.append(f"\nℹ️ <b>Sin {min_p} posts esta semana, pero cubiertas por roles ({len(roles_ok_list)}):</b>")
        r_lines = _fmt_idol_lines(roles_ok_list, max_items=25)
        if len(r_lines) > 4:
            lines.append("<blockquote expandable>" + "\n".join(r_lines) + "</blockquote>")
        else:
            lines.extend(r_lines)

    if total_missing_posts == 0:
        lines.append(f"\n✨ <i>¡Excelente semana! Todas las Idols activas cumplieron sus {min_p}+ posts semanales.</i>")

    clean_app = (app_url or getattr(_dj_settings, 'APP_URL', '') or getattr(_dj_settings, 'APP_BASE_URL', '') or '').strip().rstrip('/')
    kb = [
        [
            {'text': f'📋 Ver lista ({total_missing_posts})', 'callback_data': 'post_warn_rpt:urgent:1'},
            {'text': '📋 Texto para copiar', 'callback_data': 'post_warn_rpt:copy:0'},
        ],
    ]
    pend_cnt = int(wdata.get('pending_warn_count', 0) or 0)
    if pend_cnt > 0:
        kb.append([{'text': f'📩 Avisar pendientes por DM ({pend_cnt})', 'callback_data': 'post_warn_send:urgent'}])
    if clean_app and staff_uid:
        kb.append([{'text': '🌐 Abrir Monitor Web', 'url': f"{clean_app}/celestia/staff/?tg_id={int(staff_uid)}&tab=actividad"}])

    txt = "\n".join(lines)
    if len(txt) > 3950:
        txt = txt[:3900] + "\n\n<i>(Lista recortada por límite de Telegram — usa «Ver lista» abajo.)</i>"
    return txt, kb


def build_weekly_digest_text(cur_wk=None, now_override=None):
    """Construye el texto HTML del cierre semanal comparativo para Staff."""
    txt, _kb = build_weekly_digest_payload(cur_wk=cur_wk, now_override=now_override)
    return txt


def snapshot_current_week_digest_for_staff(now_override=None):
    """
    Guarda un respaldo del resumen semanal de posts antes del reinicio del lunes 00:00,
    así si el domingo por la noche no hubo mensajes, el lunes igual se envía el reporte real de la semana cerrada.
    """
    now_loc = timezone.localtime(now_override or timezone.now())
    cur_wk = _week_key_for_dt(now_loc)
    prev_snap = _get_json(WEEKLY_DIGEST_SNAP_KEY, {})
    if isinstance(prev_snap, dict) and prev_snap.get('week_key') == cur_wk:
        saved_dt = _parse_iso(prev_snap.get('saved_at'))
        if saved_dt and (timezone.now() - saved_dt).total_seconds() < 3600:
            return prev_snap
    txt_s, _kb_s = build_weekly_digest_payload(cur_wk=cur_wk, now_override=now_override)
    wdata = build_weekly_posts_warning_list(skip_staff=False, cooldown_hours=24)
    snap = {
        'week_key': cur_wk,
        'text': txt_s,
        'pending_warn_count': int(wdata.get('pending_warn_count', 0) or 0),
        'missing_count': len(wdata.get('all_missing') or []),
        'saved_at': _now_iso(),
    }
    _set_json(WEEKLY_DIGEST_SNAP_KEY, snap)
    return snap


def run_scheduled_weekly_monitoring(force_preventive=False, force_digest=False, now_override=None, app_url=''):
    """
    Resúmenes programados (#5):
    - Preventivo de fin de semana (Viernes >=12h o Sábado): DM cordial a Idols faltantes de posts (si Radar Auto está activo).
    - Resumen semanal de actividad e Idols sin posts al DM de TODOS los Admins y Staff:
      se envía automáticamente cada Domingo >=18h (o rescate automático el Lunes si el domingo no hubo tráfico)
      siempre que weekly_digest_staff_dm esté activo (independiente de si los avisos automáticos a Idols están activados).
    """
    import html as py_html
    from django.conf import settings as _dj_settings
    from .telegram_notify import send_telegram_msg, send_telegram_msg_result

    cfg = get_inactivity_auto_config()
    now_loc = timezone.localtime(now_override or timezone.now())
    cur_wk = _week_key_for_dt(now_loc)
    wd = now_loc.weekday()  # 0=Lun .. 4=Vie, 5=Sab, 6=Dom
    hr = now_loc.hour
    eff_app_url = (app_url or getattr(_dj_settings, 'APP_URL', '') or getattr(_dj_settings, 'APP_BASE_URL', '') or '').strip().rstrip('/')

    # Siempre mantener actualizado el snapshot de métricas de la semana en curso
    record_weekly_snapshot(cur_wk)

    preventive_sent = 0
    digest_sent = 0
    digest_failed = 0
    digest_week_sent = cur_wk

    is_weekend_window = (wd == 4 and hr >= 12) or (wd == 5)
    if (cfg.get('enabled') or force_preventive) and cfg.get('weekly_preventive_dm', True):
        if force_preventive or (is_weekend_window and cfg.get('last_preventive_week') != cur_wk):
            wdata = build_weekly_posts_warning_list(
                skip_staff=bool(cfg.get('skip_staff', True)),
                cooldown_hours=24,
            )
            for row in wdata.get('urgent', []):
                if not force_preventive and row.get('warned_recently'):
                    continue
                uid_t = int(row['tg_id'])
                try:
                    send_telegram_msg(
                        chat_id=uid_t,
                        text=(
                            f"🌸 <b>Recordatorio amable de fin de semana — Celestia</b>\n\n"
                            f"Hola <b>{py_html.escape(row['mention_label'])}</b>, ¡casi cierra la semana ({cur_wk})!\n"
                            f"🎀 <b>Idol(s):</b> {py_html.escape(row['idol_names'])}\n"
                            f"📸 <b>Posts esta semana:</b> <code>{row['posts_week']}/{row['min_posts_week']}</code> · "
                            f"🎭 <b>Roles mes:</b> <code>{row['rp_month_sessions']}/{row['min_roles_month']}</code>\n\n"
                            f"Aún estás a tiempo de subir <b>{row['missing_posts']} post(s)</b> con hashtag (#Ig, #Of, #Hot o #Antojo) antes del cierre dominical, o activar <code>/hiatus [días] [motivo]</code> si estás ocupada. ✨"
                        ),
                    )
                    preventive_sent += 1
                    record_idol_activity_notice(
                        uid_t,
                        sent_by='Preventivo Fin de Semana',
                        note=f"Recordatorio fin de semana {cur_wk} ({row['posts_week']}/{row['min_posts_week']} posts)",
                        idol_names=row['idol_names'],
                    )
                except Exception:
                    pass
            cfg = get_inactivity_auto_config()
            cfg['last_preventive_week'] = cur_wk
            _set_json('celestia_inactivity_auto_cfg_v1', cfg)

    # Resumen semanal al DM de Admins y Staff (NO requiere cfg['enabled'], basta con weekly_digest_staff_dm=True)
    digest_enabled = bool(force_digest or cfg.get('weekly_digest_staff_dm', True))
    if digest_enabled:
        is_sunday_window = (wd == 6 and hr >= 18)
        prev_snap = _get_json(WEEKLY_DIGEST_SNAP_KEY, {})
        snap_wk = prev_snap.get('week_key') if isinstance(prev_snap, dict) else ''
        needs_monday_rescue = (
            (not force_digest)
            and bool(snap_wk)
            and snap_wk != cur_wk
            and cfg.get('last_sunday_digest_week') != snap_wk
        )
        should_send_sunday = (not force_digest) and is_sunday_window and (cfg.get('last_sunday_digest_week') != cur_wk)

        if force_digest or should_send_sunday or needs_monday_rescue:
            use_rescue_snap = needs_monday_rescue and (not force_digest) and (not should_send_sunday)
            digest_week_sent = snap_wk if use_rescue_snap else cur_wk
            staff_targets = get_all_staff_tg_ids()
            for sid_admin in staff_targets:
                try:
                    if use_rescue_snap and prev_snap.get('text'):
                        dig_txt = str(prev_snap['text'])
                        dig_kb = [[
                            {'text': '📋 Ver reporte actual', 'callback_data': 'post_warn_rpt:urgent:1'},
                            {'text': '📋 Texto para copiar', 'callback_data': 'post_warn_rpt:copy:0'},
                        ]]
                        if eff_app_url:
                            dig_kb.append([{'text': '🌐 Abrir Monitor Web', 'url': f"{eff_app_url}/celestia/staff/?tg_id={int(sid_admin)}&tab=actividad"}])
                    else:
                        dig_txt, dig_kb = build_weekly_digest_payload(
                            cur_wk=cur_wk,
                            now_override=now_override,
                            app_url=eff_app_url,
                            staff_uid=sid_admin,
                        )
                    res_dm = send_telegram_msg_result(chat_id=sid_admin, text=dig_txt, inline_keyboard=dig_kb)
                    if isinstance(res_dm, dict) and res_dm.get('ok'):
                        digest_sent += 1
                    else:
                        digest_failed += 1
                except Exception:
                    digest_failed += 1
            cfg = get_inactivity_auto_config()
            if not force_digest:
                cfg['last_sunday_digest_week'] = digest_week_sent
            cfg['last_staff_digest_at'] = _now_iso()
            _set_json('celestia_inactivity_auto_cfg_v1', cfg)

    # Guardar respaldo de la semana en curso después de revisar rescate del lunes
    try:
        snapshot_current_week_digest_for_staff(now_override=now_override)
    except Exception:
        pass

    return {
        'week_key': digest_week_sent,
        'preventive_sent': preventive_sent,
        'digest_sent': digest_sent,
        'digest_failed': digest_failed,
        'staff_total': len(get_all_staff_tg_ids()),
    }


def trigger_weekly_staff_digest_bg():
    """Verifica cada 20 min si toca enviar el resumen semanal de actividad e Idols sin posts al DM de Admins y Staff."""
    from django.core.cache import cache as _wcache
    import threading
    if _wcache.get('celestia_weekly_staff_digest_chk_v1'):
        return
    _wcache.set('celestia_weekly_staff_digest_chk_v1', True, timeout=1200)

    def _run():
        try:
            run_scheduled_weekly_monitoring(force_preventive=False, force_digest=False)
        except Exception:
            pass

    try:
        threading.Thread(target=_run, daemon=True).start()
    except Exception:
        pass


def trigger_inactivity_auto_alert_bg():
    """Ejecuta run_inactivity_auto_alert_check() y resúmenes semanales en segundo plano cada 6 horas si está activado."""
    from django.core.cache import cache as _icache
    import threading
    if _icache.get('celestia_inactivity_auto_chk_v1'):
        return
    _icache.set('celestia_inactivity_auto_chk_v1', True, timeout=21600)

    def _run():
        try:
            run_inactivity_auto_alert_check(force=False, actor_label='Radar Auto')
        except Exception:
            pass
        try:
            run_scheduled_weekly_monitoring()
        except Exception:
            pass

    try:
        threading.Thread(target=_run, daemon=True).start()
    except Exception:
        pass


# ==============================================================================
# 16. SISTEMA DE BIENVENIDA 2.0 (PERSONALIZADA, INTERACTIVA, MEDIA Y KIT DM)
# ==============================================================================
WELCOME_GREETS_KEY = 'celestia_welcome_greets_v1'
WELCOME_LAST_MSG_KEY = 'celestia_last_welcome_msg_v1'


def _welcome_bot_url(bot_username, start_param=''):
    uname = (bot_username or 'CelestiaKpop_bot').strip().lstrip('@') or 'CelestiaKpop_bot'
    if start_param:
        return f"https://t.me/{uname}?start={start_param}"
    return f"https://t.me/{uname}"


def _get_cached_member_count(chat_id=None):
    from django.core.cache import cache as _wmc_cache
    cache_key = f"celestia_member_count_{chat_id or 'default'}"
    cached = _wmc_cache.get(cache_key)
    if isinstance(cached, int) and cached > 0:
        return cached
    count = None
    if chat_id:
        try:
            from core.telegram_notify import get_chat_member_count
            count = get_chat_member_count(chat_id)
        except Exception:
            count = None
    if not count:
        try:
            count = UserRole.objects.filter(is_banned=False).count()
        except Exception:
            count = 0
    if count and count > 0:
        _wmc_cache.set(cache_key, count, timeout=300)
    return int(count or 0)


def _clip_welcome_bio(raw_text, max_chars=180):
    clean = re.sub(r'\s+', ' ', str(raw_text or '')).strip()
    if len(clean) <= max_chars:
        return clean
    cut = clean[:max_chars - 1].rsplit(' ', 1)[0].rstrip('.,;: ')
    return (cut or clean[:max_chars - 1]) + '…'


def _read_idol_photo_bytes(idol_obj=None, iv_dict=None):
    """Obtiene bytes de imagen (IdolProfile.photo o data URL de entrevista) para enviar con sendPhoto."""
    if idol_obj is not None and getattr(idol_obj, 'photo', None):
        try:
            ph_field = idol_obj.photo
            fn = str(getattr(ph_field, 'name', '') or 'idol_welcome.jpg').rsplit('/', 1)[-1]
            with ph_field.open('rb') as fp:
                raw_b = fp.read(2 * 1024 * 1024)
            if raw_b:
                return raw_b, fn
        except Exception:
            pass
    if isinstance(iv_dict, dict):
        raw_d = (iv_dict.get('idol_photo_data') or '').strip()
        if raw_d.startswith('data:image/') and ';base64,' in raw_d:
            try:
                hdr, b64p = raw_d.split(';base64,', 1)
                ext = 'png' if 'png' in hdr else ('webp' if 'webp' in hdr else 'jpg')
                raw_b = base64.b64decode(b64p, validate=False)
                if raw_b and len(raw_b) <= 2 * 1024 * 1024:
                    return raw_b, f"idol_welcome.{ext}"
            except Exception:
                pass
    return None, ''


def resolve_welcome_member_context(telegram_id, first_name='', username='', chat_id=None, override_role=None, is_preview=False):
    """Resuelve rol (Idol vs Cliente), Idols asignadas, foto de Idol, presentación de entrevista y conteo."""
    import html as _html
    uid = int(telegram_id) if str(telegram_id).isdigit() else 0
    clean_fname = (first_name or '').strip() or (f"Usuario_{uid}" if uid else "Miembro")
    clean_uname = (username or '').strip().lstrip('@')
    mention_html = f'<a href="tg://user?id={uid}">{_html.escape(clean_fname)}</a>' if uid else f"<b>{_html.escape(clean_fname)}</b>"
    handle_disp = f"@{clean_uname}" if clean_uname else clean_fname

    is_idol = False
    idol_names = []
    idol_photo_bytes = None
    idol_photo_filename = ''
    interview_presentation = ''

    iv = get_interview(uid) if uid else None
    if isinstance(iv, dict) and iv.get('status') in ('approved', 'pending'):
        interview_presentation = _clip_welcome_bio(iv.get('presentation') or '', max_chars=180)

    if override_role in ('idol', 'client'):
        is_idol = (override_role == 'idol')
        if is_idol:
            idol_names = ['Karina (aespa)']
            if not interview_presentation:
                interview_presentation = '¡Hola Celestia! Me encanta rolear conciertos, backstage y momentos tiernos con el grupo ✨'
        elif not interview_presentation and is_preview:
            interview_presentation = '¡Hola a todos! Vengo con muchas ganas de conocer Idols y compartir buenos roles en Celestia ✨'
    else:
        try:
            owned = list(IdolProfile.objects.filter(telegram_user_id=uid).order_by('id'))
            for ip in owned:
                g = (getattr(ip, 'group', '') or getattr(ip, 'group_name', '') or '').strip()
                n = (getattr(ip, 'stage_name', '') or getattr(ip, 'name', '') or '').strip()
                if n:
                    idol_names.append(f"{n} ({g})" if g else n)
                if idol_photo_bytes is None and getattr(ip, 'photo', None):
                    b_img, fn_img = _read_idol_photo_bytes(idol_obj=ip, iv_dict=None)
                    if b_img:
                        idol_photo_bytes, idol_photo_filename = b_img, fn_img
            if idol_names:
                is_idol = True
        except Exception:
            pass

        if not is_idol and uid:
            try:
                ur = UserRole.objects.filter(telegram_id=uid).first()
                if ur and (getattr(ur, 'is_idol', False) or str(getattr(ur, 'role', '')).lower() == 'idol'):
                    is_idol = True
            except Exception:
                pass

        if uid and isinstance(iv, dict) and iv.get('status') in ('approved', 'pending'):
            iv_role = (iv.get('role_choice') or iv.get('desired_role') or '').strip().lower()
            if iv_role == 'idol':
                if not is_idol:
                    is_idol = True
                iv_in = (iv.get('idol_name') or '').strip()
                iv_ig = (iv.get('idol_group') or '').strip()
                if iv_in and not idol_names:
                    idol_names.append(f"{iv_in} ({iv_ig})" if iv_ig else iv_in)
        if is_idol and idol_photo_bytes is None and isinstance(iv, dict):
            b_img, fn_img = _read_idol_photo_bytes(idol_obj=None, iv_dict=iv)
            if b_img:
                idol_photo_bytes, idol_photo_filename = b_img, fn_img

    role_label = 'Idol' if is_idol else 'Cliente'
    idol_primary = ', '.join(idol_names) if idol_names else ('Tu Idol' if is_idol else 'Celestia')
    member_count = _get_cached_member_count(chat_id)

    return {
        'uid': uid,
        'first_name': clean_fname,
        'username': clean_uname,
        'handle_disp': handle_disp,
        'mention_html': mention_html,
        'is_idol': is_idol,
        'role_label': role_label,
        'idol_names': idol_names,
        'idol_primary': idol_primary,
        'idol_photo_bytes': idol_photo_bytes,
        'idol_photo_filename': idol_photo_filename,
        'interview_presentation': interview_presentation,
        'member_count': member_count,
    }


def _render_welcome_template(raw_template, ctx):
    import html as _html
    escaped = _html.escape(raw_template or '')
    count_str = str(ctx.get('member_count') or '')
    out = escaped.replace('{name}', ctx['mention_html'])
    out = out.replace('{username}', _html.escape(ctx['handle_disp']))
    out = out.replace('{role}', f"<b>{_html.escape(ctx['role_label'])}</b>")
    out = out.replace('{idol}', f"<b>{_html.escape(ctx['idol_primary'])}</b>")
    out = out.replace('{count}', f"<b>#{_html.escape(count_str)}</b>" if count_str else '')
    return out


def _build_welcome_keyboard(welcome_token, is_idol, bot_username='CelestiaKpop_bot', greet_count=0, greet_enabled=True, is_preview=False):
    guia_url = _welcome_bot_url(bot_username, 'guia')
    idols_url = _welcome_bot_url(bot_username, 'idols')
    kb = []
    if greet_enabled:
        if is_preview:
            kb.append([{'text': '👋 Dar la bienvenida (0) · Vista previa', 'callback_data': 'wlc_preview_noop'}])
        elif welcome_token:
            kb.append([{'text': f'👋 Dar la bienvenida ({int(greet_count)})', 'callback_data': f'wlc_greet:{welcome_token}'}])
    kb.append([
        {'text': '📖 Guía y Reglas', 'url': guia_url},
        {'text': '🎤 Mi Perfil Idol' if is_idol else '✨ Ver Idols', 'url': idols_url},
    ])
    return kb


def build_group_welcome_payload(
    telegram_id,
    first_name='',
    username='',
    chat_id=None,
    bot_username='CelestiaKpop_bot',
    is_preview=False,
    override_role=None,
    welcome_token='',
):
    """Construye el texto HTML, media y teclado interactivo para la bienvenida en el grupo."""
    import html as _html
    cfg = get_guide_config()
    ctx = resolve_welcome_member_context(
        telegram_id,
        first_name=first_name,
        username=username,
        chat_id=chat_id,
        override_role=override_role,
        is_preview=is_preview,
    )

    if ctx['is_idol']:
        header = "✦ <b>¡NUEVA IDOL EN CELESTIA!</b> 🎤✨"
        raw_tpl = (cfg.get('welcome_message_idol') or '').strip() or (cfg.get('welcome_message') or '').strip()
        if not raw_tpl:
            raw_tpl = "¡Bienvenida al escenario de Celestia, {name}! Qué alegría recibirte como {idol}."
    else:
        header = "✦ <b>¡BIENVENID@ A CELESTIA!</b> 🌌✨"
        raw_tpl = (cfg.get('welcome_message_client') or '').strip() or (cfg.get('welcome_message') or '').strip()
        if not raw_tpl:
            raw_tpl = "¡Bienvenida/o a Celestia, {name}! Consulta la guía rápida y disfruta del rol en la comunidad."

    body = _render_welcome_template(raw_tpl, ctx)

    meta_lines = []
    if ctx['is_idol']:
        if ctx['idol_names']:
            meta_lines.append(f"🎤 <b>Idol:</b> {_html.escape(', '.join(ctx['idol_names']))}")
        else:
            meta_lines.append("🎤 <b>Rol:</b> Idol de Celestia")
    else:
        meta_lines.append("💫 <b>Rol:</b> Cliente")

    if ctx['member_count'] > 0:
        meta_lines.append(f"👥 <b>Comunidad:</b> Miembro #{ctx['member_count']}")

    preview_banner = "🧪 <i>VISTA PREVIA — Así se verá en el grupo</i>\n\n" if is_preview else ""
    bio_block = ''
    if cfg.get('welcome_include_interview_bio', True) and ctx.get('interview_presentation'):
        bio_block = (
            f"\n\n💬 <b>Presentación de ingreso:</b>\n"
            f"<blockquote><i>«{_html.escape(ctx['interview_presentation'])}»</i></blockquote>"
        )

    text = (
        f"{preview_banner}{header}\n"
        f"────────────\n\n"
        f"<blockquote>{body}</blockquote>\n\n"
        + "\n".join(meta_lines)
        + bio_block
    )

    if ctx['is_idol']:
        text += "\n\n💡 <i>Tip rápido: usa <code>/disponible</code> cuando quieras rolear y <code>/tarjeta</code> para personalizar tu presentación.</i>"
    else:
        text += "\n\n💡 <i>Tip rápido: usa <code>/disponibles</code> para ver Idols activas ahora o <code>/buscorol</code> para pedir rol.</i>"

    kb = _build_welcome_keyboard(
        welcome_token=welcome_token,
        is_idol=ctx['is_idol'],
        bot_username=bot_username,
        greet_count=0,
        greet_enabled=bool(cfg.get('welcome_greet_button', True)),
        is_preview=is_preview,
    )

    fallback_media_type = (cfg.get('welcome_media_type') or 'none').strip().lower()
    fallback_media_url = (cfg.get('welcome_media_url') or '').strip()
    if fallback_media_type not in ('photo', 'animation') or not fallback_media_url:
        fallback_media_type = 'none'
        fallback_media_url = ''

    media_type = fallback_media_type
    media_url = fallback_media_url
    media_bytes = None
    media_filename = ''
    if cfg.get('welcome_use_idol_photo', True) and ctx.get('idol_photo_bytes'):
        media_type = 'photo_bytes'
        media_bytes = ctx['idol_photo_bytes']
        media_filename = ctx.get('idol_photo_filename') or 'idol_welcome.jpg'

    return {
        'text': text,
        'inline_keyboard': kb,
        'media_type': media_type,
        'media_url': media_url,
        'media_bytes': media_bytes,
        'media_filename': media_filename,
        'fallback_media_type': fallback_media_type,
        'fallback_media_url': fallback_media_url,
        'ctx': ctx,
        'cfg': cfg,
    }


def build_welcome_dm_payload(
    telegram_id,
    first_name='',
    username='',
    bot_username='CelestiaKpop_bot',
    is_preview=False,
    override_role=None,
):
    """Construye el Kit de Inicio privado por DM adaptado a Idol o Cliente."""
    import html as _html
    cfg = get_guide_config()
    ctx = resolve_welcome_member_context(
        telegram_id,
        first_name=first_name,
        username=username,
        chat_id=None,
        override_role=override_role,
    )
    prefix = "🧪 <i>VISTA PREVIA — Kit de Inicio privado por DM</i>\n\n" if is_preview else ""

    if ctx['is_idol']:
        idol_line = f" como <b>{_html.escape(', '.join(ctx['idol_names']))}</b>" if ctx['idol_names'] else ""
        text = (
            f"{prefix}✦ <b>¡Tu Kit de Inicio en Celestia, {_html.escape(ctx['first_name'])}!</b> 🎤✨\n\n"
            f"Ya estás dentro del grupo oficial{idol_line}. Aquí tienes los 4 comandos clave para empezar con el pie derecho:\n\n"
            f"1️⃣ <code>/disponible</code> — Avisa al grupo que estás lista para rolear.\n"
            f"2️⃣ <code>/tarjeta</code> — Personaliza tu tarjeta de presentación y preferencias.\n"
            f"3️⃣ <code>/miidol</code> — Mira tu perfil, calificación promedio y reseñas.\n"
            f"4️⃣ <code>/hiatus</code> — Registra un permiso de ausencia si estarás unos días fuera."
        )
    else:
        text = (
            f"{prefix}✦ <b>¡Tu Kit de Inicio en Celestia, {_html.escape(ctx['first_name'])}!</b> 🌌✨\n\n"
            f"Ya eres parte oficial de la comunidad. Aquí tienes los 4 comandos más útiles para empezar:\n\n"
            f"1️⃣ <code>/disponibles</code> — Revisa qué Idols están activas para rolear ahora.\n"
            f"2️⃣ <code>/buscorol</code> — Publica qué tipo de rol buscas para que te contacten.\n"
            f"3️⃣ <code>/ocupadas</code> — Explora el catálogo oficial de Idols en Celestia.\n"
            f"4️⃣ <code>/guia</code> y <code>/perfil</code> — Consulta las normas y tu progreso en el grupo."
        )

    extra_note = (cfg.get('welcome_dm_note') or '').strip()
    if extra_note:
        text += f"\n\n💌 <b>Nota del Staff:</b> {_html.escape(extra_note)}"

    guia_url = _welcome_bot_url(bot_username, 'guia')
    idols_url = _welcome_bot_url(bot_username, 'idols')
    kb = [[
        {'text': '📖 Abrir Guía de Celestia', 'url': guia_url},
        {'text': '🎤 Mi Perfil Idol' if ctx['is_idol'] else '✨ Explorar Idols', 'url': idols_url},
    ]]
    return {'text': text, 'inline_keyboard': kb, 'ctx': ctx}


def _save_welcome_greet_record(token, record):
    with _locked_setting_tx(WELCOME_GREETS_KEY):
        data = _get_json(WELCOME_GREETS_KEY, {})
        if not isinstance(data, dict):
            data = {}
        data[token] = record
        if len(data) > 80:
            ordered = sorted(data.items(), key=lambda kv: kv[1].get('created_at', ''), reverse=True)[:80]
            data = dict(ordered)
        _set_json(WELCOME_GREETS_KEY, data)


def record_welcome_greet(welcome_token, greeter_uid, greeter_name='', bot_username='CelestiaKpop_bot'):
    """Registra el saludo interactivo «👋 Dar la bienvenida» sin duplicados y devuelve teclado actualizado."""
    token = (welcome_token or '').strip()
    if not token:
        return False, "Esta bienvenida ya expiró.", None

    with _locked_setting_tx(WELCOME_GREETS_KEY):
        data = _get_json(WELCOME_GREETS_KEY, {})
        rec = data.get(token) if isinstance(data, dict) else None
        if not rec:
            return False, "Esta bienvenida ya no acepta nuevos saludos.", None

        gid_str = str(greeter_uid)
        target_uid_str = str(rec.get('target_uid') or '')
        target_name = rec.get('target_name') or 'el nuevo miembro'
        if target_uid_str and gid_str == target_uid_str:
            return False, "¡Esta es tu propia bienvenida! ✨", None

        greeters = list(rec.get('greeters') or [])
        if gid_str in greeters:
            return False, f"Ya le diste la bienvenida a {target_name} 💫", None

        greeters.append(gid_str)
        rec['greeters'] = greeters
        data[token] = rec
        _set_json(WELCOME_GREETS_KEY, data)
        is_idol = bool(rec.get('is_idol'))
        saved_bot = rec.get('bot_username') or bot_username
        count_now = len(greeters)

    new_kb = _build_welcome_keyboard(
        welcome_token=token,
        is_idol=is_idol,
        bot_username=saved_bot,
        greet_count=count_now,
        greet_enabled=True,
        is_preview=False,
    )
    try:
        from core import stars_store
        stars_store.award_welcome_greet_stars(greeter_uid, token)
    except Exception:
        pass
    return True, f"¡Le diste la bienvenida a {target_name}! 👋 ({count_now})", new_kb


def _deliver_welcome_card(target_chat_id, payload, thread_id=None):
    """Envía tarjeta como foto de Idol, banner, GIF o texto con respaldo automático si el medio falla."""
    from core.telegram_notify import (
        send_telegram_msg_result,
        send_telegram_photo,
        send_telegram_photo_bytes,
        send_telegram_animation_result,
    )
    m_type = payload.get('media_type', 'none')
    m_url = payload.get('media_url', '')
    m_bytes = payload.get('media_bytes')
    m_filename = payload.get('media_filename') or 'idol_welcome.jpg'
    text = payload.get('text', '')
    kb = payload.get('inline_keyboard')

    res = None
    if m_type == 'photo_bytes' and m_bytes:
        res = send_telegram_photo_bytes(
            chat_id=target_chat_id,
            photo_bytes=m_bytes,
            filename=m_filename,
            caption=text,
            message_thread_id=thread_id,
            inline_keyboard=kb,
        )
        if not (isinstance(res, dict) and res.get('ok')):
            fb_type = payload.get('fallback_media_type', 'none')
            fb_url = payload.get('fallback_media_url', '')
            if fb_type == 'photo' and fb_url:
                res = send_telegram_photo(chat_id=target_chat_id, photo_url=fb_url, caption=text, message_thread_id=thread_id, inline_keyboard=kb)
            elif fb_type == 'animation' and fb_url:
                res = send_telegram_animation_result(chat_id=target_chat_id, animation=fb_url, caption=text, message_thread_id=thread_id, inline_keyboard=kb)
    elif m_type == 'photo' and m_url:
        res = send_telegram_photo(
            chat_id=target_chat_id,
            photo_url=m_url,
            caption=text,
            message_thread_id=thread_id,
            inline_keyboard=kb,
        )
    elif m_type == 'animation' and m_url:
        res = send_telegram_animation_result(
            chat_id=target_chat_id,
            animation=m_url,
            caption=text,
            message_thread_id=thread_id,
            inline_keyboard=kb,
        )

    if not (isinstance(res, dict) and res.get('ok')):
        res = send_telegram_msg_result(
            chat_id=target_chat_id,
            text=text,
            message_thread_id=thread_id,
            inline_keyboard=kb,
        )
    return res


def send_member_welcome(
    chat_id,
    telegram_id,
    first_name='',
    username='',
    message_thread_id=None,
    bot_username='CelestiaKpop_bot',
    is_preview=False,
    preview_target_chat_id=None,
    override_role=None,
):
    """Envía la bienvenida 2.0 (grupo + botón interactivo + anti-flood + Kit DM privado) o vista previa al Staff."""
    import threading
    import time as _time
    from core.telegram_notify import send_telegram_msg_result, delete_telegram_message

    cfg = get_guide_config()
    if not is_preview and not cfg.get('welcome_enabled', True):
        return {'ok': False, 'skipped': True}

    token = '' if is_preview else uuid.uuid4().hex[:10]
    payload = build_group_welcome_payload(
        telegram_id=telegram_id,
        first_name=first_name,
        username=username,
        chat_id=chat_id,
        bot_username=bot_username,
        is_preview=is_preview,
        override_role=override_role,
        welcome_token=token,
    )

    if is_preview:
        dest = preview_target_chat_id or telegram_id
        res_grp = _deliver_welcome_card(dest, payload, thread_id=None)
        res_dm = None
        if cfg.get('welcome_dm_enabled', True):
            dm_p = build_welcome_dm_payload(
                telegram_id=telegram_id,
                first_name=first_name,
                username=username,
                bot_username=bot_username,
                is_preview=True,
                override_role=override_role,
            )
            res_dm = send_telegram_msg_result(
                chat_id=dest,
                text=dm_p['text'],
                inline_keyboard=dm_p['inline_keyboard'],
            )
        return {
            'ok': bool(isinstance(res_grp, dict) and res_grp.get('ok')),
            'dm_ok': bool(isinstance(res_dm, dict) and res_dm.get('ok')) if res_dm is not None else None,
        }

    # Determinar topic destino (prioriza welcome_topic_id configurado por Staff)
    cfg_tid = str(cfg.get('welcome_topic_id') or '').strip()
    target_tid = int(cfg_tid) if cfg_tid.isdigit() and int(cfg_tid) > 1 else message_thread_id

    # Borrar bienvenida anterior si está activado
    if cfg.get('welcome_delete_previous'):
        last_w = _get_json(WELCOME_LAST_MSG_KEY, {})
        if isinstance(last_w, dict) and str(last_w.get('chat_id')) == str(chat_id) and last_w.get('message_id'):
            try:
                delete_telegram_message(chat_id, last_w['message_id'])
            except Exception:
                pass

    # Pre-registrar token antes de enviar para que incluso un toque instantáneo funcione sin carrera
    if cfg.get('welcome_greet_button', True) and token:
        _save_welcome_greet_record(token, {
            'target_uid': str(telegram_id),
            'target_name': payload['ctx']['first_name'],
            'is_idol': payload['ctx']['is_idol'],
            'chat_id': str(chat_id),
            'message_id': None,
            'bot_username': bot_username,
            'greeters': [],
            'created_at': _now_iso(),
        })

    res = _deliver_welcome_card(chat_id, payload, thread_id=target_tid)
    sent_mid = (res.get('result') or {}).get('message_id') if isinstance(res, dict) and res.get('ok') else None

    if sent_mid:
        _set_json(WELCOME_LAST_MSG_KEY, {
            'chat_id': str(chat_id),
            'message_id': sent_mid,
            'updated_at': _now_iso(),
        })

        try:
            auto_del_mins = int(cfg.get('welcome_auto_delete_minutes') or 0)
        except (ValueError, TypeError):
            auto_del_mins = 0
        if auto_del_mins > 0:
            def _auto_del(cid, mid, delay_sec):
                _time.sleep(delay_sec)
                try:
                    delete_telegram_message(cid, mid)
                except Exception:
                    pass
            threading.Thread(target=_auto_del, args=(chat_id, sent_mid, min(auto_del_mins, 120) * 60), daemon=True).start()

    # Kit de Inicio privado por DM (silencioso si el usuario nunca inició el bot)
    if cfg.get('welcome_dm_enabled', True) and telegram_id:
        dm_payload = build_welcome_dm_payload(
            telegram_id=telegram_id,
            first_name=first_name,
            username=username,
            bot_username=bot_username,
            is_preview=False,
        )
        def _send_dm(uid_dm, p_dm):
            try:
                send_telegram_msg_result(
                    chat_id=uid_dm,
                    text=p_dm['text'],
                    inline_keyboard=p_dm['inline_keyboard'],
                )
            except Exception:
                pass
        threading.Thread(target=_send_dm, args=(telegram_id, dm_payload), daemon=True).start()

    return {'ok': bool(sent_mid), 'message_id': sent_mid}


# ==============================================================================
# 24. PERSONALIZACIÓN DEL ANUNCIO /DISPONIBLE (POR IDOL — BOT DM + MINI APP)
# ==============================================================================
RP_AD_STYLES = {
    'classic': {
        'label': '🟢 Clásico',
        'badge': '🟢',
        'header': '🟢 <b>IDOL DISPONIBLE PARA ROL</b>',
        'icon': '🎀',
        'sep': '────────────',
        'cta': '🥂 <i>¿Quieres rolear? Toca <b>Solicitar Rol</b> abajo y espera su confirmación.</i>',
    },
    'glam': {
        'label': '✨ Glam Estrella',
        'badge': '✨',
        'header': '✨ <b>✦ ESCENARIO ABIERTO PARA ROL ✦</b>',
        'icon': '🌟',
        'sep': '✦ ──────── ✦',
        'cta': '🥂 <i>¿Listo para brillar en rol? Toca <b>Solicitar Rol</b> abajo.</i>',
    },
    'romantic': {
        'label': '🩷 Romántico',
        'badge': '🩷',
        'header': '🩷 <b>✧ CITA DISPONIBLE PARA ROL ✧</b>',
        'icon': '🌷',
        'sep': '✧ ──────── ✧',
        'cta': '💌 <i>¿Te animas a una cita? Toca <b>Solicitar Rol</b> y espera confirmación.</i>',
    },
    'hot': {
        'label': '🔥 Intenso',
        'badge': '🔥',
        'header': '🔥 <b>✦ NOCHE DE ROL ACTIVA ✦</b>',
        'icon': '💋',
        'sep': '🔥 ──────── 🔥',
        'cta': '🥂 <i>¿Te atreves? Pulsa <b>Solicitar Rol</b> abajo y espera su visto bueno.</i>',
    },
    'mystery': {
        'label': '🌙 Nocturno',
        'badge': '🌙',
        'header': '🌙 <b>✧ DISPONIBLE PARA ROL ✧</b>',
        'icon': '🦋',
        'sep': '☾ ──────── ☽',
        'cta': '🥂 <i>Toca <b>Solicitar Rol</b> abajo para proponer tu trama.</i>',
    },
    'starlight': {
        'label': '🌠 Starlight (VIP ⭐)',
        'badge': '🌠',
        'header': '🌠 <b>✦ STARLIGHT VIP · ROL ABIERTO ✦</b>',
        'icon': '⭐',
        'sep': '★ ──────── ★',
        'cta': '✨ <i>Escenario VIP abierto · Toca <b>Solicitar Rol</b> abajo.</i>',
        'vip': True,
    },
    'celestia_crown': {
        'label': '👑 Celestia Crown (VIP ⭐)',
        'badge': '👑',
        'header': '👑 <b>✦ CELESTIA CROWN · IDOL VIP ✦</b>',
        'icon': '👑',
        'sep': '♛ ──────── ♛',
        'cta': '🥂 <i>Invitación exclusiva · Pulsa <b>Solicitar Rol</b> abajo.</i>',
        'vip': True,
    },
    'velvet_gold': {
        'label': '⚜️ Velvet Gold (VIP ⭐)',
        'badge': '⚜️',
        'header': '⚜️ <b>✧ VELVET GOLD · ROL DISPONIBLE ✧</b>',
        'icon': '💎',
        'sep': '⚜ ──────── ⚜',
        'cta': '💎 <i>Sesión especial disponible · Toca <b>Solicitar Rol</b> abajo.</i>',
        'vip': True,
    },
}
RP_AD_STYLE_ORDER = ['classic', 'glam', 'romantic', 'hot', 'mystery', 'starlight', 'celestia_crown', 'velvet_gold']

DEFAULT_RP_AD_CONFIG = {
    'style': 'classic',
    'title': '',
    'phrase': '',
    'genres': '',
    'schedule': '',
    'media_type': 'none',
    'media_ref': '',
}


def _rp_ad_key(tg_id):
    return f"celestia_rp_ad_{int(tg_id)}"


def _norm_rp_stage_key(stage_name=''):
    clean = (stage_name or '').strip().lower()
    return clean if clean else '__default__'


def get_rp_ad_all(tg_id):
    raw = _get_json(_rp_ad_key(tg_id), {})
    return raw if isinstance(raw, dict) else {}


def get_rp_ad_config(tg_id, stage_name=''):
    """Obtiene la configuración personalizada de /disponible para una Idol específica (o default del usuario)."""
    try:
        all_cfg = get_rp_ad_all(tg_id)
    except Exception:
        all_cfg = {}
    base = dict(DEFAULT_RP_AD_CONFIG)
    user_def = all_cfg.get('__default__')
    if isinstance(user_def, dict):
        base.update(user_def)
    sk = _norm_rp_stage_key(stage_name)
    if sk != '__default__' and isinstance(all_cfg.get(sk), dict):
        base.update(all_cfg[sk])
    if base.get('style') not in RP_AD_STYLES:
        base['style'] = 'classic'
    if base.get('media_type') not in ('none', 'photo', 'animation'):
        base['media_type'] = 'none'
    if not (base.get('media_ref') or '').strip():
        base['media_type'] = 'none'
        base['media_ref'] = ''
    return base


def get_rp_ad_style_choices_for_user(tg_id, is_staff=False):
    unlocked = set()
    try:
        from core import stars_store
        unlocked = stars_store.get_unlocked_rp_styles(tg_id)
    except Exception:
        unlocked = set()
    out = []
    for k in RP_AD_STYLE_ORDER:
        meta = RP_AD_STYLES[k]
        if meta.get('vip') and (not is_staff) and (k not in unlocked):
            continue
        out.append((k, meta['label']))
    return out


def save_rp_ad_config(tg_id, updates, stage_name='', is_staff=False):
    all_cfg = get_rp_ad_all(tg_id)
    sk = _norm_rp_stage_key(stage_name)
    current = get_rp_ad_config(tg_id, stage_name=stage_name)
    if isinstance(updates, dict):
        if 'style' in updates:
            st_v = str(updates['style'] or 'classic').strip().lower()
            meta_st = RP_AD_STYLES.get(st_v)
            if meta_st:
                if meta_st.get('vip') and not is_staff:
                    try:
                        from core import stars_store
                        allowed = st_v in stars_store.get_unlocked_rp_styles(tg_id)
                    except Exception:
                        allowed = False
                    current['style'] = st_v if allowed else current.get('style', 'classic')
                else:
                    current['style'] = st_v
            else:
                current['style'] = 'classic'
        if 'title' in updates:
            current['title'] = str(updates['title'] or '').strip()[:60]
        if 'phrase' in updates:
            current['phrase'] = str(updates['phrase'] or '').strip()[:220]
        if 'genres' in updates:
            current['genres'] = str(updates['genres'] or '').strip()[:100]
        if 'schedule' in updates:
            current['schedule'] = str(updates['schedule'] or '').strip()[:80]
        if 'media_type' in updates:
            mt = str(updates['media_type'] or 'none').strip().lower()
            current['media_type'] = mt if mt in ('none', 'photo', 'animation') else 'none'
        if 'media_ref' in updates:
            current['media_ref'] = str(updates['media_ref'] or '').strip()[:500]
        if not current.get('media_ref'):
            current['media_type'] = 'none'
    current['updated_at'] = _now_iso()
    all_cfg[sk] = current
    _set_json(_rp_ad_key(tg_id), all_cfg)
    return current


def reset_rp_ad_config(tg_id, stage_name=''):
    all_cfg = get_rp_ad_all(tg_id)
    sk = _norm_rp_stage_key(stage_name)
    all_cfg.pop(sk, None)
    if sk == '__default__':
        all_cfg.pop('__default__', None)
    _set_json(_rp_ad_key(tg_id), all_cfg)
    return dict(DEFAULT_RP_AD_CONFIG)


def get_rp_ad_wizard(tg_id):
    data = _get_json(f"celestia_rp_ad_wiz_{int(tg_id)}", None)
    if not isinstance(data, dict):
        return None
    exp = _parse_iso(data.get('expires_at'))
    if exp and timezone.now() > exp:
        clear_rp_ad_wizard(tg_id)
        return None
    return data


def set_rp_ad_wizard(tg_id, field_name, stage_name=''):
    payload = {
        'field': str(field_name),
        'stage_name': str(stage_name or '').strip()[:60],
        'expires_at': (timezone.now() + timedelta(minutes=15)).isoformat(),
    }
    _set_json(f"celestia_rp_ad_wiz_{int(tg_id)}", payload)
    return payload


def clear_rp_ad_wizard(tg_id):
    try:
        KingdomSetting.objects.filter(key=f"celestia_rp_ad_wiz_{int(tg_id)}").delete()
    except Exception:
        _set_json(f"celestia_rp_ad_wiz_{int(tg_id)}", {})


def send_rp_availability_card(chat_id, session, message_thread_id=None, idol_stats_override=None):
    """Envía la tarjeta /disponible como foto, GIF o texto según personalización. Devuelve (res_dict, has_media)."""
    from core.telegram_notify import (
        send_telegram_msg_result,
        send_telegram_photo,
        send_telegram_animation_result,
    )
    txt, kb = render_rp_card_payload(session, idol_stats_override=idol_stats_override)
    m_type = (session.get('ad_media_type') or 'none').strip().lower()
    m_ref = (session.get('ad_media_ref') or '').strip()

    res = None
    used_media = False
    if m_type == 'photo' and m_ref:
        res = send_telegram_photo(
            chat_id=chat_id,
            photo_url=m_ref,
            caption=txt,
            message_thread_id=message_thread_id,
            inline_keyboard=kb,
        )
        if isinstance(res, dict) and res.get('ok'):
            used_media = True
    elif m_type == 'animation' and m_ref:
        res = send_telegram_animation_result(
            chat_id=chat_id,
            animation=m_ref,
            caption=txt,
            message_thread_id=message_thread_id,
            inline_keyboard=kb,
        )
        if isinstance(res, dict) and res.get('ok'):
            used_media = True

    if not used_media:
        res = send_telegram_msg_result(
            chat_id=chat_id,
            text=txt,
            message_thread_id=message_thread_id,
            inline_keyboard=kb,
        )
    return res, used_media


def update_rp_card_message(session, text=None, inline_keyboard=None, idol_stats_override=None):
    """Edita una tarjeta de rol en Telegram respetando si es texto o foto/GIF (caption)."""
    from core.telegram_notify import edit_message_text, edit_message_caption
    if not isinstance(session, dict):
        return {'ok': False}
    cid = session.get('chat_id')
    mid = session.get('message_id')
    if not cid or not mid:
        return {'ok': False}
    if text is None:
        text, inline_keyboard = render_rp_card_payload(session, idol_stats_override=idol_stats_override)
    if session.get('has_media'):
        res = edit_message_caption(cid, mid, text, inline_keyboard=inline_keyboard)
        if isinstance(res, dict) and res.get('ok'):
            return res
        err_s = str((res or {}).get('error', '')).lower()
        if 'not modified' in err_s:
            return res
        # Respaldo a edit_message_text si no era media
        return edit_message_text(cid, mid, text, inline_keyboard=inline_keyboard)
    return edit_message_text(cid, mid, text, inline_keyboard=inline_keyboard)


def build_rp_ad_menu_payload(tg_id, idols_list=None, selected_stage=''):
    """Construye el menú interactivo en DM para personalizar el anuncio /disponible de una Idol."""
    import html as _html
    idols = list(idols_list or [])
    chosen_stage = (selected_stage or '').strip()
    if idols and not chosen_stage:
        chosen_stage = (getattr(idols[0], 'stage_name', '') or '').strip()
    elif idols and chosen_stage:
        valid_names = {((getattr(i, 'stage_name', '') or '').strip()).lower(): (getattr(i, 'stage_name', '') or '').strip() for i in idols}
        chosen_stage = valid_names.get(chosen_stage.lower(), (getattr(idols[0], 'stage_name', '') or '').strip())

    cfg = get_rp_ad_config(tg_id, stage_name=chosen_stage)
    st_meta = RP_AD_STYLES.get(cfg['style'], RP_AD_STYLES['classic'])
    sk_cb = chosen_stage[:28]

    media_lbl = 'Ninguno (solo texto)'
    if cfg['media_type'] == 'photo':
        media_lbl = '🖼️ Foto guardada'
    elif cfg['media_type'] == 'animation':
        media_lbl = '🎞️ GIF guardado'

    target_lbl = f"<b>{_html.escape(chosen_stage)}</b>" if chosen_stage else "<b>tu perfil Idol</b>"
    txt = (
        f"✨ <b>Personalizar anuncio /disponible</b>\n"
        f"🎀 <b>Editando:</b> {target_lbl}\n"
        f"────────────\n\n"
        f"🎨 <b>Estilo:</b> {st_meta['label']}\n"
        f"🏷️ <b>Título:</b> {_html.escape(cfg['title']) if cfg['title'] else '<i>Estándar del estilo</i>'}\n"
        f"💬 <b>Frase fija:</b> {_html.escape(cfg['phrase']) if cfg['phrase'] else '<i>Sin frase fija</i>'}\n"
        f"🎭 <b>Temáticas:</b> {_html.escape(cfg['genres']) if cfg['genres'] else '<i>Sin definir</i>'}\n"
        f"⏰ <b>Horario:</b> {_html.escape(cfg['schedule']) if cfg['schedule'] else '<i>Sin definir</i>'}\n"
        f"🖼️ <b>Banner:</b> {media_lbl}\n\n"
        f"💡 <i>Toca cualquier botón para editar. Todo se aplicará automáticamente al usar <code>/disponible</code>.</i>"
    )

    kb = []
    if len(idols) > 1:
        row_switch = []
        for idx, idl in enumerate(idols[:2]):
            sn = (getattr(idl, 'stage_name', '') or '').strip()
            mark = '✅ ' if sn.lower() == chosen_stage.lower() else '🎀 '
            row_switch.append({'text': f"{mark}{sn[:18]}", 'callback_data': f"rpad_sel:{idx}"})
        kb.append(row_switch)

    kb.append([
        {'text': f"🎨 Estilo: {st_meta['label']}", 'callback_data': f"rpad_style:{sk_cb}"},
    ])
    kb.append([
        {'text': '🏷️ Título', 'callback_data': f"rpad_edit:title:{sk_cb}"},
        {'text': '💬 Frase fija', 'callback_data': f"rpad_edit:phrase:{sk_cb}"},
    ])
    kb.append([
        {'text': '🎭 Temáticas', 'callback_data': f"rpad_edit:genres:{sk_cb}"},
        {'text': '⏰ Horario', 'callback_data': f"rpad_edit:schedule:{sk_cb}"},
    ])
    media_row = [{'text': '🖼️ Poner Foto / GIF', 'callback_data': f"rpad_edit:media:{sk_cb}"}]
    if cfg['media_type'] != 'none':
        media_row.append({'text': '🗑️ Quitar Media', 'callback_data': f"rpad_clear_media:{sk_cb}"})
    kb.append(media_row)
    kb.append([
        {'text': '🧪 Ver Vista Previa', 'callback_data': f"rpad_preview:{sk_cb}"},
        {'text': '♻️ Restablecer', 'callback_data': f"rpad_reset:{sk_cb}"},
    ])
    return txt, kb, chosen_stage


# ==============================================================================
# 25. CASINO CELESTIA (OCIO — FICHAS GRATIS, 5 JUEGOS, ECONOMÍA BALANCEADA ~97% RTP)
# ==============================================================================
CASINO_WALLETS_KEY = 'celestia_casino_wallets_v1'
CASINO_CFG_KEY = 'celestia_casino_cfg_v1'
CASINO_BJ_PREFIX = 'celestia_casino_bj_'
CASINO_MINES_PREFIX = 'celestia_casino_mines_'

DEFAULT_CASINO_CFG = {
    'announce_jackpots': True,
    'topic_id': '',
    'jackpot_min_win': 2000,
    'starting_chips': 1000,
}

# Pesos calibrados junto a multiplicadores para ~96.6% RTP exacto (ocio justo y emocionante)
CASINO_SLOT_REELS = [
    ('🍒', 23),
    ('🍋', 21),
    ('💜', 19),
    ('🎤', 15),
    ('💎', 11),
    ('👑', 7),
    ('7️⃣', 4),
]

CASINO_ROULETTE_REDS = {
    1, 3, 5, 7, 9, 12, 14, 16, 18,
    19, 21, 23, 25, 27, 30, 32, 34, 36,
}

CASINO_DAILY_REWARDS = [300, 400, 500, 600, 700, 850, 1000]
CASINO_MINES_ALLOWED = (3, 5, 7, 10, 15)


def get_casino_config():
    return _get_json(CASINO_CFG_KEY, DEFAULT_CASINO_CFG)


def save_casino_config(updates):
    cfg = get_casino_config()
    if isinstance(updates, dict):
        if 'announce_jackpots' in updates:
            cfg['announce_jackpots'] = bool(updates['announce_jackpots'])
        if 'topic_id' in updates:
            raw_t = str(updates['topic_id'] or '').strip()
            cfg['topic_id'] = raw_t if raw_t.isdigit() else ''
        if 'jackpot_min_win' in updates:
            try:
                cfg['jackpot_min_win'] = max(250, min(50000, int(updates['jackpot_min_win'] or 2000)))
            except (ValueError, TypeError):
                pass
    _set_json(CASINO_CFG_KEY, cfg)
    return cfg


def _casino_atomic(fn):
    from functools import wraps
    @wraps(fn)
    def _wrapped(*args, **kwargs):
        with _locked_setting_tx(CASINO_WALLETS_KEY):
            return fn(*args, **kwargs)
    return _wrapped


def _load_casino_wallets():
    raw = _get_json(CASINO_WALLETS_KEY, {})
    return raw if isinstance(raw, dict) else {}


def _save_casino_wallets(wallets):
    _set_json(CASINO_WALLETS_KEY, wallets)


@_casino_atomic
def credit_casino_chips(tg_id, amount, display_name='', reason='Canje de Estrellas'):
    """Acredita fichas atómicamente en la billetera del Casino Celestia."""
    uid = int(tg_id)
    add_chips = max(1, int(amount or 0))
    key = str(uid)
    wallets = _load_casino_wallets()
    w = wallets.get(key)
    if not isinstance(w, dict):
        w = _default_casino_wallet(uid, display_name=display_name)
    w['chips'] = int(w.get('chips', 0)) + add_chips
    hist = list(w.get('history') or [])
    hist.insert(0, {
        'game': '⭐ Estrellas',
        'bet': 0,
        'payout': add_chips,
        'net': add_chips,
        'text': f"+{add_chips:,} fichas ({str(reason or '')[:45]})",
        'at': timezone.localtime(timezone.now()).strftime('%d/%m %H:%M'),
    })
    w['history'] = hist[:15]
    w['updated_at'] = _now_iso()
    wallets[key] = w
    _save_casino_wallets(wallets)
    return int(w['chips'])


def _default_casino_wallet(tg_id, display_name=''):
    cfg = get_casino_config()
    start_chips = int(cfg.get('starting_chips') or 1000)
    return {
        'tg_id': int(tg_id),
        'name': (display_name or f"Usuario_{str(tg_id)[-4:]}")[:60],
        'chips': start_chips,
        'games_played': 0,
        'wins_count': 0,
        'biggest_win': 0,
        'total_won': 0,
        'daily_streak': 0,
        'last_daily_at': '',
        'last_rescue_at': '',
        'history': [],
        'updated_at': _now_iso(),
    }


def get_casino_wallet(tg_id, display_name=''):
    uid = int(tg_id)
    key = str(uid)
    wallets = _load_casino_wallets()
    w = wallets.get(key)
    changed = False
    if not isinstance(w, dict):
        w = _default_casino_wallet(uid, display_name=display_name)
        wallets[key] = w
        changed = True
    else:
        base = _default_casino_wallet(uid, display_name=display_name)
        base.update(w)
        w = base
        if display_name and display_name != w.get('name'):
            w['name'] = display_name[:60]
            wallets[key] = w
            changed = True
    if changed:
        _save_casino_wallets(wallets)
    return _enrich_casino_wallet(w)


def _enrich_casino_wallet(w):
    now = timezone.now()
    can_daily = True
    daily_wait_sec = 0
    last_d = _parse_iso(w.get('last_daily_at'))
    if last_d:
        diff = (now - last_d).total_seconds()
        if diff < 86400:
            can_daily = False
            daily_wait_sec = int(86400 - diff)

    can_rescue = False
    rescue_wait_sec = 0
    chips = int(w.get('chips') or 0)
    uid_chk = w.get('tg_id')
    has_active_round = False
    if uid_chk:
        bj_act = _get_json(f"{CASINO_BJ_PREFIX}{int(uid_chk)}", None)
        mn_act = _get_json(f"{CASINO_MINES_PREFIX}{int(uid_chk)}", None)
        if (isinstance(bj_act, dict) and bj_act.get('status') == 'playing') or (
            isinstance(mn_act, dict) and mn_act.get('status') == 'playing'
        ):
            has_active_round = True
    if chips < 100 and not has_active_round:
        last_r = _parse_iso(w.get('last_rescue_at'))
        if last_r:
            rdiff = (now - last_r).total_seconds()
            if rdiff < 10800:
                rescue_wait_sec = int(10800 - rdiff)
            else:
                can_rescue = True
        else:
            can_rescue = True

    next_streak_idx = min(int(w.get('daily_streak') or 0), len(CASINO_DAILY_REWARDS) - 1)
    if last_d and (now - last_d).total_seconds() > 172800:
        next_streak_idx = 0

    out = dict(w)
    out['chips'] = chips
    out['can_daily'] = can_daily
    out['daily_wait_sec'] = daily_wait_sec
    out['next_daily_amount'] = CASINO_DAILY_REWARDS[next_streak_idx]
    out['can_rescue'] = can_rescue
    out['rescue_wait_sec'] = rescue_wait_sec
    return out


@_casino_atomic
def claim_casino_daily(tg_id, display_name=''):
    uid = int(tg_id)
    key = str(uid)
    wallets = _load_casino_wallets()
    w = wallets.get(key)
    if not isinstance(w, dict):
        w = _default_casino_wallet(uid, display_name=display_name)
    now = timezone.now()
    last_d = _parse_iso(w.get('last_daily_at'))
    if last_d:
        diff = (now - last_d).total_seconds()
        if diff < 86400:
            hrs = int((86400 - diff) // 3600)
            mins = int(((86400 - diff) % 3600) // 60)
            return None, f"Ya cobraste tu bono diario. Vuelve en {hrs}h {mins:02d}m."
        streak = (int(w.get('daily_streak') or 0) + 1) if diff <= 172800 else 1
    else:
        streak = 1

    reward = CASINO_DAILY_REWARDS[min(streak - 1, len(CASINO_DAILY_REWARDS) - 1)]
    w['chips'] = int(w.get('chips') or 0) + reward
    w['daily_streak'] = streak
    w['last_daily_at'] = _now_iso()
    if display_name:
        w['name'] = display_name[:60]
    w['updated_at'] = _now_iso()
    wallets[key] = w
    _save_casino_wallets(wallets)
    return {'wallet': _enrich_casino_wallet(w), 'reward': reward, 'streak': streak}, ''


@_casino_atomic
def claim_casino_rescue(tg_id, display_name=''):
    uid = int(tg_id)
    key = str(uid)
    wallets = _load_casino_wallets()
    w = wallets.get(key)
    if not isinstance(w, dict):
        w = _default_casino_wallet(uid, display_name=display_name)
    bj_act = _get_json(f"{CASINO_BJ_PREFIX}{uid}", None)
    mn_act = _get_json(f"{CASINO_MINES_PREFIX}{uid}", None)
    if (isinstance(bj_act, dict) and bj_act.get('status') == 'playing') or (
        isinstance(mn_act, dict) and mn_act.get('status') == 'playing'
    ):
        return None, "Termina tu partida activa (Blackjack o Buscaminas) antes de pedir recarga gratis."
    chips = int(w.get('chips') or 0)
    if chips >= 100:
        return None, "Solo necesitas recarga gratis cuando tengas menos de 100 fichas."
    now = timezone.now()
    last_r = _parse_iso(w.get('last_rescue_at'))
    if last_r:
        diff = (now - last_r).total_seconds()
        if diff < 10800:
            hrs = int((10800 - diff) // 3600)
            mins = int(((10800 - diff) % 3600) // 60)
            return None, f"Recarga gratis disponible de nuevo en {hrs}h {mins:02d}m."

    grant = 200
    w['chips'] = chips + grant
    w['last_rescue_at'] = _now_iso()
    if display_name:
        w['name'] = display_name[:60]
    w['updated_at'] = _now_iso()
    wallets[key] = w
    _save_casino_wallets(wallets)
    return {'wallet': _enrich_casino_wallet(w), 'reward': grant}, ''


def _record_casino_outcome(w, game_name, bet, payout, summary_text):
    net = int(payout) - int(bet)
    w['games_played'] = int(w.get('games_played') or 0) + 1
    if payout > bet:
        w['wins_count'] = int(w.get('wins_count') or 0) + 1
    if payout > 0:
        w['total_won'] = int(w.get('total_won') or 0) + int(payout)
    if net > int(w.get('biggest_win') or 0):
        w['biggest_win'] = net
    hist = list(w.get('history') or [])
    hist.insert(0, {
        'game': game_name,
        'bet': int(bet),
        'payout': int(payout),
        'net': net,
        'summary': summary_text[:90],
        'at': _now_iso(),
    })
    w['history'] = hist[:12]
    w['updated_at'] = _now_iso()


def _maybe_announce_casino_jackpot(tg_id, player_name, game_label, detail_str, net_win, payout, force_jackpot=False):
    """Anuncia en el grupo solo premios grandes (con cooldown anti-spam de 2 min por jugador)."""
    import html as _html
    from django.conf import settings as _s
    from django.core.cache import cache as _jcache
    from core.telegram_notify import send_telegram_msg

    cfg = get_casino_config()
    if not cfg.get('announce_jackpots', True):
        return False
    min_w = int(cfg.get('jackpot_min_win') or 2000)
    if not force_jackpot and int(net_win) < min_w:
        return False
    if int(payout) < 500:
        return False

    gid = getattr(_s, 'TELEGRAM_GROUP_ID', None)
    if not gid:
        return False
    cd_key = f"celestia_casino_jp_cd_{int(tg_id)}"
    if _jcache.get(cd_key):
        return False
    _jcache.set(cd_key, True, timeout=120)

    tid_raw = str(cfg.get('topic_id') or '').strip()
    tid = int(tid_raw) if tid_raw.isdigit() and int(tid_raw) > 1 else None
    bot_uname = getattr(_s, 'TELEGRAM_BOT_USERNAME', 'CelestiaKpop_bot')

    txt = (
        f"🎰 <b>¡GRAN PREMIO EN CASINO CELESTIA!</b> ✨\n"
        f"────────────\n\n"
        f"🏆 <b>Jugador:</b> {_html.escape(player_name)}\n"
        f"🎲 <b>Juego:</b> {_html.escape(game_label)} · {_html.escape(detail_str)}\n\n"
        f"🪙 <b>Premio:</b> <b>+{int(payout):,} fichas</b> <i>(+{int(net_win):,} netas)</i>"
    )
    send_telegram_msg(
        chat_id=gid,
        text=txt,
        button_text="🎰 Probar suerte en el Casino",
        button_url=_welcome_bot_url(bot_uname, 'casino'),
        message_thread_id=tid,
    )
    return True


def _validate_casino_bet(w, raw_bet, min_bet=10, max_bet=5000):
    try:
        bet = int(raw_bet)
    except (ValueError, TypeError):
        return None, "Apuesta inválida."
    if bet < min_bet or bet > max_bet:
        return None, f"La apuesta debe estar entre {min_bet} y {max_bet:,} fichas."
    if int(w.get('chips') or 0) < bet:
        return None, "No tienes suficientes fichas para esa apuesta."
    return bet, ''


@_casino_atomic
def play_casino_slots(tg_id, bet_raw, display_name=''):
    import random
    uid = int(tg_id)
    key = str(uid)
    wallets = _load_casino_wallets()
    w = wallets.get(key)
    if not isinstance(w, dict):
        w = _default_casino_wallet(uid, display_name=display_name)
    if display_name:
        w['name'] = display_name[:60]

    bet, err = _validate_casino_bet(w, bet_raw, min_bet=10, max_bet=2000)
    if err:
        return None, err

    symbols = [s for s, _ in CASINO_SLOT_REELS]
    weights = [wt for _, wt in CASINO_SLOT_REELS]
    reels = random.choices(symbols, weights=weights, k=3)
    a, b, c = reels

    mult = 0.0
    label = "Sin premio esta vez"
    is_jackpot = False

    if a == b == c:
        triple_map = {
            '7️⃣': (60.0, "MEGA JACKPOT TRIPLE 7", True),
            '👑': (35.0, "JACKPOT REAL TRIPLE CORONA", True),
            '💎': (22.0, "TRIPLE DIAMANTE", False),
            '🎤': (15.0, "TRIPLE MICRÓFONO IDOL", False),
            '💜': (10.0, "TRIPLE CORAZÓN CELESTIA", False),
            '🍋': (8.0, "TRIPLE LIMÓN", False),
            '🍒': (7.0, "TRIPLE CEREZA", False),
        }
        mult, label, is_jackpot = triple_map.get(a, (7.0, "TRIPLE COMBINACIÓN", False))
    elif a == b or b == c:
        pair_sym = b
        if pair_sym in ('7️⃣', '👑', '💎'):
            mult = 3.2
            label = f"Par seguido dorado ({pair_sym} {pair_sym})"
        else:
            mult = 2.05
            label = f"Par seguido ({pair_sym} {pair_sym})"

    payout = int(round(bet * mult))
    w['chips'] = int(w.get('chips') or 0) - bet + payout
    net = payout - bet
    _record_casino_outcome(w, 'Slots', bet, payout, f"{' '.join(reels)} · {label}")
    wallets[key] = w
    _save_casino_wallets(wallets)

    if is_jackpot or net >= int(get_casino_config().get('jackpot_min_win') or 2000):
        _maybe_announce_casino_jackpot(uid, w['name'], 'Tragamonedas', f"{' '.join(reels)} ({label})", net, payout, force_jackpot=is_jackpot)

    return {
        'reels': reels,
        'bet': bet,
        'payout': payout,
        'net': net,
        'multiplier': mult,
        'label': label,
        'is_jackpot': is_jackpot,
        'wallet': _enrich_casino_wallet(w),
    }, ''


@_casino_atomic
def play_casino_roulette(tg_id, bet_raw, bet_type, bet_number=None, display_name=''):
    import random
    uid = int(tg_id)
    key = str(uid)
    wallets = _load_casino_wallets()
    w = wallets.get(key)
    if not isinstance(w, dict):
        w = _default_casino_wallet(uid, display_name=display_name)
    if display_name:
        w['name'] = display_name[:60]

    bet, err = _validate_casino_bet(w, bet_raw, min_bet=10, max_bet=2000)
    if err:
        return None, err

    bt = str(bet_type or '').strip().lower()
    if bt not in ('red', 'black', 'even', 'odd', 'low', 'high', 'zero', 'number'):
        return None, "Tipo de apuesta de ruleta inválido."

    chosen_num = None
    if bt == 'number':
        try:
            chosen_num = int(bet_number)
            if chosen_num < 0 or chosen_num > 36:
                raise ValueError()
        except (ValueError, TypeError):
            return None, "Elige un número del 0 al 36."

    result_num = random.randint(0, 36)
    color = 'green' if result_num == 0 else ('red' if result_num in CASINO_ROULETTE_REDS else 'black')

    won = False
    mult = 0.0
    if bt == 'red' and color == 'red':
        won, mult = True, 1.95
    elif bt == 'black' and color == 'black':
        won, mult = True, 1.95
    elif bt == 'even' and result_num > 0 and result_num % 2 == 0:
        won, mult = True, 1.95
    elif bt == 'odd' and result_num % 2 == 1:
        won, mult = True, 1.95
    elif bt == 'low' and 1 <= result_num <= 18:
        won, mult = True, 1.95
    elif bt == 'high' and 19 <= result_num <= 36:
        won, mult = True, 1.95
    elif bt == 'zero' and result_num == 0:
        won, mult = True, 35.0
    elif bt == 'number' and result_num == chosen_num:
        won, mult = True, 35.0

    payout = int(round(bet * mult)) if won else 0
    w['chips'] = int(w.get('chips') or 0) - bet + payout
    net = payout - bet
    color_es = {'red': 'Rojo', 'black': 'Negro', 'green': 'Verde'}[color]
    is_jp = won and mult >= 18
    lbl = f"¡Salió el {result_num} {color_es}! (×{mult})" if won else f"Salió el {result_num} {color_es}"
    _record_casino_outcome(w, 'Ruleta', bet, payout, lbl)
    wallets[key] = w
    _save_casino_wallets(wallets)

    if is_jp or net >= int(get_casino_config().get('jackpot_min_win') or 2000):
        _maybe_announce_casino_jackpot(uid, w['name'], 'Ruleta Europea', lbl, net, payout, force_jackpot=is_jp)

    return {
        'result_num': result_num,
        'color': color,
        'color_es': color_es,
        'won': won,
        'multiplier': mult,
        'bet': bet,
        'payout': payout,
        'net': net,
        'label': lbl,
        'is_jackpot': is_jp,
        'wallet': _enrich_casino_wallet(w),
    }, ''


@_casino_atomic
def play_casino_dice(tg_id, bet_raw, pick_type, pick_number=None, display_name=''):
    import random
    uid = int(tg_id)
    key = str(uid)
    wallets = _load_casino_wallets()
    w = wallets.get(key)
    if not isinstance(w, dict):
        w = _default_casino_wallet(uid, display_name=display_name)
    if display_name:
        w['name'] = display_name[:60]

    bet, err = _validate_casino_bet(w, bet_raw, min_bet=10, max_bet=2000)
    if err:
        return None, err

    pt = str(pick_type or '').strip().lower()
    if pt not in ('low', 'high', 'even', 'odd', 'exact'):
        return None, "Elige Bajo (1-3), Alto (4-6), Par, Impar o Número exacto."

    exact_n = None
    if pt == 'exact':
        try:
            exact_n = int(pick_number)
            if exact_n < 1 or exact_n > 6:
                raise ValueError()
        except (ValueError, TypeError):
            return None, "Elige una cara del dado del 1 al 6."

    roll = random.randint(1, 6)
    won = False
    mult = 0.0
    if pt == 'low' and roll <= 3:
        won, mult = True, 1.88
    elif pt == 'high' and roll >= 4:
        won, mult = True, 1.88
    elif pt == 'even' and roll % 2 == 0:
        won, mult = True, 1.88
    elif pt == 'odd' and roll % 2 == 1:
        won, mult = True, 1.88
    elif pt == 'exact' and roll == exact_n:
        won, mult = True, 5.6

    payout = int(round(bet * mult)) if won else 0
    w['chips'] = int(w.get('chips') or 0) - bet + payout
    net = payout - bet
    lbl = f"¡Dado en {roll}! Ganaste ×{mult:g}" if won else f"El dado cayó en {roll}"
    _record_casino_outcome(w, 'Dado', bet, payout, lbl)
    wallets[key] = w
    _save_casino_wallets(wallets)

    if net >= int(get_casino_config().get('jackpot_min_win') or 2000):
        _maybe_announce_casino_jackpot(uid, w['name'], 'Dado Doble o Nada', lbl, net, payout)

    return {
        'roll': roll,
        'won': won,
        'multiplier': mult,
        'bet': bet,
        'payout': payout,
        'net': net,
        'label': lbl,
        'wallet': _enrich_casino_wallet(w),
    }, ''


# --- Blackjack 21 (Baraja 52 cartas, estado en servidor) ---
def _bj_new_deck():
    import random
    suits = ['♠', '♥', '♦', '♣']
    ranks = ['A', '2', '3', '4', '5', '6', '7', '8', '9', '10', 'J', 'Q', 'K']
    deck = [{'r': r, 's': s} for _ in range(6) for s in suits for r in ranks]
    random.shuffle(deck)
    return deck


def _bj_is_soft_17(cards):
    total = 0
    aces = 0
    for c in cards:
        r = c['r']
        if r == 'A':
            total += 11
            aces += 1
        elif r in ('K', 'Q', 'J'):
            total += 10
        else:
            total += int(r)
    while total > 21 and aces > 0:
        total -= 10
        aces -= 1
    return total == 17 and aces > 0


def _bj_hand_value(cards):
    total = 0
    aces = 0
    for c in cards:
        r = c['r']
        if r == 'A':
            total += 11
            aces += 1
        elif r in ('K', 'Q', 'J'):
            total += 10
        else:
            total += int(r)
    while total > 21 and aces > 0:
        total -= 10
        aces -= 1
    return total


def _bj_public_state(state, wallet):
    playing = state.get('status') == 'playing'
    dealer_cards = state.get('dealer') or []
    visible_dealer = [dealer_cards[0], {'r': '?', 's': '?'}] if (playing and len(dealer_cards) >= 2) else dealer_cards
    dealer_val = _bj_hand_value([dealer_cards[0]]) if (playing and dealer_cards) else _bj_hand_value(dealer_cards)
    player_cards = state.get('player') or []
    player_val = _bj_hand_value(player_cards)
    can_double = playing and len(player_cards) == 2 and int(wallet.get('chips') or 0) >= int(state.get('bet') or 0)
    return {
        'status': state.get('status', 'idle'),
        'bet': int(state.get('bet') or 0),
        'payout': int(state.get('payout') or 0),
        'net': int(state.get('net') or 0),
        'message': state.get('message') or '',
        'player': player_cards,
        'player_value': player_val,
        'dealer': visible_dealer,
        'dealer_value': dealer_val,
        'can_double': can_double,
        'wallet': _enrich_casino_wallet(wallet),
    }


def get_casino_bj_state(tg_id, display_name=''):
    uid = int(tg_id)
    w = get_casino_wallet(uid, display_name=display_name)
    st = _get_json(f"{CASINO_BJ_PREFIX}{uid}", None)
    if not isinstance(st, dict) or st.get('status') != 'playing':
        return {'status': 'idle', 'wallet': w}
    return _bj_public_state(st, w)


def _bj_finish_hand(uid, state, wallets, w, payout, status_code, msg_text):
    bet = int(state['bet'])
    w['chips'] = int(w.get('chips') or 0) + int(payout)
    net = int(payout) - bet
    state['status'] = status_code
    state['payout'] = int(payout)
    state['net'] = net
    state['message'] = msg_text
    _record_casino_outcome(w, 'Blackjack', bet, payout, msg_text)
    wallets[str(uid)] = w
    _save_casino_wallets(wallets)
    _set_json(f"{CASINO_BJ_PREFIX}{uid}", {'status': 'idle'})
    if net >= int(get_casino_config().get('jackpot_min_win') or 2000):
        _maybe_announce_casino_jackpot(uid, w['name'], 'Blackjack 21', msg_text, net, payout)
    return _bj_public_state(state, w)


@_casino_atomic
def play_casino_bj_deal(tg_id, bet_raw, display_name=''):
    uid = int(tg_id)
    key = str(uid)
    wallets = _load_casino_wallets()
    w = wallets.get(key)
    if not isinstance(w, dict):
        w = _default_casino_wallet(uid, display_name=display_name)
    if display_name:
        w['name'] = display_name[:60]

    existing = _get_json(f"{CASINO_BJ_PREFIX}{uid}", None)
    if isinstance(existing, dict) and existing.get('status') == 'playing':
        return None, "Termina tu mano actual de Blackjack antes de repartir otra."

    bet, err = _validate_casino_bet(w, bet_raw, min_bet=10, max_bet=2000)
    if err:
        return None, err

    w['chips'] = int(w.get('chips') or 0) - bet
    deck = _bj_new_deck()
    player = [deck.pop(), deck.pop()]
    dealer = [deck.pop(), deck.pop()]

    state = {
        'status': 'playing',
        'bet': bet,
        'deck': deck,
        'player': player,
        'dealer': dealer,
        'payout': 0,
        'net': -bet,
        'message': 'Tu turno: pide carta, plántate o dobla.',
    }

    pv = _bj_hand_value(player)
    dv = _bj_hand_value(dealer)
    if pv == 21:
        if dv == 21:
            return _bj_finish_hand(uid, state, wallets, w, bet, 'push', "Empate de Blackjack (apuesta devuelta)."), ''
        payout = int(round(bet * 2.3))
        return _bj_finish_hand(uid, state, wallets, w, payout, 'blackjack', "¡BLACKJACK NATURAL 21! Pagó 2.3×"), ''

    wallets[key] = w
    _save_casino_wallets(wallets)
    _set_json(f"{CASINO_BJ_PREFIX}{uid}", state)
    return _bj_public_state(state, w), ''


@_casino_atomic
def play_casino_bj_action(tg_id, move, display_name=''):
    uid = int(tg_id)
    key = str(uid)
    mv = str(move or '').strip().lower()
    if mv not in ('hit', 'stand', 'double'):
        return None, "Acción de Blackjack inválida."

    state = _get_json(f"{CASINO_BJ_PREFIX}{uid}", None)
    if not isinstance(state, dict) or state.get('status') != 'playing':
        return None, "No tienes ninguna mano activa. Pulsa Repartir."

    wallets = _load_casino_wallets()
    w = wallets.get(key)
    if not isinstance(w, dict):
        w = _default_casino_wallet(uid, display_name=display_name)
    if display_name:
        w['name'] = display_name[:60]

    deck = state.get('deck') or _bj_new_deck()
    player = state.get('player') or []
    dealer = state.get('dealer') or []

    if mv == 'double':
        if len(player) != 2:
            return None, "Solo puedes doblar con tus 2 cartas iniciales."
        extra = int(state['bet'])
        if int(w.get('chips') or 0) < extra:
            return None, "No tienes fichas suficientes para doblar."
        w['chips'] = int(w.get('chips') or 0) - extra
        state['bet'] = extra * 2
        if not deck:
            deck = _bj_new_deck()
        player.append(deck.pop())
        pv = _bj_hand_value(player)
        if pv > 21:
            return _bj_finish_hand(uid, state, wallets, w, 0, 'lose', f"Te pasaste con {pv} al doblar."), ''
        mv = 'stand'

    if mv == 'hit':
        if not deck:
            deck = _bj_new_deck()
        player.append(deck.pop())
        pv = _bj_hand_value(player)
        if pv > 21:
            return _bj_finish_hand(uid, state, wallets, w, 0, 'lose', f"Te pasaste con {pv} puntos."), ''
        if pv == 21:
            mv = 'stand'
        else:
            state['deck'] = deck
            state['player'] = player
            state['message'] = f"Tienes {pv}. ¿Pides otra carta o te plantas?"
            _set_json(f"{CASINO_BJ_PREFIX}{uid}", state)
            return _bj_public_state(state, w), ''

    # Stand: turno de la banca (pide en <17 y en 17 suave)
    while (_bj_hand_value(dealer) < 17 or _bj_is_soft_17(dealer)) and deck:
        dealer.append(deck.pop())
    pv = _bj_hand_value(player)
    dv = _bj_hand_value(dealer)
    bet = int(state['bet'])

    if dv > 21:
        return _bj_finish_hand(uid, state, wallets, w, bet * 2, 'win', f"¡La banca se pasó con {dv}! Ganaste con {pv}."), ''
    if pv > dv:
        return _bj_finish_hand(uid, state, wallets, w, bet * 2, 'win', f"¡Ganaste {pv} contra {dv} de la banca!"), ''
    if pv == dv:
        return _bj_finish_hand(uid, state, wallets, w, bet, 'push', f"Empate en {pv}. Apuesta devuelta."), ''
    return _bj_finish_hand(uid, state, wallets, w, 0, 'lose', f"La banca gana {dv} contra tus {pv}."), ''



# --- Buscaminas VIP (Tablero 5×5, 25 casillas, 97% RTP exacto por paso) ---
def _mines_multiplier(mines_count, revealed_count):
    if revealed_count <= 0:
        return 1.0
    m = max(1, min(24, int(mines_count)))
    prob = 1.0
    for i in range(int(revealed_count)):
        denom = 25 - i
        numer = 25 - m - i
        if denom <= 0 or numer <= 0:
            return 100.0
        prob *= (numer / denom)
    if prob <= 0:
        return 100.0
    return min(100.0, max(1.01, round(0.94 / prob, 2)))


def _mines_public_state(state, wallet):
    status = state.get('status', 'idle')
    playing = status == 'playing'
    mines_count = int(state.get('mines_count') or 3)
    revealed = list(state.get('revealed') or [])
    bet = int(state.get('bet') or 0)
    cur_mult = _mines_multiplier(mines_count, len(revealed)) if len(revealed) > 0 else 1.0
    safe_total = 25 - mines_count
    safe_left = max(0, safe_total - len(revealed))
    next_mult = _mines_multiplier(mines_count, len(revealed) + 1) if (playing and safe_left > 0) else cur_mult
    cur_payout = int(round(bet * cur_mult)) if (playing and len(revealed) > 0) else int(state.get('payout') or 0)
    return {
        'status': status,
        'bet': bet,
        'mines_count': mines_count,
        'revealed': revealed,
        'mines': [] if playing else list(state.get('mines') or []),
        'exploded_cell': state.get('exploded_cell'),
        'current_multiplier': cur_mult,
        'next_multiplier': next_mult,
        'current_payout': cur_payout,
        'payout': int(state.get('payout') or 0),
        'net': int(state.get('net') or 0),
        'safe_remaining': safe_left,
        'can_cashout': playing and len(revealed) >= 1,
        'message': state.get('message') or '',
        'wallet': _enrich_casino_wallet(wallet),
    }


def get_casino_mines_state(tg_id, display_name=''):
    uid = int(tg_id)
    w = get_casino_wallet(uid, display_name=display_name)
    st = _get_json(f"{CASINO_MINES_PREFIX}{uid}", None)
    if not isinstance(st, dict) or st.get('status') != 'playing':
        return {
            'status': 'idle',
            'mines_count': 5,
            'revealed': [],
            'mines': [],
            'exploded_cell': None,
            'current_multiplier': 1.0,
            'next_multiplier': _mines_multiplier(5, 1),
            'current_payout': 0,
            'safe_remaining': 20,
            'can_cashout': False,
            'message': 'Elige cuántas minas esconder y abre las cajas para encontrar diamantes.',
            'wallet': w,
        }
    return _mines_public_state(st, w)


def _mines_finish_game(uid, state, wallets, w, payout, status_code, msg_text, force_jp=False):
    bet = int(state['bet'])
    w['chips'] = int(w.get('chips') or 0) + int(payout)
    net = int(payout) - bet
    state['status'] = status_code
    state['payout'] = int(payout)
    state['net'] = net
    state['message'] = msg_text
    _record_casino_outcome(w, 'Buscaminas', bet, payout, msg_text)
    wallets[str(uid)] = w
    _save_casino_wallets(wallets)
    _set_json(f"{CASINO_MINES_PREFIX}{uid}", {'status': 'idle'})
    if force_jp or net >= int(get_casino_config().get('jackpot_min_win') or 2000):
        _maybe_announce_casino_jackpot(uid, w['name'], 'Buscaminas VIP', msg_text, net, payout, force_jackpot=force_jp)
    return _mines_public_state(state, w)


@_casino_atomic
def play_casino_mines_start(tg_id, bet_raw, mines_raw=5, display_name=''):
    import random
    uid = int(tg_id)
    key = str(uid)
    wallets = _load_casino_wallets()
    w = wallets.get(key)
    if not isinstance(w, dict):
        w = _default_casino_wallet(uid, display_name=display_name)
    if display_name:
        w['name'] = display_name[:60]

    existing = _get_json(f"{CASINO_MINES_PREFIX}{uid}", None)
    if isinstance(existing, dict) and existing.get('status') == 'playing':
        return None, "Ya tienes una partida de Buscaminas activa. Termina o retira primero."

    try:
        mines_count = int(mines_raw)
    except (ValueError, TypeError):
        mines_count = 5
    if mines_count not in CASINO_MINES_ALLOWED:
        return None, f"Elige un número de minas válido ({', '.join(str(x) for x in CASINO_MINES_ALLOWED)})."

    bet, err = _validate_casino_bet(w, bet_raw, min_bet=10, max_bet=2000)
    if err:
        return None, err

    w['chips'] = int(w.get('chips') or 0) - bet
    mines_pos = sorted(random.sample(range(25), mines_count))
    state = {
        'status': 'playing',
        'bet': bet,
        'mines_count': mines_count,
        'mines': mines_pos,
        'revealed': [],
        'exploded_cell': None,
        'payout': 0,
        'net': -bet,
        'message': f"Partida iniciada ({mines_count} minas). ¡Toca una caja para buscar diamantes!",
    }
    wallets[key] = w
    _save_casino_wallets(wallets)
    _set_json(f"{CASINO_MINES_PREFIX}{uid}", state)
    return _mines_public_state(state, w), ''


@_casino_atomic
def play_casino_mines_reveal(tg_id, cell_raw, display_name=''):
    uid = int(tg_id)
    key = str(uid)
    try:
        cell = int(cell_raw)
        if cell < 0 or cell >= 25:
            raise ValueError()
    except (ValueError, TypeError):
        return None, "Casilla inválida."

    state = _get_json(f"{CASINO_MINES_PREFIX}{uid}", None)
    if not isinstance(state, dict) or state.get('status') != 'playing':
        return None, "Inicia primero una partida de Buscaminas."

    revealed = list(state.get('revealed') or [])
    if cell in revealed:
        return None, "Esa casilla ya está abierta."

    wallets = _load_casino_wallets()
    w = wallets.get(key)
    if not isinstance(w, dict):
        w = _default_casino_wallet(uid, display_name=display_name)
    if display_name:
        w['name'] = display_name[:60]

    mines_pos = list(state.get('mines') or [])
    mines_count = int(state.get('mines_count') or len(mines_pos) or 3)
    bet = int(state.get('bet') or 0)

    if cell in mines_pos:
        state['exploded_cell'] = cell
        msg = f"💥 ¡Bomba! Habías abierto {len(revealed)} diamantes ({mines_count} minas)."
        return _mines_finish_game(uid, state, wallets, w, 0, 'boom', msg), ''

    revealed.append(cell)
    state['revealed'] = revealed
    mult = _mines_multiplier(mines_count, len(revealed))
    safe_total = 25 - mines_count

    if len(revealed) >= safe_total or mult >= 100.0:
        payout = int(round(bet * mult))
        msg = f"💎 ¡TABLERO COMPLETADO! {len(revealed)} diamantes ({mines_count} minas) · ×{mult:g}"
        return _mines_finish_game(uid, state, wallets, w, payout, 'cashed', msg, force_jp=(mult >= 10.0)), ''

    next_m = _mines_multiplier(mines_count, len(revealed) + 1)
    cur_pay = int(round(bet * mult))
    state['message'] = f"💎 ¡Diamante #{len(revealed)}! Premio actual: {cur_pay:,} fichas (×{mult:g}) · Siguiente: ×{next_m:g}"
    _set_json(f"{CASINO_MINES_PREFIX}{uid}", state)
    return _mines_public_state(state, w), ''


@_casino_atomic
def play_casino_mines_cashout(tg_id, display_name=''):
    uid = int(tg_id)
    key = str(uid)
    state = _get_json(f"{CASINO_MINES_PREFIX}{uid}", None)
    if not isinstance(state, dict) or state.get('status') != 'playing':
        return None, "No tienes una partida activa de Buscaminas."

    revealed = list(state.get('revealed') or [])
    if len(revealed) < 1:
        return None, "Abre al menos 1 diamante antes de retirar tus fichas."

    wallets = _load_casino_wallets()
    w = wallets.get(key)
    if not isinstance(w, dict):
        w = _default_casino_wallet(uid, display_name=display_name)
    if display_name:
        w['name'] = display_name[:60]

    mines_count = int(state.get('mines_count') or 3)
    bet = int(state.get('bet') or 0)
    mult = _mines_multiplier(mines_count, len(revealed))
    payout = int(round(bet * mult))
    msg = f"💰 Retiro exitoso con {len(revealed)} diamantes ({mines_count} minas) · ×{mult:g}"
    return _mines_finish_game(uid, state, wallets, w, payout, 'cashed', msg, force_jp=(mult >= 10.0)), ''

def get_casino_leaderboard(limit=10):
    wallets = _load_casino_wallets()
    rows = []
    for k, w in wallets.items():
        if not isinstance(w, dict):
            continue
        rows.append({
            'tg_id': int(w.get('tg_id') or (int(k) if str(k).isdigit() else 0)),
            'name': w.get('name') or f"Usuario_{str(k)[-4:]}",
            'chips': int(w.get('chips') or 0),
            'games_played': int(w.get('games_played') or 0),
            'wins_count': int(w.get('wins_count') or 0),
            'biggest_win': int(w.get('biggest_win') or 0),
        })
    rows.sort(key=lambda r: (-r['chips'], -r['biggest_win'], -r['games_played']))
    return rows[:limit]



# ==============================================================================
# 10. SUB-UNIDADES / DÚOS, MEDALLAS, RESEÑAS FIJADAS Y CARTELERA DE TRAMAS
# ==============================================================================
SUBUNITS_KEY = 'celestia_idol_subunits_v1'
PINNED_REVIEWS_KEY = 'celestia_idol_pinned_reviews_v1'
IDOL_PLOTS_KEY = 'celestia_idol_plots_v1'


def _load_subunits_data():
    raw = _get_json(SUBUNITS_KEY, {'units': [], 'invites': [], 'seq': 1})
    if not isinstance(raw, dict):
        return {'units': [], 'invites': [], 'seq': 1}
    return {
        'units': list(raw.get('units') or []),
        'invites': list(raw.get('invites') or []),
        'seq': int(raw.get('seq') or 1),
    }


def _save_subunits_data(data):
    _set_json(SUBUNITS_KEY, data)


def get_all_idol_subunits_map():
    """Devuelve {tg_id: unit_dict} para todas las Idols con Sub-unidad activa."""
    data = _load_subunits_data()
    out = {}
    for u in data['units']:
        if not isinstance(u, dict):
            continue
        ua = int(u.get('idol_a_uid') or 0)
        ub = int(u.get('idol_b_uid') or 0)
        if ua:
            out[ua] = dict(u)
        if ub:
            out[ub] = dict(u)
    return out


def get_idol_subunit(tg_id):
    return get_all_idol_subunits_map().get(int(tg_id))


def list_pending_subunit_invites_for_user(tg_id):
    uid = int(tg_id)
    data = _load_subunits_data()
    now = timezone.now()
    res = []
    for inv in data['invites']:
        if not isinstance(inv, dict):
            continue
        exp = _parse_iso(inv.get('expires_at'))
        if exp and now > exp:
            continue
        if int(inv.get('to_uid') or 0) == uid or int(inv.get('from_uid') or 0) == uid:
            res.append(dict(inv))
    return res


def create_subunit_invite(from_uid, to_uid, unit_name='', from_stage='', to_stage=''):
    """Crea una invitación de Sub-unidad / Dúo entre dos Idols."""
    uid_a = int(from_uid)
    uid_b = int(to_uid)
    if uid_a == uid_b:
        return None, "No puedes formar una Sub-unidad contigo misma."
    from idols.models import IdolProfile
    has_a = IdolProfile.objects.filter(telegram_user_id=uid_a).exists()
    has_b = IdolProfile.objects.filter(telegram_user_id=uid_b).exists()
    if not has_a:
        return None, "Debes tener al menos una Idol registrada para crear un Dúo."
    if not has_b:
        return None, "La persona elegida no tiene una Idol registrada en Celestia."

    clean_name = ' '.join((unit_name or '').strip().split())[:50]
    with _locked_setting_tx(SUBUNITS_KEY):
        data = _load_subunits_data()
        for u in data['units']:
            if uid_a in (int(u.get('idol_a_uid') or 0), int(u.get('idol_b_uid') or 0)):
                return None, "Ya formas parte de una Sub-unidad activa. Disuélvela primero si quieres cambiar."
            if uid_b in (int(u.get('idol_a_uid') or 0), int(u.get('idol_b_uid') or 0)):
                return None, "Esa Idol ya forma parte de otra Sub-unidad activa."

        if not from_stage:
            i_a = IdolProfile.objects.filter(telegram_user_id=uid_a).first()
            from_stage = i_a.stage_name if i_a else f"Idol_{str(uid_a)[-4:]}"
        if not to_stage:
            i_b = IdolProfile.objects.filter(telegram_user_id=uid_b).first()
            to_stage = i_b.stage_name if i_b else f"Idol_{str(uid_b)[-4:]}"
        if not clean_name:
            clean_name = f"{from_stage} × {to_stage}"[:50]

        now = timezone.now()
        # Limpiar invitaciones previas del mismo par o expiradas
        kept_invs = []
        for inv in data['invites']:
            if not isinstance(inv, dict):
                continue
            exp = _parse_iso(inv.get('expires_at'))
            if exp and now > exp:
                continue
            if int(inv.get('from_uid') or 0) == uid_a and int(inv.get('to_uid') or 0) == uid_b:
                continue
            kept_invs.append(inv)

        inv_id = int(data.get('seq') or 1)
        data['seq'] = inv_id + 1
        inv_obj = {
            'id': inv_id,
            'from_uid': uid_a,
            'to_uid': uid_b,
            'from_stage': from_stage[:60],
            'to_stage': to_stage[:60],
            'unit_name': clean_name,
            'created_at': now.isoformat(),
            'expires_at': (now + timedelta(hours=72)).isoformat(),
        }
        kept_invs.append(inv_obj)
        data['invites'] = kept_invs[-40:]
        _save_subunits_data(data)
    return inv_obj, ''


def respond_subunit_invite(invite_id, actor_tg_id, accept=True):
    uid = int(actor_tg_id)
    with _locked_setting_tx(SUBUNITS_KEY):
        data = _load_subunits_data()
        target = None
        rest_invs = []
        for inv in data['invites']:
            if isinstance(inv, dict) and str(inv.get('id')) == str(invite_id):
                target = inv
            else:
                rest_invs.append(inv)
        if not target:
            return None, "Esta invitación de Dúo ya expiró o fue atendida."
        if int(target.get('to_uid') or 0) != uid:
            return None, "Solo la Idol invitada puede aceptar o rechazar este Dúo."
        data['invites'] = rest_invs
        if not accept:
            _save_subunits_data(data)
            return dict(target), 'rejected'

        ua = int(target['from_uid'])
        ub = int(target['to_uid'])
        for u in data['units']:
            if ua in (int(u.get('idol_a_uid') or 0), int(u.get('idol_b_uid') or 0)) or ub in (int(u.get('idol_a_uid') or 0), int(u.get('idol_b_uid') or 0)):
                _save_subunits_data(data)
                return None, "Una de las dos Idols ya está en otra Sub-unidad activa."

        unit_id = int(data.get('seq') or 1)
        data['seq'] = unit_id + 1
        unit_obj = {
            'id': unit_id,
            'name': target.get('unit_name') or f"{target.get('from_stage')} × {target.get('to_stage')}",
            'idol_a_uid': ua,
            'idol_b_uid': ub,
            'idol_a_stage': target.get('from_stage') or 'Idol A',
            'idol_b_stage': target.get('to_stage') or 'Idol B',
            'colabs_count': 0,
            'created_at': _now_iso(),
        }
        data['units'].append(unit_obj)
        # Limpiar cualquier otra invitación pendiente de ambas
        data['invites'] = [
            x for x in data['invites']
            if int(x.get('to_uid') or 0) not in (ua, ub) and int(x.get('from_uid') or 0) not in (ua, ub)
        ]
        _save_subunits_data(data)
    invalidate_directory_cache()
    return unit_obj, 'accepted'


def dissolve_idol_subunit(tg_id):
    uid = int(tg_id)
    with _locked_setting_tx(SUBUNITS_KEY):
        data = _load_subunits_data()
        removed = None
        kept = []
        for u in data['units']:
            if isinstance(u, dict) and uid in (int(u.get('idol_a_uid') or 0), int(u.get('idol_b_uid') or 0)):
                removed = u
            else:
                kept.append(u)
        if not removed:
            return None, "No perteneces a ninguna Sub-unidad activa."
        data['units'] = kept
        _save_subunits_data(data)
    invalidate_directory_cache()
    return removed, ''


def increment_subunit_colab_if_pair(uid_a, uid_b):
    ua, ub = int(uid_a), int(uid_b)
    with _locked_setting_tx(SUBUNITS_KEY):
        data = _load_subunits_data()
        changed = False
        for u in data['units']:
            if not isinstance(u, dict):
                continue
            pair = {int(u.get('idol_a_uid') or 0), int(u.get('idol_b_uid') or 0)}
            if pair == {ua, ub}:
                u['colabs_count'] = int(u.get('colabs_count', 0)) + 1
                changed = True
                break
        if changed:
            _save_subunits_data(data)


# --- MEDALLAS AUTOMÁTICAS + RESEÑAS FIJADAS ---
def compute_idol_medals(rp_stat=None, rank_info=None, colab_count=0, subunit=None, posts_total=0):
    """Calcula medallas automáticas verificadas para la tarjeta de una Idol."""
    medals = []
    rs = rp_stat if isinstance(rp_stat, dict) else {}
    sessions = int(rs.get('sessions', rs.get('idol_sessions', 0)) or 0)
    rcount = int(rs.get('ratings_count', 0) or 0)
    avg_r = rs.get('avg_rating')
    if sessions >= 10:
        medals.append({'id': 'vet_rp', 'icon': '🎬', 'label': '+10 Roles', 'tone': 'fuchsia'})
    elif sessions >= 3:
        medals.append({'id': 'act_rp', 'icon': '🎭', 'label': 'Rol Activo', 'tone': 'fuchsia'})
    if rcount >= 3 and avg_r is not None and float(avg_r) >= 9.0:
        medals.append({'id': 'top_rate', 'icon': '⭐', 'label': 'Nota 9+', 'tone': 'amber'})
    if rcount >= 5:
        medals.append({'id': 'rev_magnet', 'icon': '💬', 'label': '+5 Reseñas', 'tone': 'sky'})
    if int(colab_count or 0) >= 2:
        medals.append({'id': 'colab_queen', 'icon': '🤝', 'label': f'{int(colab_count)} Colabs', 'tone': 'emerald'})
    if subunit:
        medals.append({'id': 'duo_unit', 'icon': '👯‍♀️', 'label': 'En Dúo', 'tone': 'violet'})
    if int(posts_total or 0) >= 10:
        medals.append({'id': 'feed_star', 'icon': '📸', 'label': 'Feed Activo', 'tone': 'rose'})
    return medals[:4]


def get_all_pinned_reviews_map():
    raw = _get_json(PINNED_REVIEWS_KEY, {})
    return raw if isinstance(raw, dict) else {}


def toggle_pin_idol_review(tg_id, stage_name, session_id):
    """Fija o desfija una reseña real en la tarjeta de la Idol (máx 2 fijadas por personaje)."""
    uid = int(tg_id)
    sid = int(session_id)
    key = f"{uid}:{(stage_name or '').strip().lower()}"
    rp_st = get_rp_user_stats(uid)
    stage_k = (stage_name or '').strip().lower()
    pool = []
    if stage_k and stage_k in (rp_st.get('by_idol') or {}):
        pool = list((rp_st['by_idol'][stage_k] or {}).get('recent_reviews') or [])
    if not pool:
        pool = list(rp_st.get('recent_reviews') or [])
    match_rev = None
    for rv in pool:
        if isinstance(rv, dict) and int(rv.get('session_id') or 0) == sid:
            match_rev = dict(rv)
            break

    with _locked_setting_tx(PINNED_REVIEWS_KEY):
        store_map = get_all_pinned_reviews_map()
        cur = [x for x in (store_map.get(key) or []) if isinstance(x, dict)]
        exists_idx = next((idx for idx, x in enumerate(cur) if int(x.get('session_id') or 0) == sid), -1)
        if exists_idx >= 0:
            cur.pop(exists_idx)
            store_map[key] = cur
            _set_json(PINNED_REVIEWS_KEY, store_map)
            invalidate_directory_cache()
            return False, "Reseña quitada de tus destacadas."
        if not match_rev:
            return None, "Solo puedes fijar reseñas reales registradas en tu ficha."
        if len(cur) >= 2:
            cur = cur[:1]  # mantener máx 2 fijadas reemplazando la más antigua
        cur.insert(0, match_rev)
        store_map[key] = cur[:2]
        _set_json(PINNED_REVIEWS_KEY, store_map)
    invalidate_directory_cache()
    return True, "📌 Reseña fijada en lo más alto de tu ficha."


# --- CARTELERA DE TRAMAS ESPECÍFICAS ("BUSCO PERSONAJE / TRAMA") ---
def _load_plots_data():
    raw = _get_json(IDOL_PLOTS_KEY, {'items': [], 'seq': 1})
    if not isinstance(raw, dict):
        return {'items': [], 'seq': 1}
    return {'items': list(raw.get('items') or []), 'seq': int(raw.get('seq') or 1)}


def _save_plots_data(data):
    _set_json(IDOL_PLOTS_KEY, data)


def list_idol_plots(only_open=True):
    data = _load_plots_data()
    now = timezone.now()
    items = []
    for it in data['items']:
        if not isinstance(it, dict):
            continue
        if only_open and it.get('status') != 'open':
            continue
        cr = _parse_iso(it.get('created_at'))
        if it.get('status') == 'closed' and cr and (now - cr).days > 14:
            continue
        items.append(dict(it))
    items.sort(key=lambda x: int(x.get('id') or 0), reverse=True)
    return items


def get_idol_plot(plot_id):
    for it in _load_plots_data()['items']:
        if isinstance(it, dict) and str(it.get('id')) == str(plot_id):
            return dict(it)
    return None


def create_idol_plot(tg_id, idol_handle, stage_name, title, looking_for, description='', genres='', is_duo=False):
    uid = int(tg_id)
    ok_el, err_el = _rp_check_user_eligible(uid, require_not_hiatus=True)
    if not ok_el:
        return None, err_el
    from idols.models import IdolProfile
    if not IdolProfile.objects.filter(telegram_user_id=uid).exists():
        return None, "Solo las Idols registradas pueden publicar búsquedas de trama específica."
    clean_title = ' '.join((title or '').strip().split())[:80]
    clean_look = ' '.join((looking_for or '').strip().split())[:80]
    clean_desc = ' '.join((description or '').strip().split())[:280]
    clean_gen = ' '.join((genres or '').strip().split())[:80]
    if not clean_title and not clean_look and not clean_desc:
        return None, "Describe qué personaje o trama estás buscando."
    if not clean_title:
        clean_title = (clean_look or clean_desc)[:60]

    with _locked_setting_tx(IDOL_PLOTS_KEY):
        data = _load_plots_data()
        open_mine = [x for x in data['items'] if isinstance(x, dict) and int(x.get('idol_tg_id') or 0) == uid and x.get('status') == 'open']
        if len(open_mine) >= 3:
            return None, "Ya tienes 3 búsquedas abiertas en la cartelera. Cierra una antes de publicar otra."
        pid = int(data.get('seq') or 1)
        data['seq'] = pid + 1
        plot_obj = {
            'id': pid,
            'idol_tg_id': uid,
            'idol_handle': str(idol_handle or f"Idol_{str(uid)[-4:]}")[:80],
            'stage_name': str(stage_name or idol_handle or 'Idol')[:60],
            'title': clean_title,
            'looking_for': clean_look,
            'description': clean_desc,
            'genres': clean_gen,
            'is_duo': bool(is_duo),
            'status': 'open',
            'applicants': [],
            'created_at': _now_iso(),
        }
        data['items'].insert(0, plot_obj)
        data['items'] = data['items'][:60]
        _save_plots_data(data)
    return plot_obj, ''


def close_idol_plot(plot_id, actor_tg_id, is_staff=False):
    uid = int(actor_tg_id)
    with _locked_setting_tx(IDOL_PLOTS_KEY):
        data = _load_plots_data()
        target = None
        for it in data['items']:
            if isinstance(it, dict) and str(it.get('id')) == str(plot_id):
                target = it
                break
        if not target:
            return False, "Esta búsqueda ya no existe."
        if int(target.get('idol_tg_id') or 0) != uid and not is_staff:
            return False, "Solo la Idol dueña o el Staff puede cerrar este anuncio."
        target['status'] = 'closed'
        _save_plots_data(data)
    return True, "Anuncio de trama cerrado."


def apply_to_idol_plot(plot_id, applicant_tg_id, applicant_handle, note=''):
    uid = int(applicant_tg_id)
    ok_el, err_el = _rp_check_user_eligible(uid, require_not_hiatus=False)
    if not ok_el:
        return None, err_el
    clean_note = ' '.join((note or '').strip().split())[:160]
    with _locked_setting_tx(IDOL_PLOTS_KEY):
        data = _load_plots_data()
        target = None
        for it in data['items']:
            if isinstance(it, dict) and str(it.get('id')) == str(plot_id):
                target = it
                break
        if not target or target.get('status') != 'open':
            return None, "Esta búsqueda de trama ya cerró o no existe."
        if int(target.get('idol_tg_id') or 0) == uid:
            return None, "No puedes postularte a tu propio anuncio."
        apps = [a for a in (target.get('applicants') or []) if isinstance(a, dict)]
        if any(int(a.get('uid') or 0) == uid for a in apps):
            return None, "Ya enviaste tu postulación para esta trama."
        apps.insert(0, {
            'uid': uid,
            'handle': str(applicant_handle or f"Miembro_{str(uid)[-4:]}")[:60],
            'note': clean_note,
            'applied_at': _now_iso(),
        })
        target['applicants'] = apps[:15]
        _save_plots_data(data)
    return dict(target), ''


@_rp_atomic
def accept_idol_plot_applicant(plot_id, idol_tg_id, client_tg_id):
    """La Idol acepta a un postulante y abre automáticamente una cita de rol ('accepted')."""
    uid_i = int(idol_tg_id)
    uid_c = int(client_tg_id)
    plot = get_idol_plot(plot_id)
    if not plot:
        return None, None, "Este anuncio ya no existe."
    if int(plot.get('idol_tg_id') or 0) != uid_i:
        return None, None, "Solo la Idol dueña de este anuncio puede aceptar postulantes."
    app_row = next((a for a in (plot.get('applicants') or []) if int(a.get('uid') or 0) == uid_c), None)
    if not app_row:
        return None, None, "No se encontró esa postulación."

    sessions = _load_rp_sessions()
    busy_i = _rp_find_user_busy_session(sessions, uid_i, statuses=('requested', 'accepted', 'in_progress'))
    if busy_i:
        return None, None, f"Ya tienes un rol activo (#{busy_i['id']}). Finalízalo antes de aceptar."
    busy_c = _rp_find_user_busy_session(sessions, uid_c, statuses=('requested', 'accepted', 'in_progress'))
    if busy_c:
        return None, None, f"El miembro ya está en otro rol (#{busy_c['id']})."

    rp_cfg = get_rp_topic_config()
    seq = int(_get_json('celestia_rp_seq_v1', 0) or 0) + 1
    _set_json('celestia_rp_seq_v1', seq)
    sub = get_idol_subunit(uid_i) if plot.get('is_duo') else None
    duo_p_uid = 0
    duo_p_handle = ''
    duo_u_name = ''
    if sub:
        duo_p_uid = int(sub['idol_b_uid']) if int(sub['idol_a_uid']) == uid_i else int(sub['idol_a_uid'])
        duo_p_handle = sub['idol_b_stage'] if int(sub['idol_a_uid']) == uid_i else sub['idol_a_stage']
        duo_u_name = sub.get('name') or 'Dúo'

    note_txt = f"Trama #{plot['id']}: {plot['title']}"[:160]
    session = {
        'id': seq,
        'origin': 'plot',
        'status': 'accepted',
        'idol_tg_id': uid_i,
        'idol_handle': plot.get('idol_handle') or f"Idol_{str(uid_i)[-4:]}",
        'idol_name': plot.get('stage_name') or plot.get('idol_handle') or 'Idol',
        'idol_stage_name': plot.get('stage_name') or '',
        'idol_alt_choices': [],
        'duo_partner_uid': duo_p_uid,
        'duo_partner_handle': duo_p_handle,
        'duo_unit_name': duo_u_name,
        'note': note_txt,
        'client_tg_id': uid_c,
        'client_handle': app_row.get('handle') or f"Miembro_{str(uid_c)[-4:]}",
        'chat_id': rp_cfg.get('chat_id') or None,
        'topic_id': rp_cfg.get('topic_id') or None,
        'message_id': None,
        'created_at': _now_iso(),
        'requested_at': _now_iso(),
        'accepted_at': _now_iso(),
        'started_at': None,
        'ended_at': None,
        'reminded_at': None,
        'close_reason': '',
        'closed_by': '',
        'duration_seconds': 0,
        'rating': None,
        'rated_at': None,
        'review_text': '',
        'reviewed_at': None,
        'can_rate': False,
    }
    sessions[str(seq)] = session
    _save_rp_sessions(sessions)
    close_idol_plot(plot_id, uid_i, is_staff=False)
    return dict(session), plot, ''


# ==============================================================================
# PANEL DE AVISOS RÁPIDOS DE STAFF (FALTA NOMBRE / FOTO / PLANILLA)
# ==============================================================================
STAFF_NOTICE_PANELS_KEY = 'celestia_staff_notice_panels_v1'

STAFF_NOTICE_KIND_META = {
    'name': ('🪪 Falta nombre', 'nombre o personaje'),
    'photo': ('📷 Falta foto', 'foto de perfil o imagen de ficha'),
    'sheet': ('📝 Falta planilla', 'planilla / entrevista de ingreso'),
    'all': ('⚠️ Faltan los 3', 'nombre, foto y planilla'),
}


def save_staff_notice_panel_ctx(ctx):
    uid = int(ctx.get('target_uid') or 0)
    if not uid:
        return ''
    with _locked_setting_tx(STAFF_NOTICE_PANELS_KEY):
        raw = _get_json(STAFF_NOTICE_PANELS_KEY, {'seq': 1, 'items': {}})
        if not isinstance(raw, dict):
            raw = {'seq': 1, 'items': {}}
        seq = int(raw.get('seq') or 1)
        items = raw.get('items') if isinstance(raw.get('items'), dict) else {}
        pid = f"p{seq}"
        raw['seq'] = seq + 1
        entry = {
            'id': pid,
            'target_uid': uid,
            'target_label': str(ctx.get('target_label') or f"Miembro_{str(uid)[-4:]}")[:80],
            'group_chat_id': int(ctx.get('group_chat_id') or 0),
            'thread_id': int(ctx.get('thread_id') or 0),
            'reply_to_msg_id': int(ctx.get('reply_to_msg_id') or 0),
            'also_group': False,
            'staff_uid': int(ctx.get('staff_uid') or 0),
            'sent_log': [],
            'created_at': _now_iso(),
        }
        items[pid] = entry
        if len(items) > 45:
            keys_sorted = sorted(items.keys(), key=lambda k: int(k[1:]) if k.startswith('p') and k[1:].isdigit() else 0)
            for k_old in keys_sorted[:-45]:
                items.pop(k_old, None)
        raw['items'] = items
        _set_json(STAFF_NOTICE_PANELS_KEY, raw)
    return pid


def get_staff_notice_panel_ctx(panel_id):
    raw = _get_json(STAFF_NOTICE_PANELS_KEY, {'items': {}})
    items = raw.get('items') if isinstance(raw, dict) and isinstance(raw.get('items'), dict) else {}
    row = items.get(str(panel_id or ''))
    return dict(row) if isinstance(row, dict) else None


def update_staff_notice_panel_ctx(panel_id, updater_fn):
    pid = str(panel_id or '')
    with _locked_setting_tx(STAFF_NOTICE_PANELS_KEY):
        raw = _get_json(STAFF_NOTICE_PANELS_KEY, {'seq': 1, 'items': {}})
        items = raw.get('items') if isinstance(raw, dict) and isinstance(raw.get('items'), dict) else {}
        cur = items.get(pid)
        if not isinstance(cur, dict):
            return None
        updated = updater_fn(dict(cur))
        if updated is None:
            items.pop(pid, None)
        else:
            items[pid] = updated
        raw['items'] = items
        _set_json(STAFF_NOTICE_PANELS_KEY, raw)
    return updated


def build_staff_notice_payload(kind, target_uid, target_label='', app_url='', bot_username='', for_group=False):
    import html as _h
    from django.conf import settings
    norm_kind = {
        'nombre': 'name', 'name': 'name',
        'foto': 'photo', 'photo': 'photo',
        'planilla': 'sheet', 'entrevista': 'sheet', 'sheet': 'sheet',
        'all': 'all', 'todos': 'all',
    }.get((kind or '').strip().lower(), 'all')
    uid = int(target_uid or 0)
    lbl = (target_label or '').strip() or f"Miembro_{str(uid)[-4:]}"
    if lbl.startswith('@'):
        mention_html = _h.escape(lbl)
    else:
        mention_html = f'<a href="tg://user?id={uid}">{_h.escape(lbl)}</a>'

    clean_app = (app_url or getattr(settings, 'APP_URL', '') or '').strip().rstrip('/')
    bot_u = (bot_username or getattr(settings, 'TELEGRAM_BOT_USERNAME', '') or '').strip().lstrip('@')
    idols_url = f"{clean_app}/celestia/idols/?tg_id={uid}" if clean_app else ""
    sheet_url = (
        f"https://t.me/{bot_u}?start=entrevista"
        if (for_group and bot_u)
        else (f"{clean_app}/celestia/entrevista/?tg_id={uid}" if clean_app else "")
    )

    kb = []
    if norm_kind == 'name':
        txt = (
            f"📢 <b>Recordatorio del Staff — Celestia</b> ✨\n\n"
            f"Hola {mention_html}, aún <b>te falta colocar tu nombre / personaje</b> para completar tu perfil en el grupo.\n\n"
            f"Por favor actualiza tu nombre o registra tu personaje en el catálogo."
        )
        if idols_url:
            kb.append([{'text': '🪪 Ir al Catálogo de Idols', 'url': idols_url}])
    elif norm_kind == 'photo':
        txt = (
            f"📢 <b>Recordatorio del Staff — Celestia</b> ✨\n\n"
            f"Hola {mention_html}, aún <b>te falta colocar tu foto</b> (de perfil en Telegram y/o en tu ficha).\n\n"
            f"Por favor súbela lo antes posible para que tu perfil esté completo."
        )
        if idols_url:
            kb.append([{'text': '📷 Subir Foto en Catálogo', 'url': idols_url}])
    elif norm_kind == 'sheet':
        txt = (
            f"📢 <b>Recordatorio del Staff — Celestia</b> ✨\n\n"
            f"Hola {mention_html}, aún <b>te falta enviar tu planilla / entrevista</b> de ingreso en Celestia.\n\n"
            f"Por favor complétala ahora tocando el botón de abajo o escribiendo <code>/entrevista</code> al bot."
        )
        if sheet_url:
            kb.append([{'text': '📝 Llenar Planilla / Entrevista', 'url': sheet_url}])
    else:
        txt = (
            f"📢 <b>Recordatorio del Staff — Celestia</b> ✨\n\n"
            f"Hola {mention_html}, el Staff revisó tu perfil y te recuerda completar estos puntos pendientes:\n"
            f"• 🪪 <b>Nombre / personaje</b>\n"
            f"• 📷 <b>Foto de perfil / ficha</b>\n"
            f"• 📝 <b>Planilla / entrevista</b> (<code>/entrevista</code>)\n\n"
            f"Por favor complétalos cuanto antes desde los botones de abajo."
        )
        row = []
        if sheet_url:
            row.append({'text': '📝 Llenar Planilla', 'url': sheet_url})
        if idols_url:
            row.append({'text': '🎀 Ir al Catálogo', 'url': idols_url})
        if row:
            kb.append(row)

    label_human = STAFF_NOTICE_KIND_META[norm_kind][0]
    return norm_kind, label_human, txt, kb


def dispatch_staff_quick_notice(
    kind,
    target_uid,
    target_label='',
    staff_uid=0,
    staff_label='',
    group_chat_id=None,
    thread_id=None,
    reply_to_message_id=None,
    also_group=False,
    app_url='',
):
    from core.telegram_notify import send_telegram_msg_result
    from core.models import AdminAuditLog

    uid = int(target_uid or 0)
    if not uid:
        return False, False, False, 'Usuario inválido'

    resolved_lbl = (target_label or '').strip()
    if not resolved_lbl:
        ident = get_member_identity_history(uid)
        resolved_lbl = ident.get('current_username') or ident.get('current_name') or f"Miembro_{str(uid)[-4:]}"

    norm_kind, kind_lbl, dm_txt, dm_kb = build_staff_notice_payload(
        kind, uid, resolved_lbl, app_url=app_url, for_group=False
    )
    res_dm = send_telegram_msg_result(
        chat_id=uid,
        text=dm_txt,
        inline_keyboard=dm_kb or None,
    )
    dm_ok = bool(isinstance(res_dm, dict) and res_dm.get('ok'))

    # Los avisos individuales siempre se envían únicamente en privado (DM).
    grp_ok = False

    ok_any = dm_ok or grp_ok
    if staff_uid:
        try:
            AdminAuditLog.objects.create(
                admin_tg_id=int(staff_uid),
                action='STAFF_QUICK_NOTICE',
                target_tg_id=uid,
                details=f"Aviso rápido ({kind_lbl}) para {resolved_lbl} [Grupo={grp_ok}, DM={dm_ok}]",
            )
        except Exception:
            pass
    return ok_any, dm_ok, grp_ok, kind_lbl


# ==============================================================================
# MONITOR GENERAL E INDIVIDUAL DE ACTIVIDAD (MENSUAL / SILENCIOSOS DEL MES)
# ==============================================================================

def build_member_activity_dossier(tg_id):
    """Construye el desglose completo de actividad individual para el Staff (mensajes, posts, rol y estrellas)."""
    uid = int(tg_id or 0)
    now = timezone.now()
    act = get_member_activity(uid)
    pm = get_member_profile_summary(uid)
    rp = get_rp_user_stats(uid)
    prof = UserProfile.objects.filter(telegram_user_id=uid).first()
    role = UserRole.objects.filter(telegram_id=uid).first()

    last_seen_dt = _parse_iso(act.get('last_seen'))
    last_msg_dt = _parse_iso(act.get('last_msg_at'))
    if not last_msg_dt and int(act.get('msg_total', 0) or 0) > 0:
        last_msg_dt = last_seen_dt
    if not last_seen_dt and role and role.created_at:
        last_seen_dt = role.created_at

    days_no_msg = max(0, (now - last_msg_dt).days) if last_msg_dt else 999
    days_inactive = max(0, (now - last_seen_dt).days) if last_seen_dt else 999
    msg_total = int(act.get('msg_total', 0) or 0)
    msg_month = int(act.get('msg_month', 0) or 0)
    msg_week = int(act.get('msg_week', 0) or 0)

    if not last_msg_dt and msg_total == 0:
        last_msg_label = 'Nunca habló en el grupo'
        last_msg_date_str = 'Sin mensajes registrados'
    else:
        if days_no_msg == 0:
            last_msg_label = 'Hoy'
        elif days_no_msg == 1:
            last_msg_label = 'Ayer'
        else:
            last_msg_label = f'Hace {days_no_msg} días'
        last_msg_date_str = timezone.localtime(last_msg_dt).strftime('%d/%m/%Y %H:%M') if last_msg_dt else 'Sin mensajes'

    is_hiatus = bool(prof and prof.is_shield_active)
    hiatus_days = prof.days_of_shield_remaining if is_hiatus else 0
    hiatus_reason = (act.get('hiatus_reason') or '') if is_hiatus else ''

    recent_rp = []
    try:
        all_rp_sess = _load_rp_sessions()
        rel_sess = [
            s for s in all_rp_sess.values()
            if isinstance(s, dict) and (
                int(s.get('idol_tg_id') or 0) == uid
                or int(s.get('duo_partner_uid') or 0) == uid
                or int(s.get('client_tg_id') or 0) == uid
            )
        ]
        rel_sess.sort(key=lambda s: int(s.get('id') or 0), reverse=True)
        for s in rel_sess[:4]:
            is_main_idol = (int(s.get('idol_tg_id') or 0) == uid)
            is_duo_idol = (int(s.get('duo_partner_uid') or 0) == uid and not is_main_idol)
            dur_secs_s = int(s.get('duration_seconds') or 0)
            dur_mins_s = int(s.get('duration_minutes') or 0)
            if not dur_mins_s and dur_secs_s >= 30:
                dur_mins_s = max(1, int(round(dur_secs_s / 60.0)))
            if s.get('status') in ('completed', 'rated'):
                dur_lbl = format_rp_minutes(dur_mins_s) if dur_mins_s > 0 else format_rp_duration(dur_secs_s)
            elif s.get('status') == 'cancelled':
                dur_lbl = 'Cancelado'
            else:
                dur_lbl = 'En curso'
            if is_duo_idol:
                role_side = 'Idol (Dúo)'
                partner_lbl = f"{s.get('client_handle') or 'Cliente'} (con {s.get('idol_stage_name') or s.get('idol_handle') or 'Idol'})"
            elif is_main_idol:
                role_side = 'Idol'
                partner_lbl = s.get('client_handle') or 'Cliente'
            else:
                role_side = 'Cliente'
                partner_lbl = s.get('idol_stage_name') or s.get('idol_handle') or 'Idol'
            recent_rp.append({
                'id': s.get('id'),
                'status': s.get('status'),
                'role_side': role_side,
                'partner_label': partner_lbl,
                'duration_str': dur_lbl,
                'rating': s.get('rating'),
                'date_str': (s.get('ended_at') or s.get('created_at') or '')[:10],
            })
    except Exception:
        recent_rp = []

    stars_balance = 0
    stars_month = 0
    stars_rank_name = 'Sin rango'
    stars_rank_icon = '⭐'
    try:
        from core import stars_store
        cfg_s = stars_store.get_stars_config()
        w_all = stars_store._load_wallets()
        w_u = w_all.get(str(uid))
        if isinstance(w_u, dict):
            mk_s = stars_store._month_key()
            stars_balance = int(w_u.get('balance', 0) or 0)
            stars_month = int(w_u.get('month_stars', 0) or 0) if w_u.get('month_key') == mk_s else 0
            rk_info = stars_store.compute_rank_info(stars_month, cfg_s.get('ranks'))
            if isinstance(rk_info, dict):
                stars_rank_name = rk_info.get('current_name') or rk_info.get('name') or 'Trainee'
                stars_rank_icon = rk_info.get('current_icon') or rk_info.get('icon') or '⭐'
    except Exception:
        pass

    wk_cur = _current_week_key()
    mk_cur = _current_act_month_key()
    react_week = int(act.get('react_week', 0) or 0) if act.get('week_key') == wk_cur else 0
    react_month = int(act.get('react_month', 0) or 0) if act.get('month_key') == mk_cur else 0
    react_total = int(act.get('react_total', 0) or 0)
    client_month_sess = int(rp.get('client_month_sessions', 0) or 0)

    return {
        'tg_id': uid,
        'month_key': act.get('month_key') or mk_cur,
        'month_label': _format_month_label_es(act.get('month_key') or mk_cur),
        'msg_week': msg_week,
        'msg_month': msg_month,
        'msg_total': msg_total,
        'react_week': react_week,
        'react_month': react_month,
        'react_total': react_total,
        'silent_month': bool(msg_month == 0),
        'has_activity_month': bool(msg_month > 0 or react_month > 0 or client_month_sess > 0 or int(rp.get('idol_month_sessions', 0) or 0) > 0),
        'days_no_msg': days_no_msg,
        'days_inactive': days_inactive,
        'last_msg_label': last_msg_label,
        'last_msg_date_str': last_msg_date_str,
        'is_hiatus': is_hiatus,
        'hiatus_days': hiatus_days,
        'hiatus_reason': hiatus_reason,
        'posts_week': pm.get('posts_week') or {},
        'posts_month': pm.get('posts_month') or {},
        'posts_total': pm.get('posts_total') or {},
        'week_posts_all': int(pm.get('week_posts_all', 0) or 0),
        'month_posts_all': int(pm.get('month_posts_all', 0) or 0),
        'total_posts_all': int(pm.get('total_posts_all', 0) or 0),
        'idol_sessions': int(rp.get('idol_sessions', 0) or 0),
        'idol_month_sessions': int(rp.get('idol_month_sessions', 0) or 0),
        'idol_hours_str': rp.get('idol_hours_str') or '0m',
        'avg_rating_str': rp.get('avg_rating_str') or 'Sin notas',
        'client_sessions': int(rp.get('client_sessions', 0) or 0),
        'client_month_sessions': client_month_sess,
        'client_hours_str': rp.get('client_hours_str') or '0m',
        'idol_quota': evaluate_idol_retention_quota(
            posts_week=int(pm.get('week_posts_all', 0) or 0),
            rp_month_sessions=int(rp.get('idol_month_sessions', 0) or 0),
            is_hiatus=is_hiatus,
        ),
        'recent_rp': recent_rp,
        'stars_balance': stars_balance,
        'stars_month': stars_month,
        'stars_rank_name': stars_rank_name,
        'stars_rank_icon': stars_rank_icon,
    }


def build_staff_activity_report_payload(filter_mode='silent', page=1, app_url='', staff_uid=0):
    """Construye reporte paginado de actividad mensual y silenciosos (0 msgs en el mes) para DM del Staff."""
    import html as _h
    from collections import defaultdict as _dd
    idols_map = _dd(list)
    for idl in IdolProfile.objects.all().order_by('stage_name'):
        idols_map[idl.telegram_user_id].append({
            'id': idl.id,
            'stage_name': idl.stage_name,
            'group': idl.group or '',
        })
    all_members = [m for m in get_all_member_activities(idols_by_tg=idols_map) if not m.get('is_banned')]
    analytics = get_group_analytics()
    month_lbl = analytics.get('month_label') or _format_month_label_es()

    total_m = len(all_members)
    silent_all = [m for m in all_members if m.get('silent_month')]
    truly_silent_cnt = sum(1 for m in silent_all if m.get('truly_silent_month'))
    silent_idols = [m for m in silent_all if m.get('role_group') == 'idol']
    silent_clients = [m for m in silent_all if m.get('role_group') == 'cliente']
    hiatus_cnt = sum(1 for m in all_members if m.get('is_hiatus'))
    active_month_cnt = total_m - len(silent_all)

    fmode = (filter_mode or 'silent').strip().lower()
    if fmode not in ('silent', 'silent_idols', 'silent_clients', 'all'):
        fmode = 'silent'

    if fmode == 'silent':
        rows = list(silent_all)
        sub_title = f"🔇 0 MENSAJES EN {month_lbl.upper()} (TODOS)"
    elif fmode == 'silent_idols':
        rows = list(silent_idols)
        sub_title = f"🎤 IDOLS SIN MENSAJES EN {month_lbl.upper()}"
    elif fmode == 'silent_clients':
        rows = list(silent_clients)
        sub_title = f"👤 CLIENTES SIN MENSAJES EN {month_lbl.upper()}"
    else:
        rows = list(all_members)
        sub_title = f"📋 TODOS LOS MIEMBROS — {month_lbl.upper()}"

    if fmode == 'all':
        rows.sort(key=lambda m: (int(m.get('msg_month', 0)), -int(m.get('days_no_msg', 999)), (m.get('display_name') or '').lower()))
    else:
        rows.sort(key=lambda m: (1 if m.get('is_hiatus') else 0, 1 if m.get('is_newcomer') else 0, 1 if m.get('has_other_activity') else 0, 1 if m.get('role_group') == 'staff' else 0, -int(m.get('days_no_msg', 999)), (m.get('display_name') or '').lower()))

    per_page = 16
    total_rows = len(rows)
    total_pages = max(1, (total_rows + per_page - 1) // per_page)
    cur_page = max(1, min(total_pages, int(page or 1)))
    chunk = rows[(cur_page - 1) * per_page : cur_page * per_page]

    lines = [
        f"📊 <b>MONITOR DE ACTIVIDAD — {_h.escape(month_lbl.upper())}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"👥 <b>Miembros:</b> {total_m} · 🟢 <b>Con msgs mes:</b> {active_month_cnt} · 🔇 <b>0 msgs:</b> {len(silent_all)} (<i>{truly_silent_cnt} sin reac/rol</i>) · 🌙 <b>Hiatus:</b> {hiatus_cnt}",
        f"💬 <b>Chat del grupo:</b> {analytics.get('total_month', 0)} mes · {analytics.get('total_7d', 0)} sem · Hoy: {analytics.get('today_count', 0)} · 👍 Reac 7d: {analytics.get('reactions_7d', 0)}",
        "━━━━━━━━━━━━━━━━━━━━",
        f"<b>{_h.escape(sub_title)}</b> ({total_rows}) · Pág. {cur_page}/{total_pages}",
        "",
    ]
    if not chunk:
        lines.append("✨ <i>¡Excelente! No hay miembros en esta categoría.</i>")
    else:
        start_num = (cur_page - 1) * per_page + 1
        item_lines = []
        for idx, m in enumerate(chunk, start_num):
            uid_m = int(m['tg_id'])
            d_name = _h.escape(m.get('display_name') or f"Miembro_{uid_m}")
            handle_str = f" @{_h.escape(m['tg_handle'])}" if m.get('tg_handle') else " <i>sin @</i>"
            if m.get('role_group') == 'idol':
                r_tag = f"🎤 {_h.escape(m['idol_names'])}" if m.get('idol_names') else "🎤 Idol"
            elif m.get('role_group') == 'staff':
                r_tag = f"🛡️ {_h.escape(m.get('role_label') or 'Staff')}"
            else:
                r_tag = "👤 Cliente"
            extra_tags = []
            if m.get('is_newcomer'):
                extra_tags.append("🌱 Nuevo")
            if m.get('is_hiatus'):
                extra_tags.append("🌙 Hiatus")
            if m.get('notice_status') == 'reactivated':
                extra_tags.append("✅ Reactivada")
            elif m.get('notice_status') == 'pending':
                extra_tags.append("⏳ Avisada")
            hiatus_tag = (" · " + " · ".join(extra_tags)) if extra_tags else ""
            rm_tot = int(m.get('rp_idol_month', 0) or 0) + int(m.get('client_month_sessions', 0) or 0)
            rc_m = int(m.get('react_month', 0) or 0)
            if m.get('silent_month'):
                if m.get('has_other_activity'):
                    act_tag = f"🔇 0 msgs · 👍 {rc_m} reac · 🎭 {rm_tot} roles mes"
                else:
                    act_tag = f"🔇 0 todo ({_h.escape(m.get('last_msg_label') or 'Sin msgs')})"
            else:
                act_tag = f"💬 {m.get('msg_month', 0)} mes · {m.get('msg_week', 0)} sem" + (f" · 👍 {rc_m}" if rc_m > 0 else "") + (f" · 🎭 {rm_tot}r" if rm_tot > 0 else "")
            item_lines.append(
                f"{idx}. <a href=\"tg://user?id={uid_m}\"><b>{d_name}</b></a>{handle_str} · {r_tag}{hiatus_tag}\n"
                f"    └ {act_tag}"
            )
        if len(item_lines) > 5:
            lines.append("<blockquote expandable>" + "\n".join(item_lines) + "</blockquote>")
        else:
            lines.extend(item_lines)
    lines.append("\n💡 <i>Usa</i> <code>/actividad @usuario</code> <i>para ver el reporte individual completo de alguien.</i>")

    def _fbtn(key, lbl):
        return f"• {lbl} •" if fmode == key else lbl

    kb = [
        [
            {'text': _fbtn('silent', f'🔇 0 mes ({len(silent_all)})'), 'callback_data': 'act_rpt:silent:1'},
            {'text': _fbtn('silent_idols', f'🎤 Idols 0 ({len(silent_idols)})'), 'callback_data': 'act_rpt:silent_idols:1'},
        ],
        [
            {'text': _fbtn('silent_clients', f'👤 Clientes 0 ({len(silent_clients)})'), 'callback_data': 'act_rpt:silent_clients:1'},
            {'text': _fbtn('all', f'📋 Todos ({total_m})'), 'callback_data': 'act_rpt:all:1'},
        ],
    ]
    if total_pages > 1:
        nav_row = []
        if cur_page > 1:
            nav_row.append({'text': '⬅️ Anterior', 'callback_data': f'act_rpt:{fmode}:{cur_page - 1}'})
        nav_row.append({'text': f'Pág {cur_page}/{total_pages}', 'callback_data': f'act_rpt:{fmode}:{cur_page}'})
        if cur_page < total_pages:
            nav_row.append({'text': 'Siguiente ➡️', 'callback_data': f'act_rpt:{fmode}:{cur_page + 1}'})
        kb.append(nav_row)

    clean_app = (app_url or '').strip().rstrip('/')
    if clean_app and staff_uid:
        kb.append([{'text': '🌐 Abrir Monitor Web', 'url': f"{clean_app}/celestia/staff/?tg_id={int(staff_uid)}&tab=actividad"}])
    kb.append([
        {'text': '⬅️ Centro Staff', 'callback_data': 'staff_hub:home'},
        {'text': '🗑️ Cerrar', 'callback_data': 'act_rpt:close:0'},
    ])
    return "\n".join(lines), kb


def build_weekly_posts_warning_list(skip_staff=False, cooldown_hours=24):
    """
    Construye la lista rápida de aviso para las Idols que no han cumplido
    el mínimo de posts semanales (agrupada por dueña para no duplicar avisos).
    Excluye automáticamente recién ingresos (#7) y Hiatus de los avisos urgentes.
    """
    cfg = get_inactivity_auto_config()
    min_posts_week = max(1, int(cfg.get('min_posts_week', 2) or 2))
    min_roles_month = max(1, int(cfg.get('min_roles_month', 2) or 2))
    newcomer_grace_days = max(1, int(cfg.get('newcomer_grace_days', 5) or 5))
    now = timezone.now()
    staff_ids = set(get_all_staff_tg_ids()) if skip_staff else set()

    hiatus_uids = set()
    try:
        for hm in list_active_hiatus_members():
            hiatus_uids.add(int(hm.get('tg_id', 0)))
    except Exception:
        pass

    idols_by_owner = {}
    for idl in IdolProfile.objects.all().order_by('stage_name'):
        uid = int(idl.telegram_user_id)
        idols_by_owner.setdefault(uid, []).append(idl)

    if not idols_by_owner:
        return {
            'min_posts_week': min_posts_week,
            'min_roles_month': min_roles_month,
            'week_label': _week_key_for_dt(now),
            'cooldown_hours': max(1, int(cooldown_hours or 24)),
            'total_owners': 0,
            'urgent': [],
            'roles_ok': [],
            'hiatus': [],
            'newcomers': [],
            'all_missing': [],
            'compliant_count': 0,
            'pending_warn_count': 0,
            'mention_text_urgent': '✨ ¡Todas las Idols cumplieron sus posts semanales o están cubiertas!',
            'mention_text_all': '✨ ¡Todas las Idols cumplieron sus posts semanales!',
            'handles_line': '',
        }

    owner_uids = list(idols_by_owner.keys())
    profiles_map = {
        int(p.telegram_user_id): p
        for p in UserProfile.objects.filter(telegram_user_id__in=owner_uids)
    }
    roles_map = {
        int(r.telegram_id): r
        for r in UserRole.objects.filter(telegram_id__in=owner_uids)
    }
    act_map = {}
    for ks in KingdomSetting.objects.filter(key__in=[f"activity:{u}" for u in owner_uids]):
        try:
            _av = json.loads(ks.value)
            act_map[int(_av.get('tg_id'))] = _av
        except Exception:
            pass
    pm_map = get_all_post_music_map()
    rp_map = get_all_rp_stats_map()
    notices_map = get_idol_activity_notices()

    urgent = []
    roles_ok_list = []
    hiatus_list = []
    newcomers_list = []
    compliant_count = 0
    cd_hrs = max(0, int(cooldown_hours or 24))

    for uid, idol_objs in idols_by_owner.items():
        if skip_staff and uid in staff_ids:
            continue
        prof = profiles_map.get(uid)
        role_o = roles_map.get(uid)
        act_o = act_map.get(uid) or {}
        is_hiatus = (uid in hiatus_uids) or bool(prof and getattr(prof, 'is_shield_active', False))
        pm_row = pm_map.get(uid) or {}
        rp_row = rp_map.get(uid) or {}
        pw = max(0, int(pm_row.get('week_posts', 0) or 0))
        pm_cnt = max(0, int(pm_row.get('month_posts', 0) or 0))
        rm = max(0, int(rp_row.get('idol_month_sessions', 0) or 0))

        # Chequeo de recién ingreso (#7)
        debut_dates = [getattr(o, 'created_at', None) for o in idol_objs if getattr(o, 'created_at', None)]
        earliest_debut = min(debut_dates) if debut_dates else None
        join_cands = [d for d in (_parse_iso(act_o.get('first_seen')), getattr(role_o, 'created_at', None), earliest_debut) if d is not None]
        joined_dt = min(join_cands) if join_cands else earliest_debut
        days_since_join = max(0, int((now - joined_dt).total_seconds() // 86400)) if joined_dt else 999
        is_newcomer = bool(joined_dt is not None and days_since_join < newcomer_grace_days and str(uid) != '7474444797')

        quota = evaluate_idol_retention_quota(
            posts_week=pw,
            rp_month_sessions=rm,
            is_hiatus=is_hiatus,
            min_posts_week=min_posts_week,
            min_roles_month=min_roles_month,
        )
        if pw >= min_posts_week:
            compliant_count += 1
            continue

        raw_un = ''
        if prof and getattr(prof, 'username', None):
            raw_un = str(prof.username).strip().lstrip('@')
        if not raw_un:
            for io in idol_objs:
                ou = str(getattr(io, 'owner_username', '') or '').strip().lstrip('@')
                if ou and not ou.startswith('Miembro_') and ' ' not in ou:
                    raw_un = ou
                    break
        disp_name = ''
        if prof and getattr(prof, 'first_name', None):
            disp_name = str(prof.first_name).strip()
        if not disp_name:
            disp_name = (f"@{raw_un}" if raw_un else (getattr(idol_objs[0], 'owner_username', '') or f"Miembro_{str(uid)[-4:]}"))
        idol_names = ", ".join(o.stage_name for o in idol_objs)
        mention_label = f"@{raw_un}" if raw_un else disp_name

        last_notice = notices_map.get(str(uid)) if isinstance(notices_map, dict) else None
        last_dt = _parse_notice_dt(last_notice)
        hrs_since_notice = ((now - last_dt).total_seconds() / 3600.0) if last_dt is not None else None
        warned_recently = bool(cd_hrs > 0 and hrs_since_notice is not None and hrs_since_notice < cd_hrs)
        notice_status, notice_status_label, _ = _compute_notice_response_state(
            last_notice,
            last_msg_dt=_parse_iso(act_o.get('last_msg_at')),
            last_react_dt=_parse_iso(act_o.get('last_reaction_at')),
            last_rp_dt=_parse_iso(rp_row.get('last_rp_at')),
            is_compliant=bool(quota.get('compliant')),
        )

        row = {
            'tg_id': uid,
            'display_name': disp_name,
            'tg_handle': raw_un,
            'mention_label': mention_label,
            'idol_names': idol_names,
            'posts_week': pw,
            'posts_month': pm_cnt,
            'rp_month_sessions': rm,
            'missing_posts': max(0, min_posts_week - pw),
            'min_posts_week': min_posts_week,
            'min_roles_month': min_roles_month,
            'is_hiatus': is_hiatus,
            'is_newcomer': is_newcomer,
            'days_since_join': days_since_join,
            'is_staff': uid in staff_ids,
            'roles_ok': bool(quota.get('roles_ok')),
            'compliant': bool(quota.get('compliant')),
            'last_notice': last_notice if isinstance(last_notice, dict) else None,
            'notice_status': notice_status,
            'notice_status_label': notice_status_label,
            'warned_recently': warned_recently,
            'hrs_since_notice': int(hrs_since_notice) if hrs_since_notice is not None else None,
            'quota': quota,
        }
        if is_hiatus:
            hiatus_list.append(row)
        elif is_newcomer:
            newcomers_list.append(row)
        elif quota.get('roles_ok'):
            roles_ok_list.append(row)
        else:
            urgent.append(row)

    urgent.sort(key=lambda r: (r['posts_week'], r['rp_month_sessions'], r['idol_names'].lower()))
    roles_ok_list.sort(key=lambda r: (r['posts_week'], r['idol_names'].lower()))
    hiatus_list.sort(key=lambda r: r['idol_names'].lower())
    newcomers_list.sort(key=lambda r: r['idol_names'].lower())
    all_missing = urgent + roles_ok_list

    def _fmt_lines(rows_list, show_roles_badge=False):
        out = []
        for r in rows_list:
            extra = ''
            if show_roles_badge and r['roles_ok']:
                extra = f" · ✅ {r['rp_month_sessions']}/{min_roles_month} roles"
            else:
                extra = f" · {r['rp_month_sessions']}/{min_roles_month} roles mes"
            out.append(f"• {r['mention_label']} ({r['idol_names']}) — {r['posts_week']}/{min_posts_week} posts sem{extra}")
        return out

    if urgent:
        lines_u = [
            f"📢 Aviso rápido de posts semanales — Celestia",
            f"Recordatorio: el mínimo para conservar su Idol es {min_posts_week} posts con hashtag esta semana (o {min_roles_month} roles en el mes).",
            f"Si no pueden publicar, activen /hiatus para proteger su cupo.",
            "",
            f"⚠️ Pendientes sin meta ({len(urgent)}):",
        ] + _fmt_lines(urgent, show_roles_badge=False)
        mention_text_urgent = "\n".join(lines_u)
    else:
        mention_text_urgent = "✨ ¡Todas las Idols activas cumplieron su meta semanal de posts o están cubiertas por roles/Hiatus/ingreso reciente!"

    if all_missing:
        lines_a = [
            f"📢 Lista de posts semanales pendientes — Celestia ({len(all_missing)})",
            f"Meta semanal: {min_posts_week} posts con hashtag (#Ig, #Of, #Hot o #Antojo).",
            "",
        ]
        if urgent:
            lines_a.append(f"⚠️ Sin meta Idol ({len(urgent)}):")
            lines_a.extend(_fmt_lines(urgent, show_roles_badge=False))
        if roles_ok_list:
            if urgent:
                lines_a.append("")
            lines_a.append(f"ℹ️ Faltan posts, pero cubiertas por roles del mes ({len(roles_ok_list)}):")
            lines_a.extend(_fmt_lines(roles_ok_list, show_roles_badge=True))
        mention_text_all = "\n".join(lines_a)
    else:
        mention_text_all = "✨ ¡Todas las Idols activas cumplieron sus posts semanales!"

    handles_line = " ".join(f"@{r['tg_handle']}" for r in urgent if r.get('tg_handle'))
    pending_warn_count = sum(1 for r in urgent if not r['warned_recently'])

    return {
        'min_posts_week': min_posts_week,
        'min_roles_month': min_roles_month,
        'week_label': _week_key_for_dt(now),
        'cooldown_hours': max(1, cd_hrs),
        'total_owners': len(idols_by_owner),
        'urgent': urgent,
        'roles_ok': roles_ok_list,
        'hiatus': hiatus_list,
        'newcomers': newcomers_list,
        'all_missing': all_missing,
        'compliant_count': compliant_count,
        'pending_warn_count': pending_warn_count,
        'mention_text_urgent': mention_text_urgent,
        'mention_text_all': mention_text_all,
        'handles_line': handles_line,
    }


def send_weekly_posts_dm_warnings(target_mode='urgent', sent_by='Staff', custom_note='', respect_cooldown_hours=24, app_url=''):
    """Envía avisos privados (DM) a las Idols pendientes de posts semanales evitando re-spam dentro de cooldown."""
    import html as py_html
    from .telegram_notify import send_telegram_msg

    data = build_weekly_posts_warning_list(skip_staff=False, cooldown_hours=respect_cooldown_hours)
    mode = (target_mode or 'urgent').strip().lower()
    if mode == 'all_missing':
        rows = list(data['all_missing'])
    else:
        rows = list(data['urgent'])

    clean_app = (app_url or '').strip().rstrip('/')
    note_clean = (custom_note or '').strip()[:240]
    sent = 0
    failed = 0
    skipped_cooldown = 0
    warned_names = []

    for r in rows:
        if respect_cooldown_hours > 0 and r.get('warned_recently'):
            skipped_cooldown += 1
            continue
        uid_t = int(r['tg_id'])
        note_blk = f"\n\n💬 <b>Nota del Staff:</b> <i>{py_html.escape(note_clean)}</i>" if note_clean else ""
        role_note = (
            f"\n✅ <i>Nota: ya cumples la excepción de {r['rp_month_sessions']}/{r['min_roles_month']} roles del mes, te recordamos los posts semanales por si deseas sumar más actividad.</i>"
            if r.get('roles_ok') else ""
        )
        dm_txt = (
            f"🔔 <b>Aviso Rápido: Posts Semanales — Celestia</b> ✨\n\n"
            f"Hola <b>{py_html.escape(r['display_name'])}</b>, esta semana aún no completas el mínimo de posts con hashtag.\n"
            f"🎀 <b>Idol(s):</b> <b>{py_html.escape(r['idol_names'])}</b>\n"
            f"📸 <b>Posts esta semana:</b> <code>{r['posts_week']}/{r['min_posts_week']}</code> (mes: {r['posts_month']})\n"
            f"🎭 <b>Roles este mes:</b> <code>{r['rp_month_sessions']}/{r['min_roles_month']}</code>{role_note}\n"
            f"📌 <b>Mínimo para conservar tu Idol:</b> <b>{r['min_posts_week']} posts/semana</b> (#Ig, #Of, #Hot o #Antojo) <b>o</b> <b>{r['min_roles_month']} roles/mes</b>.{note_blk}\n\n"
            f"Si estás ocupada, puedes activar un <b>Permiso de Ausencia (Hiatus)</b> desde el Portal."
        )
        ok_dm = send_telegram_msg(
            chat_id=uid_t,
            text=dm_txt,
            button_text="🌙 Abrir Portal / Pedir Hiatus",
            button_url=(f"{clean_app}/celestia/portal/?tg_id={uid_t}&tab=hiatus" if clean_app else None),
            sync=True,
        )
        record_idol_activity_notice(
            uid_t,
            sent_by=sent_by,
            note=(note_clean or f"Aviso posts semanales ({r['posts_week']}/{r['min_posts_week']} sem · {r['rp_month_sessions']}/{r['min_roles_month']} roles)"),
            idol_names=r['idol_names'],
        )
        if ok_dm:
            sent += 1
        else:
            failed += 1
        warned_names.append(r['idol_names'])

    return {
        'targets': len(rows),
        'sent': sent,
        'failed': failed,
        'skipped_cooldown': skipped_cooldown,
        'warned_names': warned_names,
    }


def build_weekly_posts_warning_report_payload(filter_mode='urgent', page=1, app_url='', staff_uid=0):
    """Construye reporte paginado de aviso rápido de Idols sin posts semanales para DM del Staff."""
    import html as _h
    data = build_weekly_posts_warning_list(skip_staff=False, cooldown_hours=24)
    min_p = data['min_posts_week']
    min_r = data['min_roles_month']
    urgent = data['urgent']
    roles_ok = data['roles_ok']
    hiatus = data['hiatus']
    newcomers = data.get('newcomers') or []
    all_missing = data['all_missing']

    fmode = (filter_mode or 'urgent').strip().lower()
    if fmode not in ('urgent', 'all_missing', 'roles_ok', 'hiatus'):
        fmode = 'urgent'

    if fmode == 'urgent':
        rows = list(urgent)
        sub_title = f"⚠️ SIN META IDOL (faltan posts y roles)"
    elif fmode == 'all_missing':
        rows = list(all_missing)
        sub_title = f"📸 TODAS SIN {min_p} POSTS ESTA SEMANA (sin Hiatus)"
    elif fmode == 'roles_ok':
        rows = list(roles_ok)
        sub_title = f"✅ FALTAN POSTS (cubiertas por ≥{min_r} roles/mes)"
    else:
        rows = list(hiatus)
        sub_title = "🌙 EN HIATUS (cupo protegido)"

    per_page = 15
    total_rows = len(rows)
    total_pages = max(1, (total_rows + per_page - 1) // per_page)
    cur_page = max(1, min(total_pages, int(page or 1)))
    chunk = rows[(cur_page - 1) * per_page : cur_page * per_page]

    lines = [
        "📢 <b>LISTA RÁPIDA DE AVISO — POSTS SEMANALES</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"📌 <b>Meta:</b> {min_p} posts/sem o {min_r} roles/mes · Semana: <code>{_h.escape(data['week_label'])}</code>",
        f"⚠️ <b>Sin meta:</b> {len(urgent)} · ✅ <b>Roles OK:</b> {len(roles_ok)} · 🌙 <b>Hiatus:</b> {len(hiatus)} · 🌱 <b>Nuevas:</b> {len(newcomers)}",
        f"🟢 <b>Con {min_p}+ posts esta semana:</b> {data['compliant_count']}",
        "━━━━━━━━━━━━━━━━━━━━",
        f"<b>{_h.escape(sub_title)}</b> ({total_rows}) · Pág. {cur_page}/{total_pages}",
        "",
    ]
    if not chunk:
        lines.append("✨ <i>¡Excelente! No hay Idols pendientes en esta categoría.</i>")
    else:
        start_num = (cur_page - 1) * per_page + 1
        item_lines = []
        for idx, r in enumerate(chunk, start_num):
            uid_m = int(r['tg_id'])
            d_name = _h.escape(r['display_name'])
            handle_str = f" @{_h.escape(r['tg_handle'])}" if r.get('tg_handle') else " <i>sin @</i>"
            idols_str = _h.escape(r['idol_names'])
            notice_tag = ""
            if r.get('notice_status') == 'reactivated':
                notice_tag = " · ✅ Reactivada tras aviso"
            elif r.get('notice_status') == 'pending' and r.get('last_notice'):
                notice_tag = f" · ⏳ Avisada {_h.escape(r['last_notice'].get('sent_at', ''))}"
            elif r.get('last_notice'):
                notice_tag = f" · 📩 {_h.escape(r['last_notice'].get('sent_at', ''))}"
            if r.get('is_hiatus'):
                st_ico = "🌙"
            elif r.get('roles_ok'):
                st_ico = "✅"
            else:
                st_ico = "⚠️"
            item_lines.append(
                f"{idx}. {st_ico} <a href=\"tg://user?id={uid_m}\"><b>{d_name}</b></a>{handle_str} — <b>{idols_str}</b>\n"
                f"    └ 📸 <b>{r['posts_week']}/{min_p}</b> sem ({r['posts_month']} mes) · 🎭 {r['rp_month_sessions']}/{min_r} roles{notice_tag}"
            )
        if len(item_lines) > 5:
            lines.append("<blockquote expandable>" + "\n".join(item_lines) + "</blockquote>")
        else:
            lines.extend(item_lines)

    lines.append("\n💡 <i>Usa</i> <code>/avisoposts texto</code> <i>para recibir la lista lista para copiar y pegar en el grupo.</i>")

    def _fbtn(key, lbl):
        return f"• {lbl} •" if fmode == key else lbl

    kb = [
        [
            {'text': _fbtn('urgent', f'⚠️ Sin meta ({len(urgent)})'), 'callback_data': 'post_warn_rpt:urgent:1'},
            {'text': _fbtn('all_missing', f'📸 Todas ({len(all_missing)})'), 'callback_data': 'post_warn_rpt:all_missing:1'},
        ],
        [
            {'text': _fbtn('roles_ok', f'✅ Roles OK ({len(roles_ok)})'), 'callback_data': 'post_warn_rpt:roles_ok:1'},
            {'text': _fbtn('hiatus', f'🌙 Hiatus ({len(hiatus)})'), 'callback_data': 'post_warn_rpt:hiatus:1'},
        ],
    ]
    if total_pages > 1:
        nav_row = []
        if cur_page > 1:
            nav_row.append({'text': '⬅️ Anterior', 'callback_data': f'post_warn_rpt:{fmode}:{cur_page - 1}'})
        nav_row.append({'text': f'Pág {cur_page}/{total_pages}', 'callback_data': f'post_warn_rpt:{fmode}:{cur_page}'})
        if cur_page < total_pages:
            nav_row.append({'text': 'Siguiente ➡️', 'callback_data': f'post_warn_rpt:{fmode}:{cur_page + 1}'})
        kb.append(nav_row)

    act_row = [
        {'text': '📋 Texto para copiar', 'callback_data': 'post_warn_rpt:copy:0'},
    ]
    if data['pending_warn_count'] > 0:
        act_row.append({'text': f"📩 Avisar pendientes ({data['pending_warn_count']})", 'callback_data': 'post_warn_send:urgent'})
    kb.append(act_row)

    clean_app = (app_url or '').strip().rstrip('/')
    if clean_app and staff_uid:
        kb.append([{'text': '🌐 Abrir Radar Web', 'url': f"{clean_app}/celestia/idols/?tg_id={int(staff_uid)}"}])
    kb.append([
        {'text': '⬅️ Centro Staff', 'callback_data': 'staff_hub:home'},
        {'text': '🗑️ Cerrar', 'callback_data': 'post_warn_rpt:close:0'},
    ])
    return "\n".join(lines), kb


def build_staff_individual_activity_payload(target_uid, app_url='', staff_uid=0):
    """Construye ficha individual de actividad para enviarla al Staff por Telegram (/actividad @usuario)."""
    import html as _h
    uid = int(target_uid or 0)
    dos = build_member_activity_dossier(uid)
    ident = build_member_identity_card(uid)
    mod_dos = get_member_dossier(uid)

    disp_lbl = ident.get('first_name') or ident.get('handle') or f"Miembro_{str(uid)[-4:]}"
    h_str = ident.get('handle') or ''
    handle_line = _h.escape(h_str) if str(h_str).startswith('@') else '<i>Sin @username</i>'
    idols_str = ident.get('idols_str') or ''
    role_lbl = ident.get('role_label') or 'Miembro'

    pm_m = dos.get('posts_month') or {}
    hiatus_str = (
        f"🌙 <b>Hiatus activo:</b> {dos['hiatus_days']}d restantes" + (f" ({_h.escape(dos['hiatus_reason'])})" if dos.get('hiatus_reason') else "")
        if dos.get('is_hiatus')
        else "🟢 <b>Sin Hiatus</b>"
    )
    status_emoji = (
        f"🔇 <b>0 msgs este mes</b> (👍 {dos['react_month']} reac · 🎭 {dos['idol_month_sessions'] + dos['client_month_sessions']} roles)"
        if (dos.get('silent_month') and dos.get('has_activity_month'))
        else ("🔇 <b>SIN ACTIVIDAD ESTE MES (0 msgs/reac/roles)</b>" if dos.get('silent_month') else f"💬 <b>Activo este mes:</b> {dos['msg_month']} msgs")
    )

    txt = (
        f"📊 <b>ACTIVIDAD INDIVIDUAL — {_h.escape(dos['month_label'].upper())}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 <a href=\"tg://user?id={uid}\"><b>{_h.escape(disp_lbl)}</b></a> ({handle_line}) · <code>{uid}</code>\n"
        f"🎭 <b>Rol:</b> {_h.escape(role_lbl)}" + (f" · 🎀 <b>Idols:</b> {_h.escape(idols_str)}" if idols_str else "") + "\n"
        f"{hiatus_str}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🗣️ {status_emoji}\n"
        f"• <b>Mensajes chat:</b> {dos['msg_week']} sem · <b>{dos['msg_month']} mes</b> · {dos['msg_total']} total · 👍 <b>Reac:</b> {dos['react_month']} mes ({dos['react_total']} total)\n"
        f"• <b>Último mensaje:</b> {_h.escape(dos['last_msg_label'])} ({_h.escape(dos['last_msg_date_str'])})\n"
        f"📸 <b>Posts (#Ig/#Of/#Hot/#Antojo):</b> {dos['month_posts_all']} mes · {dos['week_posts_all']} sem · {dos['total_posts_all']} total\n"
        f"   └ Mes: #Ig {int(pm_m.get('ig', 0))} · #Of {int(pm_m.get('of', 0))} · #Hot {int(pm_m.get('hot', 0))} · #Antojo {int(pm_m.get('antojo', 0))}\n"
        f"🎭 <b>Roles/Citas:</b> {dos['idol_month_sessions']} mes / {dos['idol_sessions']} total como Idol ({dos['idol_hours_str']}, {dos['avg_rating_str']}) · {dos['client_month_sessions']} mes / {dos['client_sessions']} total como Cliente\n"
        f"⭐ <b>Estrellas:</b> {dos['stars_month']} este mes · {dos['stars_balance']} saldo ({dos['stars_rank_icon']} {_h.escape(dos['stars_rank_name'])})\n"
        + (f"📌 <b>Meta Idol ({_h.escape(dos['idol_quota']['status_badge'])}):</b> {_h.escape(dos['idol_quota']['progress_text'])}\n" if idols_str or 'Idol' in role_lbl else "")
        + f"⚠️ <b>Advertencias:</b> {len(mod_dos.get('warnings') or [])}/3"
    )
    kb = []
    row1 = [
        {'text': '📩 Avisar actividad por DM', 'callback_data': f'act_ping:{uid}'},
    ]
    clean_app = (app_url or '').strip().rstrip('/')
    if clean_app and staff_uid:
        row1.append({'text': '🛡️ Abrir Ficha Web', 'url': f"{clean_app}/celestia/staff/?tg_id={int(staff_uid)}&tab=moderacion&inspect={uid}"})
    kb.append(row1)
    return txt, kb
# ==============================================================================
# REGISTRO VISUAL DE LOGS Y CAMBIOS DE IDOLS (LÍNEA DE TIEMPO STAFF)
# ==============================================================================

AUDIT_ACTION_META = {
    'CLIENT_TO_IDOL': ('idols', 'Idols', 'Autodebut a Idol', '🌟', 'bg-fuchsia-400', 'bg-fuchsia-500/20 text-fuchsia-200 border-fuchsia-400/40'),
    'IDOL_TO_CLIENT': ('idols', 'Idols', 'Cambio a Cliente', '🥂', 'bg-amber-400', 'bg-amber-500/20 text-amber-200 border-amber-400/40'),
    'REGISTER_IDOL': ('idols', 'Idols', 'Registro de Idol', '🎀', 'bg-fuchsia-400', 'bg-fuchsia-500/20 text-fuchsia-200 border-fuchsia-400/40'),
    'CHANGE_IDOL': ('idols', 'Idols', 'Cambio de Personaje', '🔄', 'bg-sky-400', 'bg-sky-500/20 text-sky-200 border-sky-400/40'),
    'RELEASE_IDOL': ('idols', 'Idols', 'Cupo Liberado (Staff)', '📤', 'bg-amber-400', 'bg-amber-500/20 text-amber-200 border-amber-400/40'),
    'SELF_RELEASE_IDOL': ('idols', 'Idols', 'Cupo Liberado', '📤', 'bg-amber-400', 'bg-amber-500/20 text-amber-200 border-amber-400/40'),
    'edit_idol_details': ('idols', 'Idols', 'Edición de Idol', '✏️', 'bg-sky-400', 'bg-sky-500/20 text-sky-200 border-sky-400/40'),
    'assign_idol': ('idols', 'Idols', 'Idol Asignada', '🎀', 'bg-fuchsia-400', 'bg-fuchsia-500/20 text-fuchsia-200 border-fuchsia-400/40'),
    'remove_idol': ('idols', 'Idols', 'Idol Retirada', '🗑️', 'bg-rose-400', 'bg-rose-500/20 text-rose-200 border-rose-400/40'),
    'REFUND_IDOL_CHANGE_QUOTA': ('idols', 'Idols', 'Reembolso de Cambio', '↩️', 'bg-emerald-400', 'bg-emerald-500/20 text-emerald-200 border-emerald-400/40'),
    'RESET_IDOL_CHANGE_QUOTA': ('idols', 'Idols', 'Cuota Reiniciada', '🔁', 'bg-emerald-400', 'bg-emerald-500/20 text-emerald-200 border-emerald-400/40'),
    'CELESTIA_RESET_IDOLS': ('idols', 'Idols', 'Reinicio Catálogo', '🧹', 'bg-rose-500', 'bg-rose-500/20 text-rose-200 border-rose-400/40'),

    'WARN_MEMBER': ('mod', 'Moderación', 'Advertencia', '⚠️', 'bg-amber-400', 'bg-amber-500/20 text-amber-200 border-amber-400/40'),
    'MUTE_MEMBER': ('mod', 'Moderación', 'Silencio Aplicado', '🔇', 'bg-orange-400', 'bg-orange-500/20 text-orange-200 border-orange-400/40'),
    'UNMUTE_MEMBER': ('mod', 'Moderación', 'Silencio Retirado', '🔊', 'bg-emerald-400', 'bg-emerald-500/20 text-emerald-200 border-emerald-400/40'),
    'BAN_MEMBER': ('mod', 'Moderación', 'Expulsión / Ban', '⛔', 'bg-rose-500', 'bg-rose-500/20 text-rose-200 border-rose-400/40'),
    'ban_toggle': ('mod', 'Moderación', 'Estado de Ban', '⚖️', 'bg-rose-400', 'bg-rose-500/20 text-rose-200 border-rose-400/40'),
    'STAFF_QUICK_NOTICE': ('mod', 'Moderación', 'Aviso Privado DM', '📩', 'bg-sky-400', 'bg-sky-500/20 text-sky-200 border-sky-400/40'),
    'WARN_IDOL_ACTIVITY': ('mod', 'Moderación', 'Aviso Actividad Idol', '⏳', 'bg-amber-400', 'bg-amber-500/20 text-amber-200 border-amber-400/40'),
    'WARN_ALL_INACTIVE_IDOLS': ('mod', 'Moderación', 'Avisos Idols Inactivas', '📣', 'bg-amber-400', 'bg-amber-500/20 text-amber-200 border-amber-400/40'),
    'ADJUST_POST_COUNT': ('idols', 'Idols', 'Ajuste Manual de Posts', '📸', 'bg-emerald-400', 'bg-emerald-500/20 text-emerald-200 border-emerald-400/40'),
    'PING_INACTIVE_MEMBER': ('mod', 'Moderación', 'Ping de Actividad', '🔔', 'bg-sky-400', 'bg-sky-500/20 text-sky-200 border-sky-400/40'),
    'NOTIFY_INACTIVE_MEMBERS': ('mod', 'Moderación', 'Aviso Lote Silenciosos', '📨', 'bg-sky-400', 'bg-sky-500/20 text-sky-200 border-sky-400/40'),
    'DELETE_USER': ('mod', 'Moderación', 'Usuario Eliminado', '🗑️', 'bg-rose-500', 'bg-rose-500/20 text-rose-200 border-rose-400/40'),
    'RP_FORCE_CLOSE': ('mod', 'Moderación', 'Cierre Forzado de Rol', '⏹️', 'bg-amber-400', 'bg-amber-500/20 text-amber-200 border-amber-400/40'),
    'grant_shield': ('mod', 'Moderación', 'Hiatus / Escudo', '🌙', 'bg-sky-400', 'bg-sky-500/20 text-sky-200 border-sky-400/40'),

    'STAR_SHOP_REDEEM': ('stars', 'Estrellas', 'Canje en Tienda ⭐', '🛍️', 'bg-yellow-400', 'bg-yellow-500/20 text-yellow-200 border-yellow-400/45'),
    'STAR_ORDER_DELIVER': ('stars', 'Estrellas', 'Pedido ⭐ Gestionado', '🎁', 'bg-yellow-400', 'bg-yellow-500/20 text-yellow-200 border-yellow-400/45'),
    'STAR_STAFF_ADJUST': ('stars', 'Estrellas', 'Ajuste de Estrellas', '⭐', 'bg-yellow-400', 'bg-yellow-500/20 text-yellow-200 border-yellow-400/45'),

    'CELESTIA_INTERVIEW_APPROVED': ('ingresos', 'Ingresos', 'Entrevista Aprobada', '✅', 'bg-emerald-400', 'bg-emerald-500/20 text-emerald-200 border-emerald-400/40'),
    'CELESTIA_INTERVIEW_REJECTED': ('ingresos', 'Ingresos', 'Entrevista Rechazada', '❌', 'bg-rose-400', 'bg-rose-500/20 text-rose-200 border-rose-400/40'),
    'CELESTIA_INTERVIEW_CHANGES_REQ': ('ingresos', 'Ingresos', 'Cambios Solicitados', '📝', 'bg-amber-400', 'bg-amber-500/20 text-amber-200 border-amber-400/40'),
    'CELESTIA_INTERVIEW_REVOKED': ('ingresos', 'Ingresos', 'Invitación Revocada', '🚫', 'bg-rose-400', 'bg-rose-500/20 text-rose-200 border-rose-400/40'),
    'CELESTIA_MEMBER_SELF_REGISTER': ('ingresos', 'Ingresos', 'Registro Inicial', '✨', 'bg-emerald-400', 'bg-emerald-500/20 text-emerald-200 border-emerald-400/40'),
    'REPLY_TICKET': ('ingresos', 'Ingresos', 'Ticket Respondido', '💬', 'bg-sky-400', 'bg-sky-500/20 text-sky-200 border-sky-400/40'),
}


def list_monthly_idol_changes_summary():
    """Lista el resumen mensual de cambios de Idol usados y su historial de transiciones."""
    m_key = _current_month_key()
    all_q = _get_json('celestia_idol_changes_v1', {})
    if not isinstance(all_q, dict):
        return []

    rows = []
    uids = []
    for k, rec in all_q.items():
        if not str(k).isdigit() or not isinstance(rec, dict):
            continue
        if rec.get('month_key') != m_key:
            continue
        used = int(rec.get('used', 0) or 0)
        bonus = int(rec.get('bonus', 0) or 0)
        hist = list(rec.get('history') or [])
        if used <= 0 and bonus <= 0 and not hist:
            continue
        uids.append(int(k))
        rows.append((int(k), rec))

    if not rows:
        return []

    prof_map = {}
    try:
        for p in UserProfile.objects.filter(telegram_user_id__in=uids):
            prof_map[int(p.telegram_user_id)] = (p.username or '').strip()
    except Exception:
        pass

    out = []
    for uid, rec in rows:
        used = int(rec.get('used', 0) or 0)
        bonus = int(rec.get('bonus', 0) or 0)
        limit = IDOL_MONTHLY_CHANGE_LIMIT + max(0, bonus)
        disp = prof_map.get(uid) or ''
        if not disp or disp.lower().startswith('noble_'):
            ident = get_member_identity_history(uid)
            disp = ident.get('current_username') or ident.get('current_name') or f"Miembro #{str(uid)[-4:]}"
        clean_hist = []
        for h in (rec.get('history') or []):
            if isinstance(h, dict):
                clean_hist.append({
                    'old': str(h.get('old') or '-'),
                    'new': str(h.get('new') or '-'),
                    'date': str(h.get('date') or ''),
                })
        out.append({
            'tg_id': uid,
            'display_name': disp,
            'used': used,
            'bonus': bonus,
            'limit': limit,
            'remaining': max(0, limit - used),
            'history': clean_hist,
            'at_limit': used >= limit,
        })
    out.sort(key=lambda r: (-r['used'], -len(r['history']), r['display_name'].lower()))
    return out


def build_staff_audit_timeline(limit=150):
    """Construye la línea de tiempo visual de eventos y cambios para el Panel Staff."""
    safe_lim = max(10, min(300, int(limit or 150)))
    try:
        logs = list(AdminAuditLog.objects.all().order_by('-created_at')[:safe_lim])
    except Exception:
        logs = []

    uids = set()
    for lg in logs:
        if lg.admin_tg_id:
            uids.add(int(lg.admin_tg_id))
        if lg.target_tg_id:
            uids.add(int(lg.target_tg_id))

    prof_map = {}
    if uids:
        try:
            for p in UserProfile.objects.filter(telegram_user_id__in=list(uids)):
                prof_map[int(p.telegram_user_id)] = (p.username or '').strip()
        except Exception:
            pass

    def _lbl(uid_val):
        if not uid_val:
            return ''
        u_int = int(uid_val)
        raw_u = prof_map.get(u_int, '')
        if raw_u and not raw_u.lower().startswith('noble_'):
            return raw_u
        ident = get_member_identity_history(u_int)
        cand = ident.get('current_username') or ident.get('current_name') or ''
        if cand:
            return cand
        return f"Miembro #{str(u_int)[-4:]}"

    now_dt = timezone.now()
    items = []
    counts = {'total': 0, 'idols': 0, 'mod': 0, 'stars': 0, 'ingresos': 0, 'sistema': 0}

    for lg in logs:
        act = str(lg.action or '').strip()
        meta = AUDIT_ACTION_META.get(act)
        if not meta:
            act_up = act.upper()
            if 'IDOL' in act_up:
                meta = ('idols', 'Idols', act.replace('_', ' ').title(), '🎀', 'bg-fuchsia-400', 'bg-fuchsia-500/20 text-fuchsia-200 border-fuchsia-400/40')
            elif any(k in act_up for k in ('WARN', 'BAN', 'MUTE', 'NOTICE', 'DELETE')):
                meta = ('mod', 'Moderación', act.replace('_', ' ').title(), '🛡️', 'bg-amber-400', 'bg-amber-500/20 text-amber-200 border-amber-400/40')
            elif 'STAR' in act_up:
                meta = ('stars', 'Estrellas', act.replace('_', ' ').title(), '⭐', 'bg-yellow-400', 'bg-yellow-500/20 text-yellow-200 border-yellow-400/45')
            else:
                meta = ('sistema', 'Sistema', act.replace('_', ' ').title() or 'Acción', '⚙️', 'bg-slate-400', 'bg-slate-700/60 text-slate-200 border-white/15')

        cat, cat_lbl, title, icon, dot_cls, pill_cls = meta
        counts['total'] += 1
        counts[cat] = counts.get(cat, 0) + 1

        actor_uid = int(lg.admin_tg_id) if lg.admin_tg_id else 0
        target_uid = int(lg.target_tg_id) if lg.target_tg_id else 0
        actor_lbl = _lbl(actor_uid) if actor_uid else 'Sistema'
        target_lbl = _lbl(target_uid) if target_uid else ''

        dt = lg.created_at
        date_str = ''
        rel_str = 'Reciente'
        if dt:
            try:
                loc_dt = timezone.localtime(dt)
                date_str = loc_dt.strftime('%d/%m %H:%M')
                secs = max(0, int((now_dt - dt).total_seconds()))
                if secs < 60:
                    rel_str = 'Ahora'
                elif secs < 3600:
                    rel_str = f"Hace {secs // 60}m"
                elif secs < 86400:
                    rel_str = f"Hace {secs // 3600}h"
                else:
                    rel_str = f"Hace {secs // 86400}d"
            except Exception:
                pass

        det = str(lg.details or '').strip()
        inspect_uid = target_uid or actor_uid
        blob = f"{act} {cat_lbl} {title} {actor_lbl} {target_lbl} {actor_uid} {target_uid} {det}".lower()

        items.append({
            'id': lg.id,
            'action': act,
            'category': cat,
            'category_label': cat_lbl,
            'title': title,
            'icon': icon,
            'dot_cls': dot_cls,
            'pill_cls': pill_cls,
            'actor_uid': actor_uid,
            'actor_label': actor_lbl,
            'target_uid': target_uid,
            'target_label': target_lbl,
            'inspect_uid': inspect_uid,
            'same_person': bool(actor_uid and target_uid and actor_uid == target_uid),
            'details': det,
            'date_str': date_str,
            'rel_str': rel_str,
            'search_blob': blob,
        })

    return {
        'items': items,
        'counts': counts,
        'month_label': _format_month_label_es(),
    }
