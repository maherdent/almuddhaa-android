#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""عميل ترخيص نظام العيادة: تسجيل الجهاز، قراءة رسالة المطوّر، والتحقق من التوقيع."""
import os, json, uuid, time, sys, platform, sqlite3
import imaplib, email, email.utils, base64, logging, smtplib, secrets, hashlib
from email.message import EmailMessage
from pathlib import Path
from datetime import datetime, timezone, timedelta
from cryptography.hazmat.primitives import serialization
from cryptography.exceptions import InvalidSignature

DEVELOPER_EMAIL = 'maherrsehlydent@gmail.com'
LICENSE_SUBJECT_TAG = 'CLINIC-LICENSE'
POLL_SECONDS = 60
TRIAL_HOURS = 72
TRIAL_CLOCK_TOLERANCE_SECONDS = 300
_RUNTIME_LICENSE_OK = False
_MONITOR_STARTED = False

def runtime_license_ok():
    return bool(_RUNTIME_LICENSE_OK)


def _base(db_path):
    return os.path.dirname(os.path.abspath(db_path))

def _paths(db_path):
    b = _base(db_path)
    return {
        'device': os.path.join(b, '.license_device_id'),
        'clinic': os.path.join(b, '.clinic_id'),
        'license': os.path.join(b, 'clinic_license.json'),
        'public': os.path.join(b, 'license_public.pem'),
        'state': os.path.join(b, 'license_state.json'),
        'trial': os.path.join(b, '.clinic_trial_state.json'),
        'trial_token': os.path.join(b, 'clinic_trial_token.json'),
        'registration': os.path.join(b, '.clinic_registration.json'),
        'cancel': os.path.join(b, '.license_portal_cancelled'),
        'config': os.path.join(b, 'license_client.json'),
        'log': os.path.join(b, 'system.log'),
    }

def _log(db_path, message, *args):
    logging.getLogger('clinic.operations').info('LICENSE ' + message, *args)

def _read_json(path, default=None):
    try:
        with open(path, encoding='utf-8') as f: return json.load(f)
    except Exception: return default if default is not None else {}

def _write_json(path, obj):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f: json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)

def get_identity(db_path):
    p = _paths(db_path)
    for key in ('device', 'clinic'):
        if not os.path.exists(p[key]):
            with open(p[key], 'w', encoding='utf-8') as f: f.write(uuid.uuid4().hex)
    return Path(p['clinic']).read_text(encoding='utf-8').strip(), Path(p['device']).read_text(encoding='utf-8').strip()

def _settings(db_path):
    out = {}
    if not os.path.exists(db_path):
        try:
            candidate = resolve_clinic_db_path(db_path)
            if os.path.isfile(candidate): db_path = candidate
        except Exception:
            return out
    if not os.path.exists(db_path): return out
    try:
        c = sqlite3.connect(db_path, timeout=5)
        rows = c.execute("SELECT key,value FROM app_settings WHERE key IN ('email_sync_address','email_sync_password','email_sync_imap_host','email_sync_imap_port')").fetchall()
        c.close(); out = {str(k): str(v or '') for k,v in rows}
    except Exception: pass
    return out

def _cfg(db_path):
    """Email-only licensing configuration. No service URL is read or used."""
    p = _paths(db_path)
    cfg = _read_json(p['config'], {})
    # Remove the obsolete HTTP endpoint from existing installations without
    # disturbing mailbox credentials or any other user configuration.
    if 'service_url' in cfg:
        cfg.pop('service_url', None)
        _write_json(p['config'], cfg)
    settings = _settings(db_path)
    mailbox = (os.environ.get('CLINIC_LICENSE_EMAIL') or cfg.get('mailbox_email')
               or settings.get('email_sync_address', '')).strip()
    password = (os.environ.get('CLINIC_LICENSE_IMAP_PASSWORD') or cfg.get('imap_password')
                or settings.get('email_sync_password', ''))
    return {
        'email': mailbox,
        'password': password,
        'imap_host': os.environ.get('CLINIC_LICENSE_IMAP_HOST') or cfg.get('imap_host') or settings.get('email_sync_imap_host') or 'imap.gmail.com',
        'imap_port': int(os.environ.get('CLINIC_LICENSE_IMAP_PORT') or cfg.get('imap_port') or settings.get('email_sync_imap_port') or 993),
        'smtp_host': os.environ.get('CLINIC_LICENSE_SMTP_HOST') or cfg.get('smtp_host') or 'smtp.gmail.com',
        'smtp_port': int(os.environ.get('CLINIC_LICENSE_SMTP_PORT') or cfg.get('smtp_port') or 465),
        'smtp_password': os.environ.get('CLINIC_LICENSE_SMTP_PASSWORD') or cfg.get('smtp_password') or password,
    }

def _trial_write(db_path, record):
    """Persist trial metadata in two local files; fail closed if persistence fails."""
    p = _paths(db_path)
    state = _read_json(p['state'], {})
    state['trial'] = record
    _write_json(p['state'], state)
    _write_json(p['trial'], record)


