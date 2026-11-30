"""Optional patient appointment calling. Claims retain their existing dialer."""
import asyncio
import hmac
import json
import secrets
import urllib.parse
import urllib.error
from datetime import datetime, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from common.audit import write_audit_event
from common.db import get_db
from common.serialize import row_to_dict, rows_to_dicts
from ..appointment_rules import (validate_appointment, validate_reminder_details, reminder_context,
                                 REMINDER_FIELDS, reschedule_time, dob_matches, valid_twilio_signature,
                                 call_failure_reason, twilio_failure_reason)
from ..config import settings
from ..invalidate import publish_invalidation
from ..handoff_states import LIVE_HANDOFF_STATES
from .calls import _auth_header, _post_form
from .handoff import _is_active_call, _log_event
from .twilio_compat import _close_call, _FINAL_TWILIO_STATUSES

router = APIRouter(tags=['appointments'])
_SELECT = '''SELECT a.*, CONCAT(p.first_name, ' ', p.last_name) AS patient_name,
 p.date_of_birth, p.member_id, p.group_number, p.policy_number, p.subscriber_name, p.relationship,
 pr.practice_name AS provider_name, pr.phone AS provider_phone
 FROM appointments a JOIN patients p ON p.id=a.patient_id
 JOIN providers pr ON pr.id=a.provider_id'''


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def staff(request: Request, db: AsyncSession = Depends(get_db)) -> dict:
    if not settings.appointments_enabled:
        raise HTTPException(404, 'Appointment calling is not enabled')
    token = request.headers.get('authorization', '').removeprefix('Bearer ')
    row = row_to_dict((await db.execute(text(
        'SELECT * FROM sessions WHERE session_token=:token AND expires_at>UTC_TIMESTAMP()'
    ), {'token': token})).first())
    if not row or row.get('user_role') not in {'admin', 'manager', 'operator'}:
        raise HTTPException(403, 'Sign in as an operator or administrator')
    return row


async def appointment(db, appointment_id, lock=False):
    row = row_to_dict((await db.execute(text(_SELECT + ' WHERE a.id=:id' + (' FOR UPDATE OF a' if lock else '')), {'id': appointment_id})).first())
    if row is None:
        raise HTTPException(404, 'Appointment not found')
    row['reminder_context'] = reminder_context(row)
    return row


async def call_record(db, call_id, lock=False):
    row = row_to_dict((await db.execute(text('''SELECT c.*, ac.appointment_id, ac.identity_verified, ac.pending_booking_change
        FROM calls c JOIN appointment_calls ac ON ac.call_id=c.id WHERE c.id=:id'''
        + (' FOR UPDATE' if lock else '')), {'id': call_id})).first())
    if not row:
        raise HTTPException(404, 'Appointment call not found')
    return row


async def bridge_call(request, db, call_id, token, lock=False):
    secret = settings.appointment_bridge_secret
    if not secret or not hmac.compare_digest(request.headers.get('authorization', ''), 'Bearer ' + secret):
        raise HTTPException(403, 'Invalid bridge credentials')
    call = await call_record(db, call_id, lock)
    if not token or not hmac.compare_digest(call.get('handoff_token') or '', token):
        raise HTTPException(403, 'Invalid call credentials')
    return call


@router.get('/appointments/config')
async def config():
    return {'enabled': settings.appointments_enabled}


@router.get('/appointments')
async def list_appointments(_=Depends(staff), db: AsyncSession = Depends(get_db)):
    query = _SELECT.replace('SELECT a.*,', '''SELECT a.*, COALESCE(summary.call_attempts,0) AS call_attempts,
        latest.started_at AS last_attempt, latest.outcome AS last_outcome, latest.status AS last_call_status,
        latest.assigned_agent_name,''') + '''
        LEFT JOIN (SELECT appointment_id, COUNT(*) AS call_attempts, MAX(call_id) AS last_call_id
            FROM appointment_calls GROUP BY appointment_id) summary ON summary.appointment_id=a.id
        LEFT JOIN calls latest ON latest.id=summary.last_call_id
        ORDER BY a.scheduled_at DESC, a.id DESC'''
    return rows_to_dicts(await db.execute(text(query)))


@router.get('/appointments/{appointment_id:int}')
async def get_appointment(appointment_id: int, _=Depends(staff), db: AsyncSession = Depends(get_db)):
    return await appointment(db, appointment_id)


