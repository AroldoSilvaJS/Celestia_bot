# core/telegram_notify.py
import urllib.request
import urllib.error
import json
import threading
import time
from django.conf import settings


def tg_api_call(method, payload, timeout=6):
    """Llamada genérica a Telegram Bot API. Devuelve dict JSON o {'ok': False, ...}."""
    token = getattr(settings, 'TELEGRAM_BOT_TOKEN', None)
    if not token:
        return {'ok': False, 'error': 'TELEGRAM_BOT_TOKEN no configurado'}
    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode('utf-8'),
            headers={'Content-Type': 'application/json'}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8')
            return json.loads(raw)
    except urllib.error.HTTPError as he:
        try:
            err_body = he.read().decode('utf-8')
            parsed = json.loads(err_body)
            return {'ok': False, 'status': he.code, 'error': parsed.get('description', err_body)}
        except Exception:
            return {'ok': False, 'status': he.code, 'error': str(he)}
    except Exception as e:
        print(f"⚠️ Error Telegram API ({method}): {e}")
        return {'ok': False, 'error': str(e)}


def _do_send_telegram_msg(
    chat_id,
    text,
    button_text=None,
    button_url=None,
    message_thread_id=None,
    inline_keyboard=None,
    reply_to_message_id=None,
):
    if not chat_id or not getattr(settings, 'TELEGRAM_BOT_TOKEN', None):
        return False

    # Nunca forzar TELEGRAM_TOPIC_ID cuando message_thread_id es None:
    # en supergrupos con topics, message_thread_id=None corresponde al topic #General,
    # y cada comando envía explícitamente el message_thread_id del topic donde se ejecutó.
    payload = {
        'chat_id': chat_id,
        'text': text,
        'parse_mode': 'HTML',
        'disable_web_page_preview': True,
    }

    if message_thread_id is not None:
        try:
            tid = int(message_thread_id)
            if tid > 1:
                payload['message_thread_id'] = tid
        except (ValueError, TypeError):
            pass

    if reply_to_message_id:
        try:
            rid = int(reply_to_message_id)
            if rid > 0:
                payload['reply_to_message_id'] = rid
                payload['allow_sending_without_reply'] = True
        except (ValueError, TypeError):
            pass

    if inline_keyboard:
        payload['reply_markup'] = {'inline_keyboard': inline_keyboard}
    elif button_text and button_url:
        try:
            is_group = int(chat_id) < 0
        except (ValueError, TypeError):
            is_group = str(chat_id).startswith('-')

        btn_dict = {'text': button_text}
        is_telegram_link = ('t.me/' in button_url) or ('telegram.me/' in button_url)
        if is_group or is_telegram_link:
            btn_dict['url'] = button_url
        else:
            btn_dict['web_app'] = {'url': button_url}

        payload['reply_markup'] = {'inline_keyboard': [[btn_dict]]}

    res = tg_api_call('sendMessage', payload, timeout=8)
    if not res.get('ok') and 'message_thread_id' in payload and 'thread' in str(res.get('error', '')).lower():
        retry_payload = dict(payload)
        retry_payload.pop('message_thread_id', None)
        res = tg_api_call('sendMessage', retry_payload, timeout=8)
    if not res.get('ok'):
        print(f"⚠️ Telegram sendMessage falló (chat={chat_id}): {res}")
    return bool(res.get('ok'))


def send_telegram_msg(
    chat_id,
    text,
    button_text=None,
    button_url=None,
    message_thread_id=None,
    sync=False,
    inline_keyboard=None,
    reply_to_message_id=None,
):
    """Envía mensajes a Telegram (asíncrono por defecto, síncrono opcional)."""
    if sync:
        return _do_send_telegram_msg(
            chat_id, text, button_text, button_url,
            message_thread_id, inline_keyboard, reply_to_message_id
        )

    t = threading.Thread(
        target=_do_send_telegram_msg,
        args=(
            chat_id, text, button_text, button_url,
            message_thread_id, inline_keyboard, reply_to_message_id
        ),
        daemon=True
    )
    t.start()
    return True


def delete_telegram_message(chat_id, message_id):
    return tg_api_call('deleteMessage', {'chat_id': chat_id, 'message_id': message_id})


def restrict_chat_member(chat_id, user_id, minutes=60, can_send=False):
    perms = {
        'can_send_messages': can_send,
        'can_send_audios': can_send,
        'can_send_documents': can_send,
        'can_send_photos': can_send,
        'can_send_videos': can_send,
        'can_send_video_notes': can_send,
        'can_send_voice_notes': can_send,
        'can_send_polls': can_send,
        'can_send_other_messages': can_send,
        'can_add_web_page_previews': can_send,
    }
    payload = {
        'chat_id': chat_id,
        'user_id': int(user_id),
        'permissions': perms,
    }
    if not can_send and minutes and minutes > 0:
        payload['until_date'] = int(time.time()) + int(minutes) * 60
    return tg_api_call('restrictChatMember', payload)