def trial_status(db_path, create=False):
    """Read the immutable 72-hour trial grant issued by the license manager."""
    p = _paths(db_path)
    token = _read_json(p['trial_token'], None)
    if not token:
        # Do not silently start a trial. A previous local-only trial marker is
        # recognized for migration, but it is never reset or extended here.
        return 'not_started', TRIAL_HOURS * 3600, 'لم تبدأ الفترة التجريبية بعد.'
    try:
        payload = verify_signed_object(db_path, token)
        clinic_id, device_id = get_identity(db_path)
        if payload.get('format') != 'clinic-trial-v1' or payload.get('clinic_id') != clinic_id or payload.get('device_id') != device_id:
            return 'expired', 0, 'رمز التجربة لا يطابق هوية العيادة أو الجهاز.'
        start = datetime.fromisoformat(payload['trial_started_at']).astimezone(timezone.utc)
        end = datetime.fromisoformat(payload['trial_expires_at']).astimezone(timezone.utc)
        now_utc = datetime.now(timezone.utc)
        state_obj = _read_json(p['state'], {})
        marker_a = _read_json(p['trial'], None)
        marker_b = state_obj.get('trial') if isinstance(state_obj,dict) else None
        if marker_a is not None and marker_b is not None and marker_a != marker_b:
            return 'expired', 0, 'سجلا متابعة التجربة غير متطابقين؛ تم إيقاف التشغيل احتياطياً.'
        clock_state = marker_a if isinstance(marker_a,dict) else (marker_b if isinstance(marker_b,dict) else {})
        if (os.path.exists(p['trial']) or (isinstance(state_obj,dict) and 'trial' in state_obj)) and not clock_state:
            return 'expired', 0, 'سجل متابعة التجربة تالف؛ تم إيقاف التشغيل احتياطياً.'
        try: last_seen = datetime.fromisoformat(clock_state.get('last_seen_at','')).astimezone(timezone.utc) if clock_state.get('last_seen_at') else None
        except Exception: last_seen = None
        if clock_state.get('started_at') and datetime.fromisoformat(clock_state['started_at']).astimezone(timezone.utc) != start:
            return 'expired', 0, 'بداية رمز التجربة لا تطابق سجل الجهاز المحلي.'
        if last_seen and now_utc.timestamp() + TRIAL_CLOCK_TOLERANCE_SECONDS < last_seen.timestamp():
            return 'expired', 0, 'تم رصد إرجاع ساعة الجهاز إلى وقت سابق؛ لا يمكن تمديد التجربة.'
        if now_utc < start - timedelta(minutes=5) or end != start + timedelta(hours=TRIAL_HOURS):
            return 'expired', 0, 'تواريخ رمز التجربة غير صالحة.'
        left = max(0, int((end-now_utc).total_seconds()))
        _trial_write(db_path, {'clinic_id':clinic_id,'device_id':device_id,'started_at':start.isoformat(),
                               'last_seen_at':max(now_utc,last_seen).isoformat() if last_seen else now_utc.isoformat(),
                               'duration_seconds':TRIAL_HOURS*3600,'status':'active' if left else 'expired'})
        return ('active' if left else 'expired'), left, ('الفترة التجريبية سارية.' if left else 'انتهت الفترة التجريبية المجانية (72 ساعة).')
    except Exception as ex:
        return 'expired', 0, 'تعذر التحقق من رمز التجربة الموقع: ' + str(ex)


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')

def _public_key(db_path):
    p = _paths(db_path)['public']
    if not os.path.isfile(p): raise RuntimeError('ملف المفتاح العام license_public.pem غير موجود بجانب قاعدة البيانات.')
    return serialization.load_pem_public_key(Path(p).read_bytes())

def verify_signed_object(db_path, obj):
    try:
        payload = obj['payload']; sig = bytes.fromhex(obj['signature'])
        _public_key(db_path).verify(sig, _canonical(payload))
        return payload
    except InvalidSignature:
        raise ValueError('التوقيع الرقمي غير صحيح.')
    except Exception as ex:
        raise ValueError('تعذر التحقق من ملف الترخيص: ' + str(ex))

def verify_license_file(db_path, license_obj=None):
    p = _paths(db_path)
    obj = license_obj if license_obj is not None else _read_json(p['license'], None)
    if not obj: return False, 'لا يوجد ملف ترخيص لهذا الجهاز.', None
    try:
        payload = verify_signed_object(db_path, obj)
        clinic_id, device_id = get_identity(db_path)
        if payload.get('format') != 'clinic-license-v1': return False, 'صيغة الترخيص غير مدعومة.', None
        if payload.get('clinic_id') != clinic_id: return False, 'الترخيص صادر لعيادة أخرى.', None
        if payload.get('device_id') != device_id: return False, 'الترخيص صادر لجهاز آخر.', None
        exp = payload.get('expires_at')
        if exp and datetime.fromisoformat(exp).astimezone(timezone.utc) < datetime.now(timezone.utc):
            return False, 'انتهت صلاحية الترخيص.', None
        return True, 'الترخيص المحلي صحيح.', payload
    except Exception as ex: return False, str(ex), None

def _smtp_send(db_path, to_addr, subject, body, profile=None):
    """Send a licensing message through the configured mailbox using SMTP/TLS."""
    cfg = _cfg(db_path)
    profile = profile if isinstance(profile, dict) else {}
    sender = str(profile.get('clinic_email') or cfg.get('email') or '').strip()
    password = str(profile.get('smtp_password') or cfg.get('smtp_password') or '')
    host = str(profile.get('smtp_host') or cfg.get('smtp_host') or 'smtp.gmail.com').strip()
    port = int(profile.get('smtp_port') or cfg.get('smtp_port') or 465)
    if not sender or not password:
        raise RuntimeError('بيانات SMTP غير مكتملة. أدخل بريد العيادة وكلمة مرور تطبيق البريد.')
    if port not in (465, 587):
        raise ValueError('منفذ SMTP يجب أن يكون 465 أو 587.')
    msg = EmailMessage()
    msg['From'] = sender
    msg['To'] = to_addr
    msg['Subject'] = subject
    msg.set_content(body)
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=25) as server:
            server.login(sender, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=25) as server:
            server.ehlo(); server.starttls(); server.ehlo()
            server.login(sender, password)
            server.send_message(msg)


def _send_developer_request(db_path, request_type, data, profile=None):
    """Send a machine-readable request by email; the developer replies with a signed JSON attachment."""
    clinic_id, device_id = get_identity(db_path)
    request_id = uuid.uuid4().hex
    envelope = {
        'protocol': 'clinic-license-email-v1',
        'request_type': str(request_type),
        'request_id': request_id,
        'sent_at': datetime.now(timezone.utc).isoformat(),
        'clinic_id': clinic_id,
        'device_id': device_id,
        'data': data if isinstance(data, dict) else {},
    }
    body = json.dumps(envelope, ensure_ascii=False, sort_keys=True, indent=2)
    subject = f'[{LICENSE_SUBJECT_TAG}] {request_type.upper()} {clinic_id} {device_id}'
    _smtp_send(db_path, DEVELOPER_EMAIL, subject, body, profile=profile)
    return request_id


def register_device(db_path):
    """No automatic registration. Registration is sent only after explicit UI confirmation."""
    _log(db_path, 'automatic registration blocked; waiting for explicit user action')
    return False, 'لن يُرسل طلب التسجيل تلقائياً. استخدم صفحة تسجيل العيادة.'


