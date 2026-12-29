# core/stars_store.py
"""
Sistema 100% parametrizable de Estrellas (⭐), Misiones Diarias/Semanales,
Rangos Mensuales y Tienda de Recompensas (Automáticas + Staff) para Idols de Celestia.

Almacenamiento en KingdomSetting (cero migraciones de base de datos),
con bloqueos atómicos (_locked_setting_tx) e idempotencia por event_id.
"""
import copy
import html as py_html
import json
import re
import uuid
from datetime import timedelta
from django.utils import timezone

from core.models import UserProfile, UserRole, AdminAuditLog
from idols.models import IdolProfile
from core import celestia_store as cstore

STARS_CONFIG_KEY = 'celestia_stars_config_v1'
STARS_WALLETS_KEY = 'celestia_stars_wallets_v1'
STARS_ORDERS_KEY = 'celestia_stars_orders_v1'

ALLOWED_MISSION_METRICS = (
    'rp_valid',           # Roles válidos completados
    'posts_valid',        # Posts con hashtag (#Ig/#Of/#Hot/#Antojo)
    'colab_valid',        # Antojos/posts colaborativos (#Colab)
    'chat_msgs',          # Mensajes en el grupo
    'welcomes',           # Bienvenidas con botón
    'presence',           # Mensajes >= meta O >= 1 bienvenida
)

MISSION_METRIC_LABELS = {
    'rp_valid': 'Roles válidos completados',
    'posts_valid': 'Posts con hashtag (#Ig/#Of/#Hot/#Antojo)',
    'colab_valid': 'Antojos colaborativos (#Colab)',
    'chat_msgs': 'Mensajes en el grupo',
    'welcomes': 'Bienvenidas a nuevos miembros',
    'presence': 'Presencia (mensajes o 1 bienvenida)',
}

AUTO_REWARD_ACTIONS = (
    'feature_idol',       # Destacar Idol en Catálogo (N horas)
    'extra_idol_change',  # +N cambios de Idol extra este mes
    'unlock_rp_style',    # Desbloquear estilo VIP de /disponible
    'casino_chips',       # Acreditar fichas en Casino Celestia
)

VIP_STYLE_KEYS = ('starlight', 'celestia_crown', 'velvet_gold')


def _default_rules():
    return {
        'enabled': True,
        'auto_claim_missions': True,
        'rp_min_minutes': 10,
        'rp_long_minutes': 30,
        'stars_rp_short': 25,
        'stars_rp_long': 50,
        'rp_review_min_score': 8,
        'stars_rp_review': 15,
        'rp_daily_cap': 3,
        'rp_same_client_cooldown_min': 120,
        'stars_post': 15,
        'post_min_text_len': 15,
        'post_daily_cap': 2,
        'stars_welcome': 5,
        'welcome_daily_cap': 3,
        'stars_colab': 25,
        'colab_daily_cap': 2,
        'colab_pair_cooldown_min': 120,
    }


def _default_ranks():
    return [
        {'id': 'r1', 'name': 'Trainee', 'icon': '🌱', 'min_stars': 0},
        {'id': 'r2', 'name': 'Debut', 'icon': '🎤', 'min_stars': 150},
        {'id': 'r3', 'name': 'Rising Star', 'icon': '✨', 'min_stars': 400},
        {'id': 'r4', 'name': 'Main Visual', 'icon': '💎', 'min_stars': 800},
        {'id': 'r5', 'name': 'Celestia Icon', 'icon': '👑', 'min_stars': 1400},
    ]


def _default_missions():
    return [
        {
            'id': 'd_rp_1',
            'period': 'daily',
            'title': 'En escena',
            'description': 'Completa 1 sesión de rol válida hoy.',
            'metric': 'rp_valid',
            'target': 1,
            'reward_stars': 25,
            'active': True,
        },
        {
            'id': 'd_post_1',
            'period': 'daily',
            'title': 'Feed activo',
            'description': 'Sube 1 post válido con #Ig, #Of, #Hot o #Antojo hoy.',
            'metric': 'posts_valid',
            'target': 1,
            'reward_stars': 15,
            'active': True,
        },
        {
            'id': 'd_presence_1',
            'period': 'daily',
            'title': 'Presencia en Celestia',
            'description': 'Envía 15 mensajes hoy o da la bienvenida a alguien nuevo.',
            'metric': 'presence',
            'target': 15,
            'reward_stars': 10,
            'active': True,
        },
        {
            'id': 'w_rp_3',
            'period': 'weekly',
            'title': 'Idol Constante',
            'description': 'Completa 3 sesiones de rol válidas esta semana.',
            'metric': 'rp_valid',
            'target': 3,
            'reward_stars': 80,
            'active': True,
        },
        {
            'id': 'w_post_4',
            'period': 'weekly',
            'title': 'Estrella del Feed',
            'description': 'Publica 4 posts válidos con hashtag esta semana.',
            'metric': 'posts_valid',
            'target': 4,
            'reward_stars': 60,
            'active': True,
        },
        {
            'id': 'w_chat_80',
            'period': 'weekly',
            'title': 'Alma del Grupo',
            'description': 'Envía 80 mensajes en el grupo durante esta semana.',
            'metric': 'chat_msgs',
            'target': 80,
            'reward_stars': 50,
            'active': True,
        },
    ]


def _default_shop_items():
    return [
        {
            'id': 'auto_feat_48h',
            'kind': 'auto',
            'action': 'feature_idol',
            'title': 'Idol Destacada (48h)',
            'description': 'Tu Idol aparece primero arriba del Catálogo con marco dorado durante 48 horas.',
            'icon': '⭐',
            'cost': 150,
            'param_value': 48,
            'style_key': '',
            'daily_limit': 0,
            'requires_note': False,
            'note_placeholder': '',
            'active': True,
        },
        {
            'id': 'auto_feat_7d',
            'kind': 'auto',
            'action': 'feature_idol',
            'title': 'Idol Destacada (7 días)',
            'description': 'Destaca tu Idol arriba del todo en el Catálogo con insignia dorada por 7 días.',
            'icon': '🌟',
            'cost': 400,
            'param_value': 168,
            'style_key': '',
            'daily_limit': 0,
            'requires_note': False,
            'note_placeholder': '',
            'active': True,
        },
        {
            'id': 'auto_change_1',
            'kind': 'auto',
            'action': 'extra_idol_change',
            'title': '+1 Cambio de Idol extra',
            'description': 'Suma 1 cambio adicional a tu cuota mensual de cambios de personaje.',
            'icon': '🔄',
            'cost': 250,
            'param_value': 1,
            'style_key': '',
            'daily_limit': 2,
            'requires_note': False,
            'note_placeholder': '',
            'active': True,
        },
        {
            'id': 'auto_vip_starlight',
            'kind': 'auto',
            'action': 'unlock_rp_style',
            'title': 'Estilo VIP /disponible: Starlight',
            'description': 'Desbloquea permanentemente el diseño exclusivo Starlight para tus tarjetas de rol.',
            'icon': '🌠',
            'cost': 200,
            'param_value': 1,
            'style_key': 'starlight',
            'daily_limit': 0,
            'requires_note': False,
            'note_placeholder': '',
            'active': True,
        },
        {
            'id': 'auto_vip_crown',
            'kind': 'auto',
            'action': 'unlock_rp_style',
            'title': 'Estilo VIP /disponible: Celestia Crown',
            'description': 'Desbloquea permanentemente el diseño imperial Celestia Crown para tus anuncios.',
            'icon': '👑',
            'cost': 220,
            'param_value': 1,
            'style_key': 'celestia_crown',
            'daily_limit': 0,
            'requires_note': False,
            'note_placeholder': '',
            'active': True,
        },
        {
            'id': 'auto_vip_velvet',
            'kind': 'auto',
            'action': 'unlock_rp_style',
            'title': 'Estilo VIP /disponible: Velvet Gold',
            'description': 'Desbloquea permanentemente el diseño Velvet Gold para destacar al anunciar rol.',
            'icon': '⚜️',
            'cost': 220,
            'param_value': 1,
            'style_key': 'velvet_gold',
            'daily_limit': 0,
            'requires_note': False,
            'note_placeholder': '',
            'active': True,
        },
        {
            'id': 'auto_casino_chips',
            'kind': 'auto',
            'action': 'casino_chips',
            'title': 'Paquete de Fichas Casino',
            'description': 'Convierte tus Estrellas en fichas instantáneas para jugar en el Casino Celestia.',
            'icon': '🎰',
            'cost': 120,
            'param_value': 1500,
            'style_key': '',
            'daily_limit': 1,
            'requires_note': False,
            'note_placeholder': '',
            'active': True,
        },
        {
            'id': 'staff_pin_post',
            'kind': 'staff',
            'action': 'staff_manual',
            'title': 'Post fijado 24h en el grupo',
            'description': 'El Staff fija uno de tus posts del grupo durante 24 horas.',
            'icon': '📌',
            'cost': 180,
            'param_value': 24,
            'style_key': '',
            'daily_limit': 1,
            'requires_note': True,
            'note_placeholder': 'Indica qué post o enlace quieres que fijemos...',
            'active': True,
        },
        {
            'id': 'staff_custom_title',
            'kind': 'staff',
            'action': 'staff_manual',
            'title': 'Título personalizado en el grupo',
            'description': 'El Staff te coloca un título especial personalizado en tu perfil del grupo.',
            'icon': '🎀',
            'cost': 300,
            'param_value': 1,
            'style_key': '',
            'daily_limit': 0,
            'requires_note': True,
            'note_placeholder': 'Escribe el título personalizado que deseas...',
            'active': True,
        },
    ]


def _default_stars_config():
    return {
        'rules': _default_rules(),
        'ranks': _default_ranks(),
        'missions': _default_missions(),
        'shop_items': _default_shop_items(),
    }


def _clamp_int(val, lo, hi, default):
    try:
        n = int(str(val).strip())
    except Exception:
        return default
    return max(lo, min(hi, n))


def _sanitize_rules(raw_rules):
    base = _default_rules()
    src = raw_rules if isinstance(raw_rules, dict) else {}
    enabled_raw = src.get('enabled', base['enabled'])
    if isinstance(enabled_raw, str):
        base['enabled'] = enabled_raw.strip().lower() in ('1', 'true', 'yes', 'on', 'si', 'sí')
    else:
        base['enabled'] = bool(enabled_raw)
    ac_raw = src.get('auto_claim_missions', base['auto_claim_missions'])
    if isinstance(ac_raw, str):
        base['auto_claim_missions'] = ac_raw.strip().lower() in ('1', 'true', 'yes', 'on', 'si', 'sí')
    else:
        base['auto_claim_missions'] = bool(ac_raw)
    bounds = {
        'rp_min_minutes': (1, 120),
        'rp_long_minutes': (2, 360),
        'stars_rp_short': (0, 2000),
        'stars_rp_long': (0, 4000),
        'rp_review_min_score': (1, 10),
        'stars_rp_review': (0, 1000),
        'rp_daily_cap': (0, 30),
        'rp_same_client_cooldown_min': (0, 1440),
        'stars_post': (0, 1000),
        'post_min_text_len': (0, 250),
        'post_daily_cap': (0, 30),
        'stars_welcome': (0, 500),
        'welcome_daily_cap': (0, 30),
        'stars_colab': (0, 2000),
        'colab_daily_cap': (0, 20),
        'colab_pair_cooldown_min': (0, 1440),
    }
    for k, (lo, hi) in bounds.items():
        if k in src:
            base[k] = _clamp_int(src.get(k), lo, hi, base[k])
    if base['rp_long_minutes'] < base['rp_min_minutes']:
        base['rp_long_minutes'] = base['rp_min_minutes']
    return base


