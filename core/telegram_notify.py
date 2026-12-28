# core/telegram_notify.py
import urllib.request
import urllib.error
import json
import re as _re
import threading
from concurrent.futures import ThreadPoolExecutor as _NotifyPoolExecutor

_TELEGRAM_SEND_POOL = _NotifyPoolExecutor(max_workers=4, thread_name_prefix='celestia_send')


_TG_DIV_LINE_RE = _re.compile(r'^\s*([✦✧🔥☾✨]?)\s*[━─═]{6,}\s*([✦✧🔥☽✨]?)\s*$')


def _polish_tg_layout(text):
    """Limpia y airea tarjetas/alertas HTML de Telegram para lectura cómoda en móvil sin líneas pegadas."""
    s = str(text or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    if not s:
        return s

    raw_lines = [ln.rstrip() for ln in s.split('\n')]
    out = []
    non_empty_seen = 0

    for idx, ln in enumerate(raw_lines):
        m = _TG_DIV_LINE_RE.match(ln)
        if m:
            left_sym, right_sym = m.group(1), m.group(2)
            if left_sym or right_sym:
                slim = f"{left_sym} ──────── {right_sym}".strip()
            else:
                slim = "────────────"
            # Evitar divisores consecutivos redundantes
            if out and _TG_DIV_LINE_RE.match(out[-1]):
                continue
            # Si es el divisor superior (bajo el título), se mantiene pegado al título y añade aire abajo
            if non_empty_seen <= 3:
                while out and out[-1] == '':
                    out.pop()
                out.append(slim)
                out.append('')
            else:
                # Divisor de sección o cierre: aire arriba, línea delgada, contenido limpio abajo
                if out and out[-1] != '':
                    out.append('')
                out.append(slim)
                # Si la siguiente línea no vacía empieza un bloque grande o es el penúltimo bloque, respira bien
                next_non_empty = ''
                for nxt in raw_lines[idx + 1:]:
                    if nxt.strip():
                        next_non_empty = nxt.strip()
                        break
                if next_non_empty and not next_non_empty.startswith(('<i>', '💡', '⏳', '▶️', '⏹️', '🥂', '💌', '🎀', '💬', '🕵️', '🔥 <b>Nivel', '📊 <i>', '🛡️ <b>')):
                    out.append('')
        else:
            if ln == '':
                # No duplicar líneas en blanco
                if out and out[-1] != '':
                    out.append('')
            else:
                out.append(ln)
                non_empty_seen += 1

    cleaned = '\n'.join(out).strip()
    cleaned = _re.sub(r'\n{3,}', '\n\n', cleaned)
    return cleaned


def _safe_clip_tg_text(text, max_len=4096):
    s = _polish_tg_layout(text)
    if len(s) <= max_len:
        return s
    reserve = 42
    cut = s[:max(64, max_len - reserve)]
    nl = cut.rfind('\n')
    if nl > max_len // 2:
        cut = cut[:nl]
    # Evitar cortar una etiqueta HTML a medias
    last_open = cut.rfind('<')
    last_close = cut.rfind('>')
    if last_open > last_close:
        cut = cut[:last_open]
    cut = cut.rstrip()
    # Cerrar etiquetas abiertas críticas (especialmente <blockquote expandable>)
    open_bq = len(_re.findall(r'<blockquote(?:\s[^>]*)?>', cut, _re.IGNORECASE))
    close_bq = len(_re.findall(r'</blockquote>', cut, _re.IGNORECASE))
    closing_suffix = ""
    for tag_name in ('pre', 'code', 'i', 'b'):
        opens = len(_re.findall(rf'<{tag_name}(?:\s[^>]*)?>', cut, _re.IGNORECASE))
        closes = len(_re.findall(rf'</{tag_name}>', cut, _re.IGNORECASE))
        if opens > closes:
            closing_suffix += f"</{tag_name}>" * (opens - closes)
    if open_bq > close_bq:
        closing_suffix += "</blockquote>" * (open_bq - close_bq)
    return cut + closing_suffix + "\n… (truncado)"


def _strip_tg_html(text):
    return _re.sub(r'<[^>]+>', '', str(text or ''))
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
        'text': _safe_clip_tg_text(text, 4096),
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
    if not res.get('ok') and any(k in str(res.get('error', '')).lower() for k in ('parse entities', "can't parse", 'unsupported start tag')):
        plain_payload = dict(payload)
        plain_payload.pop('parse_mode', None)
        plain_payload['text'] = _safe_clip_tg_text(_strip_tg_html(text), 4096)
        res = tg_api_call('sendMessage', plain_payload, timeout=8)
    if not res.get('ok'):
        print(f"⚠️ Telegram sendMessage falló (chat={chat_id}): {res}")
    return res


def send_telegram_msg_result(
    chat_id,
    text,
    button_text=None,
    button_url=None,
    message_thread_id=None,
    inline_keyboard=None,
    reply_to_message_id=None,
):
    """Envía un mensaje síncrono a Telegram y devuelve la respuesta completa (incluye result.message_id)."""
    return _do_send_telegram_msg(
        chat_id, text, button_text, button_url,
        message_thread_id, inline_keyboard, reply_to_message_id
    )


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
        res = _do_send_telegram_msg(
            chat_id, text, button_text, button_url,
            message_thread_id, inline_keyboard, reply_to_message_id
        )
        return bool(isinstance(res, dict) and res.get('ok'))

    _TELEGRAM_SEND_POOL.submit(
        _do_send_telegram_msg,
        chat_id, text, button_text, button_url,
        message_thread_id, inline_keyboard, reply_to_message_id,
    )
    return True


def delete_telegram_message(chat_id, message_id):
    return tg_api_call('deleteMessage', {'chat_id': chat_id, 'message_id': message_id})


def schedule_delete_telegram_message(chat_id, message_id, delay_sec=55):
    """Programa el borrado automático de un mensaje en segundo plano (hilo daemon)."""
    if not chat_id or not message_id:
        return None
    try:
        delay_val = float(delay_sec)
    except (ValueError, TypeError):
        delay_val = 55.0
    if delay_val <= 0:
        try:
            delete_telegram_message(chat_id, message_id)
        except Exception:
            pass
        return None

    def _run_del():
        try:
            delete_telegram_message(chat_id, message_id)
        except Exception:
            pass

    t = threading.Timer(delay_val, _run_del)
    t.daemon = True
    t.start()
    return t


def send_telegram_msg_ephemeral(
    chat_id,
    text,
    delay_sec=55,
    button_text=None,
    button_url=None,
    message_thread_id=None,
    inline_keyboard=None,
    reply_to_message_id=None,
):
    """Envía un mensaje y programa su auto-limpieza tras delay_sec segundos (ideal para respuestas de utilidad en grupo)."""
    res = send_telegram_msg_result(
        chat_id=chat_id,
        text=text,
        button_text=button_text,
        button_url=button_url,
        message_thread_id=message_thread_id,
        inline_keyboard=inline_keyboard,
        reply_to_message_id=reply_to_message_id,
    )
    if delay_sec and delay_sec > 0 and isinstance(res, dict) and res.get('ok'):
        mid = (res.get('result') or {}).get('message_id')
        if mid:
            schedule_delete_telegram_message(chat_id, mid, delay_sec=delay_sec)
    return res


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


def revoke_chat_invite_link(chat_id, invite_link):
    if not chat_id or not invite_link:
        return {'ok': False, 'error': 'Faltan parámetros'}
    return tg_api_call('revokeChatInviteLink', {
        'chat_id': chat_id,
        'invite_link': str(invite_link).strip(),
    })


def answer_callback_query(callback_query_id, text='', show_alert=False):
    return tg_api_call('answerCallbackQuery', {
        'callback_query_id': callback_query_id,
        'text': str(text)[:195],
        'show_alert': bool(show_alert),
    })


def edit_message_text(chat_id, message_id, text, inline_keyboard=None):
    payload = {
        'chat_id': chat_id,
        'message_id': message_id,
        'text': _safe_clip_tg_text(text, 4096),
        'parse_mode': 'HTML',
        'disable_web_page_preview': True,
    }
    if inline_keyboard is not None:
        payload['reply_markup'] = {'inline_keyboard': inline_keyboard}
    res = tg_api_call('editMessageText', payload)
    if not res.get('ok') and 'parse' in str(res.get('error', '')).lower():
        plain = dict(payload)
        plain.pop('parse_mode', None)
        plain['text'] = _safe_clip_tg_text(_strip_tg_html(text), 4096)
        res = tg_api_call('editMessageText', plain)
    return res


def edit_message_caption(chat_id, message_id, caption, inline_keyboard=None):
    payload = {
        'chat_id': chat_id,
        'message_id': message_id,
        'caption': _safe_clip_tg_text(caption or '', 1020),
        'parse_mode': 'HTML',
    }
    if inline_keyboard is not None:
        payload['reply_markup'] = {'inline_keyboard': inline_keyboard}
    res = tg_api_call('editMessageCaption', payload)
    if not res.get('ok') and 'parse' in str(res.get('error', '')).lower():
        plain = dict(payload)
        plain.pop('parse_mode', None)
        plain['caption'] = _safe_clip_tg_text(_strip_tg_html(caption or ''), 1020)
        res = tg_api_call('editMessageCaption', plain)
    return res


def edit_message_reply_markup(chat_id, message_id, inline_keyboard):
    payload = {
        'chat_id': chat_id,
        'message_id': message_id,
        'reply_markup': {'inline_keyboard': inline_keyboard},
    }
    return tg_api_call('editMessageReplyMarkup', payload)


def get_chat_member_count(chat_id):
    if not chat_id:
        return None
    res = tg_api_call('getChatMemberCount', {'chat_id': chat_id}, timeout=5)
    if res.get('ok') and isinstance(res.get('result'), int):
        return res['result']
    return None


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
            'caption': _safe_clip_tg_text(caption or '', 1020),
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
    _TELEGRAM_SEND_POOL.submit(
        _do_send_telegram_animation,
        chat_id, animation, caption, fallback_animation, message_thread_id, reply_to_message_id,
    )
    return True


def send_telegram_photo(
    chat_id,
    photo_url,
    caption='',
    button_text=None,
    button_url=None,
    message_thread_id=None,
    inline_keyboard=None,
):
    if not chat_id or not photo_url:
        return {'ok': False, 'error': 'Faltan parámetros'}
    payload = {
        'chat_id': chat_id,
        'photo': photo_url,
        'caption': _safe_clip_tg_text(caption or '', 1020),
        'parse_mode': 'HTML',
    }
    if message_thread_id is not None:
        try:
            tid = int(message_thread_id)
            if tid > 1:
                payload['message_thread_id'] = tid
        except (ValueError, TypeError):
            pass
    if inline_keyboard:
        payload['reply_markup'] = {'inline_keyboard': inline_keyboard}
    elif button_text and button_url:
        payload['reply_markup'] = {'inline_keyboard': [[{'text': button_text, 'url': button_url}]]}
    res = tg_api_call('sendPhoto', payload, timeout=10)
    if not res.get('ok') and 'message_thread_id' in payload and 'thread' in str(res.get('error', '')).lower():
        retry_p = dict(payload)
        retry_p.pop('message_thread_id', None)
        res = tg_api_call('sendPhoto', retry_p, timeout=10)
    if not res.get('ok') and any(k in str(res.get('error', '')).lower() for k in ('parse entities', "can't parse", 'unsupported start tag')):
        plain_p = dict(payload)
        plain_p.pop('parse_mode', None)
        plain_p['caption'] = _safe_clip_tg_text(_strip_tg_html(caption or ''), 1020)
        res = tg_api_call('sendPhoto', plain_p, timeout=10)
    return res


def _post_tg_multipart(method, fields, file_field, filename, file_bytes, content_type='image/jpeg', timeout=12):
    """Envía una petición multipart/form-data a Telegram Bot API sin dependencias externas."""
    token = getattr(settings, 'TELEGRAM_BOT_TOKEN', None)
    if not token:
        return {'ok': False, 'error': 'TELEGRAM_BOT_TOKEN no configurado'}
    import uuid as _uuid
    boundary = f"----CelestiaBoundary{_uuid.uuid4().hex}"
    chunks = []
    for k, v in (fields or {}).items():
        if v is None:
            continue
        chunks.append(f"--{boundary}\r\n".encode('utf-8'))
        chunks.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode('utf-8'))
        chunks.append(str(v).encode('utf-8'))
        chunks.append(b"\r\n")
    safe_fn = _re.sub(r'[^A-Za-z0-9_.-]+', '_', str(filename or 'photo.jpg'))[:64] or 'photo.jpg'
    chunks.append(f"--{boundary}\r\n".encode('utf-8'))
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_fn}"\r\n'
        f'Content-Type: {content_type}\r\n\r\n'.encode('utf-8')
    )
    chunks.append(bytes(file_bytes))
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode('utf-8'))
    body = b"".join(chunks)
    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        req = urllib.request.Request(
            url,
            data=body,
            headers={'Content-Type': f'multipart/form-data; boundary={boundary}'},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as he:
        try:
            err_body = he.read().decode('utf-8')
            parsed = json.loads(err_body)
            return {'ok': False, 'status': he.code, 'error': parsed.get('description', err_body)}
        except Exception:
            return {'ok': False, 'status': he.code, 'error': str(he)}
    except Exception as e:
        print(f"⚠️ Error Telegram multipart ({method}): {e}")
        return {'ok': False, 'error': str(e)}


def send_telegram_photo_bytes(
    chat_id,
    photo_bytes,
    filename='idol.jpg',
    caption='',
    button_text=None,
    button_url=None,
    message_thread_id=None,
    inline_keyboard=None,
):
    """Envía una imagen en bytes (ej. archivo local o base64) por Telegram sendPhoto."""
    if not chat_id or not photo_bytes:
        return {'ok': False, 'error': 'Faltan parámetros'}
    ext = str(filename or '').lower().rsplit('.', 1)[-1]
    ctype = {
        'png': 'image/png',
        'webp': 'image/webp',
        'jpeg': 'image/jpeg',
        'jpg': 'image/jpeg',
    }.get(ext, 'image/jpeg')
    fields = {
        'chat_id': str(chat_id),
        'caption': _safe_clip_tg_text(caption or '', 1020),
        'parse_mode': 'HTML',
    }
    if message_thread_id is not None:
        try:
            tid = int(message_thread_id)
            if tid > 1:
                fields['message_thread_id'] = str(tid)
        except (ValueError, TypeError):
            pass
    if inline_keyboard:
        fields['reply_markup'] = json.dumps({'inline_keyboard': inline_keyboard}, ensure_ascii=False)
    elif button_text and button_url:
        fields['reply_markup'] = json.dumps({'inline_keyboard': [[{'text': button_text, 'url': button_url}]]}, ensure_ascii=False)
    res = _post_tg_multipart('sendPhoto', fields, 'photo', filename, photo_bytes, content_type=ctype, timeout=12)
    if not res.get('ok') and 'message_thread_id' in fields and 'thread' in str(res.get('error', '')).lower():
        retry_f = dict(fields)
        retry_f.pop('message_thread_id', None)
        res = _post_tg_multipart('sendPhoto', retry_f, 'photo', filename, photo_bytes, content_type=ctype, timeout=12)
    if not res.get('ok') and any(k in str(res.get('error', '')).lower() for k in ('parse entities', "can't parse", 'unsupported start tag')):
        plain_f = dict(fields)
        plain_f.pop('parse_mode', None)
        plain_f['caption'] = _safe_clip_tg_text(_strip_tg_html(caption or ''), 1020)
        res = _post_tg_multipart('sendPhoto', plain_f, 'photo', filename, photo_bytes, content_type=ctype, timeout=12)
    return res


def inspect_telegram_user_profile(user_id, fetch_photo_b64=True, timeout=4):
    """
    Consulta getChat y getUserProfilePhotos en Telegram para verificar:
    - Si el usuario tiene foto de perfil pública visible (no vacía ni oculta por privacidad)
    - Su nombre actual en Telegram (first_name + last_name) y @username
    - Miniatura base64 segura para mostrar al Staff sin exponer el token del bot
    """
    out = {
        'has_public_photo': None,
        'photo_count': 0,
        'tg_photo_data': '',
        'tg_full_name': '',
        'tg_username': '',
        'api_error': '',
    }
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        out['api_error'] = 'ID inválido'
        return out
    if uid <= 0:
        out['api_error'] = 'ID inválido'
        return out
    token = getattr(settings, 'TELEGRAM_BOT_TOKEN', None)
    if not token:
        out['api_error'] = 'Sin token configurado'
        return out
    chosen_file_id = ''
    try:
        chat_res = tg_api_call('getChat', {'chat_id': uid}, timeout=timeout)
        if chat_res.get('ok') and isinstance(chat_res.get('result'), dict):
            ch = chat_res['result']
            fn = (ch.get('first_name') or '').strip()
            ln = (ch.get('last_name') or '').strip()
            out['tg_full_name'] = f"{fn} {ln}".strip()
            uname = (ch.get('username') or '').strip().lstrip('@')
            if uname:
                out['tg_username'] = f"@{uname}"
            ch_photo = ch.get('photo')
            if isinstance(ch_photo, dict) and ch_photo.get('small_file_id'):
                chosen_file_id = ch_photo['small_file_id']
                out['has_public_photo'] = True
    except Exception:
        pass
    try:
        ph_res = tg_api_call('getUserProfilePhotos', {'user_id': uid, 'limit': 1}, timeout=timeout)
        if ph_res.get('ok') and isinstance(ph_res.get('result'), dict):
            res_obj = ph_res['result']
            total_c = int(res_obj.get('total_count') or 0)
            photos = res_obj.get('photos') or []
            out['photo_count'] = total_c
            if total_c > 0 and photos and isinstance(photos[0], list) and photos[0]:
                out['has_public_photo'] = True
                sizes = photos[0]
                # Elegir miniatura mediana (~160-320px) para que cargue nítida y ligera
                best_sz = sizes[0]
                for sz in sizes:
                    w = int((sz or {}).get('width') or 0)
                    if 140 <= w <= 360:
                        best_sz = sz
                        break
                if (best_sz or {}).get('file_id'):
                    chosen_file_id = best_sz['file_id']
            elif total_c == 0 and not chosen_file_id:
                out['has_public_photo'] = False
        elif not ph_res.get('ok') and out['has_public_photo'] is None:
            out['api_error'] = str(ph_res.get('error') or '')
    except Exception as _pe:
        if out['has_public_photo'] is None:
            out['api_error'] = str(_pe)

    if fetch_photo_b64 and chosen_file_id:
        try:
            import base64 as _b64
            gf = tg_api_call('getFile', {'file_id': chosen_file_id}, timeout=timeout)
            fpath = ((gf.get('result') or {}).get('file_path') or '').strip()
            if gf.get('ok') and fpath:
                dl_url = f"https://api.telegram.org/file/bot{token}/{fpath}"
                with urllib.request.urlopen(dl_url, timeout=timeout) as rimg:
                    raw_img = rimg.read(95000)
                if raw_img and len(raw_img) <= 85000:
                    ext_l = fpath.lower().rsplit('.', 1)[-1]
                    mime = 'image/png' if ext_l == 'png' else ('image/webp' if ext_l == 'webp' else 'image/jpeg')
                    out['tg_photo_data'] = f"data:{mime};base64,{_b64.b64encode(raw_img).decode('ascii')}"
        except Exception:
            pass
    return out



def send_telegram_animation_result(
    chat_id,
    animation,
    caption='',
    message_thread_id=None,
    inline_keyboard=None,
):
    """Envía GIF/MP4 (URL o file_id) con soporte de inline_keyboard y devuelve dict completo."""
    if not chat_id or not animation:
        return {'ok': False, 'error': 'Faltan parámetros'}
    payload = {
        'chat_id': chat_id,
        'animation': animation,
        'caption': _safe_clip_tg_text(caption or '', 1020),
        'parse_mode': 'HTML',
    }
    if message_thread_id is not None:
        try:
            tid = int(message_thread_id)
            if tid > 1:
                payload['message_thread_id'] = tid
        except (ValueError, TypeError):
            pass
    if inline_keyboard:
        payload['reply_markup'] = {'inline_keyboard': inline_keyboard}
    res = tg_api_call('sendAnimation', payload, timeout=10)
    if not res.get('ok') and 'message_thread_id' in payload and 'thread' in str(res.get('error', '')).lower():
        retry_p = dict(payload)
        retry_p.pop('message_thread_id', None)
        res = tg_api_call('sendAnimation', retry_p, timeout=10)
    return res


CORE_BOT_COMMANDS = [
    {'command': 'menu', 'description': 'Abrir tu menú principal interactivo'},
    {'command': 'idols', 'description': 'Ver lista oficial de Idols'},
    {'command': 'disponible', 'description': 'Ponerse disponible para rol (Idols)'},
    {'command': 'buscorol', 'description': 'Publicar búsqueda de rol (Clientes)'},
    {'command': 'perfil', 'description': 'Ver tu perfil, posts y música'},
    {'command': 'top', 'description': 'Ranking de actividad y posts'},
    {'command': 'estrellas', 'description': 'Estrellas, misiones y tienda'},
    {'command': 'juegos', 'description': 'Ver juegos y dinámicas del chat'},
    {'command': 'hiatus', 'description': 'Activar o ver permisos de Hiatus'},
    {'command': 'ayuda', 'description': 'Guía rápida de comandos por tema'},
]

PRIVATE_BOT_COMMANDS = CORE_BOT_COMMANDS + [
    {'command': 'entrevista', 'description': 'Entrevista de ingreso a Celestia'},
]

STAFF_BOT_COMMANDS = [
    {'command': 'staff', 'description': 'Centro de control del Staff'},
] + CORE_BOT_COMMANDS


def sync_bot_commands(staff_ids=None):
    """Sincroniza en Telegram una lista limpia (~10 comandos) + scope privado para el Staff."""
    res_def = tg_api_call(
        'setMyCommands',
        {'commands': CORE_BOT_COMMANDS, 'scope': {'type': 'default'}},
        timeout=8,
    )
    res_grp = tg_api_call(
        'setMyCommands',
        {'commands': CORE_BOT_COMMANDS, 'scope': {'type': 'all_group_chats'}},
        timeout=8,
    )
    res_prv = tg_api_call(
        'setMyCommands',
        {'commands': PRIVATE_BOT_COMMANDS, 'scope': {'type': 'all_private_chats'}},
        timeout=8,
    )

    resolved_staff = []
    if staff_ids is not None:
        resolved_staff = list(staff_ids)
    else:
        try:
            from core import celestia_store as _store
            resolved_staff = list(_store.get_all_staff_tg_ids())
        except Exception:
            resolved_staff = []

    unique_staff = []
    seen = set()
    for raw_sid in resolved_staff:
        try:
            sid_int = int(raw_sid)
        except (ValueError, TypeError):
            continue
        if sid_int > 0 and sid_int not in seen:
            seen.add(sid_int)
            unique_staff.append(sid_int)

    staff_synced = 0
    for sid_int in unique_staff:
        r_st = tg_api_call(
            'setMyCommands',
            {
                'commands': STAFF_BOT_COMMANDS,
                'scope': {'type': 'chat', 'chat_id': sid_int},
            },
            timeout=6,
        )
        if isinstance(r_st, dict) and r_st.get('ok'):
            staff_synced += 1

    return {
        'ok': bool(res_def.get('ok') or res_grp.get('ok') or res_prv.get('ok')),
        'default_ok': bool(res_def.get('ok')),
        'group_ok': bool(res_grp.get('ok')),
        'private_ok': bool(res_prv.get('ok')),
        'commands_count': len(CORE_BOT_COMMANDS),
        'private_commands_count': len(PRIVATE_BOT_COMMANDS),
        'staff_commands_count': len(STAFF_BOT_COMMANDS),
        'staff_total': len(unique_staff),
        'staff_synced': staff_synced,
    }


def trigger_sync_bot_commands_bg(staff_ids=None, force=False):
    """Sincroniza los comandos de Telegram en segundo plano 1 vez cada 24h sin frenar el webhook."""
    try:
        from django.core.cache import cache as _cmd_cache
    except Exception:
        _cmd_cache = None

    cache_key = 'celestia_sync_bot_cmds_v3'
    if not force and _cmd_cache is not None:
        try:
            if _cmd_cache.get(cache_key):
                return False
            _cmd_cache.set(cache_key, 1, 86400)
        except Exception:
            pass

    def _bg_worker():
        try:
            sync_bot_commands(staff_ids=staff_ids)
        except Exception as _e:
            print(f"⚠️ Error sincronizando comandos en segundo plano: {_e}")

    t = threading.Thread(target=_bg_worker, daemon=True, name='celestia_cmd_sync')
    t.start()
    return True


def setup_bot_webhook_and_commands(base_url):
    """Registra el webhook en Telegram y configura la lista limpia oficial de comandos (/)."""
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
        'allowed_updates': [
            'message', 'edited_message', 'channel_post',
            'callback_query', 'chat_join_request', 'chat_member', 'message_reaction',
        ],
    }, timeout=10)

    cmd_sync = sync_bot_commands()
    info = tg_api_call('getWebhookInfo', {}, timeout=8)

    return {
        'ok': bool(wh.get('ok')),
        'bot_username': bot_user,
        'webhook_url': webhook_url,
        'webhook_result': wh,
        'commands_ok': bool(cmd_sync.get('ok')),
        'commands_sync': cmd_sync,
        'info': info.get('result') if info.get('ok') else {},
        'error': '' if wh.get('ok') else str(wh.get('error') or 'No se pudo configurar el webhook'),
    }