def check_license_email(db_path):
    """Fetch developer replies; accept only signed JSON objects bound to this device."""
    cfg = _cfg(db_path)
    paths = _paths(db_path)
    if not cfg['email'] or not cfg['password']:
        return False, 'بيانات IMAP غير مكتملة في إعدادات البريد.'
    clinic_id, device_id = get_identity(db_path)
    mail = None
    try:
        mail = imaplib.IMAP4_SSL(cfg['imap_host'], cfg['imap_port'], timeout=25)
        mail.login(cfg['email'], cfg['password'])
        mail.select('INBOX')
        typ, data = mail.search(None, 'FROM', '"' + DEVELOPER_EMAIL + '"', 'SUBJECT', '"' + LICENSE_SUBJECT_TAG + '"')
        if typ != 'OK':
            return False, 'تعذر البحث في صندوق البريد.'
        state = _read_json(paths['state'], {})
        seen = set(str(x) for x in state.get('license_email_uids', []))
        for uid in (data[0].split() if data and data[0] else []):
            uid_s = uid.decode() if isinstance(uid, bytes) else str(uid)
            if uid_s in seen:
                continue
            typ2, parts = mail.fetch(uid, '(RFC822)')
            if typ2 != 'OK' or not parts or not parts[0]:
                continue
            message = email.message_from_bytes(parts[0][1])
            sender = email.utils.parseaddr(message.get('From', ''))[1].strip().lower()
            subject = str(email.header.make_header(email.header.decode_header(message.get('Subject', ''))))
            if sender != DEVELOPER_EMAIL.lower() or LICENSE_SUBJECT_TAG not in subject:
                continue
            accepted = False
            for part in message.walk():
                if part.get_content_maintype() == 'multipart':
                    continue
                filename = (part.get_filename() or '').lower()
                if not filename.endswith('.json'):
                    continue
                raw = part.get_payload(decode=True)
                if not raw or len(raw) > 64 * 1024:
                    continue
                try:
                    signed = json.loads(raw.decode('utf-8'))
                    payload = verify_signed_object(db_path, signed)
                except Exception as ex:
                    _log(db_path, 'signed email attachment rejected: %r', ex)
                    continue
                fmt = payload.get('format')
                if payload.get('device_id') != device_id:
                    _log(db_path, 'signed email ignored: device mismatch format=%s', fmt)
                    continue
                if fmt == 'clinic-registration-v1':
                    required = ('clinic_id', 'clinic_name', 'clinic_start_date', 'request_id')
                    registration_meta = _read_json(paths['registration'], {})
                    if not all(payload.get(k) for k in required):
                        continue
                    if registration_meta.get('registration_request_id') and payload.get('request_id') != registration_meta.get('registration_request_id'):
                        continue
                    result = {'clinic_id': payload['clinic_id'], 'clinic_name': payload['clinic_name'],
                              'clinic_start_date': payload['clinic_start_date']}
                    _save_clinic_registration(db_path, result, payload.get('contact_email') or cfg['email'],
                                               _read_json(paths['registration'], {}).get('profile'))
                    _log(db_path, 'signed clinic registration accepted clinic_id=%s', payload['clinic_id'])
                    accepted = True
                elif fmt == 'clinic-trial-v1':
                    current_state = _read_json(paths['state'], {})
                    if (payload.get('clinic_id') != clinic_id or
                        payload.get('request_id') != current_state.get('trial_request_id')):
                        continue
                    try:
                        start = datetime.fromisoformat(payload['trial_started_at']).astimezone(timezone.utc)
                        end = datetime.fromisoformat(payload['trial_expires_at']).astimezone(timezone.utc)
                    except Exception:
                        continue
                    if end - start != timedelta(hours=TRIAL_HOURS):
                        _log(db_path, 'trial grant rejected: duration is not exactly 72 hours')
                        continue
                    _write_json(paths['trial_token'], signed)
                    state['trial_request_pending'] = False
                    _write_json(paths['state'], state)
                    _log(db_path, 'signed 72-hour trial grant accepted expires=%s', payload.get('trial_expires_at'))
                    accepted = True
                elif fmt == 'clinic-license-v1':
                    current_state = _read_json(paths['state'], {})
                    ok, reason, lic = verify_license_file(db_path, signed)
                    if (not ok or lic.get('clinic_id') != clinic_id or
                        payload.get('request_id') != current_state.get('license_request_id')):
                        _log(db_path, 'license email rejected: %s', reason)
                        continue
                    _write_json(paths['license'], signed)
                    state = _read_json(paths['state'], {})
                    state['last_server_check'] = datetime.now(timezone.utc).isoformat()
                    state['explicit_license_request'] = False
                    state['license_request_pending'] = False
                    state.pop('revoked_license_id', None)
                    _write_json(paths['state'], state)
                    _log(db_path, 'signed license accepted license_id=%s', lic.get('license_id'))
                    accepted = True
                elif fmt == 'clinic-license-status-v1':
                    license_ok, _, lic = verify_license_file(db_path)
                    current_state = _read_json(paths['state'], {})
                    if (not license_ok or payload.get('clinic_id') != clinic_id or
                        payload.get('license_id') != lic.get('license_id') or
                        payload.get('request_id') != current_state.get('status_request_id')):
                        continue
                    state = _read_json(paths['state'], {})
                    state['last_server_check'] = datetime.now(timezone.utc).isoformat()
                    state['last_signed_status'] = payload.get('status')
                    state['status_license_id'] = lic.get('license_id')
                    if payload.get('status') != 'active':
                        state['revoked_license_id'] = lic.get('license_id')
                    else:
                        state.pop('revoked_license_id', None)
                    _write_json(paths['state'], state)
                    _log(db_path, 'signed license status accepted status=%s', payload.get('status'))
                    accepted = True
                if accepted:
                    seen.add(uid_s)
                    state = _read_json(paths['state'], {})
                    state['license_email_uids'] = list(seen)[-300:]
                    _write_json(paths['state'], state)
                    return True, 'تم استلام رد المطوّر والتحقق من توقيعه وربطه بهذا الجهاز.'
            # Do not mark messages without a recognized, valid signed attachment as processed.
        return False, 'لا توجد رسالة رد موقّعة وصالحة جديدة من المطوّر.'
    except Exception as ex:
        _log(db_path, 'license IMAP check failed: %r', ex)
        return False, 'تعذر قراءة البريد: ' + str(ex)
    finally:
        if mail is not None:
            try: mail.logout()
            except Exception: pass

def upload_error_events(db_path, limit=50, force=False):
    """Diagnostics are intentionally disabled in the email-only licensing client."""
    return False, 'diagnostics_upload_disabled'

