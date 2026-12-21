# core/middleware.py
from django.shortcuts import render
from django.conf import settings
from core.telegram_auth import is_user_in_group
from core.models import UserRole

ADMIN_TG_ID = '7474444797'
_MAX_PG_BIGINT = 9223372036854775807


def _parse_valid_tg_id(val):
    if val is None or isinstance(val, bool):
        return None
    s_val = str(val).strip()
    if not s_val.isdigit():
        return None
    try:
        n = int(s_val)
    except (ValueError, TypeError):
        return None
    return n if 1 <= n <= _MAX_PG_BIGINT else None


class TelegramSessionMiddleware:
    """
    1. Aísla las sesiones por cada tg_id.
    2. Blindaje de seguridad: Bloquea a usuarios fuera del grupo.
    3. ⚖️ Mazmorra Imperial: Bloquea a usuarios con ban activo.
    """
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        verified_id = request.session.get('tg_verified_id')
        incoming_id = request.GET.get('tg_id') or request.POST.get('tg_id')

        verified_int = _parse_valid_tg_id(verified_id)
        if verified_int is not None:
            # Sesión ya autenticada con firma Telegram: nunca permitir suplantar otro tg_id por URL/POST
            request.session['tg_id'] = verified_int
        else:
            clean_in = _parse_valid_tg_id(incoming_id)
            if clean_in is not None and request.session.get('tg_id') != clean_in:
                request.session['tg_id'] = clean_in

        # Rutas exentas (Admin, Webhooks, Archivos estáticos, Entrevista y Auth WebApp)
        exempt_paths = ['/admin/', '/telegram-webhook/', '/static/', '/media/', '/celestia/entrevista/', '/celestia/auth/verify/']
        if any(request.path.startswith(p) for p in exempt_paths):
            return self.get_response(request)

        # Resolver el ID del usuario (prioriza siempre sesión verificada)
        clean_id = verified_int or _parse_valid_tg_id(request.session.get('tg_id')) or _parse_valid_tg_id(incoming_id)
        if clean_id is not None:
            
            # 1. Filtro de Grupo
            if str(clean_id) != ADMIN_TG_ID and not is_user_in_group(clean_id):
                from core import celestia_store as _st
                return render(request, 'core/access_denied.html', _st.get_access_denied_context(clean_id), status=403)

            # 2. ⚖️ MAZMORRA REAL: Si está baneado, enviarlo a prisión
            if str(clean_id) != ADMIN_TG_ID:
                role_obj = UserRole.objects.filter(telegram_id=clean_id).first()
                if role_obj and role_obj.is_banned:
                    return render(request, 'core/dungeon.html', {
                        'tg_id': clean_id,
                        'user_role': role_obj,
                        'hide_bottom_nav': True
                    }, status=403)

        response = self.get_response(request)
        return response