async def save(db, body, appointment_id=None):
    action = 'update' if appointment_id is not None else 'create'
    try:
        values = validate_appointment({key: value for key, value in body.items() if key not in REMINDER_FIELDS})
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    # Match Master Data's patient-before-appointments lock order for phone sync.
    for table, field in (('patients', 'patient_id'), ('providers', 'provider_id')):
        lock = ' FOR UPDATE' if table == 'patients' else ''
        if not (await db.execute(text(f'SELECT id FROM {table} WHERE id=:id' + lock), {'id': values[field]})).first():
            raise HTTPException(422, f'{field} does not exist')
    sync_phone = appointment_id is None
    if appointment_id is not None:
        previous = await appointment(db, appointment_id, lock=True)
        sync_phone = any(previous[key] != values[key] for key in ('patient_id', 'patient_phone'))
        active = (await db.execute(text('''SELECT c.id FROM calls c JOIN appointment_calls ac ON ac.call_id=c.id
            WHERE ac.appointment_id=:id AND c.completed_at IS NULL AND c.status IN ('initiating','in_progress')'''), {'id': appointment_id})).first()
        if active:
            raise HTTPException(409, 'End the active call before changing appointment details')
        try:
            # Older clients omit these fields; validate the merged values without erasing them.
            merged = {key: body.get(key, previous.get(key)) for key in REMINDER_FIELDS}
            details = validate_reminder_details(merged)
            values.update({key: details[key] for key in REMINDER_FIELDS if key in body})
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if datetime.fromisoformat(previous['scheduled_at']) != values['scheduled_at'] or previous['timezone'] != values['timezone']:
            values['original_scheduled_at'] = previous['original_scheduled_at'] or previous['scheduled_at']
            values['original_timezone'] = previous['original_timezone'] or previous['timezone']
            values['confirmed_at'] = None
            if values['status'] != 'cancelled':
                values['status'] = 'rescheduled'
        elif values['status'] == 'cancelled' or previous['status'] == 'cancelled':
            values['confirmed_at'] = None
        if any(previous[key] != values[key] for key in ('patient_id', 'provider_id', 'location', 'appointment_type')):
            values['confirmed_at'] = None
        await db.execute(text('UPDATE appointments SET ' + ', '.join(f'{k}=:{k}' for k in values) + ' WHERE id=:id'), {**values, 'id': appointment_id})
    else:
        try:
            values.update(validate_reminder_details(body))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        result = await db.execute(text('INSERT INTO appointments (' + ','.join(values) + ') VALUES (' + ','.join(':'+k for k in values) + ')'), values)
        appointment_id = result.lastrowid
    if sync_phone:
        phone = {'phone': values['patient_phone'], 'patient': values['patient_id']}
        await db.execute(text('UPDATE patients SET phone=:phone WHERE id=:patient'), phone)
        await db.execute(text('UPDATE appointments SET patient_phone=:phone WHERE patient_id=:patient'), phone)
        await write_audit_event(db, action='update', resource_type='patient', resource_id=str(values['patient_id']))
    await write_audit_event(db, action=action, resource_type='appointment', resource_id=str(appointment_id))
    await db.commit()
    await publish_invalidation('appointment', appointment_id)
    return await appointment(db, appointment_id)


@router.post('/appointments', status_code=201)
async def create_appointment(body: dict, _=Depends(staff), db: AsyncSession = Depends(get_db)):
    return await save(db, body)


@router.put('/appointments/{appointment_id:int}')
async def update_appointment(appointment_id: int, body: dict, _=Depends(staff), db: AsyncSession = Depends(get_db)):
    return await save(db, body, appointment_id)