def _sanitize_ranks(raw_ranks):
    defs = _default_ranks()
    if not isinstance(raw_ranks, list) or not raw_ranks:
        return defs
    cleaned = []
    for idx, r in enumerate(raw_ranks[:8]):
        if not isinstance(r, dict):
            continue
        rid = re.sub(r'[^a-z0-9_]+', '', str(r.get('id') or f'r{idx+1}').lower())[:16] or f'r{idx+1}'
        name = str(r.get('name') or '').strip()[:36] or f'Nivel {idx+1}'
        icon = str(r.get('icon') or '⭐').strip()[:8] or '⭐'
        min_s = _clamp_int(r.get('min_stars'), 0, 1000000, 0)
        cleaned.append({'id': rid, 'name': name, 'icon': icon, 'min_stars': min_s})
    if not cleaned:
        return defs
    cleaned.sort(key=lambda x: x['min_stars'])
    cleaned[0]['min_stars'] = 0
    return cleaned


def _sanitize_mission(raw, fallback_id=None):
    if not isinstance(raw, dict):
        return None
    mid = re.sub(r'[^a-zA-Z0-9_-]+', '', str(raw.get('id') or fallback_id or f'm_{uuid.uuid4().hex[:6]}'))[:32]
    if not mid:
        mid = f'm_{uuid.uuid4().hex[:6]}'
    period = 'weekly' if str(raw.get('period') or '').strip().lower() == 'weekly' else 'daily'
    title = str(raw.get('title') or '').strip()[:60]
    if not title:
        return None
    desc = str(raw.get('description') or '').strip()[:160]
    metric = str(raw.get('metric') or 'rp_valid').strip().lower()
    if metric not in ALLOWED_MISSION_METRICS:
        metric = 'rp_valid'
    target = _clamp_int(raw.get('target'), 1, 5000, 1)
    reward = _clamp_int(raw.get('reward_stars'), 1, 10000, 10)
    act_raw = raw.get('active', True)
    active = act_raw.strip().lower() in ('1', 'true', 'yes', 'on') if isinstance(act_raw, str) else bool(act_raw)
    return {
        'id': mid,
        'period': period,
        'title': title,
        'description': desc or f"{MISSION_METRIC_LABELS.get(metric, metric)} (meta: {target})",
        'metric': metric,
        'target': target,
        'reward_stars': reward,
        'active': active,
    }


def _sanitize_shop_item(raw, fallback_id=None):
    if not isinstance(raw, dict):
        return None
    iid = re.sub(r'[^a-zA-Z0-9_-]+', '', str(raw.get('id') or fallback_id or f'item_{uuid.uuid4().hex[:6]}'))[:36]
    if not iid:
        iid = f'item_{uuid.uuid4().hex[:6]}'
    kind = 'auto' if str(raw.get('kind') or '').strip().lower() == 'auto' else 'staff'
    action = str(raw.get('action') or ('staff_manual' if kind == 'staff' else 'feature_idol')).strip().lower()
    if kind == 'auto' and action not in AUTO_REWARD_ACTIONS:
        action = 'feature_idol'
    if kind == 'staff':
        action = 'staff_manual'
    title = str(raw.get('title') or '').strip()[:64]
    if not title:
        return None
    desc = str(raw.get('description') or '').strip()[:200]
    icon = str(raw.get('icon') or ('⭐' if kind == 'auto' else '🎁')).strip()[:8] or '🎁'
    cost = _clamp_int(raw.get('cost'), 1, 500000, 100)
    param_val = _clamp_int(raw.get('param_value'), 1, 1000000, 1)
    style_key = str(raw.get('style_key') or '').strip().lower()[:30]
    if action == 'unlock_rp_style' and style_key not in VIP_STYLE_KEYS:
        style_key = 'starlight'
    daily_limit = _clamp_int(raw.get('daily_limit'), 0, 20, 0)
    req_raw = raw.get('requires_note', kind == 'staff')
    requires_note = req_raw.strip().lower() in ('1', 'true', 'yes', 'on') if isinstance(req_raw, str) else bool(req_raw)
    note_ph = str(raw.get('note_placeholder') or '').strip()[:120]
    act_raw = raw.get('active', True)
    active = act_raw.strip().lower() in ('1', 'true', 'yes', 'on') if isinstance(act_raw, str) else bool(act_raw)
    return {
        'id': iid,
        'kind': kind,
        'action': action,
        'title': title,
        'description': desc,
        'icon': icon,
        'cost': cost,
        'param_value': param_val,
        'style_key': style_key if action == 'unlock_rp_style' else '',
        'daily_limit': daily_limit,
        'requires_note': requires_note if kind == 'staff' else False,
        'note_placeholder': note_ph if kind == 'staff' else '',
        'active': active,
    }


def get_stars_config():
    """Carga la configuración completa de Estrellas, completando valores de fábrica si faltan claves."""
    raw = cstore._get_json(STARS_CONFIG_KEY, None)
    if not isinstance(raw, dict):
        return _default_stars_config()
    rules = _sanitize_rules(raw.get('rules'))
    ranks = _sanitize_ranks(raw.get('ranks'))

    raw_missions = raw.get('missions')
    if isinstance(raw_missions, list):
        missions = [m for m in (_sanitize_mission(x) for x in raw_missions) if m]
    else:
        missions = _default_missions()

    raw_shop = raw.get('shop_items')
    if isinstance(raw_shop, list):
        shop_items = [it for it in (_sanitize_shop_item(x) for x in raw_shop) if it]
    else:
        shop_items = _default_shop_items()

    return {
        'rules': rules,
        'ranks': ranks,
        'missions': missions,
        'shop_items': shop_items,
    }


def save_stars_config(cfg):
    sanitized = {
        'rules': _sanitize_rules(cfg.get('rules')),
        'ranks': _sanitize_ranks(cfg.get('ranks')),
        'missions': [m for m in (_sanitize_mission(x) for x in (cfg.get('missions') or [])) if m],
        'shop_items': [it for it in (_sanitize_shop_item(x) for x in (cfg.get('shop_items') or [])) if it],
    }
    cstore._set_json(STARS_CONFIG_KEY, sanitized)
    return sanitized


def update_stars_rules(updates):
    with cstore._locked_setting_tx(STARS_CONFIG_KEY):
        cfg = get_stars_config()
        merged = dict(cfg['rules'])
        if isinstance(updates, dict):
            merged.update(updates)
        cfg['rules'] = _sanitize_rules(merged)
        return save_stars_config(cfg)


def update_stars_ranks(ranks_list):
    with cstore._locked_setting_tx(STARS_CONFIG_KEY):
        cfg = get_stars_config()
        cfg['ranks'] = _sanitize_ranks(ranks_list)
        return save_stars_config(cfg)


def upsert_stars_mission(mission_data):
    with cstore._locked_setting_tx(STARS_CONFIG_KEY):
        cfg = get_stars_config()
        clean = _sanitize_mission(mission_data)
        if not clean:
            return None, "El título de la misión es obligatorio."
        missions = list(cfg['missions'])
        replaced = False
        for idx, m in enumerate(missions):
            if m['id'] == clean['id']:
                missions[idx] = clean
                replaced = True
                break
        if not replaced:
            if len(missions) >= 24:
                return None, "Máximo 24 misiones configuradas simultáneamente."
            missions.append(clean)
        cfg['missions'] = missions
        save_stars_config(cfg)
        return clean, ''


def toggle_stars_mission(mission_id):
    with cstore._locked_setting_tx(STARS_CONFIG_KEY):
        cfg = get_stars_config()
        for m in cfg['missions']:
            if m['id'] == str(mission_id):
                m['active'] = not bool(m.get('active', True))
                save_stars_config(cfg)
                return m
        return None


def delete_stars_mission(mission_id):
    with cstore._locked_setting_tx(STARS_CONFIG_KEY):
        cfg = get_stars_config()
        before = len(cfg['missions'])
        cfg['missions'] = [m for m in cfg['missions'] if m['id'] != str(mission_id)]
        if len(cfg['missions']) != before:
            save_stars_config(cfg)
            return True
        return False


def upsert_stars_shop_item(item_data):
    with cstore._locked_setting_tx(STARS_CONFIG_KEY):
        cfg = get_stars_config()
        items = list(cfg['shop_items'])
        existing = next((x for x in items if x['id'] == str(item_data.get('id') or '')), None)
        merged = dict(existing) if existing else {}
        merged.update(item_data)
        # Preserve original kind/action/style_key for built-in auto items so editing price/name never breaks behavior
        if existing and existing.get('kind') == 'auto':
            merged['kind'] = 'auto'
            merged['action'] = existing.get('action')
            if existing.get('style_key'):
                merged['style_key'] = existing.get('style_key')
        clean = _sanitize_shop_item(merged)
        if not clean:
            return None, "El nombre de la recompensa es obligatorio."
        replaced = False
        for idx, it in enumerate(items):
            if it['id'] == clean['id']:
                items[idx] = clean
                replaced = True
                break
        if not replaced:
            if len(items) >= 30:
                return None, "Máximo 30 recompensas en la tienda."
            items.append(clean)
        cfg['shop_items'] = items
        save_stars_config(cfg)
        return clean, ''


def toggle_stars_shop_item(item_id):
    with cstore._locked_setting_tx(STARS_CONFIG_KEY):
        cfg = get_stars_config()
        for it in cfg['shop_items']:
            if it['id'] == str(item_id):
                it['active'] = not bool(it.get('active', True))
                save_stars_config(cfg)
                return it
        return None


def delete_stars_shop_item(item_id):
    with cstore._locked_setting_tx(STARS_CONFIG_KEY):
        cfg = get_stars_config()
        target = next((x for x in cfg['shop_items'] if x['id'] == str(item_id)), None)
        if not target:
            return False, "Recompensa no encontrada."
        if target.get('kind') == 'auto':
            return False, "Los premios automáticos no se eliminan (puedes pausarlos con el interruptor)."
        cfg['shop_items'] = [it for it in cfg['shop_items'] if it['id'] != str(item_id)]
        save_stars_config(cfg)
        return True, ''


def reset_stars_config_section(section='all'):
    """Restaura valores predeterminados de una sección ('rules'|'ranks'|'missions'|'shop'|'all')."""
    with cstore._locked_setting_tx(STARS_CONFIG_KEY):
        cfg = get_stars_config()
        sec = str(section or 'all').strip().lower()
        if sec in ('all', 'rules'):
            cfg['rules'] = _default_rules()
        if sec in ('all', 'ranks'):
            cfg['ranks'] = _default_ranks()
        if sec in ('all', 'missions'):
            cfg['missions'] = _default_missions()
        if sec in ('all', 'shop', 'shop_items'):
            cfg['shop_items'] = _default_shop_items()
        return save_stars_config(cfg)


# ==============================================================================
# BILLETERAS, RANGOS Y PROGRESO POR IDOL
# ==============================================================================

def _today_key():
    return timezone.localtime(timezone.now()).strftime('%Y-%m-%d')


def _week_key():
    return cstore._current_week_key()


def _month_key():
    return cstore._current_act_month_key()


def is_eligible_idol(tg_id):
    """Solo Idols activas (no baneadas) acumulan Estrellas y canjean premios."""
    try:
        uid = int(tg_id)
    except (TypeError, ValueError):
        return False
    if uid <= 0:
        return False
    ur = UserRole.objects.filter(telegram_id=uid).first()
    if ur and ur.is_banned:
        return False
    if IdolProfile.objects.filter(telegram_user_id=uid).exists():
        return True
    return bool(ur and ur.role == 'idol')