def heartbeat(db_path):
    """No HTTP heartbeat exists. Signed status replies arrive as email attachments."""
    ok, reason, lic = verify_license_file(db_path)
    if not ok:
        return False, reason
    state = _read_json(_paths(db_path)['state'], {})
    if state.get('revoked_license_id') == lic.get('license_id'):
        return False, 'تم إيقاف هذا الترخيص برسالة موقعة من المطوّر.'
    return True, 'local_signed_license_valid'

def _save_clinic_registration(db_path, result, email_addr, profile=None):
    p = _paths(db_path)
    with open(p['clinic'], 'w', encoding='utf-8') as f: f.write(str(result['clinic_id']))
    meta = {'clinic_id':result['clinic_id'],'clinic_name':result['clinic_name'],
            'clinic_start_date':result['clinic_start_date'],'contact_email':email_addr,
            'registered_at':datetime.now(timezone.utc).isoformat()}
    if isinstance(profile, dict): meta['profile'] = {k:str(v)[:240] for k,v in profile.items() if k in ('clinic_address','clinic_phone','owner_name','owner_mobile','server_mobile','server_email','clinic_email','smtp_host','smtp_port')}
    meta['registration_pending'] = False
    _write_json(p['registration'], meta)
    state = _read_json(p['state'], {})
    state['registration_request_pending'] = False
    _write_json(p['state'], state)
    return meta

def register_clinic_with_manager(db_path, clinic_name, email_addr, join_confirm=False, profile=None):
    """Send clinic registration request by SMTP; wait for signed IMAP registration reply."""
    paths = _paths(db_path)
    existing = _read_json(paths['registration'], {})
    if existing.get('clinic_id') and existing.get('clinic_name') and existing.get('clinic_name') != clinic_name.strip():
        return {'error': 'اسم العيادة مسجل مسبقاً ولا يمكن تغييره.'}
    if not os.path.isfile(paths['public']):
        return {'error': 'ملف المفتاح العام license_public.pem غير موجود بجانب قاعدة البيانات.'}
    old_trial = _read_json(paths['trial'], None)
    old_state = _read_json(paths['state'], {})
    state_trial = old_state.get('trial') if isinstance(old_state, dict) else None
    if old_trial is not None and state_trial is not None and old_trial != state_trial:
        return {'error': 'سجلا التجربة المحليان غير متطابقين؛ أوقف التسجيل واطلب مراجعة المطوّر.'}
    old_record = old_trial if isinstance(old_trial, dict) else state_trial
    old_started = old_record.get('started_at', '') if isinstance(old_record, dict) else ''
    if (os.path.exists(paths['trial']) or (isinstance(old_state, dict) and 'trial' in old_state)) and not old_started:
        return {'error': 'سجل التجربة السابق تالف؛ لا يمكن بدء تجربة جديدة تلقائياً.'}
    clean_profile = {k: str(v)[:240] for k, v in (profile or {}).items()
                     if k in ('clinic_address', 'clinic_phone', 'owner_name', 'owner_mobile',
                              'server_mobile', 'server_email', 'clinic_email', 'smtp_host', 'smtp_port')}
    try:
        request_id = _send_developer_request(db_path, 'REGISTER', {
            'clinic_name': clinic_name.strip(), 'contact_email': email_addr,
            'device_name': platform.node() or 'Clinic device', 'platform': sys.platform,
            'join_confirm': bool(join_confirm), 'existing_clinic_id': get_identity(db_path)[0],
            'legacy_trial_started_at': old_started, 'profile': clean_profile,
        }, profile=profile)
        meta = _read_json(paths['registration'], {})
        meta.update({'clinic_name_pending': clinic_name.strip(), 'contact_email': email_addr,
                     'profile': clean_profile, 'registration_request_id': request_id,
                     'registration_pending': True})
        _write_json(paths['registration'], meta)
        state = _read_json(paths['state'], {})
        state['registration_request_pending'] = True
        _write_json(paths['state'], state)
        _log(db_path, 'clinic registration email sent request_id=%s', request_id)
        return {'status': 'registration_pending', 'request_id': request_id,
                'message': 'أُرسل طلب تسجيل العيادة إلى المطوّر عبر البريد. انتظر رسالة التسجيل الموقّعة؛ لن تبدأ التجربة قبل وصولها.'}
    except Exception as ex:
        _log(db_path, 'clinic registration email failed: %r', ex)
        return {'error': 'تعذر إرسال طلب التسجيل عبر SMTP: ' + str(ex)}

def start_registered_trial(db_path):
    """Explicitly request the one-time 72-hour signed trial by email."""
    meta = _read_json(_paths(db_path)['registration'], {})
    if not meta.get('clinic_id'):
        return False, 'سجّل العيادة وانتظر رد التسجيل الموقّع أولاً.'
    if meta.get('profile') and not meta.get('developer_notice_sent', True):
        return False, 'لم يكتمل إرسال بيانات تسجيل العيادة إلى المطوّر.'
    status, left, message = trial_status(db_path, create=False)
    if status == 'active':
        return True, message
    if status == 'expired' and os.path.isfile(_paths(db_path)['trial_token']):
        return False, 'انتهت التجربة الوحيدة الممنوحة لهذه العيادة؛ لا يمكن طلب تجربة جديدة.'
    state = _read_json(_paths(db_path)['state'], {})
    if state.get('trial_request_pending'):
        return True, 'طلب بدء التجربة أُرسل سابقاً؛ ننتظر رمز التجربة الموقّع عبر البريد.'
    try:
        request_id = _send_developer_request(db_path, 'START_TRIAL', {
            'clinic_id': meta['clinic_id'], 'clinic_name': meta.get('clinic_name', ''),
            'clinic_start_date': meta.get('clinic_start_date', ''),
            'duration_hours': TRIAL_HOURS, 'user_confirmed': True,
        })
        state['trial_request_pending'] = True
        state['trial_request_id'] = request_id
        _write_json(_paths(db_path)['state'], state)
        return True, 'أُرسل طلب بدء التجربة عبر البريد. تبدأ الساعات الـ72 فقط عند وصول رمز التجربة الموقّع والتحقق منه.'
    except Exception as ex:
        _log(db_path, 'trial request email failed: %r', ex)
        return False, 'تعذر إرسال طلب التجربة عبر SMTP: ' + str(ex)