@router.patch('/appointments/{appointment_id:int}/status')
async def update_status(appointment_id: int, body: dict, user=Depends(staff), db: AsyncSession = Depends(get_db)):
    field, value = body.get('field'), body.get('value')
    options = {'appointment_status': {'scheduled', 'rescheduled', 'cancelled'},
               'call_status': {'not_called', 'completed', 'no_answer', 'failed', 'callback_needed'}}
    if not isinstance(field, str) or field not in options or not isinstance(value, str) or value not in options[field]:
        raise HTTPException(422, 'Choose a valid appointment or call status')
    previous = await appointment(db, appointment_id, lock=True)
    active = (await db.execute(text('''SELECT c.id FROM calls c JOIN appointment_calls ac ON ac.call_id=c.id
        WHERE ac.appointment_id=:id AND c.completed_at IS NULL AND c.status IN ('initiating','in_progress')
        FOR UPDATE OF c'''), {'id': appointment_id})).first()
    if active:
        raise HTTPException(409, 'End the active call before changing statuses')
    if field == 'appointment_status':
        await db.execute(text('''UPDATE appointments SET status=:status,
            confirmed_at=CASE WHEN :previous=:status THEN confirmed_at ELSE NULL END
            WHERE id=:id'''), {'id': appointment_id, 'status': value, 'previous': previous['status']})
    else:
        await db.execute(text('''UPDATE appointments SET call_status_override=:status,
            callback_requested_at=:requested,callback_reason=:reason WHERE id=:id'''),
            {'id': appointment_id, 'status': None if value == 'callback_needed' else value,
             'requested': now() if value == 'callback_needed' else None,
             'reason': (previous['callback_reason'] or 'Callback requested by staff') if value == 'callback_needed' else None})
    await write_audit_event(db, action='update', resource_type='appointment', resource_id=str(appointment_id),
                           user_id=str(user['user_id']), user_role=user['user_role'],
                           payload_summary=f'Manual {field}: {value}')
    await db.commit()
    await publish_invalidation('appointment', appointment_id)
    return await appointment(db, appointment_id)


@router.post('/appointments/operators/presence')
async def presence(body: dict, user=Depends(staff), db: AsyncSession = Depends(get_db)):
    key = 'appointmentOperator:' + str(user['user_id'])
    value = now().isoformat() if body.get('ready') is True else ''
    await db.execute(text('INSERT INTO call_settings (`key`,value) VALUES (:key,:value) ON DUPLICATE KEY UPDATE value=:value'), {'key': key, 'value': value})
    await db.commit()
    return {'ok': True}


@router.get('/appointments/{appointment_id:int}/calls')
async def history(appointment_id: int, _=Depends(staff), db: AsyncSession = Depends(get_db)):
    await appointment(db, appointment_id)
    calls = rows_to_dicts(await db.execute(text('''SELECT c.*, ac.transcription_error FROM calls c JOIN appointment_calls ac ON ac.call_id=c.id
        WHERE ac.appointment_id=:id ORDER BY c.id DESC'''), {'id': appointment_id}))
    events = rows_to_dicts(await db.execute(text('''SELECT e.call_id,e.type,e.message,e.timestamp
        FROM call_events e JOIN appointment_calls ac ON ac.call_id=e.call_id
        WHERE ac.appointment_id=:id AND e.type IN ('reschedule_appointment','cancel_appointment','confirm_appointment')
        ORDER BY e.id'''), {'id': appointment_id}))
    by_id = {call['id']: call for call in calls}
    for call in calls:
        call['booking_changes'] = []
        call['failure_reason'] = call_failure_reason(call)
    for event in events:
        by_id[event['call_id']]['booking_changes'].append(event)
    return calls