def compute_rank_info(month_stars, ranks=None):
    r_list = ranks if isinstance(ranks, list) and ranks else get_stars_config()['ranks']
    ms = max(0, int(month_stars or 0))
    current = r_list[0]
    next_rank = None
    for idx, r in enumerate(r_list):
        if ms >= int(r.get('min_stars', 0)):
            current = r
            next_rank = r_list[idx + 1] if (idx + 1) < len(r_list) else None
        else:
            break
    if next_rank:
        span = max(1, int(next_rank['min_stars']) - int(current['min_stars']))
        prog = max(0, ms - int(current['min_stars']))
        pct = min(100, int(round((prog * 100.0) / span)))
        remaining = max(0, int(next_rank['min_stars']) - ms)
    else:
        pct = 100
        remaining = 0
    return {
        'id': current['id'],
        'name': current['name'],
        'icon': current['icon'],
        'label': f"{current['icon']} {current['name']}",
        'min_stars': int(current['min_stars']),
        'next_rank': next_rank,
        'next_label': f"{next_rank['icon']} {next_rank['name']}" if next_rank else 'Máximo rango',
        'next_min': int(next_rank['min_stars']) if next_rank else int(current['min_stars']),
        'progress_pct': pct,
        'remaining_to_next': remaining,
    }


def _default_wallet(uid):
    return {
        'tg_id': int(uid),
        'balance': 0,
        'month_key': _month_key(),
        'month_stars': 0,
        'total_earned': 0,
        'total_spent': 0,
        'day_key': _today_key(),
        'colabs_total': 0,
        'day_counts': {
            'rp_valid': 0,
            'rp_rewarded': 0,
            'posts_valid': 0,
            'posts_rewarded': 0,
            'colabs': 0,
            'colabs_rewarded': 0,
            'welcomes': 0,
            'welcomes_rewarded': 0,
            'chat_msgs': 0,
            'stars_earned': 0,
        },
        'week_key': _week_key(),
        'week_counts': {
            'rp_valid': 0,
            'posts_valid': 0,
            'colabs': 0,
            'welcomes': 0,
            'chat_msgs': 0,
        },
        'month_counts': {
            'rp_valid': 0,
            'posts_valid': 0,
            'colabs': 0,
            'welcomes': 0,
            'chat_msgs': 0,
        },
        'claimed_daily': {},     # {mission_id: day_key}
        'claimed_weekly': {},    # {mission_id: week_key}
        'shop_daily': {},        # {item_id: {'day': day_key, 'count': n}}
        'client_rp_ts': {},      # {str(client_uid): epoch_float}
        'colab_pair_ts': {},     # {str(partner_uid): epoch_float}
        'unlocked_styles': [],   # ['starlight', ...]
        'seen_events': [],       # últimos 80 event_ids idempotentes
        'history': [],           # últimos 25 movimientos
        'updated_at': cstore._now_iso(),
    }


def _auto_claim_completed_missions_in_wallet(w, cfg, only_period=None, add_to_month_stars=True, count_in_today_stars=True):
    """
    Acredita automáticamente dentro de `w` cualquier misión activa que ya haya alcanzado su meta
    y aún no esté reclamada en el periodo actual de `w`.
    Devuelve lista de tuplas [(title, reward, period), ...].
    """
    if not isinstance(w, dict) or not isinstance(cfg, dict):
        return []
    rules = cfg.get('rules') or {}
    if not rules.get('enabled', True) or not rules.get('auto_claim_missions', True):
        return []

    if not isinstance(w.get('claimed_daily'), dict):
        w['claimed_daily'] = {}
    if not isinstance(w.get('claimed_weekly'), dict):
        w['claimed_weekly'] = {}
    if not isinstance(w.get('day_counts'), dict):
        w['day_counts'] = {}
    if not isinstance(w.get('week_counts'), dict):
        w['week_counts'] = {}

    claimed_now = []
    for m in (cfg.get('missions') or []):
        if not isinstance(m, dict) or not m.get('active', True):
            continue
        p = m.get('period', 'daily')
        if only_period and p != only_period:
            continue
        mp = _mission_progress_for_wallet(w, m)
        if not mp['can_claim']:
            continue
        reward = max(0, int(m.get('reward_stars', 0) or 0))
        if p == 'daily':
            w['claimed_daily'][m['id']] = w.get('day_key') or _today_key()
        else:
            w['claimed_weekly'][m['id']] = w.get('week_key') or _week_key()
        if reward > 0:
            w['balance'] = max(0, int(w.get('balance', 0))) + reward
            if add_to_month_stars:
                w['month_stars'] = max(0, int(w.get('month_stars', 0))) + reward
            w['total_earned'] = max(0, int(w.get('total_earned', 0))) + reward
            if count_in_today_stars:
                w['day_counts']['stars_earned'] = int(w['day_counts'].get('stars_earned', 0)) + reward
            _append_history(w, reward, f"Misión completada: {m['title']}", kind='mission')
            claimed_now.append((m['title'], reward, p))
    return claimed_now


def _notify_auto_claimed_missions_dm(uid, claimed_list, balance, promoted_rank=None):
    """Envía un DM limpio y único a la Idol cuando una o más misiones se acreditan automáticamente."""
    if not claimed_list and not promoted_rank:
        return
    lines = []
    if len(claimed_list) == 1:
        t0, r0, _p0 = claimed_list[0]
        lines.append("🎯✨ <b>¡Misión completada automáticamente!</b>")
        lines.append(f"✅ <b>{py_html.escape(t0)}</b> — <b>+{r0} ⭐</b>")
        lines.append(f"💫 Saldo actual: <b>{int(balance)} ⭐</b>")
    elif len(claimed_list) > 1:
        tot_r = sum(int(x[1]) for x in claimed_list)
        lines.append("🎯✨ <b>¡Misiones completadas automáticamente!</b>")
        for t_i, r_i, _p_i in claimed_list:
            lines.append(f"• ✅ <b>{py_html.escape(t_i)}</b> (+{r_i} ⭐)")
        lines.append(f"💫 Total sumado: <b>+{tot_r} ⭐</b> · Saldo actual: <b>{int(balance)} ⭐</b>")
    if promoted_rank:
        if lines:
            lines.append("")
        lines.append(
            f"✨ <b>¡Subiste de Rango Mensual en Celestia!</b>\n"
            f"Tu nueva insignia es <b>{py_html.escape(promoted_rank['label'])}</b>."
        )
    if lines:
        _notify_idol_dm_silent(uid, "\n".join(lines))


def _normalize_wallet_periods(w, cfg=None, rescue_out=None):
    if not isinstance(w, dict):
        return _default_wallet(0)
    dk = _today_key()
    wk = _week_key()
    mk = _month_key()
    prev_mk = w.get('month_key')
    prev_dk = w.get('day_key')
    prev_wk = w.get('week_key')

    if not isinstance(w.get('claimed_daily'), dict):
        w['claimed_daily'] = {}
    if not isinstance(w.get('claimed_weekly'), dict):
        w['claimed_weekly'] = {}

    # Antes de reiniciar contadores por cambio de día o semana, rescatar misiones cumplidas sin reclamar
    if isinstance(cfg, dict) and cfg.get('rules', {}).get('enabled', True) and cfg.get('rules', {}).get('auto_claim_missions', True):
        same_month_for_rescue = (prev_mk == mk)
        if prev_dk and prev_dk != dk and isinstance(w.get('day_counts'), dict):
            rescued_d = _auto_claim_completed_missions_in_wallet(
                w, cfg, only_period='daily', add_to_month_stars=same_month_for_rescue, count_in_today_stars=False
            )
            if rescued_d and isinstance(rescue_out, list):
                rescue_out.extend(rescued_d)
        if prev_wk and prev_wk != wk and isinstance(w.get('week_counts'), dict):
            rescued_w = _auto_claim_completed_missions_in_wallet(
                w, cfg, only_period='weekly', add_to_month_stars=same_month_for_rescue, count_in_today_stars=False
            )
            if rescued_w and isinstance(rescue_out, list):
                rescue_out.extend(rescued_w)

    if prev_mk != mk:
        w['month_key'] = mk
        w['month_stars'] = 0
        w['month_counts'] = {'rp_valid': 0, 'posts_valid': 0, 'colabs': 0, 'welcomes': 0, 'chat_msgs': 0}
    w['colabs_total'] = max(0, int(w.get('colabs_total', 0)))
    if not isinstance(w.get('colab_pair_ts'), dict):
        w['colab_pair_ts'] = {}
    if w.get('day_key') != dk:
        w['day_key'] = dk
        w['day_counts'] = {
            'rp_valid': 0, 'rp_rewarded': 0, 'posts_valid': 0,
            'posts_rewarded': 0, 'colabs': 0, 'colabs_rewarded': 0,
            'welcomes': 0, 'welcomes_rewarded': 0,
            'chat_msgs': 0, 'stars_earned': 0,
        }
    else:
        dc = w.get('day_counts') if isinstance(w.get('day_counts'), dict) else {}
        for k in ('rp_valid', 'rp_rewarded', 'posts_valid', 'posts_rewarded', 'colabs', 'colabs_rewarded', 'welcomes', 'welcomes_rewarded', 'chat_msgs', 'stars_earned'):
            dc[k] = int(dc.get(k, 0))
        w['day_counts'] = dc
    if w.get('week_key') != wk:
        w['week_key'] = wk
        w['week_counts'] = {'rp_valid': 0, 'posts_valid': 0, 'colabs': 0, 'welcomes': 0, 'chat_msgs': 0}
    else:
        wc = w.get('week_counts') if isinstance(w.get('week_counts'), dict) else {}
        for k in ('rp_valid', 'posts_valid', 'colabs', 'welcomes', 'chat_msgs'):
            wc[k] = int(wc.get(k, 0))
        w['week_counts'] = wc

    mc_raw = w.get('month_counts')
    if not isinstance(mc_raw, dict):
        mc = {'rp_valid': 0, 'posts_valid': 0, 'colabs': 0, 'welcomes': 0, 'chat_msgs': 0}
        if prev_mk == mk and w.get('week_key') == wk:
            for k in ('rp_valid', 'posts_valid', 'colabs', 'welcomes', 'chat_msgs'):
                mc[k] = int(w['week_counts'].get(k, 0))
        w['month_counts'] = mc
    else:
        for k in ('rp_valid', 'posts_valid', 'colabs', 'welcomes', 'chat_msgs'):
            mc_raw[k] = int(mc_raw.get(k, 0))
        w['month_counts'] = mc_raw

    w['balance'] = max(0, int(w.get('balance', 0)))
    w['month_stars'] = max(0, int(w.get('month_stars', 0)))
    w['total_earned'] = max(0, int(w.get('total_earned', 0)))
    w['total_spent'] = max(0, int(w.get('total_spent', 0)))
    if not isinstance(w.get('shop_daily'), dict):
        w['shop_daily'] = {}
    if not isinstance(w.get('client_rp_ts'), dict):
        w['client_rp_ts'] = {}
    if not isinstance(w.get('unlocked_styles'), list):
        w['unlocked_styles'] = []
    if not isinstance(w.get('seen_events'), list):
        w['seen_events'] = []
    if not isinstance(w.get('history'), list):
        w['history'] = []
    return w


def _load_wallets():
    raw = cstore._get_json(STARS_WALLETS_KEY, {})
    return raw if isinstance(raw, dict) else {}


def _save_wallets(wallets):
    cstore._set_json(STARS_WALLETS_KEY, wallets)


def _append_history(w, delta, label, kind='earn'):
    hist = list(w.get('history') or [])
    now_loc = timezone.localtime(timezone.now())
    hist.insert(0, {
        'delta': int(delta),
        'label': str(label or '')[:90],
        'kind': kind,
        'date': now_loc.strftime('%d/%m %H:%M'),
        'month_key': now_loc.strftime('%Y-%m'),
    })
    w['history'] = hist[:25]


def _log_star_audit(uid, action_code, details_txt):
    try:
        from core.models import AdminAuditLog
        AdminAuditLog.objects.create(
            admin_tg_id=int(uid or 0),
            action=str(action_code)[:50],
            target_tg_id=int(uid or 0),
            details=str(details_txt)[:400],
        )
    except Exception:
        pass


