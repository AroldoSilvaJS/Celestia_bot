# core/context_processors.py
from django.core.cache import cache
from core.models import UserRole, KingdomSetting
from core import celestia_store as store

ADMIN_TG_ID = '7474444797'


def kingdom_notifications(request):
    raw_id = (
        request.GET.get('tg_id') or
        request.POST.get('tg_id') or
        request.COOKIES.get('tg_id') or
        request.session.get('tg_id')
    )

    try:
        bc = cache.get('celestia_ctx_broadcast_v1')
        if bc is None:
            bc = (
                KingdomSetting.get_val('broadcast_active', 'false') == 'true',
                KingdomSetting.get_val('broadcast_message', ''),
            )
            cache.set('celestia_ctx_broadcast_v1', bc, timeout=20)
        broadcast_active, broadcast_msg = bc
    except Exception:
        broadcast_active, broadcast_msg = (False, '')

    raw_uname = (
        request.GET.get('tg_username') or
        request.POST.get('tg_username') or
        ''
    )
    clean_uname = str(raw_uname).strip()
    if clean_uname in ('None', 'undefined', 'null'):
        clean_uname = ''

    context = {
        'broadcast_active': broadcast_active,
        'broadcast_message': broadcast_msg,
        'unread_notifications_count': 0,
        'celestia_is_staff': False,
        'celestia_tg_id': '',
        'celestia_tg_username': clean_uname,
    }

    if not raw_id or str(raw_id).strip() in ['', 'None', 'undefined', 'null']:
        return context

    s_raw = str(raw_id).strip()
    if not s_raw.isdigit():
        return context
    try:
        tg_id = int(s_raw)
    except (ValueError, TypeError):
        return context
    if tg_id < 1 or tg_id > 9223372036854775807:
        return context

    context['celestia_tg_id'] = tg_id
    user_ctx_key = f'celestia_ctx_user_v1:{tg_id}'
    try:
        cached_u = cache.get(user_ctx_key)
        if cached_u is not None:
            context['celestia_is_staff'] = cached_u[0]
            context['unread_notifications_count'] = cached_u[1]
            return context
        role_obj = UserRole.objects.filter(telegram_id=tg_id).first()
    except Exception:
        role_obj = None
    is_staff = (str(tg_id) == ADMIN_TG_ID) or bool(
        role_obj and (role_obj.is_admin or role_obj.is_moderator)
    )
    context['celestia_is_staff'] = is_staff

    unread = 0
    try:
        if is_staff:
            open_tickets = sum(1 for t in store.list_tickets() if t.get('status') != 'resolved')
            pending_joins = len(store.list_join_requests(only_pending=True)) + len(store.list_interviews(only_pending=True))
            unread = open_tickets + pending_joins
        else:
            my_tickets = store.list_tickets(only_tg_id=tg_id)
            unread = sum(1 for t in my_tickets if t.get('replies') and t.get('status') != 'resolved')
    except Exception:
        unread = 0

    context['unread_notifications_count'] = unread
    cache.set(user_ctx_key, (is_staff, unread), timeout=15)
    return context