def send_trial_ping(db_path):
    """Send a low-frequency trial status notice by email for the developer's records."""
    meta = _read_json(_paths(db_path)['registration'], {})
    if not meta.get('clinic_id'):
        return False
    state = _read_json(_paths(db_path)['state'], {})
    last = state.get('last_trial_notice_sent_at')
    try:
        if last and datetime.now(timezone.utc) - datetime.fromisoformat(last).astimezone(timezone.utc) < timedelta(hours=24):
            return True
    except Exception:
        pass
    trial, left, _ = trial_status(db_path, create=False)
    license_ok, _, lic = verify_license_file(db_path)
    try:
        request_id = _send_developer_request(db_path, 'TRIAL_STATUS', {
            'clinic_id': meta['clinic_id'], 'trial_status': trial,
            'seconds_left': left, 'license_status': 'active' if license_ok else 'unlicensed',
            'license_id': lic.get('license_id') if license_ok else None,
        })
        state['last_trial_notice_sent_at'] = datetime.now(timezone.utc).isoformat()
        state['last_trial_notice_request_id'] = request_id
        _write_json(_paths(db_path)['state'], state)
        return True
    except Exception as ex:
        _log(db_path, 'trial status email failed: %r', ex)
        return False

def submit_license_request(db_path, email_addr=''):
    """Send an explicit license request through SMTP; wait for signed license JSON by IMAP."""
    paths = _paths(db_path)
    meta = _read_json(paths['registration'], {})
    if not meta.get('clinic_id'):
        return False, 'يجب تسجيل العيادة وانتظار رد التسجيل الموقّع أولاً.'
    state = _read_json(paths['state'], {})
    if state.get('license_request_pending'):
        return True, 'طلب الترخيص أُرسل سابقاً؛ ننتظر ملف الترخيص الموقّع عبر البريد.'
    try:
        request_id = _send_developer_request(db_path, 'REQUEST_LICENSE', {
            'clinic_id': meta['clinic_id'], 'contact_email': email_addr or meta.get('contact_email', ''),
            'user_confirmed': True,
        })
        state['explicit_license_request'] = True
        state['license_request_pending'] = True
        state['license_request_id'] = request_id
        _write_json(paths['state'], state)
        _log(db_path, 'explicit license request email sent request_id=%s', request_id)
        return True, 'أُرسل طلب الترخيص إلى المطوّر عبر SMTP. سيُفعّل الجهاز بعد استلام ملف JSON الموقّع والتحقق منه عبر IMAP.'
    except Exception as ex:
        _log(db_path, 'explicit license request email failed: %r', ex)
        return False, 'تعذر إرسال طلب الترخيص عبر SMTP: ' + str(ex)


LICENSE_PORTAL_HTML = r'''<!doctype html><html lang="ar" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>تسجيل العيادة والترخيص</title><style>body{font-family:Tahoma,Arial;background:#f3f5f7;color:#18212b;margin:0;padding:14px}.card{max-width:720px;margin:14px auto;background:white;border:1px solid #dce2e8;border-radius:14px;padding:18px}input,button{box-sizing:border-box;width:100%;padding:11px;margin:6px 0;border-radius:8px;border:1px solid #ccd4dc;font-size:15px}button{background:#1d5f91;color:white;border:0}button.alt{background:#536579}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:7px}small{color:#667085}#msg{white-space:pre-wrap;margin-top:12px}.hidden{display:none}</style><div class="card"><h2>تسجيل العيادة وإدارة الترخيص</h2><p>أدخل بيانات العيادة والبريد الإلكتروني. لن تبدأ التجربة ولن يُرسل طلب الترخيص قبل إتمام تأكيد استلام رسالة البريد وإرسال بيانات التسجيل إلى المطوّر.</p><div id="reg"><div class="grid"><div><label>اسم العيادة الثابت *</label><input id="clinic" maxlength="120" required></div><div><label>عنوان العيادة</label><input id="clinic_address"></div><div><label>رقم هاتف العيادة</label><input id="clinic_phone"></div><div><label>الاسم الثلاثي للطبيب الرئيسي *</label><input id="owner_name" required></div><div><label>جوال الطبيب صاحب العيادة</label><input id="owner_mobile"></div><div><label>جوال المخدّم</label><input id="server_mobile"></div><div><label>إيميل المخدّم</label><input id="server_email" type="email"></div><div><label>إيميل العيادة / بريد التواصل *</label><input id="email" type="email" required></div><div><label>كلمة مرور تطبيق البريد (لا تُحفظ)</label><input id="smtp_password" type="password" autocomplete="new-password"></div><div><label>خادم SMTP</label><input id="smtp_host" value="smtp.gmail.com"></div><div><label>منفذ SMTP</label><input id="smtp_port" type="number" value="465"></div></div><button onclick="sendCode()">إرسال رمز تأكيد البريد</button></div><div id="verify" class="hidden"><p>أُرسلت رسالة تحقق إلى بريد العيادة. أدخل الرمز الذي وصل إلى صندوق الوارد لتأكيد الاستلام.</p><input id="verify_code" inputmode="numeric" maxlength="6" placeholder="رمز التأكيد المكوّن من 6 أرقام"><button onclick="confirmRegistration(false)">تأكيد البريد وتسجيل العيادة</button></div><div id="join" class="hidden"><p id="joinmsg"></p><button onclick="confirmRegistration(true)">تأكيد أن الجهاز تابع للعيادة نفسها</button></div><div id="actions" class="hidden"><h3 id="clinicTitle"></h3><p id="clinicDate"></p><p>تم تأكيد البريد وإرسال بيانات التسجيل إلى المطوّر.</p><button id="trialBtn" onclick="act('/start-trial')">بدء التجربة المجانية (72 ساعة)</button><button id="requestBtn" class="alt" onclick="act('/request-license')">طلب الترخيص الآن</button><button class="alt" onclick="act('/cancel')">تأجيل وإيقاف التشغيل الآن</button></div><p id="msg"></p><small>لا تُرسل بيانات المرضى أو كلمات مرور البريد إلى مدير الترخيص أو المطوّر. كلمة مرور التطبيق تُستخدم مؤقتاً لإرسال البريد ولا تُحفظ.</small></div><script>
let pendingProfile=null;function v(id){return document.getElementById(id).value.trim();}function profile(){return {clinic_name:v('clinic'),clinic_address:v('clinic_address'),clinic_phone:v('clinic_phone'),owner_name:v('owner_name'),owner_mobile:v('owner_mobile'),server_mobile:v('server_mobile'),server_email:v('server_email'),clinic_email:v('email'),contact_email:v('email'),smtp_password:v('smtp_password'),smtp_host:v('smtp_host')||'smtp.gmail.com',smtp_port:parseInt(v('smtp_port')||'465',10)};}async function sendCode(){let p=profile();if(!p.clinic_name||!p.owner_name||!p.clinic_email||!p.smtp_password){msg.textContent='يرجى إدخال اسم العيادة والطبيب الرئيسي والبريد وكلمة مرور تطبيق البريد.';return;}pendingProfile=p;msg.textContent='جارٍ إرسال رسالة التحقق...';try{let r=await fetch('/send-registration-code',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(p)});let j=await r.json();if(!r.ok||j.error){msg.textContent=j.error||'تعذر إرسال رمز التحقق';return;}reg.classList.add('hidden');verify.classList.remove('hidden');msg.textContent=j.message;}catch(e){msg.textContent='تعذر الاتصال: '+e.message;}}async function confirmRegistration(joinConfirm){if(!pendingProfile){msg.textContent='أعد إرسال رمز التحقق أولاً.';return;}let payload={...pendingProfile,code:v('verify_code'),join_confirm:joinConfirm};msg.textContent='جارٍ تأكيد البريد وتسجيل العيادة وإبلاغ المطوّر...';try{let r=await fetch('/confirm-registration',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});let j=await r.json();if(j.status==='join_confirmation_required'){joinmsg.textContent=j.message+' الاسم: '+j.clinic_name+'، تاريخ بدء العيادة: '+j.clinic_start_date;document.getElementById('join').classList.remove('hidden');return;}if(!r.ok||j.error){msg.textContent=j.error||'تعذر إكمال التسجيل';return;}verify.classList.add('hidden');document.getElementById('join').classList.add('hidden');actions.classList.remove('hidden');clinicTitle.textContent=j.clinic_name;clinicDate.textContent='تاريخ بدء العيادة: '+j.clinic_start_date;msg.textContent=j.message||'اكتمل التسجيل.';pendingProfile=null;}catch(e){msg.textContent='تعذر الاتصال: '+e.message;}}async function act(path){let r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({contact_email:v('email')})});let j=await r.json();msg.textContent=j.message||j.error||j.status||'تم';}async function loadState(){try{let r=await fetch('/status');let s=await r.json();if(s.registered&&s.developer_notice_sent){reg.classList.add('hidden');verify.classList.add('hidden');actions.classList.remove('hidden');clinicTitle.textContent=s.clinic_name;clinicDate.textContent='تاريخ بدء العيادة: '+s.clinic_start_date;let tb=document.getElementById('trialBtn'),rb=document.getElementById('requestBtn');if(s.license_status==='active'){msg.textContent='الترخيص مفعّل وصالح محلياً. لا حاجة إلى بدء التجربة أو إرسال طلب ترخيص جديد.';tb.hidden=true;rb.hidden=true;}else if(s.trial_status==='active'){msg.textContent='التجربة سارية. المتبقي: '+Math.floor(s.seconds_left/3600)+' ساعة و'+Math.floor((s.seconds_left%3600)/60)+' دقيقة.';tb.textContent='استعادة/متابعة التجربة الحالية';}else if(s.trial_status==='expired'){msg.textContent='انتهت التجربة. لا يمكن بدء تجربة جديدة لهذه العيادة.';tb.disabled=true;}else{msg.textContent='العيادة مسجلة. اختر بدء التجربة أو إرسال طلب الترخيص عند رغبتك.';}}}catch(e){msg.textContent='تعذر قراءة حالة التسجيل: '+e.message}}loadState();setInterval(loadState,15000);
</script></html>
'''