def _notify_idol_dm_silent(tg_id, text):
    """Envía aviso únicamente por chat privado (DM) a la Idol, jamás al grupo."""
    try:
        from core.telegram_notify import send_telegram_msg
        send_telegram_msg(chat_id=int(tg_id), text=text)
    except Exception:
        pass


def get_unlocked_rp_styles(tg_id):
    """Devuelve el conjunto de estilos VIP /disponible desbloqueados por una Idol."""
    try:
        uid_s = str(int(tg_id))
    except (TypeError, ValueError):
        return set()
    wallets = _load_wallets()
    w = wallets.get(uid_s)
    if not isinstance(w, dict):
        return set()
    return {str(s).strip().lower() for s in (w.get('unlocked_styles') or []) if s}


def _mission_progress_for_wallet(w, mission):
    period = mission.get('period', 'daily')
    metric = mission.get('metric', 'rp_valid')
    target = max(1, int(mission.get('target', 1)))
    counts = w['day_counts'] if period == 'daily' else w['week_counts']
    if metric == 'presence':
        msgs = int(counts.get('chat_msgs', 0))
        wlcs = int(counts.get('welcomes', 0))
        if wlcs >= 1:
            current = target
        else:
            current = min(target, msgs)
    elif metric == 'colab_valid':
        current = int(counts.get('colabs', 0))
    else:
        current = int(counts.get(metric, 0))
    dk = w['day_key']
    wk = w['week_key']
    if period == 'daily':
        claimed = (w['claimed_daily'].get(mission['id']) == dk)
    else:
        claimed = (w['claimed_weekly'].get(mission['id']) == wk)
    completed = current >= target
    pct = min(100, int(round((min(current, target) * 100.0) / target)))
    return {
        'id': mission['id'],
        'period': period,
        'title': mission['title'],
        'description': mission['description'],
        'metric': metric,
        'metric_label': MISSION_METRIC_LABELS.get(metric, metric),
        'current': min(current, target),
        'raw_current': current,
        'target': target,
        'reward_stars': int(mission['reward_stars']),
        'completed': completed,
        'claimed': claimed,
        'can_claim': completed and (not claimed),
        'pct': pct,
    }


def get_idol_stars_profile(tg_id):
    """Devuelve estado completo de Estrellas, rango, misiones y saldo de una Idol (auto-acreditando misiones cumplidas si está activo)."""
    uid = int(tg_id)
    cfg = get_stars_config()
    wallets = _load_wallets()
    raw_w = wallets.get(str(uid))
    auto_on = bool(cfg['rules'].get('enabled', True) and cfg['rules'].get('auto_claim_missions', True))

    # Si tiene misiones ya cumplidas sin reclamar (p. ej. previas a la actualización o por cambio de día/semana), acreditarlas al instante
    if auto_on and isinstance(raw_w, dict) and is_eligible_idol(uid):
        test_rescue = []
        w_preview = _normalize_wallet_periods(copy.deepcopy(raw_w), cfg=cfg, rescue_out=test_rescue)
        has_pending = bool(test_rescue) or any(
            m.get('active', True) and _mission_progress_for_wallet(w_preview, m)['can_claim']
            for m in cfg['missions']
        )
        if has_pending:
            promoted_r = None
            claimed_all = []
            new_bal = 0
            with cstore._locked_setting_tx(STARS_WALLETS_KEY):
                wallets_tx = _load_wallets()
                w_tx = wallets_tx.get(str(uid)) or _default_wallet(uid)
                old_r = compute_rank_info(int(w_tx.get('month_stars', 0)), cfg['ranks'])
                w_tx = _normalize_wallet_periods(w_tx, cfg=cfg, rescue_out=claimed_all)
                claimed_all.extend(_auto_claim_completed_missions_in_wallet(w_tx, cfg))
                if claimed_all:
                    new_r = compute_rank_info(w_tx['month_stars'], cfg['ranks'])
                    if new_r['min_stars'] > old_r['min_stars']:
                        promoted_r = new_r
                    w_tx['updated_at'] = cstore._now_iso()
                    wallets_tx[str(uid)] = w_tx
                    _save_wallets(wallets_tx)
                    new_bal = w_tx['balance']
                w = copy.deepcopy(w_tx)
            if claimed_all or promoted_r:
                _notify_auto_claimed_missions_dm(uid, claimed_all, new_bal, promoted_rank=promoted_r)
        else:
            w = w_preview
    else:
        w = _normalize_wallet_periods(copy.deepcopy(raw_w or _default_wallet(uid)))

    rank = compute_rank_info(w['month_stars'], cfg['ranks'])

    daily_missions = []
    weekly_missions = []
    claimable_count = 0
    for m in cfg['missions']:
        if not m.get('active', True):
            continue
        mp = _mission_progress_for_wallet(w, m)
        if mp['can_claim']:
            claimable_count += 1
        if m['period'] == 'daily':
            daily_missions.append(mp)
        else:
            weekly_missions.append(mp)

    return {
        'tg_id': uid,
        'enabled': bool(cfg['rules'].get('enabled', True)),
        'auto_claim_missions': bool(cfg['rules'].get('auto_claim_missions', True)),
        'balance': w['balance'],
        'month_stars': w['month_stars'],
        'month_key': w['month_key'],
        'month_label': cstore._format_month_label_es(w['month_key']),
        'total_earned': w['total_earned'],
        'total_spent': w['total_spent'],
        'rank': rank,
        'day_counts': dict(w['day_counts']),
        'week_counts': dict(w['week_counts']),
        'daily_missions': daily_missions,
        'weekly_missions': weekly_missions,
        'claimable_count': claimable_count,
        'unlocked_styles': list(w['unlocked_styles']),
        'history': list(w['history']),
    }


def get_all_idol_ranks_map():
    """Mapa rápido {tg_id_int: rank_dict} para mostrar insignias en el Catálogo de Idols."""
    cfg = get_stars_config()
    wallets = _load_wallets()
    mk = _month_key()
    out = {}
    for k, raw in wallets.items():
        try:
            uid = int(k)
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        ms = int(raw.get('month_stars', 0)) if raw.get('month_key') == mk else 0
        out[uid] = compute_rank_info(ms, cfg['ranks'])
    return out


# ==============================================================================
# MOTOR AUTOMÁTICO DE ACREDITACIÓN (ATÓMICO + IDEMPOTENTE + ANTI-TRAMPAS)
# ==============================================================================

def _credit_stars_tx(uid, stars_delta, label, event_id='', count_increments=None, client_cooldown_uid=None):
    """
    Aplica atómicamente Estrellas y/o contadores de misión a una Idol elegible.
    Devuelve (credited_stars, new_rank_if_promoted_or_None).
    """
    if not is_eligible_idol(uid):
        return 0, None
    cfg = get_stars_config()
    if not cfg['rules'].get('enabled', True):
        return 0, None

    uid_str = str(int(uid))
    promoted_rank = None
    credited = 0
    auto_claimed = []
    final_balance = 0

    with cstore._locked_setting_tx(STARS_WALLETS_KEY):
        wallets = _load_wallets()
        raw_w = wallets.get(uid_str) or _default_wallet(uid)
        old_rank = compute_rank_info(int(raw_w.get('month_stars', 0)) if raw_w.get('month_key') == _month_key() else 0, cfg['ranks'])
        w = _normalize_wallet_periods(raw_w, cfg=cfg, rescue_out=auto_claimed)
        if event_id and event_id in w['seen_events']:
            if auto_claimed:
                w['updated_at'] = cstore._now_iso()
                wallets[uid_str] = w
                _save_wallets(wallets)
                final_balance = w['balance']
            return 0, None

        if isinstance(count_increments, dict):
            for k_d, v_d in (count_increments.get('day') or {}).items():
                w['day_counts'][k_d] = int(w['day_counts'].get(k_d, 0)) + int(v_d)
            for k_w, v_w in (count_increments.get('week') or {}).items():
                w['week_counts'][k_w] = int(w['week_counts'].get(k_w, 0)) + int(v_w)
                if k_w in w['month_counts']:
                    w['month_counts'][k_w] = int(w['month_counts'].get(k_w, 0)) + int(v_w)

        if client_cooldown_uid:
            now_ts = timezone.now().timestamp()
            w['client_rp_ts'][str(int(client_cooldown_uid))] = now_ts
            # Limpiar entradas viejas > 48h
            cutoff = now_ts - 48 * 3600
            w['client_rp_ts'] = {ck: cv for ck, cv in w['client_rp_ts'].items() if float(cv or 0) >= cutoff}

        amt = max(0, int(stars_delta or 0))
        if amt > 0:
            w['balance'] += amt
            w['month_stars'] += amt
            w['total_earned'] += amt
            w['day_counts']['stars_earned'] = int(w['day_counts'].get('stars_earned', 0)) + amt
            _append_history(w, amt, label, kind='earn')
            credited = amt

        if event_id:
            w['seen_events'].append(event_id)
            w['seen_events'] = w['seen_events'][-80:]

        # Acreditación automática de misiones que acaban de alcanzar su meta
        auto_claimed.extend(_auto_claim_completed_missions_in_wallet(w, cfg))

        new_rank = compute_rank_info(w['month_stars'], cfg['ranks'])
        if (credited > 0 or auto_claimed) and new_rank['min_stars'] > old_rank['min_stars']:
            promoted_rank = new_rank

        final_balance = w['balance']
        w['updated_at'] = cstore._now_iso()
        wallets[uid_str] = w
        _save_wallets(wallets)

    if auto_claimed or promoted_rank:
        _notify_auto_claimed_missions_dm(uid, auto_claimed, final_balance, promoted_rank=promoted_rank)
    return credited, promoted_rank


def award_rp_completion_stars(session_dict):
    """Acredita Estrellas y progreso de misión al completar un rol verificado."""
    if not isinstance(session_dict, dict):
        return 0
    idol_uid = int(session_dict.get('idol_tg_id') or 0)
    client_uid = int(session_dict.get('client_tg_id') or 0)
    sid = str(session_dict.get('id') or '').strip()
    if not idol_uid or not sid or idol_uid == client_uid:
        return 0
    if not is_eligible_idol(idol_uid):
        return 0

    cfg = get_stars_config()
    rules = cfg['rules']
    if not rules.get('enabled', True):
        return 0

    dur_secs = int(session_dict.get('duration_seconds') or 0)
    dur_mins = dur_secs / 60.0
    if dur_mins < int(rules['rp_min_minutes']):
        return 0

    # Evaluar tope diario y cooldown de mismo cliente dentro de estado actual
    wallets = _load_wallets()
    w_snap = _normalize_wallet_periods(copy.deepcopy(wallets.get(str(idol_uid)) or _default_wallet(idol_uid)))
    event_id = f"rp:{sid}"
    if event_id in w_snap['seen_events']:
        return 0

    cd_min = int(rules.get('rp_same_client_cooldown_min', 120))
    now_ts = timezone.now().timestamp()
    last_ts = float(w_snap['client_rp_ts'].get(str(client_uid), 0) or 0) if client_uid else 0
    in_client_cooldown = bool(client_uid and cd_min > 0 and (now_ts - last_ts) < (cd_min * 60))

    daily_cap = int(rules.get('rp_daily_cap', 3))
    under_cap = (w_snap['day_counts']['rp_rewarded'] < daily_cap) if daily_cap > 0 else False

    if in_client_cooldown:
        # En cooldown mismo cliente: no premia estrellas ni suma a misión anti-farmeo
        return 0

    stars_amt = 0
    if under_cap:
        stars_amt = int(rules['stars_rp_long']) if dur_mins >= int(rules['rp_long_minutes']) else int(rules['stars_rp_short'])

    inc = {
        'day': {'rp_valid': 1, 'rp_rewarded': 1 if stars_amt > 0 else 0},
        'week': {'rp_valid': 1},
    }
    stage = (session_dict.get('idol_stage_name') or 'Idol').strip()
    mins_int = max(1, int(round(dur_mins)))
    credited, _ = _credit_stars_tx(
        idol_uid,
        stars_delta=stars_amt,
        label=f"Rol completado ({stage} · {mins_int} min)",
        event_id=event_id,
        count_increments=inc,
        client_cooldown_uid=client_uid,
    )
    duo_uid = int(session_dict.get('duo_partner_uid') or 0)
    if duo_uid and duo_uid != idol_uid and duo_uid != client_uid and is_eligible_idol(duo_uid):
        wallets_d = _load_wallets()
        wd_snap = _normalize_wallet_periods(copy.deepcopy(wallets_d.get(str(duo_uid)) or _default_wallet(duo_uid)))
        last_d_ts = float(wd_snap['client_rp_ts'].get(str(client_uid), 0) or 0) if client_uid else 0
        in_d_cd = bool(client_uid and cd_min > 0 and (now_ts - last_d_ts) < (cd_min * 60))
        if not in_d_cd:
            under_d = (wd_snap['day_counts']['rp_rewarded'] < daily_cap) if daily_cap > 0 else False
            base_duo = int(rules['stars_rp_long']) if dur_mins >= int(rules['rp_long_minutes']) else int(rules['stars_rp_short'])
            stars_d = base_duo if under_d else 0
            inc_d = {
                'day': {'rp_valid': 1, 'rp_rewarded': 1 if stars_d > 0 else 0},
                'week': {'rp_valid': 1},
            }
            _credit_stars_tx(
                duo_uid,
                stars_delta=stars_d,
                label=f"Rol en Dúo ({mins_int} min)",
                event_id=f"{event_id}:duo:{duo_uid}",
                count_increments=inc_d,
                client_cooldown_uid=client_uid,
            )
    return credited


