# core/context_processors.py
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

    broadcast_active = KingdomSetting.get_val('broadcast_active', 'false') == 'true'
    broadcast_msg = KingdomSetting.get_val('broadcast_message', '')

    context = {
        'broadcast_active': broadcast_active,
        'broadcast_message': broadcast_msg,
        'unread_notifications_count': 0,
        'celestia_is_staff': False,
    }

    if not raw_id or str(raw_id).strip() in ['', 'None', 'undefined', 'null']:
        return context

    try:
        tg_id = int(raw_id)
    except (ValueError, TypeError):
        return context

    role_obj = UserRole.objects.filter(telegram_id=tg_id).first()
    is_staff = (str(tg_id) == ADMIN_TG_ID) or bool(
        role_obj and (role_obj.is_admin or role_obj.is_moderator)
    )
    context['celestia_is_staff'] = is_staff

    try:
        if is_staff:
            open_tickets = sum(1 for t in store.list_tickets() if t.get('status') != 'resolved')
            pending_joins = len(store.list_join_requests(only_pending=True)) + len(store.list_interviews(only_pending=True))
            context['unread_notifications_count'] = open_tickets + pending_joins
        else:
            my_tickets = store.list_tickets(only_tg_id=tg_id)
            replied = sum(1 for t in my_tickets if t.get('replies') and t.get('status') != 'resolved')
            context['unread_notifications_count'] = replied
    except Exception:
        context['unread_notifications_count'] = 0

    return context
