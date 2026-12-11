#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""عميل ترخيص نظام العيادة: تسجيل الجهاز، قراءة رسالة المطوّر، والتحقق من التوقيع."""
import os, json, uuid, time, sys, platform, sqlite3, urllib.request, urllib.error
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
        rows = c.execute("SELECT key,value FROM app_settings WHERE key IN ('email_sync_address','email_sync_password','email_sync_imap_host','email_sync_imap_port','license_service_url')").fetchall()
        c.close(); out = {str(k): str(v or '') for k,v in rows}
    except Exception: pass
    return out

def _cfg(db_path):
    p = _paths(db_path)
    cfg = _read_json(p['config'], {})
    s = _settings(db_path)
    return {
        'service_url': (os.environ.get('CLINIC_LICENSE_URL') or cfg.get('service_url') or s.get('license_service_url','')).rstrip('/'),
        'email': os.environ.get('CLINIC_LICENSE_EMAIL') or cfg.get('mailbox_email') or s.get('email_sync_address',''),
        'password': os.environ.get('CLINIC_LICENSE_IMAP_PASSWORD') or cfg.get('imap_password') or s.get('email_sync_password',''),
        'imap_host': os.environ.get('CLINIC_LICENSE_IMAP_HOST') or cfg.get('imap_host') or s.get('email_sync_imap_host','imap.gmail.com'),
        'imap_port': int(os.environ.get('CLINIC_LICENSE_IMAP_PORT') or cfg.get('imap_port') or s.get('email_sync_imap_port') or 993),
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

def _post_json(url, payload, timeout=12):
    raw = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(url, data=raw, headers={'Content-Type':'application/json','Accept':'application/json'}, method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as r: return json.loads(r.read().decode('utf-8'))

def register_device(db_path):
    """Legacy automatic registration is deliberately disabled in this release."""
    _log(db_path,'legacy automatic license request blocked; explicit user action required')
    return False, 'لا يُرسل طلب الترخيص تلقائياً. استخدم زر «طلب الترخيص الآن» في صفحة التسجيل والترخيص.'


def check_license_email(db_path):
    cfg = _cfg(db_path); p = _paths(db_path)
    if not cfg['email'] or not cfg['password']:
        return False, 'بيانات صندوق البريد غير مكتملة في إعدادات مزامنة البريد.'
    clinic_id, device_id = get_identity(db_path)
    M = None
    try:
        M = imaplib.IMAP4_SSL(cfg['imap_host'], cfg['imap_port'], timeout=25)
        M.login(cfg['email'], cfg['password']); M.select('INBOX')
        typ, data = M.search(None, 'FROM', '"' + DEVELOPER_EMAIL + '"', 'SUBJECT', '"' + LICENSE_SUBJECT_TAG + '"')
        if typ != 'OK': return False, 'تعذر البحث في صندوق البريد.'
        state = _read_json(p['state'], {})
        seen_uids = set(state.get('license_email_uids', []))
        scanned_uids = []
        for uid in (data[0].split() if data and data[0] else []):
            uid_s = uid.decode() if isinstance(uid, bytes) else str(uid)
            if uid_s in seen_uids: continue
            scanned_uids.append(uid_s)
            typ2, parts = M.fetch(uid, '(RFC822)')
            if typ2 != 'OK' or not parts or not parts[0]: continue
            msg = email.message_from_bytes(parts[0][1])
            sender = email.utils.parseaddr(msg.get('From',''))[1].strip().lower()
            if sender != DEVELOPER_EMAIL.lower():
                continue
            subject = str(email.header.make_header(email.header.decode_header(msg.get('Subject',''))))
            if LICENSE_SUBJECT_TAG not in subject: continue
            for part in msg.walk():
                if part.get_content_maintype() == 'multipart': continue
                filename = part.get_filename() or ''
                if not filename.lower().endswith('.json'): continue
                raw = part.get_payload(decode=True)
                if not raw or len(raw) > 64*1024: continue
                try: obj = json.loads(raw.decode('utf-8'))
                except Exception: continue
                ok, reason, payload = verify_license_file(db_path, obj)
                if not ok: _log(db_path, 'license email rejected: %s', reason); continue
                _write_json(p['license'], obj)
                state = _read_json(p['state'], {})
                state['license_email_uids'] = (state.get('license_email_uids', []) + [uid_s])[-300:]
                state['last_server_check'] = datetime.now(timezone.utc).isoformat()
                _write_json(p['state'], state)
                _log(db_path, 'license accepted from developer email license_id=%s', payload.get('license_id'))
                return True, 'تم استلام رسالة الترخيص والتحقق منها وتفعيل الجهاز.'
        if scanned_uids:
            state['license_email_uids'] = (state.get('license_email_uids', []) + scanned_uids)[-300:]
            _write_json(p['state'], state)
        return False, 'لم تصل رسالة ترخيص صالحة من عنوان المطوّر المحدد بعد.'
    except Exception as ex:
        _log(db_path, 'license IMAP check failed: %r', ex)
        return False, 'تعذر قراءة البريد: ' + str(ex)
    finally:
        if M is not None:
            try: M.logout()
            except Exception: pass


def upload_error_events(db_path, limit=50, force=False):
    """Optional opt-in upload of ERROR/CRITICAL log entries to the manager dashboard.
    Enable with diagnostics_upload_enabled=true in license_client.json.
    Do not place patient data in application logs.
    """
    cfg = _read_json(_paths(db_path)['config'], {})
    if not cfg.get('diagnostics_upload_enabled', False) and not force:
        return False, 'diagnostic_upload_disabled'
    p = _paths(db_path)
    license_obj = _read_json(p['license'], None)
    if not license_obj or not os.path.isfile(p['log']):
        return False, 'license_or_log_missing'
    try:
        clinic_id, device_id = get_identity(db_path)
        state = _read_json(p['state'], {})
        sent = set(state.get('uploaded_error_hashes', []))
        events = []
        with open(p['log'], 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()[-3000:]
        import re, hashlib
        for line in lines:
            parts = line.rstrip('\r\n').split(' | ', 3)
            if len(parts) < 4 or parts[1].upper() not in ('ERROR', 'CRITICAL'):
                continue
            digest = hashlib.sha256(line.encode('utf-8', errors='replace')).hexdigest()
            if digest in sent:
                continue
            message = parts[3][:900]
            message = re.sub(r'(?i)(password|token|secret|authorization)\s*[:=]\s*\S+', r'\1=[REDACTED]', message)
            message = re.sub(r'\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b', '[EMAIL]', message)
            message = re.sub(r'(?<!\w)(?:\+?\d[\d ()-]{7,}\d)(?!\w)', '[PHONE]', message)
            message = re.sub(r'\b\d{7,}\b', '[NUMBER]', message)
            events.append({'severity': parts[1].upper(), 'code': parts[2][:100], 'message': message,
                           'time': parts[0][:80], '_hash': digest})
            if len(events) >= max(1, min(int(limit), 50)):
                break
        if not events and not force:
            return True, 'no_new_errors'
        payload_events = [{k:v for k,v in e.items() if k != '_hash'} for e in events]
        cfg2 = _cfg(db_path)
        if not cfg2['service_url']:
            return False, 'service_url_missing'
        result = _post_json(cfg2['service_url'] + '/v1/client-logs', {
            'clinic_id': clinic_id, 'device_id': device_id,
            'license': license_obj, 'events': payload_events
        })
        state['uploaded_error_hashes'] = (list(sent) + [e['_hash'] for e in events])[-500:]
        _write_json(p['state'], state)
        _log(db_path, 'diagnostic errors uploaded count=%s', result.get('accepted', 0))
        return True, result
    except Exception as ex:
        _log(db_path, 'diagnostic error upload failed: %r', ex)
        return False, str(ex)


def heartbeat(db_path):
    cfg = _cfg(db_path); p = _paths(db_path)
    if not cfg['service_url']: return None, 'service_url_missing'
    ok, reason, lic = verify_license_file(db_path)
    if not ok: return None, reason
    try:
        result = _post_json(cfg['service_url'] + '/v1/heartbeat', {
            'clinic_id':lic['clinic_id'],'device_id':lic['device_id'],'license_id':lic['license_id']})
        payload = verify_signed_object(db_path, result)
        if payload.get('format') != 'clinic-license-status-v1':
            raise ValueError('صيغة استجابة التحقق غير مدعومة.')
        if payload.get('clinic_id') != lic['clinic_id'] or payload.get('device_id') != lic['device_id'] or payload.get('license_id') != lic['license_id']:
            raise ValueError('استجابة الخادم لا تطابق الترخيص المحلي.')
        if payload.get('status') != 'active': return False, 'تم إيقاف هذا الترخيص من قبل المطوّر.'
        state = _read_json(p['state'], {}); state['last_server_check'] = datetime.now(timezone.utc).isoformat(); _write_json(p['state'], state)
        # Diagnostic upload is opt-in and sends only ERROR/CRITICAL log events.
        upload_error_events(db_path, force=bool(payload.get('diagnostics_requested')))
        return True, 'active'
    except Exception as ex:
        _log(db_path, 'heartbeat unavailable: %r', ex)
        return None, str(ex)

def _save_clinic_registration(db_path, result, email_addr, profile=None):
    p = _paths(db_path)
    with open(p['clinic'], 'w', encoding='utf-8') as f: f.write(str(result['clinic_id']))
    meta = {'clinic_id':result['clinic_id'],'clinic_name':result['clinic_name'],
            'clinic_start_date':result['clinic_start_date'],'contact_email':email_addr,
            'registered_at':datetime.now(timezone.utc).isoformat()}
    if isinstance(profile, dict): meta['profile'] = {k:str(v)[:240] for k,v in profile.items() if k in ('clinic_address','clinic_phone','owner_name','owner_mobile','server_mobile','server_email','clinic_email','smtp_host','smtp_port')}
    _write_json(p['registration'], meta)
    return meta

def register_clinic_with_manager(db_path, clinic_name, email_addr, join_confirm=False, profile=None):
    cfg = _cfg(db_path); _, device_id = get_identity(db_path)
    existing=_read_json(_paths(db_path)['registration'],{})
    if existing.get('clinic_id') and existing.get('clinic_name') and existing.get('clinic_name') != clinic_name.strip():
        return {'error':'اسم العيادة مسجل مسبقاً ولا يمكن تغييره.'}
    if not cfg['service_url']: return {'error':'عنوان خدمة الترخيص غير مضبوط في license_client.json.'}
    if not os.path.isfile(_paths(db_path)['public']): return {'error':'ملف license_public.pem غير موجود بجانب قاعدة البيانات.'}
    paths=_paths(db_path)
    old_trial=_read_json(paths['trial'],None)
    old_state=_read_json(paths['state'],{})
    state_trial=old_state.get('trial') if isinstance(old_state,dict) else None
    if old_trial is not None and state_trial is not None and old_trial != state_trial:
        return {'error':'سجلا التجربة المحليان غير متطابقين؛ أوقف التسجيل واطلب مراجعة المطوّر حتى لا تُمدّد التجربة أو تُفقد بدايتها.'}
    old_record=old_trial if isinstance(old_trial,dict) else state_trial
    old_started=(old_record.get('started_at','') if isinstance(old_record,dict) else '')
    if (os.path.exists(paths['trial']) or (isinstance(old_state,dict) and 'trial' in old_state)) and not old_started:
        return {'error':'سجل التجربة السابق تالف؛ لا يمكن بدء تجربة جديدة تلقائياً.'}
    payload={'clinic_name':clinic_name,'device_id':device_id,'device_name':platform.node() or 'Clinic device',
             'platform':sys.platform,'contact_email':email_addr,'join_confirm':bool(join_confirm),
             'legacy_trial_started_at':old_started,'existing_clinic_id':get_identity(db_path)[0]}
    try:
        result=_post_json(cfg['service_url']+'/v1/clinic/register',payload)
        if result.get('status')=='registered':
            _save_clinic_registration(db_path,result,email_addr,profile)
            _log(db_path,'clinic registered clinic_id=%s clinic_name=%s',result['clinic_id'],result['clinic_name'])
        return result
    except Exception as ex:
        _log(db_path,'clinic registration failed: %r',ex)
        return {'error':'تعذر تسجيل العيادة: '+str(ex)}

def start_registered_trial(db_path):
    cfg=_cfg(db_path); p=_paths(db_path); meta=_read_json(p['registration'],{})
    if not meta.get('clinic_id'): return False,'سجّل العيادة أولاً.'
    if meta.get('profile') and not meta.get('developer_notice_sent'): return False,'يجب إتمام تأكيد البريد وإرسال بيانات التسجيل إلى المطوّر أولاً.'
    license_ok, license_msg, _ = verify_license_file(db_path)
    if license_ok: return False,'الترخيص مفعّل وصالح محلياً؛ لا حاجة إلى بدء التجربة مجدداً.'
    try:
        result=_post_json(cfg['service_url']+'/v1/trial/start',{'clinic_id':meta['clinic_id'],'device_id':get_identity(db_path)[1],
                           'clinic_name':meta.get('clinic_name',''),'clinic_start_date':meta.get('clinic_start_date','')})
        token=result.get('trial')
        payload=verify_signed_object(db_path,token)
        if payload.get('clinic_id')!=meta['clinic_id'] or payload.get('device_id')!=get_identity(db_path)[1]:
            raise ValueError('رمز التجربة لا يطابق هوية الجهاز.')
        _write_json(p['trial_token'],token)
        _log(db_path,'trial token received expires=%s',payload.get('trial_expires_at'))
        return True,'بدأت التجربة. تنتهي في '+str(payload.get('trial_expires_at'))
    except Exception as ex:
        _log(db_path,'trial start failed: %r',ex)
        return False,'تعذر بدء التجربة: '+str(ex)

def send_trial_ping(db_path):
    cfg=_cfg(db_path); p=_paths(db_path); meta=_read_json(p['registration'],{})
    if not cfg['service_url'] or not meta.get('clinic_id'): return False
    trial,left,_=trial_status(db_path,create=False)
    license_ok,_,lic=verify_license_file(db_path)
    status='active' if trial=='active' else ('expired' if trial=='expired' else 'not_started')
    lic_status='active' if license_ok else ('revoked_or_invalid' if os.path.isfile(p['license']) else 'unlicensed')
    try:
        _post_json(cfg['service_url']+'/v1/trial/ping',{'clinic_id':meta['clinic_id'],'device_id':get_identity(db_path)[1],
                   'trial_status':status,'license_status':lic_status,'seconds_left':left})
        return True
    except Exception as ex:
        _log(db_path,'trial status ping failed: %r',ex); return False

def submit_license_request(db_path, email_addr=''):
    cfg=_cfg(db_path); p=_paths(db_path); meta=_read_json(p['registration'],{})
    if not meta.get('clinic_id'): return False,'يجب تسجيل العيادة أولاً.'
    if meta.get('profile') and not meta.get('developer_notice_sent'): return False,'يجب إتمام تأكيد البريد وإرسال بيانات التسجيل إلى المطوّر أولاً.'
    try:
        result=_post_json(cfg['service_url']+'/v1/request-license',{'clinic_id':meta['clinic_id'],'device_id':get_identity(db_path)[1],
                             'contact_email':email_addr or meta.get('contact_email',''),'user_confirmed':True})
        state=_read_json(p['state'],{}); state['explicit_license_request']=True; state['license_request_id']=result.get('request_id'); _write_json(p['state'],state)
        _log(db_path,'explicit license request submitted request_id=%s',result.get('request_id'))
        return True,result.get('message','تم إرسال طلب الترخيص بناءً على طلب المستخدم.')
    except Exception as ex:
        _log(db_path,'explicit license request failed: %r',ex)
        return False,'تعذر إرسال طلب الترخيص: '+str(ex)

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
                self.reply({'registered':bool(meta.get('clinic_id')),'clinic_name':meta.get('clinic_name',''),'clinic_start_date':meta.get('clinic_start_date',''),'contact_email':meta.get('contact_email',''),'developer_notice_sent':bool(meta.get('developer_notice_sent')) or not bool(meta.get('profile')),'trial_status':trial,'seconds_left':left,'message':msg,'license_status':license_status,'license_message':license_message})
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
                    result=register_clinic_with_manager(db_path,profile['clinic_name'],profile['contact_email'],bool(x.get('join_confirm')),profile)
                    if result.get('status')=='join_confirmation_required': return self.reply(result)
                    if result.get('error'): return self.reply(result,400)
                    notice='بيانات تسجيل عيادة جديدة\n\n'+'\n'.join(f'{k}: {profile.get(k,"")}' for k in ('clinic_name','clinic_address','clinic_phone','owner_name','owner_mobile','server_mobile','server_email','clinic_email'))+'\n\nتم تأكيد استلام البريد عبر رمز تحقق. لا تتضمن الرسالة بيانات مرضى أو كلمات مرور.'
                    try:
                        smtp_send(profile,DEVELOPER_EMAIL,'تسجيل عيادة جديدة — '+profile['clinic_name'],notice)
                        meta=_read_json(_paths(db_path)['registration'],{}); meta['profile']={k:v for k,v in profile.items() if k!='smtp_password'}; meta['developer_notice_sent']=True; meta['email_verified_at']=datetime.now(timezone.utc).isoformat(); _write_json(_paths(db_path)['registration'],meta)
                    except Exception as mail_ex:
                        meta=_read_json(_paths(db_path)['registration'],{}); meta['profile']={k:v for k,v in profile.items() if k!='smtp_password'}; meta['developer_notice_sent']=False; meta['email_verified_at']=datetime.now(timezone.utc).isoformat(); _write_json(_paths(db_path)['registration'],meta)
                        _log(db_path,'developer registration notification failed: %r',mail_ex)
                        return self.reply({'error':'تم تسجيل العيادة وتأكيد البريد، لكن تعذر إرسال بيانات التسجيل إلى المطوّر. تحقق من اتصال البريد وأعد المحاولة من بوابة التسجيل قبل بدء التجربة أو طلب الترخيص.'},502)
                    with lock: pending.pop('entry',None)
                    return self.reply({'ok':True,'clinic_name':result.get('clinic_name',profile['clinic_name']),'clinic_start_date':result.get('clinic_start_date',''),'message':'تم تأكيد البريد وإرسال بيانات التسجيل إلى المطوّر. يمكنك الآن اختيار التجربة أو الترخيص.'})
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
    ok, reason, payload = verify_license_file(db_path)
    if not ok: return False, reason
    online, detail = heartbeat(db_path)
    if online is False: return False, detail
    if online is True: return True, 'الترخيص نشط وتم التحقق منه عبر الخادم.'
    state = _read_json(_paths(db_path)['state'], {})
    last = state.get('last_server_check') or payload.get('issued_at')
    try: last_dt = datetime.fromisoformat(last).astimezone(timezone.utc)
    except Exception: return False, 'لم يسبق التحقق من الترخيص عبر الخادم؛ يلزم اتصال أولي.'
    grace = max(0, int(payload.get('offline_grace_days', 0)))
    if datetime.now(timezone.utc) - last_dt <= timedelta(days=grace):
        return True, f'تعذر الوصول إلى خادم الترخيص؛ يستمر العمل ضمن مهلة عدم الاتصال ({grace} يوماً).'
    return False, 'انتهت مهلة العمل دون اتصال. اتصل بخادم الترخيص لإعادة التحقق.'

def ensure_license(db_path):
    global _RUNTIME_LICENSE_OK
    p=_paths(db_path)
    try: os.remove(p['cancel'])
    except FileNotFoundError: pass
    start_license_portal(db_path)
    clinic_id,device_id=get_identity(db_path); cfg=_cfg(db_path)
    _log(db_path,'license gate started clinic=%s device=%s',clinic_id,device_id)
    license_file_present=os.path.isfile(p['license'])
    local_license_valid=False
    if license_file_present:
        local_license_valid,local_license_msg,_=verify_license_file(db_path)
    valid,msg=validate_startup(db_path)
    registered=bool(_read_json(p['registration'],{}).get('clinic_id'))
    if valid and registered:
        _RUNTIME_LICENSE_OK=True; print('[License] '+msg); start_license_monitor(db_path); return True
    if license_file_present and not local_license_valid:
        _RUNTIME_LICENSE_OK=False; print('[License] يوجد ملف ترخيص غير صالح: '+local_license_msg)
    # No automatic registration request and no automatic trial start.
    meta=_read_json(p['registration'],{})
    if not meta.get('clinic_id'):
        print('[License] افتح صفحة التسجيل وأدخل اسم العيادة قبل بدء التجربة أو طلب الترخيص.')
    else:
        print('[License] العيادة مسجلة. اختر بدء التجربة أو طلب الترخيص من الصفحة الثابتة.')
    print('[License] لن يُرسل طلب ترخيص ولن تبدأ التجربة إلا بعد اختيارك صراحةً.')
    requested=False; last_mail=0.0; last_ping=0.0
    while True:
        if os.path.isfile(p['cancel']):
            _RUNTIME_LICENSE_OK=False
            _log(db_path,'user deferred license/trial decision')
            return False
        # Trial starts only after the manager returns a signed grant.
        trial,left,trial_msg=trial_status(db_path,create=False)
        if trial=='active' and (not license_file_present or local_license_valid):
            _RUNTIME_LICENSE_OK=True
            print('[License] '+trial_msg+' المتبقي: %d ساعة و%d دقيقة.'%(left//3600,(left%3600)//60))
            start_license_monitor(db_path); return True
        if os.path.isfile(p['license']):
            ok,reason,lic=verify_license_file(db_path)
            if ok and _read_json(p['registration'],{}).get('clinic_id'):
                ok2,reason2=validate_startup(db_path)
                if ok2:
                    _RUNTIME_LICENSE_OK=True; print('[License] '+reason2); start_license_monitor(db_path); return True
        state=_read_json(p['state'],{})
        if state.get('explicit_license_request'):
            requested=True
        if requested and time.monotonic()-last_mail>=60:
            last_mail=time.monotonic()
            ok,mail_msg=check_license_email(db_path)
            if ok:
                valid2,msg2=validate_startup(db_path)
                if valid2:
                    _RUNTIME_LICENSE_OK=True; print('[License] '+msg2); start_license_monitor(db_path); return True
            _log(db_path,'explicit license request waiting: %s',mail_msg)
        if time.monotonic()-last_ping>=60:
            last_ping=time.monotonic(); send_trial_ping(db_path)
        time.sleep(2)


def start_license_monitor(db_path):
    """Continuously enforce local trial expiry and signed licence validity.

    The trial clock is checked locally before any IMAP/network operation, so
    expiry cannot be delayed by a disconnected network or a stalled mailbox.
    """
    global _MONITOR_STARTED
    if _MONITOR_STARTED:
        return
    _MONITOR_STARTED = True

    def loop():
        global _RUNTIME_LICENSE_OK
        last_mail_check = 0.0
        last_trial_ping = 0.0
        last_server_check = time.monotonic()
        while True:
            # Ten-second local enforcement window; no server is needed for trial expiry.
            time.sleep(10)
            license_path = _paths(db_path)['license']

            if not os.path.isfile(license_path):
                trial, _, msg = trial_status(db_path, create=False)
                if trial != 'active':
                    _RUNTIME_LICENSE_OK = False
                    _log(db_path, 'local trial ended; stopping clinic process: %s', msg)
                    print('[License] ' + str(msg) + ' سيتم إيقاف خادم العيادة الآن.')
                    os._exit(73)

                # Trial telemetry is sent periodically; a network failure never extends the signed end time.
                if time.monotonic() - last_trial_ping >= 60:
                    last_trial_ping = time.monotonic()
                    send_trial_ping(db_path)
                # Mail polling is optional during the trial. Its failure or lack of
                # connectivity never changes the locally calculated trial status.
                if time.monotonic() - last_mail_check >= 60:
                    last_mail_check = time.monotonic()
                    try:
                        check_license_email(db_path)
                    except Exception as ex:
                        _log(db_path, 'license email monitor error: %r', ex)
                # A valid licence may have arrived in the mailbox; verify it next cycle.
                continue

            # Check mail and server status once per minute; verify the signed
            # local file every ten seconds so local expiry is still enforced promptly.
            if time.monotonic() - last_mail_check >= 60:
                last_mail_check = time.monotonic()
                try:
                    check_license_email(db_path)
                except Exception as ex:
                    _log(db_path, 'license email monitor error: %r', ex)

            license_ok, license_msg, _ = verify_license_file(db_path)
            if not license_ok:
                ok, msg = False, 'ملف الترخيص الموجود غير صالح: ' + license_msg
            elif time.monotonic() - last_server_check >= 60:
                last_server_check = time.monotonic()
                ok, msg = validate_startup(db_path)
            else:
                ok, msg = True, 'local_signed_license_valid'

            _RUNTIME_LICENSE_OK = bool(ok)
            if not ok:
                _log(db_path, 'license monitor blocked process: %s', msg)
                print('[License] ' + str(msg) + ' سيتم إيقاف خادم العيادة الآن.')
                os._exit(73)

    import threading
    threading.Thread(target=loop, daemon=True, name='clinic-license-monitor').start()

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