def start_license_portal(db_path):
    """Start localhost registration portal with email receipt verification."""
    import threading, smtplib, secrets, hashlib
    from email.message import EmailMessage
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlparse
    if getattr(start_license_portal,'_started',False): return
    pending = {}
    lock = threading.Lock()

    def smtp_send(profile, to_addr, subject, body):
        host = str(profile.get('smtp_host') or 'smtp.gmail.com')[:160]
        port = int(profile.get('smtp_port') or 465)
        if port not in (465, 587): raise ValueError('منفذ SMTP يجب أن يكون 465 أو 587.')
        sender = str(profile.get('clinic_email') or '').strip()
        password = str(profile.get('smtp_password') or '')
        if not sender or not password: raise ValueError('بيانات البريد غير مكتملة.')
        msg = EmailMessage(); msg['From'] = sender; msg['To'] = to_addr; msg['Subject'] = subject; msg.set_content(body)
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=20) as server:
                server.login(sender, password); server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=20) as server:
                server.ehlo(); server.starttls(); server.ehlo(); server.login(sender, password); server.send_message(msg)

    def clean_profile(x):
        keys=('clinic_name','clinic_address','clinic_phone','owner_name','owner_mobile','server_mobile','server_email','clinic_email','contact_email','smtp_host','smtp_port')
        out={k:str(x.get(k,'')).strip()[:240] for k in keys}
        out['smtp_port']=int(x.get('smtp_port') or 465)
        if not out['clinic_name'] or not out['owner_name'] or not out['clinic_email']:
            raise ValueError('اسم العيادة والطبيب الرئيسي وبريد العيادة حقول إلزامية.')
        if out['smtp_port'] not in (465,587): raise ValueError('منفذ SMTP غير مدعوم.')
        return out

    class PortalHandler(BaseHTTPRequestHandler):
        def reply(self,obj,code=200):
            raw=json.dumps(obj,ensure_ascii=False).encode('utf-8'); self.send_response(code); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Content-Length',str(len(raw))); self.end_headers(); self.wfile.write(raw)
        def read_json(self):
            n=int(self.headers.get('Content-Length','0'))
            if n>16384: raise ValueError('حجم الطلب أكبر من الحد المسموح.')
            return json.loads(self.rfile.read(n).decode('utf-8') or '{}')
        def do_GET(self):
            path=urlparse(self.path).path
            if path=='/':
                raw=LICENSE_PORTAL_HTML.encode('utf-8'); self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Content-Length',str(len(raw))); self.end_headers(); self.wfile.write(raw)
            elif path=='/status':
                trial,left,msg=trial_status(db_path,False); meta=_read_json(_paths(db_path)['registration'],{})
                license_ok, license_message, _ = verify_license_file(db_path)
                license_status = 'active' if license_ok else ('invalid' if os.path.isfile(_paths(db_path)['license']) else 'none')
                self.reply({'registered':bool(meta.get('clinic_id')),'registration_pending':bool(meta.get('registration_pending')),'clinic_name':meta.get('clinic_name') or meta.get('clinic_name_pending',''),'clinic_start_date':meta.get('clinic_start_date',''),'contact_email':meta.get('contact_email',''),'developer_notice_sent':True,'trial_status':trial,'trial_request_pending':bool(_read_json(_paths(db_path)['state'],{}).get('trial_request_pending')),'license_request_pending':bool(_read_json(_paths(db_path)['state'],{}).get('license_request_pending')),'seconds_left':left,'message':msg,'license_status':license_status,'license_message':license_message})
            else:self.reply({'error':'not_found'},404)
        def do_POST(self):
            try:
                x=self.read_json(); path=urlparse(self.path).path
                if path=='/send-registration-code':
                    profile=clean_profile(x); password=str(x.get('smtp_password') or '')
                    if len(password)<8: return self.reply({'error':'كلمة مرور تطبيق البريد غير صالحة أو قصيرة.'},400)
                    code=f'{secrets.randbelow(1000000):06d}'
                    smtp_profile={**profile,'smtp_password':password}
                    smtp_send(smtp_profile,profile['clinic_email'],'تأكيد بريد تسجيل العيادة',f'رمز تأكيد البريد الخاص بتسجيل العيادة هو: {code}\nصلاحية الرمز 10 دقائق. لا تشارك هذا الرمز مع أحد.')
                    with lock: pending['entry']={'code_hash':hashlib.sha256(code.encode()).hexdigest(),'expires':time.time()+600,'profile':profile,'smtp_password':password}
                    return self.reply({'ok':True,'message':'تم إرسال رمز التحقق. أدخله بعد وصوله إلى صندوق البريد.'})
                if path=='/confirm-registration':
                    profile=clean_profile(x); code=str(x.get('code') or '').strip()
                    with lock: entry=pending.get('entry')
                    if not entry or time.time()>entry['expires']: return self.reply({'error':'انتهت صلاحية رمز التحقق. أرسل رمزاً جديداً.'},400)
                    if not secrets.compare_digest(hashlib.sha256(code.encode()).hexdigest(),entry['code_hash']): return self.reply({'error':'رمز التحقق غير صحيح.'},400)
                    profile=entry['profile']; profile['smtp_password']=entry['smtp_password']
                    # Store mailbox credentials in the app-private config so IMAP and SMTP
                    # can continue after this one-time email verification. Never send them to developer.
                    cfg_path=_paths(db_path)['config']; saved_cfg=_read_json(cfg_path,{})
                    saved_cfg.update({'mailbox_email':profile['clinic_email'],'imap_password':entry['smtp_password'],
                                      'smtp_password':entry['smtp_password'],'smtp_host':profile.get('smtp_host') or 'smtp.gmail.com',
                                      'smtp_port':int(profile.get('smtp_port') or 465)})
                    _write_json(cfg_path,saved_cfg)
                    profile['smtp_password']=entry['smtp_password']
                    result=register_clinic_with_manager(db_path,profile['clinic_name'],profile['contact_email'],bool(x.get('join_confirm')),profile)
                    if result.get('error'): return self.reply(result,400)
                    with lock: pending.pop('entry',None)
                    meta=_read_json(_paths(db_path)['registration'],{}); meta['email_verified_at']=datetime.now(timezone.utc).isoformat(); _write_json(_paths(db_path)['registration'],meta)
                    return self.reply({'ok':True,'pending':True,'clinic_name':profile['clinic_name'],'message':result.get('message','أُرسل طلب التسجيل عبر البريد. انتظر رد المطوّر الموقّع.')})
                if path=='/start-trial':
                    ok,msg=start_registered_trial(db_path); return self.reply({'ok':ok,'message':msg},200 if ok else 400)
                if path=='/request-license':
                    ok,msg=submit_license_request(db_path,x.get('contact_email','')); return self.reply({'ok':ok,'message':msg},200 if ok else 400)
                if path=='/cancel':
                    Path(_paths(db_path)['cancel']).write_text('cancelled',encoding='utf-8'); return self.reply({'ok':True,'message':'تم تأجيل التفعيل. أعد تشغيل النظام عندما ترغب بالمتابعة.'})
                return self.reply({'error':'not_found'},404)
            except Exception as ex: return self.reply({'error':str(ex)},400)
        def log_message(self,*a): pass
    server=ThreadingHTTPServer(('127.0.0.1',5002),PortalHandler)
    threading.Thread(target=server.serve_forever,daemon=True,name='clinic-license-portal').start()
    start_license_portal._started=True
    print('[License] صفحة التسجيل والترخيص: http://127.0.0.1:%s' % server.server_address[1])
    return server.server_address[1]