@router.post('/appointments/{appointment_id:int}/calls', status_code=201)
async def dial(appointment_id: int, _=Depends(staff), db: AsyncSession = Depends(get_db)):
    if not all((settings.appointment_agent_id, settings.appointment_bridge_secret, settings.twilio_account_sid,
                settings.twilio_auth_token, settings.twilio_phone_number)):
        raise HTTPException(503, 'Appointment calling has not been configured')
    row = await appointment(db, appointment_id, lock=True)
    if row['status'] == 'cancelled':
        raise HTTPException(409, 'Cannot call for a cancelled appointment')
    active = (await db.execute(text('''SELECT c.id FROM calls c JOIN appointment_calls ac ON ac.call_id=c.id
        WHERE ac.appointment_id=:id AND c.completed_at IS NULL AND c.status IN ('initiating','in_progress')'''), {'id': appointment_id})).first()
    if active:
        raise HTTPException(409, 'This appointment already has an active call')
    token = secrets.token_hex(24)
    result = await db.execute(text('''INSERT INTO calls (use_case,status,started_at,handoff_token)
        VALUES ('appointment','initiating',:now,:token)'''), {'now': now(), 'token': token})
    call_id = result.lastrowid
    await db.execute(text('INSERT INTO appointment_calls (call_id,appointment_id) VALUES (:call,:appointment)'), {'call': call_id, 'appointment': appointment_id})
    await db.execute(text('UPDATE appointments SET call_status_override=NULL WHERE id=:id'), {'id': appointment_id})
    await db.commit()
    base = settings.public_base_url.rstrip('/')
    try:
        response = await asyncio.to_thread(_post_form,
            f'https://api.twilio.com/2010-04-01/Accounts/{settings.twilio_account_sid}/Calls.json',
            {'To': row['patient_phone'], 'From': settings.twilio_phone_number,
             'Url': f'{base}/appointment-voice/start?callId={call_id}&token={token}',
             'StatusCallback': f'{base}/appointment-voice/status?callId={call_id}&token={token}',
             'StatusCallbackEvent': ['initiated', 'ringing', 'answered', 'completed'], 'Timeout': '45'},
            _auth_header(settings.twilio_account_sid, settings.twilio_auth_token))
    except urllib.error.HTTPError as exc:
        if 400 <= exc.code < 500:
            try:
                rejection = json.loads(exc.read(8192))
                reason = twilio_failure_reason(rejection.get('code'), 'failed', rejection.get('message'))
            except (ValueError, AttributeError):
                reason = f'The phone service rejected the call (HTTP {exc.code}). Ask an administrator to check the phone service settings.'
            await db.execute(text("UPDATE calls SET status='failed',completed_at=:now,error_message=:error WHERE id=:id"), {'id': call_id, 'now': now(), 'error': reason})
            await db.commit()
            await publish_invalidation('call', call_id)
        raise HTTPException(502, 'Twilio could not place the call. Check call history and the mobile number.') from exc
    except Exception as exc:
        # A transport timeout can mean Twilio accepted the call. Keep it reserved
        # until a status callback/reconciliation resolves it; never auto-redial.
        await db.execute(text('UPDATE calls SET error_message=:error WHERE id=:id'), {'id': call_id, 'error': 'Call placement could not be confirmed; check call status before retrying.'})
        await db.commit()
        await publish_invalidation('call', call_id)
        raise HTTPException(502, 'Call placement could not be confirmed. Check call history before retrying.') from exc
    await db.execute(text("UPDATE calls SET twilio_call_sid=:sid, status=IF(completed_at IS NULL,'in_progress',status) WHERE id=:id"), {'id': call_id, 'sid': response['sid']})
    await _log_event(db, call_id, 'appointment_called', 'Appointment confirmation call placed')
    await db.commit()
    await publish_invalidation('call', call_id)
    return {'callId': call_id}


@router.api_route('/appointment-voice/start', methods=['POST'])
async def start(request: Request, callId: int, token: str, db: AsyncSession = Depends(get_db)):
    form = urllib.parse.parse_qs((await request.body()).decode(), keep_blank_values=True)
    public_url = settings.public_base_url.rstrip('/') + request.url.path + '?' + request.url.query
    if not valid_twilio_signature(public_url, form, request.headers.get('x-twilio-signature', ''), settings.twilio_auth_token):
        raise HTTPException(403, 'Invalid Twilio signature')
    call = await call_record(db, callId)
    if not hmac.compare_digest(call.get('handoff_token') or '', token) or call.get('completed_at'):
        raise HTTPException(403, 'Invalid or ended call')
    # Correlate early callbacks, which can arrive before Calls.json returns.
    sid = form.get('CallSid', [''])[0]
    if sid and not call.get('twilio_call_sid'):
        await db.execute(text('UPDATE calls SET twilio_call_sid=:sid WHERE id=:id AND twilio_call_sid IS NULL'), {'sid': sid, 'id': callId})
        await db.commit()
    url = settings.bridge_server_url.rstrip('/') + '/appointment-media-stream'
    xml = f'''<Response><Connect><Stream url="{escape(url)}"><Parameter name="callId" value="{callId}"/>
        <Parameter name="token" value="{escape(token)}"/></Stream></Connect></Response>'''
    return Response(xml, media_type='application/xml')


