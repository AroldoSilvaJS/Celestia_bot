# core/telegram_auth.py
import json
import urllib.request
import urllib.error
import sys
from django.conf import settings
from django.core.cache import cache

ADMIN_TG_ID = '7474444797'


def invalidate_member_cache(user_tg_id: int) -> None:
    if not user_tg_id:
        return
    try:
        cache.delete(f"tg_member_status_{int(user_tg_id)}")
    except Exception:
        pass


def check_group_access_status() -> tuple[bool, str]:
    """Diagnostica si el bot puede consultar el grupo configurado en TELEGRAM_GROUP_ID."""
    bot_token = getattr(settings, 'TELEGRAM_BOT_TOKEN', None)
    group_id = getattr(settings, 'TELEGRAM_GROUP_ID', None)
    if not bot_token or not group_id:
        return False, "Falta TELEGRAM_BOT_TOKEN o TELEGRAM_GROUP_ID en Render."

    url = f"https://api.telegram.org/bot{bot_token}/getChat?chat_id={group_id}"
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'CelestiaBot/2.1'})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            if data.get('ok'):
                title = (data.get('result') or {}).get('title') or str(group_id)
                return True, f"Conectado al grupo «{title}» ({group_id})"
            return False, f"Telegram respondió: {data.get('description', 'error desconocido')}"
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode('utf-8'))
            desc = body.get('description', str(e))
        except Exception:
            desc = str(e)
        return False, f"HTTP {e.code} en grupo {group_id}: {desc}"
    except Exception as e:
        return False, f"Error de red consultando grupo {group_id}: {e}"


def is_user_in_group(user_tg_id: int, force_refresh: bool = False) -> bool:
    """
    Verifica con la API oficial de Telegram (getChatMember) si el usuario está
    actualmente dentro del grupo configurado en TELEGRAM_GROUP_ID.

    IMPORTANTE (Fail-Closed): Si Telegram devuelve error (400/403/timeout) o el usuario
    tiene status 'left'/'kicked' o 'restricted' con is_member=False, retorna False
    para NO dejar pasar a personas externas sin entrevista.
    """
    if not user_tg_id:
        return False

    # 1. Pase libre inmediato para Administrador principal o Tests automatizados
    if 'test' in sys.argv or str(user_tg_id) == ADMIN_TG_ID:
        return True

    # Pase libre únicamente en desarrollo local con DEBUG=True
    if str(user_tg_id) == '123456789' and getattr(settings, 'DEBUG', False):
        return True

    # 2. Caché breve para evitar bloqueos y reflejar ingresos/salidas rápidamente
    cache_key = f"tg_member_status_{int(user_tg_id)}"
    if not force_refresh:
        cached_status = cache.get(cache_key)
        if cached_status is not None:
            return cached_status

    bot_token = getattr(settings, 'TELEGRAM_BOT_TOKEN', None)
    group_id = getattr(settings, 'TELEGRAM_GROUP_ID', None)
    if not bot_token or not group_id:
        print("⚠️ is_user_in_group: Falta TELEGRAM_BOT_TOKEN o TELEGRAM_GROUP_ID -> acceso denegado (False).")
        return False

    url = f"https://api.telegram.org/bot{bot_token}/getChatMember?chat_id={group_id}&user_id={int(user_tg_id)}"
    try:
        req = urllib.request.Request(
            url,
            headers={'User-Agent': 'CelestiaBot/2.1'}
        )
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            if data.get('ok'):
                result = data.get('result') or {}
                status = result.get('status')
                if status in ('creator', 'administrator', 'member'):
                    is_member = True
                elif status == 'restricted':
                    # Un usuario restringido que abandonó el grupo tiene is_member=False
                    is_member = bool(result.get('is_member', False))
                else:
                    # 'left', 'kicked', etc.
                    is_member = False
                cache.set(cache_key, is_member, timeout=300 if is_member else 20)
                return is_member
            else:
                print(f"⚠️ getChatMember ok=False para {user_tg_id} en {group_id}: {data.get('description')}")
                cache.set(cache_key, False, timeout=15)
                return False
    except urllib.error.HTTPError as e:
        try:
            err_body = e.read().decode('utf-8')
        except Exception:
            err_body = str(e)
        print(f"⚠️ Error HTTP {e.code} getChatMember para {user_tg_id} en grupo {group_id}: {err_body}")
        cache.set(cache_key, False, timeout=15)
        return False
    except Exception as e:
        print(f"⚠️ Error de red getChatMember para {user_tg_id} en grupo {group_id}: {e}")
        return False

def verify_telegram_init_data(init_data_raw: str, max_age_sec: int = 86400):
    """
    Verifica criptográficamente (HMAC-SHA256) el initData oficial de Telegram WebApp.
    Devuelve dict {'id': int, 'username': str, 'first_name': str} si es auténtico, o None.
    """
    import hashlib
    import hmac
    import time
    from urllib.parse import parse_qsl

    raw = (init_data_raw or '').strip()
    bot_token = (getattr(settings, 'TELEGRAM_BOT_TOKEN', None) or '').strip()
    if not raw or not bot_token:
        return None
    try:
        pairs = parse_qsl(raw, keep_blank_values=True)
        data = dict(pairs)
        received_hash = data.pop('hash', '')
        if not received_hash:
            return None

        auth_date_raw = data.get('auth_date')
        if auth_date_raw:
            auth_ts = int(auth_date_raw)
            if abs(time.time() - auth_ts) > max_age_sec:
                return None

        check_str = '\n'.join(f"{k}={v}" for k, v in sorted(data.items()))
        secret_key = hmac.new(b"WebAppData", bot_token.encode('utf-8'), hashlib.sha256).digest()
        expected_hash = hmac.new(secret_key, check_str.encode('utf-8'), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_hash, received_hash):
            return None

        user_raw = data.get('user')
        if not user_raw:
            return None
        user_obj = json.loads(user_raw)
        uid = int(user_obj.get('id') or 0)
        if uid <= 0:
            return None
        uname = (user_obj.get('username') or '').strip()
        fname = (user_obj.get('first_name') or '').strip()
        return {
            'id': uid,
            'username': f"@{uname}" if uname else (fname or f"Miembro_{str(uid)[-4:]}"),
            'first_name': fname,
        }
    except Exception:
        return None