def resolve_clinic_db_path(current_path):
    """Rename the local patient DB to clinic-name_YYYYMMDD.db without overwriting data."""
    import re, unicodedata
    meta=_read_json(_paths(current_path)['registration'],{})
    name=str(meta.get('clinic_name','')).strip(); start=str(meta.get('clinic_start_date','')).strip()
    if not name or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',start):
        raise RuntimeError('بيانات اسم العيادة أو تاريخ تسجيلها غير مكتملة؛ لم يتم تغيير اسم قاعدة البيانات.')
    normalized=unicodedata.normalize('NFKC',name)
    slug=''.join(ch if ch.isalnum() else '_' for ch in normalized).strip('_')
    slug=re.sub(r'_+','_',slug)[:70] or 'clinic'
    target=os.path.join(os.path.dirname(os.path.abspath(current_path)),f'{slug}_{start.replace("-","")}.db')
    source=os.path.abspath(current_path)
    if source==target: return target
    if os.path.exists(target):
        if os.path.exists(source):
            raise RuntimeError('توجد قاعدتا بيانات بالاسم القديم والجديد. أوقف التشغيل واحتفظ بنسختين احتياطيتين قبل المتابعة؛ لم يتم دمجهما أو استبدال أي منهما.')
        return target
    if os.path.exists(source):
        os.replace(source,target)
        for suffix in ('-wal','-shm'):
            if os.path.exists(source+suffix): os.replace(source+suffix,target+suffix)
    return target