@router.post('/appointment-voice/status')
async def status(request: Request, callId: int, token: str, db: AsyncSession = Depends(get_db)):
    form = urllib.parse.parse_qs((await request.body()).decode(), keep_blank_values=True)
    url = settings.public_base_url.rstrip('/') + request.url.path + '?' + request.url.query
    if not valid_twilio_signature(url, form, request.headers.get('x-twilio-signature', ''), settings.twilio_auth_token):
        raise HTTPException(403, 'Invalid Twilio signature')
    call = await call_record(db, callId, lock=True)
    if not hmac.compare_digest(call.get('handoff_token') or '', token):
        raise HTTPException(403, 'Invalid call token')
    sid = form.get('CallSid', [''])[0]
    if not sid or (call.get('twilio_call_sid') and call['twilio_call_sid'] != sid):
        raise HTTPException(403, 'Invalid call ID')
    await db.execute(text('UPDATE calls SET twilio_call_sid=:sid WHERE id=:id'), {'sid': sid, 'id': callId})
    value = form.get('CallStatus', [''])[0]
    if value in _FINAL_TWILIO_STATUSES:
        reason = twilio_failure_reason(form.get('ErrorCode', [None])[0], value)
        if reason:
            await db.execute(text('UPDATE calls SET error_message=COALESCE(error_message,:reason) WHERE id=:id'), {'id': callId, 'reason': reason})
        await _close_call(db, call_id=callId, twilio_status_value=value, duration=form.get('CallDuration', [None])[0])
    elif value == 'in-progress':
        await db.execute(text("UPDATE calls SET status='in_progress' WHERE id=:id AND completed_at IS NULL"), {'id': callId})
    await db.commit()
    await publish_invalidation('call', callId)
    return {'ok': True}


@router.get('/appointment-voice/metadata')
async def metadata(request: Request, callId: int, token: str, db: AsyncSession = Depends(get_db)):
    call = await bridge_call(request, db, callId, token)
    if call.get('completed_at'):
        raise HTTPException(409, 'Call ended')
    if call.get('handoff_state') in {'accepting', 'connected', 'handoff_ended'}:
        raise HTTPException(409, 'The operator has taken over; the voice agent must stop using tools')
    row = await appointment(db, call['appointment_id'])
    hour = datetime.now(ZoneInfo(row['timezone'])).hour
    greeting = 'Good morning' if 5 <= hour < 12 else 'Good afternoon' if 12 <= hour < 17 else 'Good evening'
    # Details are returned only by verify_patient; the model never sees the DOB.
    return {'agent_id': settings.appointment_agent_id,
            'dynamic_variables': {'patient_name': row['patient_name'], 'practice_name': row['provider_name'], 'greeting': greeting}}


async def operator_candidates(db):
    # Reserve users before calls: occupancy reads can scan other incoming calls.
    return rows_to_dicts(await db.execute(text("SELECT * FROM users WHERE status!='disabled' AND role='operator' ORDER BY name,email,id FOR UPDATE")))


async def request_operator(db, call, reason, candidates, user_id=None):
    if call.get('completed_at') or call['status'] not in {'initiating', 'in_progress'}:
        raise HTTPException(409, 'Call already ended')
    waiting = {'status': 'waiting_for_operator', 'message': 'An operator has been requested but has not connected yet. Say this once. Continue helping with cancellation or rescheduling if the patient asks while waiting; ask for confirmation and save the change before reporting success. Do not discard a pending booking request merely because a human was requested.'}
    if call.get('handoff_state') in LIVE_HANDOFF_STATES:
        requested = call.get('handoff_requested_at')
        if call['handoff_state'] == 'awaiting_human' and requested and datetime.fromisoformat(requested) < now()-timedelta(seconds=60):
            await db.execute(text("UPDATE calls SET handoff_state=NULL,assigned_agent_user_id=NULL,assigned_agent_email=NULL,assigned_agent_name=NULL WHERE id=:id"), {'id': call['id']})
            return {'status': 'no_operator', 'message': 'The operator did not answer. Offer a callback and record it if the patient agrees.'}
        return waiting
    chosen = None
    for user in candidates:
        if user_id is not None and str(user['id']) != str(user_id):
            continue
        # Automatic assignment uses the same availability as claims; explicit
        # takeover still requires the requesting browser's phone to be ready.
        if user_id is not None:
            ready = (await db.execute(text('SELECT value FROM call_settings WHERE `key`=:key'), {'key': 'appointmentOperator:'+str(user['id'])})).scalar()
            if not ready or ready < (now()-timedelta(seconds=45)).isoformat():
                continue
        # A locking read sees a reservation committed while we waited for the user lock.
        calls = rows_to_dicts(await db.execute(text('SELECT * FROM calls WHERE assigned_agent_user_id=:id ORDER BY id DESC LIMIT 25 FOR UPDATE'), {'id': user['id']}))
        if not any(_is_active_call(c) for c in calls if c['id'] != call['id']):
            chosen = user
            break
    if not chosen:
        return {'status': 'no_operator', 'message': 'No operator is available. Offer a callback; record it only if the patient agrees.'}
    await db.execute(text('''UPDATE calls SET handoff_state='awaiting_human', handoff_requested_at=:now,
        handoff_reason=:reason, assigned_agent_user_id=:agent, assigned_agent_email=:email,
        assigned_agent_name=:name, conference_name=:conference WHERE id=:id'''),
        {'now': now(), 'reason': reason[:255], 'agent': chosen['id'], 'email': chosen['email'],
         'name': chosen.get('name') or chosen['email'], 'conference': f"cadence-{call['id']}", 'id': call['id']})
    await _log_event(db, call['id'], 'handoff_requested', reason[:255])
    return waiting