def award_rp_rating_stars(session_dict, score):
    """Acredita bonus de Estrellas si la calificación del rol alcanza la nota mínima configurada."""
    if not isinstance(session_dict, dict):
        return 0
    idol_uid = int(session_dict.get('idol_tg_id') or 0)
    sid = str(session_dict.get('id') or '').strip()
    if not idol_uid or not sid or not is_eligible_idol(idol_uid):
        return 0
    cfg = get_stars_config()
    rules = cfg['rules']
    if not rules.get('enabled', True):
        return 0
    dur_mins = int(session_dict.get('duration_seconds') or 0) / 60.0
    if dur_mins < int(rules['rp_min_minutes']):
        return 0
    if int(score or 0) < int(rules['rp_review_min_score']):
        return 0
    bonus = int(rules.get('stars_rp_review', 15))
    if bonus <= 0:
        return 0
    credited, _ = _credit_stars_tx(
        idol_uid,
        stars_delta=bonus,
        label=f"Bonus reseña alta ({int(score)}/10)",
        event_id=f"rprev:{sid}",
    )
    return credited


def award_hashtag_post_stars(tg_id, raw_text, counted_tags, has_media=False, media_group_id='', msg_id=None):
    """Acredita Estrellas por un post válido (#Ig/#Of/#Hot/#Antojo) deduplicado por álbum/mensaje."""
    if not tg_id or not counted_tags:
        return 0
    uid = int(tg_id)
    if not is_eligible_idol(uid):
        return 0
    cfg = get_stars_config()
    rules = cfg['rules']
    if not rules.get('enabled', True):
        return 0

    # Validar contenido mínimo si no lleva foto/video (permite #Antojo texto libre igual que el rastreador de posts)
    has_antojo_tag = any(str(t or '').strip().lower() == 'antojo' for t in (counted_tags or []))
    if not has_media and not has_antojo_tag:
        stripped = re.sub(r'#[A-Za-z0-9_áéíóúñÁÉÍÓÚÑ]+', '', str(raw_text or '')).strip()
        min_len_eff = min(12, int(rules.get('post_min_text_len', 15)))
        if len(stripped) < min_len_eff:
            return 0

    ev_key = f"post:mg:{media_group_id}" if media_group_id else (f"post:msg:{msg_id}" if msg_id else f"post:u:{uuid.uuid4().hex[:8]}")

    wallets = _load_wallets()
    w_snap = _normalize_wallet_periods(copy.deepcopy(wallets.get(str(uid)) or _default_wallet(uid)))
    if ev_key in w_snap['seen_events']:
        return 0

    cap = int(rules.get('post_daily_cap', 2))
    under_cap = (w_snap['day_counts']['posts_rewarded'] < cap) if cap > 0 else False
    stars_amt = int(rules.get('stars_post', 15)) if under_cap else 0

    tag_str = ', '.join(f"#{t.capitalize()}" for t in counted_tags[:2])
    inc = {
        'day': {'posts_valid': 1, 'posts_rewarded': 1 if stars_amt > 0 else 0},
        'week': {'posts_valid': 1},
    }
    credited, _ = _credit_stars_tx(
        uid,
        stars_delta=stars_amt,
        label=f"Post publicado ({tag_str})",
        event_id=ev_key,
        count_increments=inc,
    )
    return credited


def _format_colab_names_es(labels):
    clean = [str(x).strip()[:40] for x in (labels or []) if str(x or '').strip()]
    if not clean:
        return 'otra Idol'
    if len(clean) == 1:
        return clean[0]
    if len(clean) == 2:
        return f"{clean[0]} y {clean[1]}"
    return ", ".join(clean[:-1]) + f" y {clean[-1]}"


def award_colab_post_stars(
    author_uid,
    partner_uid=None,
    raw_text='',
    has_media=False,
    media_group_id='',
    msg_id=None,
    author_label='',
    partner_label='',
    partners=None,
    colab_tags=None,
):
    """Acredita Estrellas a la autora y a TODAS las Idols mencionadas en un #Colab (2, 3 o más Idols).
    Devuelve (handled_bool, stars_author, total_stars_partners).
    """
    if not author_uid:
        return False, 0, 0
    uid_a = int(author_uid)
    if not is_eligible_idol(uid_a):
        return False, 0, 0

    raw_partners = []
    if partners:
        for item in partners:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                raw_partners.append((item[0], item[1]))
            elif isinstance(item, dict) and item.get('uid'):
                raw_partners.append((item.get('uid'), item.get('label') or ''))
            else:
                raw_partners.append((item, ''))
    elif partner_uid:
        raw_partners.append((partner_uid, partner_label))

    clean_partners = []
    seen_p = set()
    for p_uid_raw, p_lbl_raw in raw_partners:
        try:
            uid_p = int(p_uid_raw or 0)
        except (TypeError, ValueError):
            uid_p = 0
        if not uid_p or uid_p == uid_a or uid_p in seen_p:
            continue
        if not is_eligible_idol(uid_p):
            continue
        seen_p.add(uid_p)
        clean_partners.append((uid_p, (str(p_lbl_raw or '').strip() or f"Idol {uid_p}")[:40]))
        if len(clean_partners) >= 6:
            break

    if not clean_partners:
        return False, 0, 0

    cfg = get_stars_config()
    rules = cfg['rules']
    if not rules.get('enabled', True):
        return False, 0, 0
    if not has_media:
        stripped = re.sub(r'#[A-Za-z0-9_áéíóúñÁÉÍÓÚÑ]+|@[A-Za-z0-9_]+', '', str(raw_text or '')).strip()
        if len(stripped) < int(rules.get('post_min_text_len', 15)):
            return False, 0, 0

    base_ev = f"mg:{media_group_id}" if media_group_id else (f"msg:{msg_id}" if msg_id else f"u:{uuid.uuid4().hex[:8]}")
    ev_a = f"colab:a:{base_ev}"
    legacy_ev_b = f"colab:b:{base_ev}"

    now_ts = timezone.now().timestamp()
    pair_cd_sec = int(rules.get('colab_pair_cooldown_min', 120)) * 60
    cap = int(rules.get('colab_daily_cap', 2))
    colab_amt = int(rules.get('stars_colab', 25))

    a_lbl = (str(author_label or '').strip() or f"Idol {uid_a}")[:40]
    all_partner_labels = [lbl for _, lbl in clean_partners]

    def _apply_colab_wallet(w_obj, stars_delta, ev_id, other_uids, label_txt, record_cooldown=True):
        old_rank = compute_rank_info(w_obj['month_stars'], cfg['ranks'])
        w_obj['seen_events'].append(ev_id)
        w_obj['seen_events'] = w_obj['seen_events'][-80:]
        w_obj['colabs_total'] = int(w_obj.get('colabs_total', 0)) + 1
        w_obj['day_counts']['colabs'] += 1
        w_obj['day_counts']['posts_valid'] += 1
        w_obj['week_counts']['colabs'] += 1
        w_obj['week_counts']['posts_valid'] += 1
        w_obj['month_counts']['colabs'] += 1
        w_obj['month_counts']['posts_valid'] += 1
        if stars_delta > 0:
            w_obj['day_counts']['colabs_rewarded'] += 1
            w_obj['day_counts']['posts_rewarded'] += 1
            w_obj['day_counts']['stars_earned'] += stars_delta
            w_obj['balance'] += stars_delta
            w_obj['month_stars'] += stars_delta
            w_obj['total_earned'] += stars_delta
            _append_history(w_obj, stars_delta, label_txt, kind='earn')
        if record_cooldown and other_uids:
            cpt = dict(w_obj.get('colab_pair_ts') or {})
            for o_uid in other_uids:
                cpt[str(o_uid)] = now_ts
            if len(cpt) > 40:
                top_p = sorted(cpt.items(), key=lambda kv: kv[1], reverse=True)[:40]
                cpt = dict(top_p)
            w_obj['colab_pair_ts'] = cpt
        w_obj['updated_at'] = cstore._now_iso()
        ac_missions = _auto_claim_completed_missions_in_wallet(w_obj, cfg)
        new_rank = compute_rank_info(w_obj['month_stars'], cfg['ranks'])
        return old_rank, new_rank, ac_missions

    dm_notifications = []
    credited_partner_uids = []
    stars_a = 0
    total_partners_stars = 0
    any_change = False

    with cstore._locked_setting_tx(STARS_WALLETS_KEY):
        wallets = _load_wallets()
        rescued_a = []
        wa = _normalize_wallet_periods(copy.deepcopy(wallets.get(str(uid_a)) or _default_wallet(uid_a)), cfg=cfg, rescue_out=rescued_a)
        author_seen = ev_a in wa['seen_events']

        partner_states = []
        any_pair_ok = False
        author_pair_ts = wa.get('colab_pair_ts') or {}
        for uid_p, lbl_p in clean_partners:
            rescued_p = []
            wp = _normalize_wallet_periods(copy.deepcopy(wallets.get(str(uid_p)) or _default_wallet(uid_p)), cfg=cfg, rescue_out=rescued_p)
            ev_p = f"colab:p:{uid_p}:{base_ev}"
            p_seen = (ev_p in wp['seen_events']) or (legacy_ev_b in wp['seen_events'])
            last_ts_a = float(author_pair_ts.get(str(uid_p), 0) or 0)
            last_ts_p = float((wp.get('colab_pair_ts') or {}).get(str(uid_a), 0) or 0)
            last_pair_ts = max(last_ts_a, last_ts_p)
            pair_ok_p = (pair_cd_sec <= 0) or ((now_ts - last_pair_ts) >= pair_cd_sec)
            if not p_seen and pair_ok_p:
                any_pair_ok = True
            partner_states.append((uid_p, lbl_p, wp, ev_p, p_seen, pair_ok_p, rescued_p))

        if author_seen and all(ps[4] for ps in partner_states):
            return True, 0, 0

        if not author_seen:
            stars_a = colab_amt if (any_pair_ok and cap > 0 and wa['day_counts']['colabs_rewarded'] < cap) else 0
            a_with_str = _format_colab_names_es(all_partner_labels)
            cd_targets_a = [uid_p for uid_p, _, _, _, p_seen, p_ok, _ in partner_states if (not p_seen and p_ok)]
            old_ra, new_ra, ac_a = _apply_colab_wallet(
                wa,
                stars_a,
                ev_a,
                cd_targets_a,
                f"Antojo #Colab con {a_with_str}"[:85],
                record_cooldown=bool(cd_targets_a),
            )
            ac_a = list(rescued_a) + list(ac_a)
            wallets[str(uid_a)] = wa
            any_change = True
            if stars_a > 0 or ac_a:
                dm_notifications.append((uid_a, stars_a, a_with_str, old_ra, new_ra, wa['balance'], ac_a))

        for uid_p, lbl_p, wp, ev_p, p_seen, pair_ok_p, rescued_p in partner_states:
            if p_seen:
                continue
            stars_p = colab_amt if (pair_ok_p and cap > 0 and wp['day_counts']['colabs_rewarded'] < cap) else 0
            others_for_p = [a_lbl] + [olbl for ouid, olbl in clean_partners if ouid != uid_p]
            p_with_str = _format_colab_names_es(others_for_p)
            old_rp, new_rp, ac_p = _apply_colab_wallet(
                wp,
                stars_p,
                ev_p,
                [uid_a] if pair_ok_p else [],
                f"Antojo #Colab con {p_with_str}"[:85],
                record_cooldown=pair_ok_p,
            )
            ac_p = list(rescued_p) + list(ac_p)
            wallets[str(uid_p)] = wp
            credited_partner_uids.append(uid_p)
            total_partners_stars += stars_p
            any_change = True
            if stars_p > 0 or ac_p:
                dm_notifications.append((uid_p, stars_p, p_with_str, old_rp, new_rp, wp['balance'], ac_p))

        if any_change:
            _save_wallets(wallets)

    for target_u, s_amt, other_lbl, o_r, n_r, w_tot, ac_list in dm_notifications:
        msg_lines = []
        if s_amt > 0:
            msg_lines.append(f"🤝✨ <b>+{s_amt} ⭐ por #Colab</b> con <b>{py_html.escape(other_lbl)}</b>")
        for m_t, m_r, _m_p in (ac_list or []):
            msg_lines.append(f"🎯 <b>Misión completada:</b> {py_html.escape(m_t)} (<b>+{m_r} ⭐</b>)")
        msg_lines.append(f"💫 Saldo actual: <b>{w_tot} ⭐</b>")
        if n_r['id'] != o_r['id'] and n_r['min_stars'] > o_r['min_stars']:
            msg_lines.append(f"🎊 <b>¡Subiste de rango mensual!</b> Ahora eres {n_r['icon']} <b>{py_html.escape(n_r['name'])}</b>")
        _notify_idol_dm_silent(target_u, "\n".join(msg_lines))

    post_tags_for_colab = []
    if colab_tags:
        for ct in colab_tags:
            ct_l = str(ct or '').strip().lower()
            if ct_l in ('ig', 'of', 'hot', 'antojo') and ct_l not in post_tags_for_colab:
                post_tags_for_colab.append(ct_l)
    if not post_tags_for_colab:
        post_tags_for_colab = cstore.extract_post_hashtags(raw_text) or ['antojo']
    colab_tags_text = ' '.join(f'#{t}' for t in post_tags_for_colab)
    colab_rec_uids = []
    if any_change:
        colab_rec_uids.append(uid_a)
    for uid_p in credited_partner_uids:
        if uid_p not in colab_rec_uids:
            colab_rec_uids.append(uid_p)
    for rec_u in colab_rec_uids:
        try:
            cstore.record_hashtag_posts(
                rec_u,
                colab_tags_text,
                media_group_id=media_group_id,
                msg_id=msg_id,
                fallback_tags=post_tags_for_colab,
            )
        except Exception:
            pass

    for uid_p in credited_partner_uids:
        try:
            cstore.record_group_activity(uid_p, is_group_msg=False)
        except Exception:
            pass

    all_uids = [uid_a] + [uid_p for uid_p, _ in clean_partners]
    for i in range(len(all_uids)):
        for j in range(i + 1, len(all_uids)):
            try:
                cstore.increment_subunit_colab_if_pair(all_uids[i], all_uids[j])
            except Exception:
                pass
    return True, stars_a, total_partners_stars