def ban_chat_member(chat_id, user_id):
    return tg_api_call('banChatMember', {'chat_id': chat_id, 'user_id': int(user_id)})


def unban_chat_member(chat_id, user_id):
    return tg_api_call('unbanChatMember', {'chat_id': chat_id, 'user_id': int(user_id), 'only_if_banned': True})


def approve_chat_join_request(chat_id, user_id):
    return tg_api_call('approveChatJoinRequest', {'chat_id': chat_id, 'user_id': int(user_id)})


def decline_chat_join_request(chat_id, user_id):
    return tg_api_call('declineChatJoinRequest', {'chat_id': chat_id, 'user_id': int(user_id)})


def create_chat_invite_link(chat_id, name, creates_join_request=True, member_limit=None):
    payload = {
        'chat_id': chat_id,
        'name': str(name)[:32],
        'creates_join_request': bool(creates_join_request),
    }
    if not creates_join_request and member_limit:
        payload['member_limit'] = int(member_limit)
    return tg_api_call('createChatInviteLink', payload)


def answer_callback_query(callback_query_id, text=''):
    return tg_api_call('answerCallbackQuery', {
        'callback_query_id': callback_query_id,
        'text': str(text)[:180],
        'show_alert': False,
    })


def edit_message_text(chat_id, message_id, text):
    return tg_api_call('editMessageText', {
        'chat_id': chat_id,
        'message_id': message_id,
        'text': text,
        'parse_mode': 'HTML',
        'disable_web_page_preview': True,
    })


def _do_send_telegram_animation(
    chat_id,
    animation,
    caption='',
    fallback_animation=None,
    message_thread_id=None,
    reply_to_message_id=None,
):
    if not chat_id or not animation:
        return _do_send_telegram_msg(
            chat_id, caption, message_thread_id=message_thread_id, reply_to_message_id=reply_to_message_id
        )

    def _call_anim(anim_ref):
        payload = {
            'chat_id': chat_id,
            'animation': anim_ref,
            'caption': (caption or '')[:1024],
            'parse_mode': 'HTML',
        }
        if message_thread_id is not None:
            try:
                tid = int(message_thread_id)
                if tid > 0:
                    payload['message_thread_id'] = tid
            except (ValueError, TypeError):
                pass
        if reply_to_message_id:
            try:
                payload['reply_to_message_id'] = int(reply_to_message_id)
            except (ValueError, TypeError):
                pass
        res = tg_api_call('sendAnimation', payload, timeout=10)
        if not res.get('ok') and 'message_thread_id' in payload and 'thread' in str(res.get('error', '')).lower():
            retry_p = dict(payload)
            retry_p.pop('message_thread_id', None)
            res = tg_api_call('sendAnimation', retry_p, timeout=10)
        return res

    res = _call_anim(animation)
    if not res.get('ok') and fallback_animation and fallback_animation != animation:
        res = _call_anim(fallback_animation)
    if not res.get('ok'):
        print(f"⚠️ Telegram sendAnimation falló, enviando texto como respaldo: {res}")
        return _do_send_telegram_msg(
            chat_id, caption, message_thread_id=message_thread_id, reply_to_message_id=reply_to_message_id
        )
    return True


def send_telegram_animation(
    chat_id,
    animation,
    caption='',
    fallback_animation=None,
    message_thread_id=None,
    reply_to_message_id=None,
    sync=False,
):
    """Envía un GIF animado (file_id o URL .gif/.mp4) con caption HTML y fallback automático."""
    if sync:
        return _do_send_telegram_animation(
            chat_id, animation, caption, fallback_animation, message_thread_id, reply_to_message_id
        )
    t = threading.Thread(
        target=_do_send_telegram_animation,
        args=(chat_id, animation, caption, fallback_animation, message_thread_id, reply_to_message_id),
        daemon=True,
    )
    t.start()
    return True


def send_telegram_photo(chat_id, photo_url, caption='', button_text=None, button_url=None, message_thread_id=None):
    if not chat_id or not photo_url:
        return {'ok': False, 'error': 'Faltan parámetros'}
    payload = {
        'chat_id': chat_id,
        'photo': photo_url,
        'caption': caption[:1000],
        'parse_mode': 'HTML',
    }
    if message_thread_id:
        try:
            tid = int(message_thread_id)
            if tid > 0:
                payload['message_thread_id'] = tid
        except (ValueError, TypeError):
            pass
    if button_text and button_url:
        payload['reply_markup'] = {'inline_keyboard': [[{'text': button_text, 'url': button_url}]]}
    return tg_api_call('sendPhoto', payload)