@router.post('/appointments/calls/{call_id:int}/takeover')
async def takeover(call_id: int, user=Depends(staff), db: AsyncSession = Depends(get_db)):
    if user['user_role'] != 'operator':
        raise HTTPException(403, 'Only operators can take over appointment calls')
    candidates = await operator_candidates(db)
    if not any(str(candidate['id']) == str(user['user_id']) for candidate in candidates):
        raise HTTPException(403, 'An active operator account is required')
    call = await call_record(db, call_id, lock=True)
    if call.get('handoff_state') in LIVE_HANDOFF_STATES and str(call.get('assigned_agent_user_id')) != str(user['user_id']):
        raise HTTPException(409, 'This call is assigned to another operator')
    result = await request_operator(db, call, 'Monitoring operator requested takeover', candidates, int(user['user_id']))
    await db.commit()
    await publish_invalidation('call', call_id)
    if result['status'] == 'no_operator':
        raise HTTPException(409, 'Prepare the browser phone and finish any other call or wrap-up first')
    return result


@router.post('/appointments/calls/{call_id:int}/release')
async def release(call_id: int, user=Depends(staff), db: AsyncSession = Depends(get_db)):
    await call_record(db, call_id)
    await db.execute(text("""UPDATE calls SET handoff_state='awaiting_human'
        WHERE id=:id AND assigned_agent_user_id=:user AND handoff_state='accepting' AND completed_at IS NULL"""), {'id': call_id, 'user': user['user_id']})
    await db.commit()
    await publish_invalidation('call', call_id)
    return {'ok': True}