def validate_startup(db_path):
    """Validate the local signature and the most recent signed email status."""
    ok, reason, payload = verify_license_file(db_path)
    if not ok:
        return False, reason
    state = _read_json(_paths(db_path)['state'], {})
    if state.get('revoked_license_id') == payload.get('license_id'):
        return False, 'تم إيقاف هذا الترخيص برسالة حالة موقّعة من المطوّر.'
    last = state.get('last_server_check') or payload.get('issued_at')
    try:
        last_dt = datetime.fromisoformat(last).astimezone(timezone.utc)
    except Exception:
        return False, 'لا يوجد تاريخ تحقق موثوق؛ يلزم استلام الترخيص أو رد حالة موقّع من المطوّر.'
    grace = max(0, int(payload.get('offline_grace_days', 0)))
    if datetime.now(timezone.utc) - last_dt <= timedelta(days=grace):
        return True, 'الترخيص المحلي صحيح والتوقيع سليم.'
    return False, f'انتهت مهلة التحقق البريدي ({grace} يوماً). اتصل بالبريد لاستلام رد حالة موقّع من المطوّر.'

def ensure_license(db_path):
    global _RUNTIME_LICENSE_OK
    paths = _paths(db_path)
    try: os.remove(paths['cancel'])
    except FileNotFoundError: pass
    start_license_portal(db_path)
    clinic_id, device_id = get_identity(db_path)
    _log(db_path, 'email-only license gate started clinic=%s device=%s', clinic_id, device_id)
    valid, message = validate_startup(db_path)
    meta = _read_json(paths['registration'], {})
    if valid and meta.get('clinic_id'):
        _RUNTIME_LICENSE_OK = True
        print('[License] ' + message)
        start_license_monitor(db_path)
        return True
    trial_now, trial_left, trial_message = trial_status(db_path, create=False)
    if meta.get('clinic_id') and trial_now == 'active' and not os.path.isfile(paths['license']):
        _RUNTIME_LICENSE_OK = True
        print('[License] ' + trial_message)
        start_license_monitor(db_path)
        return True
    print('[License] الترخيص والتسجيل والتجربة تُدار حصراً عبر البريد الإلكتروني.')
    if not meta.get('clinic_id'):
        print('[License] أكمل تسجيل العيادة من الصفحة، ثم انتظر رسالة التسجيل الموقّعة من المطوّر.')
    else:
        print('[License] العيادة مسجلة. اختر بدء التجربة أو طلب الترخيص من الصفحة.')
    _RUNTIME_LICENSE_OK = False
    last_check = 0.0
    while True:
        if os.path.isfile(paths['cancel']):
            _RUNTIME_LICENSE_OK = False
            _log(db_path, 'user deferred license/trial decision')
            return False
        # Poll only the mailbox. A signed registration/trial/license/status attachment
        # is the sole authority for state transitions.
        if time.monotonic() - last_check >= POLL_SECONDS:
            last_check = time.monotonic()
            received, detail = check_license_email(db_path)
            if received:
                meta = _read_json(paths['registration'], {})
                trial, left, trial_message = trial_status(db_path, create=False)
                if meta.get('clinic_id') and trial == 'active' and not os.path.isfile(paths['license']):
                    _RUNTIME_LICENSE_OK = True
                    print('[License] ' + trial_message)
                    start_license_monitor(db_path)
                    return True
                valid, message = validate_startup(db_path)
                if valid and meta.get('clinic_id'):
                    _RUNTIME_LICENSE_OK = True
                    print('[License] ' + message)
                    start_license_monitor(db_path)
                    return True
        time.sleep(2)

def start_license_monitor(db_path):
    """Enforce expiry locally and exchange signed status messages by email only."""
    global _MONITOR_STARTED
    if _MONITOR_STARTED:
        return
    _MONITOR_STARTED = True

    def loop():
        global _RUNTIME_LICENSE_OK
        last_mail_check = 0.0
        last_status_request = 0.0
        while True:
            time.sleep(10)
            paths = _paths(db_path)
            # Trial expiry is enforced locally and cannot be extended by email delay.
            if not os.path.isfile(paths['license']):
                trial, _, message = trial_status(db_path, create=False)
                if trial != 'active':
                    _RUNTIME_LICENSE_OK = False
                    _log(db_path, 'local trial ended; stopping clinic process: %s', message)
                    print('[License] ' + str(message) + ' سيتم إيقاف خادم العيادة الآن.')
                    os._exit(73)
                send_trial_ping(db_path)
            else:
                valid, message = validate_startup(db_path)
                _RUNTIME_LICENSE_OK = bool(valid)
                if not valid:
                    _log(db_path, 'email-only license monitor blocked process: %s', message)
                    print('[License] ' + str(message) + ' سيتم إيقاف خادم العيادة الآن.')
                    os._exit(73)
                # Ask the developer for a signed status response once per day.
                if time.monotonic() - last_status_request >= 86400:
                    last_status_request = time.monotonic()
                    try:
                        _, _, lic = verify_license_file(db_path)
                        request_id = _send_developer_request(db_path, 'CHECK_STATUS', {
                            'clinic_id': lic['clinic_id'], 'license_id': lic['license_id'],
                        })
                        state = _read_json(paths['state'], {})
                        state['status_request_id'] = request_id
                        _write_json(paths['state'], state)
                    except Exception as ex:
                        _log(db_path, 'signed status request email failed: %r', ex)
            if time.monotonic() - last_mail_check >= POLL_SECONDS:
                last_mail_check = time.monotonic()
                try:
                    check_license_email(db_path)
                    if os.path.isfile(paths['license']):
                        valid, message = validate_startup(db_path)
                        _RUNTIME_LICENSE_OK = bool(valid)
                        if not valid:
                            _log(db_path, 'license status email rejected startup: %s', message)
                            print('[License] ' + str(message) + ' سيتم إيقاف خادم العيادة الآن.')
                            os._exit(73)
                except Exception as ex:
                    _log(db_path, 'license email monitor error: %r', ex)

    import threading
    threading.Thread(target=loop, daemon=True, name='clinic-license-email-monitor').start()

def peer_license_header(db_path):
    obj = _read_json(_paths(db_path)['license'], None)
    if not obj: raise RuntimeError('لا يوجد ترخيص محلي لإثبات هوية جهاز المزامنة.')
    return base64.urlsafe_b64encode(json.dumps(obj,separators=(',',':')).encode()).decode()

def verify_peer_header(db_path, header):
    try:
        obj = json.loads(base64.urlsafe_b64decode(header.encode()).decode())
        payload = verify_signed_object(db_path, obj)
        clinic_id, _ = get_identity(db_path)
        if payload.get('format') != 'clinic-license-v1' or payload.get('clinic_id') != clinic_id:
            return False
        exp = payload.get('expires_at')
        if exp and datetime.fromisoformat(exp).astimezone(timezone.utc) < datetime.now(timezone.utc): return False
        return True
    except Exception: return False