def get_all_idol_colab_counts():
    """Devuelve {tg_id: colabs_total} para medallas e indicadores del Catálogo."""
    wallets = _load_wallets()
    out = {}
    for k, w in wallets.items():
        if str(k).isdigit() and isinstance(w, dict):
            out[int(k)] = int(w.get('colabs_total', 0))
    return out


def award_welcome_greet_stars(greeter_uid, welcome_token):
    """Acredita Estrellas y progreso de misión cuando una Idol saluda con 👋 Dar la bienvenida."""
    if not greeter_uid or not welcome_token:
        return 0
    uid = int(greeter_uid)
    if not is_eligible_idol(uid):
        return 0
    cfg = get_stars_config()
    rules = cfg['rules']
    if not rules.get('enabled', True):
        return 0

    ev_key = f"wlc:{str(welcome_token).strip()}"
    wallets = _load_wallets()
    w_snap = _normalize_wallet_periods(copy.deepcopy(wallets.get(str(uid)) or _default_wallet(uid)))
    if ev_key in w_snap['seen_events']:
        return 0

    cap = int(rules.get('welcome_daily_cap', 3))
    under_cap = (w_snap['day_counts']['welcomes_rewarded'] < cap) if cap > 0 else False
    stars_amt = int(rules.get('stars_welcome', 5)) if under_cap else 0

    inc = {
        'day': {'welcomes': 1, 'welcomes_rewarded': 1 if stars_amt > 0 else 0},
        'week': {'welcomes': 1},
    }
    credited, _ = _credit_stars_tx(
        uid,
        stars_delta=stars_amt,
        label="Bienvenida a nuevo miembro",
        event_id=ev_key,
        count_increments=inc,
    )
    return credited


def record_idol_chat_msg_for_missions(tg_id):
    """Suma 1 mensaje al progreso de misiones diarias/semanales de una Idol y acredita misiones completadas automáticamente."""
    if not tg_id or not is_eligible_idol(tg_id):
        return
    cfg = get_stars_config()
    if not cfg['rules'].get('enabled', True):
        return
    uid_i = int(tg_id)
    uid_str = str(uid_i)
    auto_claimed = []
    promoted_rank = None
    final_bal = 0
    with cstore._locked_setting_tx(STARS_WALLETS_KEY):
        wallets = _load_wallets()
        raw_w = wallets.get(uid_str) or _default_wallet(uid_i)
        old_rank = compute_rank_info(int(raw_w.get('month_stars', 0)) if raw_w.get('month_key') == _month_key() else 0, cfg['ranks'])
        w = _normalize_wallet_periods(raw_w, cfg=cfg, rescue_out=auto_claimed)
        w['day_counts']['chat_msgs'] = int(w['day_counts'].get('chat_msgs', 0)) + 1
        w['week_counts']['chat_msgs'] = int(w['week_counts'].get('chat_msgs', 0)) + 1
        auto_claimed.extend(_auto_claim_completed_missions_in_wallet(w, cfg))
        if auto_claimed:
            new_rank = compute_rank_info(w['month_stars'], cfg['ranks'])
            if new_rank['min_stars'] > old_rank['min_stars']:
                promoted_rank = new_rank
        final_bal = w['balance']
        w['updated_at'] = cstore._now_iso()
        wallets[uid_str] = w
        _save_wallets(wallets)
    if auto_claimed or promoted_rank:
        _notify_auto_claimed_missions_dm(uid_i, auto_claimed, final_bal, promoted_rank=promoted_rank)


def auto_claim_all_pending_missions():
    """Recorre todas las billeteras de Idols y acredita de una sola vez todas las misiones cumplidas pendientes."""
    cfg = get_stars_config()
    if not cfg['rules'].get('enabled', True):
        return {'idols_updated': 0, 'missions_claimed': 0, 'stars_credited': 0}

    # Forzar acreditación temporalmente incluso si el toggle estuviera en manual al ejecutar rescate manual del Staff
    cfg_force = copy.deepcopy(cfg)
    cfg_force['rules']['auto_claim_missions'] = True

    dm_batch = []
    idols_updated = 0
    missions_claimed = 0
    stars_credited = 0

    with cstore._locked_setting_tx(STARS_WALLETS_KEY):
        wallets = _load_wallets()
        changed = False
        for k, raw_w in list(wallets.items()):
            if not str(k).isdigit() or not isinstance(raw_w, dict):
                continue
            uid = int(k)
            if not is_eligible_idol(uid):
                continue
            claimed_here = []
            old_r = compute_rank_info(int(raw_w.get('month_stars', 0)) if raw_w.get('month_key') == _month_key() else 0, cfg['ranks'])
            w = _normalize_wallet_periods(raw_w, cfg=cfg_force, rescue_out=claimed_here)
            claimed_here.extend(_auto_claim_completed_missions_in_wallet(w, cfg_force))
            if claimed_here:
                new_r = compute_rank_info(w['month_stars'], cfg['ranks'])
                promo = new_r if new_r['min_stars'] > old_r['min_stars'] else None
                w['updated_at'] = cstore._now_iso()
                wallets[k] = w
                changed = True
                idols_updated += 1
                missions_claimed += len(claimed_here)
                stars_credited += sum(int(x[1]) for x in claimed_here)
                dm_batch.append((uid, claimed_here, w['balance'], promo))
        if changed:
            _save_wallets(wallets)

    for uid_n, cl_n, bal_n, promo_n in dm_batch:
        _notify_auto_claimed_missions_dm(uid_n, cl_n, bal_n, promoted_rank=promo_n)

    return {
        'idols_updated': idols_updated,
        'missions_claimed': missions_claimed,
        'stars_credited': stars_credited,
    }


# ==============================================================================
# RECLAMO DE MISIONES (ATÓMICO E IDEMPOTENTE)
# ==============================================================================

def claim_mission(tg_id, mission_id):
    """Reclama una misión completada (diaria o semanal) de forma atómica y sin duplicados."""
    uid = int(tg_id)
    if not is_eligible_idol(uid):
        return False, "Solo las Idols registradas pueden reclamar misiones.", 0

    cfg = get_stars_config()
    if not cfg['rules'].get('enabled', True):
        return False, "El sistema de Estrellas está pausado temporalmente por el Staff.", 0

    mission = next((m for m in cfg['missions'] if m['id'] == str(mission_id) and m.get('active', True)), None)
    if not mission:
        return False, "Esta misión no está disponible.", 0

    uid_str = str(uid)
    promoted_rank = None
    reward = int(mission['reward_stars'])

    with cstore._locked_setting_tx(STARS_WALLETS_KEY):
        wallets = _load_wallets()
        w = _normalize_wallet_periods(wallets.get(uid_str) or _default_wallet(uid))
        mp = _mission_progress_for_wallet(w, mission)
        if mp['claimed']:
            return False, "Ya reclamaste esta misión en este periodo.", 0
        if not mp['completed']:
            return False, f"Aún te falta progreso ({mp['current']}/{mp['target']}).", 0

        old_rank = compute_rank_info(w['month_stars'], cfg['ranks'])
        if mission['period'] == 'daily':
            w['claimed_daily'][mission['id']] = w['day_key']
        else:
            w['claimed_weekly'][mission['id']] = w['week_key']

        w['balance'] += reward
        w['month_stars'] += reward
        w['total_earned'] += reward
        w['day_counts']['stars_earned'] = int(w['day_counts'].get('stars_earned', 0)) + reward
        _append_history(w, reward, f"Misión: {mission['title']}", kind='mission')

        new_rank = compute_rank_info(w['month_stars'], cfg['ranks'])
        if new_rank['min_stars'] > old_rank['min_stars']:
            promoted_rank = new_rank

        w['updated_at'] = cstore._now_iso()
        wallets[uid_str] = w
        _save_wallets(wallets)

    if promoted_rank:
        _notify_idol_dm_silent(
            uid,
            f"✨ <b>¡Subiste de Rango Mensual en Celestia!</b>\n\n"
            f"Tu nueva insignia es <b>{py_html.escape(promoted_rank['label'])}</b>.",
        )
    return True, f"⭐ ¡Reclamaste +{reward} Estrellas por «{mission['title']}»!", reward