@router.post('/appointment-voice/tool')
async def tool(request: Request, body: dict, db: AsyncSession = Depends(get_db)):
    name, args = body.get('name'), body.get('arguments') or {}
    call = await bridge_call(request, db, int(body.get('callId') or 0), str(body.get('token') or ''), lock=name != 'request_human')
    candidates = None
    if name == 'request_human':
        candidates = await operator_candidates(db)
        call = await call_record(db, call['id'], lock=True)
    if call.get('completed_at'):
        raise HTTPException(409, 'Call ended')
    if call.get('handoff_state') in {'accepting', 'connected', 'handoff_ended'}:
        raise HTTPException(409, 'The operator has taken over; the voice agent must stop using tools')
    if not isinstance(args, dict):
        raise HTTPException(422, 'Tool arguments must be an object')
    # Booking mutations need a slot lock; operator reservation has its own locks.
    row = await appointment(db, call['appointment_id'], lock=name in {'confirm_appointment', 'reschedule_appointment', 'cancel_appointment'})
    if name == 'verify_patient':
        # Keep DOB compatibility for calls already using the previous agent tools.
        identified = args.get('is_intended_patient') is True if 'is_intended_patient' in args else dob_matches(row['date_of_birth'], args.get('date_of_birth'))
        if not identified:
            return {'verified': False, 'message': 'Do not disclose appointment details to a wrong recipient. Ask whether this is the intended patient; do not ask for date of birth.'}
        await db.execute(text('UPDATE appointment_calls SET identity_verified=TRUE WHERE call_id=:id'), {'id': call['id']})
        result = {'verified': True, 'patient_name': row['patient_name'], 'provider': row['provider_name'],
                  **row['reminder_context'],
                  'scheduled_at': str(row['scheduled_at']), 'timezone': row['timezone'], 'location': row['location'],
                  'appointment_type': row['appointment_type'], 'instructions': row['instructions'], 'status': row['status'],
                  'current_clinic_time': datetime.now(ZoneInfo(row['timezone'])).isoformat(),
                  'attendance_confirmed': bool(row['confirmed_at']),
                  'clinic_phone': row['provider_phone'], 'patient_record': {key: row.get(key) for key in
                      ('member_id', 'group_number', 'policy_number', 'subscriber_name', 'relationship')}}
    elif name == 'confirm_appointment':
        if not call['identity_verified']:
            raise HTTPException(403, 'Verify the patient before confirming')
        if row['status'] == 'cancelled':
            raise HTTPException(409, 'Appointment is cancelled')
        await db.execute(text("UPDATE appointments SET confirmed_at=COALESCE(confirmed_at,:now) WHERE id=:id"), {'id': row['id'], 'now': now()})
        await db.execute(text("UPDATE calls SET outcome='confirmed' WHERE id=:id"), {'id': call['id']})
        result = {'status': 'confirmed'}
    elif name in {'reschedule_appointment', 'cancel_appointment'}:
        if not call['identity_verified']:
            raise HTTPException(403, 'Verify the patient before changing the booking')
        if name == 'reschedule_appointment':
            if row['status'] == 'cancelled':
                return {'status': 'cancelled', 'message': 'This booking is cancelled and cannot be rescheduled. Do not claim it was changed.'}
            try:
                scheduled = reschedule_time(row, args.get('scheduled_at'))
            except ValueError as exc:
                await _log_event(db, call['id'], name, 'Booking not changed: '+str(exc))
                await db.commit()
                return {'status': 'clarification_required', 'message': str(exc)}
        turn = body.get('patient_turn')
        if isinstance(turn, bool) or not isinstance(turn, int) or turn < 1:
            raise HTTPException(422, 'A patient conversation turn is required')
        pending = call.get('pending_booking_change')
        if isinstance(pending, str):
            pending = json.loads(pending)
        slot = scheduled.isoformat() if name == 'reschedule_appointment' else str(row['scheduled_at'])
        if not pending or pending['name'] != name or pending['slot'] != slot or args.get('confirmation_id') != pending['id']:
            pending = {'id': secrets.token_hex(16), 'name': name, 'slot': slot, 'turn': turn}
            await db.execute(text('UPDATE appointment_calls SET pending_booking_change=:pending WHERE call_id=:id'), {'id':call['id'], 'pending':json.dumps(pending)})
            await db.commit()
            return {'status': 'confirmation_required', 'confirmation_id': pending['id'],
                    'message': f"Nothing has been changed. Ask whether the patient confirms {'rescheduling to' if name == 'reschedule_appointment' else 'cancelling'} {slot} ({row['timezone']}). Wait for their next spoken answer before calling this tool again with this confirmation_id and confirmed=true. If they decline, do not change the booking."}
        if turn <= pending['turn']:
            return {'status': 'confirmation_required', 'confirmation_id': pending['id'], 'message': 'Wait for a new patient answer. No change has been saved.'}
        if args.get('confirmed') is not True:
            if args.get('declined') is not True:
                return {'status': 'confirmation_required', 'confirmation_id': pending['id'],
                        'message': 'The booking is unchanged and the request is still pending. Ask the patient explicitly whether to proceed, then wait for their answer. A repeated cancellation request or a request for a human is not a refusal.'}
            await db.execute(text('UPDATE appointment_calls SET pending_booking_change=NULL WHERE call_id=:id'), {'id':call['id']})
            await db.commit()
            return {'status': 'unchanged', 'message': 'The booking has not changed. Ask again before any future change.'}
        if name == 'reschedule_appointment':
            await db.execute(text('''UPDATE appointments SET
                original_scheduled_at=COALESCE(original_scheduled_at,scheduled_at),
                original_timezone=COALESCE(original_timezone,timezone),
                scheduled_at=:scheduled, status='rescheduled', confirmed_at=:now WHERE id=:id'''),
                {'id': row['id'], 'scheduled': scheduled, 'now': now()})
            result = {'status': 'rescheduled', 'scheduled_at': scheduled.isoformat(), 'timezone': row['timezone'],
                      **reminder_context({**row, 'scheduled_at': scheduled, 'status': 'rescheduled'}),
                      'message': f"Changed from {row['scheduled_at']} to {scheduled.isoformat()} ({row['timezone']})."}
        else:
            await db.execute(text("UPDATE appointments SET status='cancelled',confirmed_at=NULL WHERE id=:id"), {'id': row['id']})
            result = {'status': 'cancelled', 'message': f"Patient confirmed cancellation of {row['scheduled_at']} ({row['timezone']})."}
        await db.execute(text('UPDATE calls SET outcome=:outcome WHERE id=:id'), {'id': call['id'], 'outcome': result['status']})
        await db.execute(text('UPDATE appointment_calls SET pending_booking_change=NULL WHERE call_id=:id'), {'id':call['id']})
        await write_audit_event(db, action='update', resource_type='appointment', resource_id=str(row['id']))
    elif name == 'request_human':
        if args.get('reason_type') == 'booking_change':
            result = {'status': 'handle_booking', 'message': 'No operator was requested. Handle rescheduling or cancellation with the booking tools. Clarify missing details, prepare the change, read it back and wait for confirmation. A tool validation error is not a reason to transfer.'}
        else:
            result = await request_operator(db, call, str(args.get('reason') or 'Patient requested assistance')[:500], candidates)
    elif name == 'request_callback':
        reason = str(args.get('reason') or 'Patient requested a callback')[:500]
        await db.execute(text('UPDATE appointments SET callback_requested_at=:now,callback_reason=:reason WHERE id=:id'), {'id': row['id'], 'now': now(), 'reason': reason})
        await db.execute(text("UPDATE calls SET outcome='callback_needed' WHERE id=:id"), {'id': call['id']})
        result = {'status': 'callback_recorded', 'message': 'A callback request is saved. Do not promise a time.'}
    else:
        raise HTTPException(422, 'Unknown appointment tool')
    await _log_event(db, call['id'], name, result.get('message') or result.get('status') or 'Patient verified')
    await db.commit()
    await publish_invalidation('call', call['id'])
    await publish_invalidation('appointment', row['id'])
    return result