def setup_bot_webhook_and_commands(base_url):
    """Registra el webhook en Telegram y configura la lista oficial de comandos (/)."""
    clean_base = (base_url or '').strip().rstrip('/')
    if not clean_base.startswith('https://'):
        clean_base = clean_base.replace('http://', 'https://', 1)
    webhook_url = f"{clean_base}/telegram-webhook/"

    me = tg_api_call('getMe', {}, timeout=8)
    if not me.get('ok'):
        return {'ok': False, 'error': f"Token inválido o sin conexión (getMe): {me.get('error', 'desconocido')}"}

    bot_user = (me.get('result') or {}).get('username') or ''
    wh = tg_api_call('setWebhook', {
        'url': webhook_url,
        'allowed_updates': ['message', 'edited_message', 'channel_post', 'callback_query', 'chat_join_request', 'chat_member'],
    }, timeout=10)

    commands = [
        {'command': 'start', 'description': 'Abrir Portal Celestia'},
        {'command': 'parejadeldia', 'description': 'Ver la Pareja Oficial del Día'},
        {'command': 'dispatch', 'description': 'Lanzar exclusiva o rumor de Dispatch Celestia'},
        {'command': 'besar', 'description': 'Dar un beso en rol (con contador)'},
        {'command': 'morder', 'description': 'Dar un mordisco en rol (con contador)'},
        {'command': 'acorralar', 'description': 'Acorralar en rol (con contador)'},
        {'command': 'seducir', 'description': 'Provocar o seducir en rol (con GIF y contador)'},
        {'command': 'susurrar', 'description': 'Susurrar al oído en rol (con GIF y contador)'},
        {'command': 'nalgada', 'description': 'Dar una nalgada en rol (con GIF y contador)'},
        {'command': 'acariciar', 'description': 'Acariciar en rol (con GIF y contador)'},
        {'command': 'abrazar', 'description': 'Dar un abrazo en rol (con GIF y contador)'},
        {'command': 'juegos', 'description': 'Ver todos los juegos y dinámicas random'},
        {'command': 'match', 'description': 'Cita sorpresa con alguien al azar'},
        {'command': 'kmb', 'description': 'Juego Beso, Boda o Bloqueo (3 al azar)'},
        {'command': 'botella', 'description': 'Girar la botella con reto rápido'},
        {'command': 'boda', 'description': 'Acta de boda de rol entre 2 miembros'},
        {'command': 'duelo', 'description': 'Duelo random entre 2 miembros'},
        {'command': 'oraculo', 'description': 'Consultar una pregunta al Oráculo'},
        {'command': 'ship', 'description': 'Calcular compatibilidad entre 2 personas'},
        {'command': 'reto', 'description': 'Lanzar un reto de rol en el chat'},
        {'command': 'verdad', 'description': 'Lanzar una pregunta de verdad en rol'},
        {'command': 'preguntar', 'description': 'Hacer pregunta anónima estilo CuriousCat/Ask'},
        {'command': 'responder', 'description': 'Responder pregunta de tu Buzón Ask'},
        {'command': 'quienes', 'description': 'Ver historial de @usuario y nombres de un miembro'},
        {'command': 'confesar', 'description': 'Enviar confesión anónima al grupo'},
        {'command': 'perfil', 'description': 'Ver perfil, posts y radar musical'},
        {'command': 'ranking', 'description': 'Ver Top semanal de Idols y chat'},
        {'command': 'idols', 'description': 'Ver lista oficial de Idols'},
        {'command': 'libre', 'description': 'Comprobar si una Idol está libre'},
        {'command': 'hiatus', 'description': 'Activar permiso de ausencia'},
        {'command': 'cumples', 'description': 'Ver próximos cumpleaños'},
        {'command': 'reglas', 'description': 'Ver normas de Celestia'},
    ]
    cmd_res = tg_api_call('setMyCommands', {'commands': commands}, timeout=8)
    info = tg_api_call('getWebhookInfo', {}, timeout=8)

    return {
        'ok': bool(wh.get('ok')),
        'bot_username': bot_user,
        'webhook_url': webhook_url,
        'webhook_result': wh,
        'commands_ok': bool(cmd_res.get('ok')),
        'info': info.get('result') if info.get('ok') else {},
        'error': '' if wh.get('ok') else str(wh.get('error') or 'No se pudo configurar el webhook'),
    }