# ==============================================================================
# TIENDA DE RECOMPENSAS (AUTOMÁTICAS + STAFF CON SNAPSHOT Y REEMBOLSO SEGURO)
# ==============================================================================

def _load_orders():
    raw = cstore._get_json(STARS_ORDERS_KEY, [])
    return raw if isinstance(raw, list) else []


def _save_orders(orders):
    cstore._set_json(STARS_ORDERS_KEY, orders[:150])


def list_star_orders(only_pending=False, only_tg_id=None):
    orders = _load_orders()
    if only_pending:
        orders = [o for o in orders if o.get('status') == 'pending']
    if only_tg_id is not None:
        orders = [o for o in orders if int(o.get('tg_id') or 0) == int(only_tg_id)]
    return orders


def redeem_shop_item(tg_id, item_id, idol_id=None, note='', username=''):
    """Canjea un premio automático o del Staff de forma atómica con reversión automática si falla."""
    uid = int(tg_id)
    if not is_eligible_idol(uid):
        return False, "Solo las Idols registradas pueden canjear premios de la Tienda."

    cfg = get_stars_config()
    if not cfg['rules'].get('enabled', True):
        return False, "La Tienda de Estrellas está pausada temporalmente por el Staff."

    item = next((x for x in cfg['shop_items'] if x['id'] == str(item_id) and x.get('active', True)), None)
    if not item:
        return False, "Esta recompensa no está disponible."

    cost = int(item['cost'])
    clean_note = str(note or '').strip()[:240]
    if item['kind'] == 'staff' and item.get('requires_note') and not clean_note:
        return False, "Por favor escribe el detalle/solicitud antes de canjear este premio."

    # Pre-validaciones específicas de premios automáticos antes de cobrar
    target_idol = None
    if item['kind'] == 'auto' and item['action'] == 'feature_idol':
        my_idols = list(IdolProfile.objects.filter(telegram_user_id=uid).order_by('stage_name'))
        if not my_idols:
            return False, "Necesitas tener al menos una Idol registrada para destacarla."
        if idol_id and str(idol_id).isdigit():
            target_idol = next((i for i in my_idols if i.id == int(idol_id)), None)
        if not target_idol:
            target_idol = my_idols[0]

    uid_str = str(uid)
    dk = _today_key()

    # Paso 1: Verificar saldo, límites y descontar atómicamente
    with cstore._locked_setting_tx(STARS_WALLETS_KEY):
        wallets = _load_wallets()
        w = _normalize_wallet_periods(wallets.get(uid_str) or _default_wallet(uid))

        if item['kind'] == 'auto' and item['action'] == 'unlock_rp_style':
            sk = item.get('style_key', '')
            if sk in w['unlocked_styles']:
                return False, "Ya tienes este estilo VIP desbloqueado permanentemente."

        dlim = int(item.get('daily_limit', 0))
        if dlim > 0:
            sd = w['shop_daily'].get(item['id']) or {}
            used_today = int(sd.get('count', 0)) if sd.get('day') == dk else 0
            if used_today >= dlim:
                return False, f"Ya alcanzaste el límite diario ({dlim}/día) para este premio."

        if w['balance'] < cost:
            return False, f"Te faltan {cost - w['balance']} ⭐ para canjear «{item['title']}»."

        # Descontar saldo
        w['balance'] -= cost
        w['total_spent'] += cost
        if dlim > 0:
            sd = w['shop_daily'].get(item['id']) or {}
            used_today = int(sd.get('count', 0)) if sd.get('day') == dk else 0
            w['shop_daily'][item['id']] = {'day': dk, 'count': used_today + 1}
        if item['kind'] == 'auto' and item['action'] == 'unlock_rp_style':
            sk = item.get('style_key', '')
            if sk and sk not in w['unlocked_styles']:
                w['unlocked_styles'].append(sk)

        _append_history(w, -cost, f"Canje: {item['title']}", kind='spend')
        w['updated_at'] = cstore._now_iso()
        wallets[uid_str] = w
        _save_wallets(wallets)
    _log_star_audit(uid, 'STAR_SHOP_REDEEM', f"Canjeó «{item['title']}» ({cost} ⭐)" + (f" — {clean_note}" if clean_note else ""))

    # Paso 2: Aplicar efecto externo (si falla, reembolsamos atómicamente)
    try:
        if item['kind'] == 'auto':
            act = item['action']
            pval = max(1, int(item.get('param_value', 1)))
            if act == 'feature_idol':
                now_dt = timezone.now()
                base_dt = target_idol.is_featured_until if (target_idol.is_featured_until and target_idol.is_featured_until > now_dt) else now_dt
                target_idol.is_featured_until = base_dt + timedelta(hours=pval)
                target_idol.save(update_fields=['is_featured_until'])
                cstore.invalidate_directory_cache()
                until_lbl = timezone.localtime(target_idol.is_featured_until).strftime('%d/%m %H:%M')
                msg_ok = f"⭐ ¡{target_idol.stage_name} quedó Destacada en el Catálogo hasta el {until_lbl}!"
                _notify_idol_dm_silent(uid, f"⭐ <b>¡Premio activado!</b>\n\n<b>{py_html.escape(target_idol.stage_name)}</b> ahora aparece destacada arriba del Catálogo hasta el <b>{until_lbl}</b>.")
                return True, msg_ok

            if act == 'extra_idol_change':
                cstore.grant_bonus_idol_changes(uid, amount=pval)
                msg_ok = f"🔄 ¡Listo! Se sumó +{pval} cambio extra de Idol a tu cuota de este mes."
                _notify_idol_dm_silent(uid, f"🔄 <b>¡Premio activado!</b>\n\nRecibiste <b>+{pval} cambio extra de Idol</b> para usar este mes en el Catálogo.")
                return True, msg_ok

            if act == 'unlock_rp_style':
                msg_ok = f"✨ ¡Desbloqueaste permanentemente «{item['title']}»! Ya puedes elegirlo en /midisponible o en el Catálogo."
                _notify_idol_dm_silent(uid, f"✨ <b>¡Estilo VIP desbloqueado!</b>\n\nYa puedes activar <b>{py_html.escape(item['title'])}</b> desde <code>/midisponible</code> o el Catálogo de Idols.")
                return True, msg_ok

            if act == 'casino_chips':
                new_chips = cstore.credit_casino_chips(uid, pval, display_name=username, reason=f"Canje Estrellas ({item['title']})")
                msg_ok = f"🎰 ¡Se acreditaron +{pval:,} fichas en tu Casino Celestia! (Saldo actual: {new_chips:,} fichas)."
                _notify_idol_dm_silent(uid, f"🎰 <b>¡Fichas acreditadas!</b>\n\nRecibiste <b>+{pval:,} fichas</b> en el Casino Celestia por tu canje de Estrellas.")
                return True, msg_ok

        # Premio manual del Staff: crear orden con snapshot del costo pagado
        oid = f"so_{uuid.uuid4().hex[:8]}"
        my_idols_str = ', '.join(IdolProfile.objects.filter(telegram_user_id=uid).values_list('stage_name', flat=True))
        order = {
            'id': oid,
            'tg_id': uid,
            'username': (username or f"Idol_{str(uid)[-4:]}")[:64],
            'idol_names': my_idols_str[:120],
            'item_id': item['id'],
            'item_title': item['title'],
            'cost_paid': cost,
            'note': clean_note,
            'status': 'pending',
            'created_at': cstore._now_iso(),
            'resolved_at': '',
            'resolved_by': '',
        }
        with cstore._locked_setting_tx(STARS_ORDERS_KEY):
            orders = _load_orders()
            orders.insert(0, order)
            _save_orders(orders)

        # Notificar al Staff únicamente por privado (sync_key para evitar doble entrega entre admins)
        try:
            staff_txt = (
                f"🎁 <b>Nuevo Canje de Premio Staff (Estrellas)</b>\n"
                f"────────────\n"
                f"🎀 <b>Idol:</b> {py_html.escape(order['username'])}"
                + (f" ({py_html.escape(my_idols_str)})" if my_idols_str else "")
                + f"\n🛍️ <b>Premio:</b> <b>{py_html.escape(item['title'])}</b> ({cost} ⭐)\n"
                + (f"📝 <b>Detalle:</b> <blockquote>{py_html.escape(clean_note)}</blockquote>\n" if clean_note else "")
                + "\nCuando lo entregues, confirma abajo (o reembolsa las Estrellas si no procede):"
            )
            staff_kb = [[
                {'text': '✅ Marcar Entregado', 'callback_data': f"star_ord_ok:{oid}"},
                {'text': '↩️ Reembolsar ⭐', 'callback_data': f"star_ord_ref:{oid}"},
            ]]
            cstore.notify_staff_synced(f"star_order:{oid}", staff_txt, inline_keyboard=staff_kb)
        except Exception:
            pass

        return True, f"🎁 ¡Solicitud enviada al Staff! Se descontaron {cost} ⭐ y te avisaremos por privado al entregarlo."

    except Exception as exc:
        # Reversión atómica garantizada si ocurrió algún error externo
        with cstore._locked_setting_tx(STARS_WALLETS_KEY):
            wallets = _load_wallets()
            w = _normalize_wallet_periods(wallets.get(uid_str) or _default_wallet(uid))
            w['balance'] += cost
            w['total_spent'] = max(0, w['total_spent'] - cost)
            _append_history(w, cost, f"Reversión automática: {item['title']}", kind='refund')
            wallets[uid_str] = w
            _save_wallets(wallets)
        return False, f"No se pudo completar el canje ({exc}). Tus {cost} ⭐ fueron devueltas automáticamente."


def resolve_staff_order(order_id, action, actor_label='Staff', actor_tg_id=0):
    """
    Resuelve un canje pendiente del Staff ('deliver' o 'refund') de forma atómica.
    En 'refund', devuelve exactamente cost_paid (snapshot histórico).
    """
    act = 'deliver' if str(action).strip().lower() in ('deliver', 'delivered', 'ok') else 'refund'
    target_ord = None
    with cstore._locked_setting_tx(STARS_ORDERS_KEY):
        orders = _load_orders()
        for o in orders:
            if o.get('id') == str(order_id):
                if o.get('status') != 'pending':
                    return False, f"Este canje ya fue gestionado ({o.get('status')}).", o
                o['status'] = 'delivered' if act == 'deliver' else 'refunded'
                o['resolved_at'] = cstore._now_iso()
                o['resolved_by'] = str(actor_label or 'Staff')[:60]
                target_ord = dict(o)
                _save_orders(orders)
                break
    if not target_ord:
        return False, "No se encontró ese canje.", None

    uid = int(target_ord['tg_id'])
    cost_paid = int(target_ord.get('cost_paid', 0))
    if act == 'refund' and cost_paid > 0:
        with cstore._locked_setting_tx(STARS_WALLETS_KEY):
            wallets = _load_wallets()
            w = _normalize_wallet_periods(wallets.get(str(uid)) or _default_wallet(uid))
            w['balance'] += cost_paid
            w['total_spent'] = max(0, w['total_spent'] - cost_paid)
            _append_history(w, cost_paid, f"Reembolso Staff: {target_ord['item_title']}", kind='refund')
            w['updated_at'] = cstore._now_iso()
            wallets[str(uid)] = w
            _save_wallets(wallets)
        _notify_idol_dm_silent(
            uid,
            f"↩️ <b>Canje reembolsado por el Staff</b>\n\n"
            f"El premio <b>{py_html.escape(target_ord['item_title'])}</b> no pudo entregarse y se te devolvieron tus <b>+{cost_paid} ⭐</b>.",
        )
        msg_res = f"↩️ Canje reembolsado (+{cost_paid} ⭐ devueltas a {target_ord['username']})."
    else:
        _notify_idol_dm_silent(
            uid,
            f"✅ <b>¡Tu premio fue entregado!</b>\n\n"
            f"El Staff completó tu canje de <b>{py_html.escape(target_ord['item_title'])}</b>. ¡Disfrútalo!",
        )
        msg_res = f"✅ Canje marcado como ENTREGADO para {target_ord['username']}."

    try:
        AdminAuditLog.objects.create(
            admin_tg_id=int(actor_tg_id or 0),
            action='STAR_ORDER_DELIVER' if act == 'deliver' else 'STAR_ORDER_REFUND',
            target_tg_id=uid,
            details=f"{target_ord['item_title']} ({cost_paid} ⭐) — {actor_label}",
        )
    except Exception:
        pass
    return True, msg_res, target_ord