@router.post('/appointment-voice/artifacts')
async def artifacts(request: Request, body: dict, db: AsyncSession = Depends(get_db)):
    call = await bridge_call(request, db, int(body.get('callId') or 0), str(body.get('token') or ''))
    failure = {
        'agent_unavailable': 'The voice agent could not start. Ask an administrator to check the ElevenLabs agent and connection.',
        'agent_connection_failed': 'The connection to the voice agent was lost. Please try again once the voice service is available.',
        'stream_start_failed': 'The appointment voice connection could not start. Ask an administrator to check the call bridge and voice service.',
    }.get(str(body.get('failure_code') or ''))
    if failure and call.get('handoff_state') not in {'accepting', 'connected', 'handoff_ended'}:
        await db.execute(text('UPDATE calls SET error_message=COALESCE(error_message,:reason) WHERE id=:id'), {'id': call['id'], 'reason': failure})
    await db.execute(text('''UPDATE calls SET eleven_labs_conversation_id=COALESCE(eleven_labs_conversation_id,:cid),
        transcript=COALESCE(:transcript,transcript) WHERE id=:id'''),
        {'id': call['id'], 'cid': body.get('conversation_id'), 'transcript': body.get('transcript') or None})
    # Closing the AI stream is expected during takeover; Twilio owns call end.
    await db.commit()
    await publish_invalidation('call', call['id'])
    return {'ok': True}


async def enrich_handoff(db, calls):
    ids = [int(c['id']) for c in calls if c.get('use_case') == 'appointment']
    if not ids:
        return calls
    rows = rows_to_dicts(await db.execute(text('''SELECT ac.call_id, a.*, p.first_name AS patient_first_name,
        p.last_name AS patient_last_name, p.date_of_birth AS patient_dob, pr.practice_name AS provider_name
        FROM appointment_calls ac JOIN appointments a ON a.id=ac.appointment_id
        JOIN patients p ON p.id=a.patient_id JOIN providers pr ON pr.id=a.provider_id
        WHERE ac.call_id IN (''' + ','.join(str(i) for i in ids) + ')')))
    by_id = {r['call_id']: r for r in rows}
    for call in calls:
        row = by_id.get(call['id'])
        if row:
            row['reminder_context'] = reminder_context(row)
            call.update({k: row[k] for k in ('patient_first_name','patient_last_name','patient_dob','provider_name')})
            call['appointment'] = row
    return calls