def staff_adjust_idol_stars(target_tg_id, delta, reason='', actor_tg_id=0, actor_label='Staff', affect_month=True):
    """Permite al Staff sumar o restar Estrellas manualmente a cualquier Idol."""
    uid = int(target_tg_id)
    try:
        amt = int(delta)
    except Exception:
        return False, "Cantidad de Estrellas inválida."
    if amt == 0 or abs(amt) > 50000:
        return False, "Indica una cantidad distinta de 0 (máximo ±50,000)."
    clean_reason = str(reason or 'Ajuste del Staff').strip()[:120]
    cfg = get_stars_config()
    promoted_rank = None

    with cstore._locked_setting_tx(STARS_WALLETS_KEY):
        wallets = _load_wallets()
        w = _normalize_wallet_periods(wallets.get(str(uid)) or _default_wallet(uid))
        old_rank = compute_rank_info(w['month_stars'], cfg['ranks'])
        if amt > 0:
            w['balance'] += amt
            w['total_earned'] += amt
            if affect_month:
                w['month_stars'] += amt
        else:
            ded = min(w['balance'], abs(amt))
            w['balance'] -= ded
            if affect_month:
                w['month_stars'] = max(0, w['month_stars'] - abs(amt))
        _append_history(w, amt, f"Staff: {clean_reason}", kind='staff')
        new_rank = compute_rank_info(w['month_stars'], cfg['ranks'])
        if amt > 0 and new_rank['min_stars'] > old_rank['min_stars']:
            promoted_rank = new_rank
        w['updated_at'] = cstore._now_iso()
        wallets[str(uid)] = w
        _save_wallets(wallets)
        new_bal = w['balance']

    try:
        AdminAuditLog.objects.create(
            admin_tg_id=int(actor_tg_id or 0),
            action='STAR_STAFF_ADJUST',
            target_tg_id=uid,
            details=f"{'+' if amt > 0 else ''}{amt} ⭐ ({clean_reason}) -> saldo {new_bal}",
        )
    except Exception:
        pass

    sign_s = f"+{amt}" if amt > 0 else f"{amt}"
    dm_extra = f"\n✨ ¡Además subiste a <b>{py_html.escape(promoted_rank['label'])}</b>!" if promoted_rank else ""
    _notify_idol_dm_silent(
        uid,
        f"⭐ <b>Actualización de Estrellas ({sign_s} ⭐)</b>\n\n"
        f"📝 <b>Motivo:</b> {py_html.escape(clean_reason)}\n"
        f"💰 <b>Saldo actual:</b> <b>{new_bal} ⭐</b>{dm_extra}",
    )
    return True, f"⭐ Ajuste aplicado ({sign_s} ⭐). Nuevo saldo: {new_bal} ⭐."


# ==============================================================================
# TOP DE ESTRELLAS Y TARJETAS DE TELEGRAM
# ==============================================================================

def get_stars_leaderboard(period='month', limit=10):
    """Top de Idols por Estrellas del Mes o Histórico Total (visible para todos)."""
    cfg = get_stars_config()
    wallets = _load_wallets()
    mk = _month_key()

    profiles_map = {p.telegram_user_id: p for p in UserProfile.objects.all()}
    idols_by_tg = {}
    for idl in IdolProfile.objects.all().order_by('stage_name'):
        idols_by_tg.setdefault(idl.telegram_user_id, []).append(
            f"{idl.stage_name} ({idl.group})" if idl.group else idl.stage_name
        )

    rows = []
    for uid, idol_list in idols_by_tg.items():
        raw = wallets.get(str(uid))
        w = _normalize_wallet_periods(copy.deepcopy(raw)) if isinstance(raw, dict) else _default_wallet(uid)
        prof = profiles_map.get(uid)
        handle = (prof.username if prof and prof.username else '') or f"Idol_{str(uid)[-4:]}"
        rank = compute_rank_info(w['month_stars'], cfg['ranks'])
        rows.append({
            'tg_id': uid,
            'handle': handle,
            'idol_label': ', '.join(idol_list),
            'month_stars': w['month_stars'],
            'total_earned': w['total_earned'],
            'balance': w['balance'],
            'rank_label': rank['label'],
            'rank_icon': rank['icon'],
            'rank_name': rank['name'],
        })

    if str(period).lower() == 'total':
        rows = [r for r in rows if r['total_earned'] > 0]
        rows.sort(key=lambda x: (-x['total_earned'], -x['month_stars'], x['idol_label'].lower()))
    else:
        rows = [r for r in rows if r['month_stars'] > 0 or r['total_earned'] > 0]
        rows.sort(key=lambda x: (-x['month_stars'], -x['total_earned'], x['idol_label'].lower()))

    return {
        'period': 'total' if str(period).lower() == 'total' else 'month',
        'month_label': cstore._format_month_label_es(mk),
        'rows': rows[:limit],
    }


def build_missions_telegram_payload(tg_id, app_url=''):
    """Tarjeta limpia de Telegram para /misiones y /estrellas con botones para reclamar."""
    if not is_eligible_idol(tg_id):
        txt = (
            "⭐ <b>SISTEMA DE ESTRELLAS — CELESTIA</b>\n"
            "────────────\n"
            "Las Estrellas y Misiones son exclusivas para <b>Idols registradas</b>.\n"
            "Como Cliente puedes ver el ranking oficial con <code>/topestrellas</code> o debutar como Idol con <code>/seridol</code>."
        )
        kb = [[{'text': '🏆 Ver Top de Estrellas', 'callback_data': 'stars_top:month'}]]
        if app_url:
            kb[0].append({'text': '✨ Abrir App', 'url': app_url})
        return txt, kb

    prof = get_idol_stars_profile(tg_id)
    rk = prof['rank']
    sep = "────────────"
    lines = [
        "⭐ <b>MIS ESTRELLAS Y MISIONES — CELESTIA</b>",
        sep,
        f"💰 <b>Saldo canjeable:</b> <b>{prof['balance']} ⭐</b>",
        f"🏅 <b>Rango ({py_html.escape(prof['month_label'])}):</b> <b>{py_html.escape(rk['label'])}</b> <i>({prof['month_stars']} ⭐ mes)</i>",
    ]
    if rk.get('next_rank'):
        lines.append(f"📈 <b>Siguiente rango:</b> {py_html.escape(rk['next_label'])} <i>(faltan {rk['remaining_to_next']} ⭐)</i>")

    if prof.get('auto_claim_missions', True):
        lines.append("⚡ <i>Las misiones se acreditan automáticamente al completarlas.</i>")

    lines.append("")
    lines.append("📅 <b>Misiones Diarias</b>")
    if prof['daily_missions']:
        for m in prof['daily_missions']:
            st = "✅" if m['claimed'] else ("🎁" if m['can_claim'] else "▫️")
            done_lbl = " <i>(Acreditada)</i>" if prof.get('auto_claim_missions', True) else " <i>(Reclamada)</i>"
            extra = done_lbl if m['claimed'] else (" <b>¡Lista!</b>" if m['can_claim'] else f" ({m['current']}/{m['target']})")
            lines.append(f"  {st} <b>{py_html.escape(m['title'])}</b> — +{m['reward_stars']} ⭐{extra}")
    else:
        lines.append("  <i>Sin misiones diarias activas.</i>")

    lines.append("")
    lines.append("🗓️ <b>Misiones Semanales</b>")
    if prof['weekly_missions']:
        for m in prof['weekly_missions']:
            st = "✅" if m['claimed'] else ("🎁" if m['can_claim'] else "▫️")
            done_lbl = " <i>(Acreditada)</i>" if prof.get('auto_claim_missions', True) else " <i>(Reclamada)</i>"
            extra = done_lbl if m['claimed'] else (" <b>¡Lista!</b>" if m['can_claim'] else f" ({m['current']}/{m['target']})")
            lines.append(f"  {st} <b>{py_html.escape(m['title'])}</b> — +{m['reward_stars']} ⭐{extra}")
    else:
        lines.append("  <i>Sin misiones semanales activas.</i>")

    kb = []
    for m in (prof['daily_missions'] + prof['weekly_missions']):
        if m['can_claim']:
            kb.append([{
                'text': f"🎁 Reclamar +{m['reward_stars']} ⭐ · {m['title'][:24]}",
                'callback_data': f"star_claim:{m['id']}",
            }])
    row_nav = [{'text': '🏆 Top Estrellas', 'callback_data': 'stars_top:month'}]
    if app_url:
        row_nav.append({'text': '🛍️ Abrir Tienda en App', 'url': app_url})
    kb.append(row_nav)
    return "\n".join(lines), kb


def build_stars_top_telegram_payload(period='month', app_url=''):
    """Tarjeta limpia de Telegram para /topestrellas (Mensual / Histórico)."""
    p_clean = 'total' if str(period).lower() == 'total' else 'month'
    lb = get_stars_leaderboard(period=p_clean, limit=10)
    medals = ['🥇', '🥈', '🥉', '4️⃣', '5️⃣', '6️⃣', '7️⃣', '8️⃣', '9️⃣', '🔟']
    sep = "────────────"
    if p_clean == 'total':
        title = "🏆 <b>TOP ESTRELLAS DE IDOLS — HISTÓRICO</b>"
        sub = "<i>Estrellas totales acumuladas por nuestras Idols.</i>"
    else:
        title = f"⭐ <b>TOP ESTRELLAS DE IDOLS — {py_html.escape(lb['month_label'].upper())}</b>"
        sub = "<i>Clasificación mensual de actividad y constancia.</i>"

    lines = [title, sep, sub, ""]
    if lb['rows']:
        for idx, r in enumerate(lb['rows']):
            m_icon = medals[idx] if idx < len(medals) else f"{idx+1}."
            val = r['total_earned'] if p_clean == 'total' else r['month_stars']
            lines.append(
                f"{m_icon} <b>{py_html.escape(r['idol_label'])}</b> ({py_html.escape(r['handle'])})\n"
                f"    {py_html.escape(r['rank_label'])} · <b>{val} ⭐</b>"
            )
    else:
        lines.append("<i>Aún no hay Estrellas registradas en este periodo.</i>")

    def _lbl(code, text):
        return f"• {text} •" if p_clean == code else text

    kb = [[
        {'text': _lbl('month', '⭐ Top del Mes'), 'callback_data': 'stars_top:month'},
        {'text': _lbl('total', '🏆 Histórico'), 'callback_data': 'stars_top:total'},
    ]]
    if app_url:
        kb.append([{'text': '✨ Abrir Centro de Estrellas', 'url': app_url}])
    return "\n".join(lines), kb
