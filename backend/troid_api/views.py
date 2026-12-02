import logging
import re
import secrets
import string
import uuid
from datetime import timedelta
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import (
    action, api_view, authentication_classes, permission_classes, throttle_classes,
)
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from django.contrib.auth.hashers import check_password, make_password
from django.core.mail import send_mail
from django.conf import settings
from django.db import transaction
from django.db.models import Count, Max, Q
from django.utils import timezone

try:
    from rest_framework.routers import DefaultRouter
except ImportError:
    from rest_framework.routers import DefaultRouter

from .models import (
    Boat, DetectionEvent, User, Operator, Request, DeploymentSchedule,
    LandfillRecord, RecyclingRecord, SegregationRecord,
    AuditLog, HeatmapData, Photo, StatusHistory, CollectionArea, Notification, LetterFile, SystemPause, LiveVersion,
)
from .serializers import (
    BoatSerializer, UserSerializer, OperatorSerializer, RequestSerializer,
    DeploymentScheduleSerializer, LandfillRecordSerializer, RecyclingRecordSerializer,
    SegregationRecordSerializer, AuditLogSerializer, HeatmapDataSerializer, LoginSerializer,
    CollectionAreaSerializer, NotificationSerializer, TrashReportSerializer, LetterUploadSerializer,
    TRASH_REPORT_FIELDS,
)
from . import backup, boundaries, maintenance
from .authentication import INACTIVE_STATUSES, CompanionTokenAuthentication, is_app_operator
from .permissions import ADMIN, ANY_ROLE, MAYOR, PUBLIC, REQUESTERS, STAFF, HasRole, RoleViewSetMixin, require
from .drives import TROID_CLASSES, active_drive, class_counts, class_totals, scheduled_request_ids, troid_counts
from .realtime import broadcast_after_commit, notifications_changed
from . import live
from .priority import WINDOW_DAYS, area_history, end_of_day, evaluate_priority_areas, hotspot_history
from .throttles import CompanionLoginEmailThrottle, CompanionLoginIPThrottle

logger = logging.getLogger(__name__)

SPECIAL_CHARS = '!@#$%^&*()-_=+?'

# Matches the role labels the frontend writes into audit logs.
ROLE_LABELS = {'admin': 'Admin', 'mayorsoffice': 'City Admin', 'barangay': 'Barangay', 'ngo': 'NGO', 'operator': 'Operator'}

# DeploymentSchedule.day is a local calendar date chosen in the browser (San Fernando, La Union,
# Philippines); TIME_ZONE is UTC, so comparisons against it must be converted to local time first.
APP_TIMEZONE = ZoneInfo('Asia/Manila')


def generate_temp_password(length=12):
    all_chars = string.ascii_lowercase + string.ascii_uppercase + string.digits + SPECIAL_CHARS
    while True:
        pwd = ''.join(secrets.choice(all_chars) for _ in range(length))
        if (
            any(c.islower() for c in pwd)
            and any(c.isupper() for c in pwd)
            and any(c.isdigit() for c in pwd)
            and any(c in SPECIAL_CHARS for c in pwd)
        ):
            return pwd


def validate_password_strength(password):
    errors = []
    if len(password) < 8:
        errors.append('Password must be at least 8 characters long.')
    if not any(c.islower() for c in password):
        errors.append('Password must include a lowercase letter.')
    if not any(c.isupper() for c in password):
        errors.append('Password must include an uppercase letter.')
    if not re.search(r'[^A-Za-z0-9]', password):
        errors.append('Password must include a special character.')
    return errors


def send_temp_password_email(user, temp_password):
    """Returns True if the email backend accepted/sent the message, False if it failed.
    Errors are caught (not fail_silently) so we can report the real outcome to the caller
    instead of always claiming success."""
    subject = 'Your CENRO TROID account'
    message = (
        f'Hi {user.name},\n\n'
        f'An account has been created for you on the CENRO TROID Aquatic Management System.\n\n'
        f'Email: {user.email}\n'
        f'Temporary password: {temp_password}\n\n'
        f'For security, you will be asked to set a new password the first time you sign in.\n'
    )
    try:
        sent = send_mail(
            subject,
            message,
            getattr(settings, 'DEFAULT_FROM_EMAIL', None),
            [user.email],
            fail_silently=False,
        )
        return sent > 0
    except Exception as exc:
        print(f'[email] Failed to send temp password email to {user.email}: {exc}')
        return False


def record_audit(request, **fields):
    """Writes an AuditLog row stamped with the server's time and the caller's IP."""
    return AuditLog.objects.create(
        time=timezone.localtime().strftime('%b %d, %Y %I:%M %p'),
        ip=request.META.get('REMOTE_ADDR') or '-',
        **fields,
    )


def own_barangay(user):
    """The barangay a barangay or NGO account is assigned to, as officially named ('' if none)."""
    location = (getattr(user, 'location', '') or '').strip()
    return boundaries.canonical_barangay(location) or location


def own_user_id(request, requested_id):
    """Signed-in callers only ever see their own notifications; anonymous
    callers (report-only phase) keep the old ?user_id= behavior."""
    if getattr(request.user, 'is_authenticated', False):
        return request.user.pk
    return requested_id


def notify_request_update(req, notif_type, title, message):
    """Tells the requester about a change to their request (see _notify_requester). The
    requests merged into it share its cleanup, so their requesters are told as well."""
    _notify_requester(req, notif_type, title, message)
    told = {(req.email or '').strip().lower()}
    for merged in req.merged_requests.filter(archived=False).order_by('id'):
        email = (merged.email or '').strip().lower()
        if email and email in told:
            continue
        told.add(email)
        _notify_requester(
            merged, notif_type, title,
            f'{message} Your request {merged.request_id} was merged into {req.request_id}, so this applies to it too.',
        )


def _notify_requester(req, notif_type, title, message):
    """Creates an in-app Notification for the requester (matched by email) and
    emails them, mirroring send_temp_password_email's best-effort error handling."""
    recipient = User.for_email(req.email)
    if recipient:
        Notification.objects.create(
            recipient=recipient,
            request=req,
            notif_type=notif_type,
            title=title,
            message=message,
        )
        notifications_changed([recipient.pk])
    if req.email:
        try:
            send_mail(
                title,
                message,
                getattr(settings, 'DEFAULT_FROM_EMAIL', None),
                [req.email],
                fail_silently=False,
            )
        except Exception as exc:
            print(f'[email] Failed to send {notif_type} notification to {req.email}: {exc}')


def notify_city_admins(req, title):
    """Tells every active City Admin that a request is waiting on their approval."""
    _notify_approvers(req, 'mayorsoffice', title)


def notify_cenro_admins(req, title):
    """Tells every active CENRO admin that a request is waiting on their approval."""
    _notify_approvers(req, 'admin', title)


def _notify_approvers(req, role, title):
    message = f'Request {req.request_id} from {req.barangay or req.requested_by_name or "a requester"} needs your approval.'
    approvers = list(User.objects.filter(role=role, status='active'))
    Notification.objects.bulk_create(
        Notification(recipient=approver, request=req, notif_type='awaiting_approval', title=title, message=message)
        for approver in approvers
    )
    notifications_changed([approver.pk for approver in approvers])


def notify_area_update(area, notif_type, title, message, recipients):
    """In-app notifications about a collection area; they light the Collection Areas item."""
    recipients = list(recipients)
    Notification.objects.bulk_create(
        Notification(recipient=user, collection_area=area, notif_type=notif_type, title=title, message=message)
        for user in recipients
    )
    notifications_changed([user.pk for user in recipients])


def barangay_accounts(barangay):
    """The active barangay and NGO accounts assigned to this barangay."""
    return [
        user for user in User.objects.filter(role__in=REQUESTERS, status='active')
        if barangay and own_barangay(user) == barangay
    ]


def actor_of(request, default):
    """(name, role label) of whoever made this API call, for StatusHistory."""
    user = getattr(request, 'user', None)
    name = getattr(user, 'name', None) or default
    role = ROLE_LABELS.get(getattr(user, 'role', None), default)
    return name, role


def is_own_request(user, req):
    """Did this signed-in barangay or NGO account make the request? Requests are tied to
    their requester by email, the same way their notifications are."""
    email = (getattr(user, 'email', '') or '').strip().lower()
    return bool(email) and email == (req.email or '').strip().lower()


@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def health(request):
    """Is the web process answering? Skips the database on purpose, so Render's
    health check doesn't restart the server over a database problem."""
    return Response({"status": "ok"})


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def login(request):
    serializer = LoginSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    email = serializer.validated_data['email']
    password = serializer.validated_data['password']
    user = User.for_email(email)
    if not user or not check_password(password, user.password):
        # Logged here rather than by the browser, which has no session yet.
        record_audit(request, user=email[:100], role='-', action='Login failed', module='Authentication',
                     details='Invalid email or password', status='failed')
        return Response({"error": "Invalid email or password"}, status=status.HTTP_401_UNAUTHORIZED)
    if user.status in INACTIVE_STATUSES:
        if settings.API_AUTH_ENFORCED:
            record_audit(request, user=email[:100], role=ROLE_LABELS.get(user.role, user.role), action='Login failed',
                         module='Authentication', details=f'Account is {user.status}', status='failed')
            return Response({"error": "This account is not active. Please contact CENRO."},
                            status=status.HTTP_403_FORBIDDEN)
        logger.warning('[auth] would deny POST %s user=%s reason=account %s', request.path, user.pk, user.status)

    # Only one active session per account: each login mints a new token,
    # invalidating whatever session was previously active for this user.
    session_token = secrets.token_hex(16)
    user.session_token = session_token
    user.save(update_fields=['session_token'])
    return Response({
        "id": user.id,
        "user_id": user.user_id,
        "name": user.name,
        "email": user.email,
        "role": user.role,
        "status": user.status,
        "location": user.location,
        "must_change_password": user.must_change_password,
        "session_token": session_token,
    })


@api_view(['POST'])
@permission_classes([AllowAny])
def logout(request):
    """Ends the caller's session on the server, so the token stops working."""
    if getattr(request.user, 'is_authenticated', False):
        request.user.session_token = None
        request.user.save(update_fields=['session_token'])
    return Response(status=status.HTTP_204_NO_CONTENT)


TASK_STATUSES = {'completed', 'to_be_continued', 'in_progress'}


def supabase_configured():
    """The task status updates live in Supabase, reached with the server-only secret key."""
    try:
        supabase_url = urlparse(settings.SUPABASE_URL)
    except ValueError:
        return False
    return bool(settings.SUPABASE_SECRET_KEY) and supabase_url.scheme == 'https' and bool(supabase_url.netloc)


# --- TROID Companion mobile app -------------------------------------------
# Operators sign in to the app with the account an admin created for them here.
# The app gets its own session token (User.companion_session_token), so it never
# ends the operator's website session, and these checks are always enforced,
# whatever API_AUTH_ENFORCED says.

COMPANION_MODULE = 'Companion App'
CompanionOperator = HasRole(
    'operator',
    always_enforce=True,
    not_authenticated_message='Please sign in to the TROID Companion app.',
)


def companion_profile(user):
    return {
        "id": user.id,
        "user_id": user.user_id,
        "name": user.name,
        "email": user.email,
        "must_change_password": user.must_change_password,
    }


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([CompanionLoginEmailThrottle, CompanionLoginIPThrottle])
def companion_login(request):
    serializer = LoginSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    email = serializer.validated_data['email'].strip()
    password = serializer.validated_data['password']
    # Matched ignoring case: phones often capitalize the first letter.
    user = User.for_email(email)

    def refuse(code, error, details, role='-'):
        record_audit(request, user=email[:100], role=role, action='Login failed', module=COMPANION_MODULE,
                     details=details, status='failed')
        return Response({"error": error}, status=code)

    if not user or not check_password(password, user.password):
        return refuse(status.HTTP_401_UNAUTHORIZED, "Invalid email or password", 'Invalid email or password')
    role = ROLE_LABELS.get(user.role, user.role)
    if user.role != 'operator':
        return refuse(status.HTTP_403_FORBIDDEN, "Only operator accounts can use the TROID Companion app.",
                      'Not an operator account', role)
    if user.status in INACTIVE_STATUSES:
        return refuse(status.HTTP_403_FORBIDDEN, "This account is not active. Please contact CENRO.",
                      f'Account is {user.status}', role)
    if not is_app_operator(user):
        return refuse(status.HTTP_403_FORBIDDEN,
                      "You haven't been assigned to a bot yet. Please ask a CENRO admin to assign you in Operator Management.",
                      'Not an assigned operator in Operator Management', role)

    # One app session per operator: a new login ends the one on any other phone.
    session_token = secrets.token_hex(32)
    user.companion_session_token = session_token
    user.save(update_fields=['companion_session_token'])
    record_audit(request, user=user.email[:100], role=role, action='Login', module=COMPANION_MODULE,
                 details='Signed in to the TROID Companion app', status='success')
    return Response({**companion_profile(user), "session_token": session_token})


@api_view(['GET'])
@authentication_classes([CompanionTokenAuthentication])
@permission_classes([CompanionOperator])
def companion_me(request):
    """Lets the app re-check that its session and account are still valid."""
    return Response(companion_profile(request.user))


@api_view(['POST'])
@authentication_classes([CompanionTokenAuthentication])
@permission_classes([CompanionOperator])
def companion_change_password(request):
    user = request.user
    old_password = request.data.get('old_password') or ''
    new_password = request.data.get('password') or ''
    if not check_password(old_password, user.password):
        return Response({'error': 'Current password is incorrect.'}, status=status.HTTP_400_BAD_REQUEST)
    errors = validate_password_strength(new_password)
    if errors:
        return Response({'error': errors[0]}, status=status.HTTP_400_BAD_REQUEST)
    user.password = make_password(new_password)
    user.must_change_password = False
    user.save(update_fields=['password', 'must_change_password'])
    record_audit(request, user=user.email[:100], role=ROLE_LABELS['operator'], action='Changed password',
                 module=COMPANION_MODULE, details='Changed password in the TROID Companion app', status='success')
    return Response(companion_profile(user))


@api_view(['POST'])
@authentication_classes([CompanionTokenAuthentication])
@permission_classes([CompanionOperator])
def companion_logout(request):
    """Ends the app's session on the server, so the token stops working, and frees
    any robot this operator was using (the app's own "stopped" report could arrive
    after the session is gone)."""
    request.user.companion_session_token = None
    request.user.save(update_fields=['companion_session_token'])
    for boat in Boat.objects.filter(in_use_by__user=request.user):
        Boat.objects.filter(pk=boat.pk).update(in_use_by=None, in_use_since=None, in_use_seen_at=None)
        record_audit(request, user=request.user.email[:100], role=ROLE_LABELS['operator'], action='Stopped using robot',
                     module='Bot Management', details=f'{request.user.name} on {boat.label} (logged out)',
                     status='success')
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['GET'])
@authentication_classes([CompanionTokenAuthentication])
@permission_classes([CompanionOperator])
def companion_bot(request):
    """The robot assigned to this operator (Operator Management), with its live
    condition from the robot's heartbeats."""
    profile = Operator.objects.filter(user=request.user, archived=False).select_related('assigned_bot').first()
    boat = profile.assigned_bot if profile else None
    if not boat or boat.archived:
        return Response({'bot': None})
    return Response({'bot': {
        'id': boat.id,
        'label': boat.label,
        'name': boat.name,
        'is_online': boat.is_connected,
        'is_active': boat.is_active,
        'battery_level': boat.battery_level,
        'last_seen': boat.last_seen,
    }})


@api_view(['POST'])
@authentication_classes([CompanionTokenAuthentication])
@permission_classes([CompanionOperator])
def companion_bot_presence(request):
    """The app reports, every 10 s, whether this operator's phone can reach their
    assigned robot's Pi ({"in_use": true}) or has left it ({"in_use": false}), so
    the website can show who is using each robot (Boat.current_operator).

    Only the caller's own assigned robot is affected. While another operator is
    using it, the robot stays theirs until they leave or their reports stop.
    """
    in_use = request.data.get('in_use')
    if not isinstance(in_use, bool):
        return Response({'error': '"in_use" must be true or false.'}, status=status.HTTP_400_BAD_REQUEST)
    profile = Operator.objects.filter(user=request.user, archived=False).select_related('assigned_bot').first()
    boat = profile.assigned_bot if profile else None
    if not boat or boat.archived:
        return Response({'error': 'No robot is assigned to you.'}, status=status.HTTP_404_NOT_FOUND)

    holder = boat.current_operator
    # .update(), not save(): save() would touch last_seen (auto_now), which is the
    # robot's own heartbeat time and decides whether it shows Online.
    boats = Boat.objects.filter(pk=boat.pk)
    now = timezone.now()

    def audit(action):
        record_audit(request, user=request.user.email[:100], role=ROLE_LABELS['operator'], action=action,
                     module='Bot Management', details=f'{profile.name} on {boat.label}', status='success')

    if in_use:
        if holder and holder.pk != profile.pk:
            return Response({'bot': boat.label, 'in_use': False, 'in_use_by': holder.name})
        if holder is None:
            boats.update(in_use_by=profile, in_use_since=now, in_use_seen_at=now)
            audit('Started using robot')
        else:
            boats.update(in_use_seen_at=now)
    elif holder and holder.pk == profile.pk:
        boats.update(in_use_by=None, in_use_since=None, in_use_seen_at=None)
        audit('Stopped using robot')
    return Response({'bot': boat.label, 'in_use': in_use})


@api_view(['POST'])
@authentication_classes([CompanionTokenAuthentication])
@permission_classes([CompanionOperator])
def companion_task_status(request):
    """Stores an operator's task status update in Supabase's task_status_updates.

    The operator is taken from the app session, never from the request body, so
    an update can't be sent under someone else's name. `id` is generated by the
    app; a retry of an update that already arrived counts as delivered.
    """
    data = request.data
    try:
        update_id = str(uuid.UUID(str(data.get('id', ''))))
    except ValueError:
        return Response({'error': 'Invalid update id.'}, status=status.HTTP_400_BAD_REQUEST)
    task_status = data.get('status')
    if task_status not in TASK_STATUSES:
        return Response({'error': 'Invalid task status.'}, status=status.HTTP_400_BAD_REQUEST)
    notes = data.get('notes')
    if notes is not None and not isinstance(notes, str):
        return Response({'error': 'Notes must be text.'}, status=status.HTTP_400_BAD_REQUEST)
    notes = (notes or '').strip() or None
    if notes and len(notes) > 2000:
        return Response({'error': 'Notes must be 2000 characters or fewer.'}, status=status.HTTP_400_BAD_REQUEST)
    created_at = parse_datetime(str(data.get('created_at', '')))
    if created_at is None or timezone.is_naive(created_at):
        return Response(
            {'error': 'created_at must be an ISO 8601 datetime with a timezone.'}, status=status.HTTP_400_BAD_REQUEST,
        )

    if not supabase_configured():
        return Response({'error': 'Supabase task status access is not configured.'}, status=status.HTTP_502_BAD_GATEWAY)
    try:
        upstream = requests.post(
            f'{settings.SUPABASE_URL}/rest/v1/task_status_updates',
            json={
                'id': update_id,
                'status': task_status,
                'notes': notes,
                'operator_email': request.user.email,
                'created_at': created_at.isoformat(),
            },
            headers={'apikey': settings.SUPABASE_SECRET_KEY, 'Prefer': 'return=minimal'},
            timeout=10,
        )
    except requests.RequestException:
        return Response({'error': 'Unable to reach Supabase.'}, status=status.HTTP_502_BAD_GATEWAY)

    if upstream.ok:
        return Response({'id': update_id}, status=status.HTTP_201_CREATED)
    try:
        code = upstream.json().get('code')
    except ValueError:
        code = None
    # 23505 = unique violation on the id: an earlier attempt already stored this update.
    if upstream.status_code == 409 and code == '23505':
        return Response({'id': update_id}, status=status.HTTP_200_OK)
    logger.error('[task-status] Supabase insert failed: %s %s', upstream.status_code, upstream.text[:500])
    return Response({'error': 'Unable to save the update in Supabase.'}, status=status.HTTP_502_BAD_GATEWAY)


DRIVE_STATUSES = ('approved', 'ongoing')


def _operator_and_bot(user):
    profile = Operator.objects.filter(user=user, archived=False).select_related('assigned_bot').first()
    boat = profile.assigned_bot if profile else None
    return profile, boat if boat and not boat.archived else None


def _drive_requests(boat):
    """(request, schedule) for the cleanups assigned to this robot and not finished
    yet: drives in progress first, then soonest first."""
    schedules = {}
    for schedule in DeploymentSchedule.objects.filter(
        bot=boat, cleanup_type='troid_supported', request_id__in=scheduled_request_ids(boat),
    ).order_by('id'):
        schedules[schedule.request_id] = schedule
    requests_ = Request.objects.filter(archived=False, status__in=DRIVE_STATUSES, request_id__in=schedules)
    pairs = [(req, schedules[req.request_id]) for req in requests_]
    pairs.sort(key=lambda pair: (pair[0].status != 'ongoing', pair[1].day, pair[1].label))
    return pairs


def _assigned_drive(user, request_id):
    """(request, schedule) if this cleanup is assigned to the operator's robot, else None."""
    _, boat = _operator_and_bot(user)
    return next((p for p in _drive_requests(boat) if p[0].request_id == request_id), None) if boat else None


def _drive_request_data(req, schedule):
    return {
        'request_id': req.request_id,
        'request_type': req.request_type,
        'status': req.status,
        'requested_by_name': req.requested_by_name,
        'requested_by_role': req.requested_by_role,
        'barangay': req.barangay,
        'location_name': req.location_name,
        'municipality': req.municipality,
        'province': req.province,
        'schedule_day': schedule.day,
        'schedule_time': schedule.label,
        'zone': schedule.zone,
        'notes': req.notes,
        'letter_file_name': req.letter_file_name,
        'drive_started_at': req.drive_started_at,
    }


@api_view(['GET'])
@authentication_classes([CompanionTokenAuthentication])
@permission_classes([CompanionOperator])
def companion_requests(request):
    """The cleanups assigned to this operator and their robot."""
    _, boat = _operator_and_bot(request.user)
    if not boat:
        return Response({'requests': []})
    return Response({'requests': [_drive_request_data(req, sch) for req, sch in _drive_requests(boat)]})


@api_view(['GET'])
@authentication_classes([CompanionTokenAuthentication])
@permission_classes([CompanionOperator])
def companion_request_detail(request, request_id):
    pair = _assigned_drive(request.user, request_id)
    if not pair:
        return Response({'error': 'This request is not assigned to you.'}, status=status.HTTP_404_NOT_FOUND)
    return Response(_drive_request_data(*pair))


@api_view(['GET'])
@authentication_classes([CompanionTokenAuthentication])
@permission_classes([CompanionOperator])
def companion_request_letter(request, request_id):
    pair = _assigned_drive(request.user, request_id)
    if not pair:
        return Response({'error': 'This request is not assigned to you.'}, status=status.HTTP_404_NOT_FOUND)
    req = pair[0]
    letter_file = LetterFile.objects.filter(request=req).first()
    if not letter_file:
        return Response({'error': 'This request has no letter file.'}, status=status.HTTP_404_NOT_FOUND)
    return Response({
        'file_name': req.letter_file_name,
        'content_type': req.letter_content_type,
        'data': letter_file.data,
    })


@api_view(['POST'])
@authentication_classes([CompanionTokenAuthentication])
@permission_classes([CompanionOperator])
def companion_start_drive(request, request_id):
    """Starts the cleanup drive: logs the time and marks the request Ongoing. From
    here the robot's detections are recorded against this request. Pressing start
    again on a drive already running changes nothing."""
    profile, boat = _operator_and_bot(request.user)
    with transaction.atomic():
        req = Request.objects.select_for_update().filter(request_id=request_id, archived=False).first()
        schedule = None
        if req and boat:
            schedule = DeploymentSchedule.objects.filter(
                bot=boat, cleanup_type='troid_supported', request_id=request_id,
            ).order_by('-id').first()
        if not schedule:
            return Response({'error': 'This request is not assigned to you.'}, status=status.HTTP_404_NOT_FOUND)
        if req.status == 'ongoing':
            return Response(_drive_request_data(req, schedule))
        if req.status != 'approved':
            return Response({'error': 'This request can no longer be started.'}, status=status.HTTP_400_BAD_REQUEST)
        running = active_drive(boat)
        if running:
            return Response(
                {'error': f'{boat.label} is still on {running.request_id}. Finish that drive first.'},
                status=status.HTTP_409_CONFLICT,
            )

        started_at = timezone.now()
        req.status = 'ongoing'
        req.drive_started_at = started_at
        req.bot_id = boat
        req.operator = profile
        req.save(update_fields=['status', 'drive_started_at', 'bot_id', 'operator'])
        StatusHistory.objects.create(
            request=req,
            label='Cleanup Drive Started',
            date=started_at,
            actor=request.user.name,
            role=ROLE_LABELS['operator'],
            state='current',
            details=f'Robot {boat.label}',
        )
        record_audit(request, user=request.user.email[:100], role=ROLE_LABELS['operator'],
                     action='Started cleanup drive', module=COMPANION_MODULE,
                     details=f'{req.request_id} with robot {boat.label}', status='success')
    return Response(_drive_request_data(req, schedule), status=status.HTTP_201_CREATED)


@api_view(['GET'])
@permission_classes([HasRole(
    *ADMIN,
    always_enforce=True,
    not_authenticated_message='A valid admin session is required.',
    message='Admin access is required.',
)])
def task_status_updates(request):
    if not supabase_configured():
        return Response(
            {'error': 'Supabase task status access is not configured.'},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    query_params = request.query_params
    status_filter = query_params.get('status', '').strip()
    if status_filter and status_filter not in TASK_STATUSES:
        return Response({'error': 'Invalid task status.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        limit = int(query_params.get('limit', 50))
        offset = int(query_params.get('offset', 0))
    except (TypeError, ValueError):
        return Response({'error': 'Limit and offset must be integers.'}, status=status.HTTP_400_BAD_REQUEST)
    if limit < 1 or offset < 0:
        return Response({'error': 'Limit must be positive and offset cannot be negative.'}, status=status.HTTP_400_BAD_REQUEST)
    limit = min(limit, 200)

    since = query_params.get('since', '').strip()
    if since:
        parsed_since = parse_datetime(since)
        if parsed_since is None or timezone.is_naive(parsed_since):
            return Response(
                {'error': 'Since must be an ISO 8601 datetime with a timezone.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

    search = query_params.get('search', '').strip()
    if len(search) > 200:
        return Response({'error': 'Search must be 200 characters or fewer.'}, status=status.HTTP_400_BAD_REQUEST)

    params = {
        'select': '*',
        'order': 'received_at.desc',
        'limit': limit,
        'offset': offset,
    }
    if status_filter:
        params['status'] = f'eq.{status_filter}'
    if since:
        params['received_at'] = f'gt.{since}'
    if search:
        escaped_search = search.replace('\\', '\\\\').replace('"', '\\"')
        params['or'] = (
            f'(notes.ilike."*{escaped_search}*",'
            f'operator_email.ilike."*{escaped_search}*")'
        )

    try:
        upstream = requests.get(
            f'{settings.SUPABASE_URL}/rest/v1/task_status_updates',
            params=params,
            headers={
                'apikey': settings.SUPABASE_SECRET_KEY,
                'Prefer': 'count=exact',
            },
            timeout=10,
        )
        upstream.raise_for_status()
        rows = upstream.json()
        if not isinstance(rows, list):
            raise ValueError('Supabase returned an unexpected response.')
    except (requests.RequestException, ValueError):
        return Response(
            {'error': 'Unable to fetch task status updates from Supabase.'},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    content_range = upstream.headers.get('Content-Range', '')
    total = content_range.rsplit('/', 1)[-1] if '/' in content_range else ''
    try:
        count = int(total)
    except ValueError:
        count = None

    return Response({'results': rows, 'count': count})


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def forgot_password(request):
    email = (request.data.get('email') or '').strip()
    generic_response = Response({
        'message': "If an account exists with that email, a temporary password has been sent to it."
    })
    if not email:
        return Response({'error': 'Email is required.'}, status=status.HTTP_400_BAD_REQUEST)
    user = User.for_email(email)
    if user is None:
        # Don't reveal whether the email exists.
        return generic_response

    temp_password = generate_temp_password()
    user.password = make_password(temp_password)
    user.must_change_password = True
    user.save()
    send_temp_password_email(user, temp_password)
    return generic_response


@api_view(['POST'])
@permission_classes([HasRole(*ADMIN)])
def log_detection(request):
    boat_id = request.data.get('boat_id')
    lat = request.data.get('latitude')
    lng = request.data.get('longitude')
    count = request.data.get('trash_count', 1)
    categories = request.data.get('categories', {})
    confidence = request.data.get('confidence', 0.0)
    is_verified = request.data.get('is_verified', False)

    if boat_id is None or lat is None or lng is None:
        return Response({"error": "Missing required fields"}, status=status.HTTP_400_BAD_REQUEST)

    try:
        boat = Boat.objects.get(id=boat_id)
        boat.last_latitude = lat
        boat.last_longitude = lng
        boat.save()

        linked_request = None
        today = timezone.now().astimezone(APP_TIMEZONE).strftime('%Y-%m-%d')
        active_schedule = DeploymentSchedule.objects.filter(bot=boat, day=today).order_by('-id').first()
        if active_schedule and active_schedule.request_id:
            linked_request = Request.objects.filter(request_id=active_schedule.request_id).first()

        DetectionEvent.objects.create(
            boat=boat,
            request=linked_request,
            latitude=lat,
            longitude=lng,
            trash_count=count,
            categories=categories,
            confidence=confidence,
            is_verified=is_verified
        )
        return Response({"status": "Detection logged successfully"}, status=status.HTTP_201_CREATED)
    except Boat.DoesNotExist:
        return Response({"error": "Boat not found"}, status=status.HTTP_404_NOT_FOUND)


@api_view(['GET'])
@permission_classes([HasRole(*STAFF)])
def get_heatmap_data(request):
    category = request.query_params.get('category')
    time_filter = request.query_params.get('time_filter', 'today')
    barangay = request.query_params.get('barangay')
    if getattr(request.user, 'role', None) in REQUESTERS:
        # Barangay and NGO accounts only see their assigned barangay's cleanups.
        barangay = own_barangay(request.user)
        if not barangay:
            return Response([])

    detections = DetectionEvent.objects.filter(is_verified=True).select_related('boat', 'request__collection_area')

    if barangay:
        detections = detections.filter(request__barangay__iexact=barangay)

    # One collection area's heatmap: what the robots found during cleanups sent to it.
    collection_area = request.query_params.get('collection_area')
    if collection_area:
        detections = detections.filter(request__collection_area__area_id=collection_area)

    # A TROID class (Plastic, Metal, ...) is matched below, from each detection's labels; any other
    # value is one of the robot's own labels.
    if category and category not in TROID_CLASSES:
        detections = detections.filter(categories__has_key=category)

    if time_filter == 'today':
        start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        detections = detections.filter(timestamp__gte=start)
    elif time_filter == 'weekly':
        detections = detections.filter(timestamp__gte=timezone.now() - timedelta(days=7))
    elif time_filter == 'monthly':
        detections = detections.filter(timestamp__gte=timezone.now() - timedelta(days=30))
    elif time_filter == 'custom':
        # ISO date-times from the page's custom range; either end may be left open.
        for param, lookup in (('start', 'timestamp__gte'), ('end', 'timestamp__lte')):
            value = parse_datetime(request.query_params.get(param) or '')
            if value is not None:
                if timezone.is_naive(value):
                    value = timezone.make_aware(value)
                detections = detections.filter(**{lookup: value})

    data = []
    # In the order they were reported (by id when two share a time), so a path joins them in sequence.
    for d in detections.order_by('timestamp', 'id'):
        # The robot's own labels ("Crisp packet", "Drink can") as the TROID classes they belong to.
        classes = class_counts(d.categories)
        if category in TROID_CLASSES and not classes.get(category):
            continue
        # Its heat is the items it found, uncapped, so a big pile shows as bigger than a few pieces;
        # the map scales the heat to what is shown (frontend MapLayers.heatScale).
        weight = float(d.trash_count or 0)
        data.append({
            'id': d.id,
            'latitude': d.latitude,
            'longitude': d.longitude,
            'weight': weight,
            'trash_count': d.trash_count,
            'categories': classes,
            'labels': d.categories or {},
            'timestamp': d.timestamp,
            'boat': d.boat.name,
            'boat_id': d.boat_id,
            'request': d.request.request_id if d.request else None,
            # The area its cleanup was sent to (the Hotspots view shows each hotspot's own heat).
            'collection_area': d.request.collection_area.area_id if d.request and d.request.collection_area else None,
            'confidence': d.confidence,
        })
    return Response(data)


@api_view(['GET'])
@permission_classes([HasRole(*ADMIN)])
def pending_user_count(request):
    count = User.objects.filter(status='pending').count()
    return Response({"pending_count": count})


@api_view(['GET'])
@permission_classes([HasRole(*ADMIN)])
def pending_request_count(request):
    count = Request.objects.filter(status='pending').count()
    return Response({"pending_count": count})


@api_view(['GET'])
@permission_classes([HasRole(*ANY_ROLE)])
def unread_notification_count(request):
    user_id = own_user_id(request, request.query_params.get('user_id'))
    count = Notification.objects.filter(recipient_id=user_id, is_read=False).count()
    return Response({"unread_count": count})


@api_view(['GET'])
@permission_classes([HasRole(*ANY_ROLE)])
def live_versions(request):
    """What open pages check every few seconds to see whether anything changed: a number per
    kind of data that moves on every change (live.py), and the caller's unread notifications."""
    versions = dict.fromkeys(live.ALL_TOPICS, 0)
    versions.update(LiveVersion.objects.values_list('topic', 'version'))
    user_id = own_user_id(request, request.query_params.get('user_id'))
    unread = Notification.objects.filter(recipient_id=user_id, is_read=False) if user_id else Notification.objects.none()
    summary = unread.aggregate(count=Count('id'), latest=Max('id'))
    return Response({'versions': versions, 'notifications': {'unread': summary['count'], 'latest': summary['latest']}})


# Always enforced (even while API_AUTH_ENFORCED is off): a backup holds password
# hashes and robot keys, and a restore replaces the whole database.
AdminOnly = HasRole(
    *ADMIN,
    always_enforce=True,
    not_authenticated_message='A valid admin session is required.',
    message='Admin access is required.',
)


def _audit_admin(request, action, details, status='success'):
    record_audit(request, user=request.user.email[:100], role=ROLE_LABELS.get(request.user.role, request.user.role),
                 action=action, module='Backup & Restore', details=details[:500], status=status)


def _own_pause(request, kind):
    """The pause this admin started for this kind of work, or None."""
    pause = maintenance.active_pause()
    if pause is None or pause.user_id != request.user.pk or pause.kind != kind:
        return None
    return pause


def _end_pause(request, pause, action, details):
    SystemPause.objects.filter(pk=pause.pk).delete()
    _audit_admin(request, action, details)
    broadcast_after_commit('system.pause', {'active': False})


def _pause_required(kind):
    return Response(
        {'error': f'Start the {kind} again: the system has to stay paused while it runs.'},
        status=status.HTTP_409_CONFLICT,
    )


def _features_text(keys):
    return ', '.join(backup.feature_labels(keys))


@api_view(['GET'])
@permission_classes([AllowAny])
def maintenance_status(request):
    """Whether the system is paused for a backup or restore. Every page asks."""
    return Response(maintenance.describe(maintenance.active_pause()))


@api_view(['POST'])
@permission_classes([AdminOnly])
def maintenance_start(request):
    """Pauses the system for everyone else while this admin backs up or restores."""
    kind = request.data.get('kind')
    if kind not in ('backup', 'restore'):
        return Response({'error': 'kind must be "backup" or "restore".'}, status=status.HTTP_400_BAD_REQUEST)
    with transaction.atomic():
        pause = maintenance.active_pause()
        if pause is not None and pause.user_id != request.user.pk:
            return Response({'error': maintenance.paused_message(pause), 'paused': maintenance.describe(pause)},
                            status=status.HTTP_409_CONFLICT)
        now = timezone.now()
        SystemPause.objects.update_or_create(pk=1, defaults={
            'kind': kind, 'user_id': request.user.pk, 'user_name': request.user.name[:100],
            'user_email': request.user.email[:254], 'started_at': now, 'heartbeat_at': now,
        })
        _audit_admin(request, f'{kind.title()} started',
                     'The system was paused for everyone else until the '
                     f'{kind} is finished or cancelled.', status='warning')
        broadcast_after_commit('system.pause', {'active': True})
    return Response(maintenance.describe(maintenance.active_pause()))


@api_view(['POST'])
@permission_classes([AdminOnly])
def maintenance_heartbeat(request):
    """Keeps this admin's pause alive (see maintenance.STALE_AFTER)."""
    updated = SystemPause.objects.filter(pk=1, user_id=request.user.pk).update(heartbeat_at=timezone.now())
    if not updated:
        return Response({'error': 'The system is not paused by you.'}, status=status.HTTP_409_CONFLICT)
    return Response(maintenance.describe(maintenance.active_pause()))


@api_view(['POST'])
@permission_classes([AdminOnly])
def maintenance_end(request):
    """Resumes the system when the admin cancels a backup or restore."""
    pause = maintenance.active_pause()
    if pause is None or pause.user_id != request.user.pk:
        return Response(maintenance.describe(pause))
    _end_pause(request, pause, f'{pause.get_kind_display()} cancelled',
               f'Nothing was {"backed up" if pause.kind == "backup" else "restored"}. The system was resumed.')
    return Response(maintenance.describe(None))


@api_view(['GET'])
@permission_classes([AdminOnly])
def backup_features(request):
    """The parts of the system a backup can hold, with how much each holds now."""
    return Response({'features': backup.feature_overview(), 'not_included': ['Audit log', 'Sign-in sessions']})


@api_view(['POST'])
@permission_classes([AdminOnly])
def backup_create(request):
    """Backs up the chosen features, then resumes the system."""
    pause = _own_pause(request, 'backup')
    if pause is None:
        return _pause_required('backup')
    try:
        data = backup.export_backup(request.data.get('features') or [])
    except backup.BackupError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    left_out = [key for key in backup.FEATURE_KEYS if key not in data['features']]
    _audit_admin(request, 'Backup created',
                 f'Backed up {_features_text(data["features"])} ({len(data["records"])} records). '
                 f'Not included: audit log{", " + _features_text(left_out) if left_out else ""}.')
    _end_pause(request, pause, 'Backup finished', 'The system was resumed.')
    return Response(data)


def _restore_args(request):
    payload = request.data.get('backup') if isinstance(request.data, dict) else None
    features = request.data.get('features') if isinstance(request.data, dict) else None
    return payload, features if isinstance(features, list) else []


@api_view(['POST'])
@permission_classes([AdminOnly])
def backup_restore_preview(request):
    """What restoring the chosen features of a backup would change; nothing is changed."""
    if _own_pause(request, 'restore') is None:
        return _pause_required('restore')
    payload, features = _restore_args(request)
    try:
        return Response(backup.preview_restore(payload, features))
    except backup.BackupError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([AdminOnly])
def backup_restore(request):
    """Restores the chosen features of a backup, then resumes the system."""
    pause = _own_pause(request, 'restore')
    if pause is None:
        return _pause_required('restore')
    me = request.user
    payload, features = _restore_args(request)
    # A big restore may take longer than the heartbeat allows; keep the pause meanwhile.
    SystemPause.objects.filter(pk=pause.pk).update(heartbeat_at=timezone.now() + timedelta(minutes=10))
    try:
        result = backup.restore_backup(payload, features)
    except backup.BackupError as exc:
        SystemPause.objects.filter(pk=pause.pk).update(heartbeat_at=timezone.now())
        return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    # Backups carry no sessions. Keep this admin signed in if their account came back as the same admin.
    still_signed_in = True
    if 'accounts' in result['features']:
        still_signed_in = User.objects.filter(
            pk=me.pk, email=me.email, role='admin', status='active',
        ).update(session_token=me.session_token) == 1
    changes = result['changes'].values()
    added = sum(c.get('added', 0) for c in changes)
    updated = sum(c.get('updated', 0) for c in changes)
    removed = sum(c.get('removed', 0) for c in changes)
    made = payload.get('created_at', 'at an unknown time') if isinstance(payload, dict) else 'at an unknown time'
    _audit_admin(request, 'Restore completed',
                 f'Restored {_features_text(result["features"])} from a backup made {made}: '
                 f'{added} added, {updated} put back, {removed} removed. The audit log was not changed.')
    _end_pause(request, pause, 'Restore finished', 'The system was resumed.')
    return Response({**result, 'still_signed_in': still_signed_in})


class BoatViewSet(RoleViewSetMixin, viewsets.ModelViewSet):
    queryset = Boat.objects.select_related('in_use_by')
    serializer_class = BoatSerializer
    action_roles = {'device_key': ADMIN}

    # Always enforced (even while API_AUTH_ENFORCED is off): the answer is a secret.
    @action(detail=True, methods=['post'], url_path='device-key', permission_classes=[HasRole(
        *ADMIN,
        always_enforce=True,
        not_authenticated_message='A valid admin session is required.',
        message='Admin access is required.',
    )])
    def device_key(self, request, pk=None):
        """Creates the key the robot signs its messages with (troid_api/bot_auth.py),
        replacing any previous one. It is shown only in this response."""
        boat = self.get_object()
        boat.device_key = secrets.token_hex(32)
        # Unpaired until the robot reports in with the new key.
        boat.is_online = False
        boat.save(update_fields=['device_key', 'is_online'])
        record_audit(request, user=request.user.email[:100], role=ROLE_LABELS.get(request.user.role, request.user.role),
                     action='Created robot device key', module='Bot Management',
                     details=f'{boat.label} ({boat.name})', status='success')
        return Response({
            'bot_id': boat.id,
            'label': boat.label,
            'device_key': boat.device_key,
            'topic_prefix': f'troid/bot/{boat.id}/',
        })


class UserViewSet(RoleViewSetMixin, viewsets.ModelViewSet):
    queryset = User.objects.all()
    serializer_class = UserSerializer
    read_roles = ADMIN
    action_roles = {
        # Everyone edits their own profile and password (Settings); see the own-account checks below.
        'partial_update': ANY_ROLE,
        'change_password': ANY_ROLE,
        # Validates the token itself, so it answers even for a stale session.
        'session_check': PUBLIC,
    }

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        temp_password = generate_temp_password()
        user = serializer.save(password=make_password(temp_password), must_change_password=True)
        email_sent = send_temp_password_email(user, temp_password)
        headers = self.get_success_headers(serializer.data)
        data = dict(serializer.data)
        data['email_sent'] = email_sent
        return Response(data, status=status.HTTP_201_CREATED, headers=headers)

    # What non-admins may change on their own account (Settings page).
    SELF_EDITABLE_FIELDS = ('name', 'email')

    def partial_update(self, request, *args, **kwargs):
        caller = request.user
        if not getattr(caller, 'is_authenticated', False) or caller.role == 'admin':
            return super().partial_update(request, *args, **kwargs)
        require(request, str(caller.pk) == str(kwargs.get('pk')), 'can only edit own account')
        data = {k: v for k, v in request.data.items() if k in self.SELF_EDITABLE_FIELDS}
        serializer = self.get_serializer(self.get_object(), data=data, partial=True)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response(serializer.data)

    @action(detail=True, methods=['post'], url_path='reset-password')
    def reset_password(self, request, pk=None):
        user = self.get_object()
        temp_password = generate_temp_password()
        user.password = make_password(temp_password)
        user.must_change_password = True
        # Signs the account out of the Companion app; it must log in with the new password.
        user.companion_session_token = None
        user.save()
        email_sent = send_temp_password_email(user, temp_password)
        return Response({'status': 'password reset', 'email_sent': email_sent})

    @action(detail=True, methods=['post'], url_path='change-password')
    def change_password(self, request, pk=None):
        user = self.get_object()
        if getattr(request.user, 'is_authenticated', False):
            require(request, request.user.pk == user.pk, 'can only change own password')
        old_password = request.data.get('old_password') or ''
        new_password = request.data.get('password') or ''
        if not check_password(old_password, user.password):
            return Response({'error': 'Current password is incorrect.'}, status=status.HTTP_400_BAD_REQUEST)
        errors = validate_password_strength(new_password)
        if errors:
            return Response({'error': errors[0]}, status=status.HTTP_400_BAD_REQUEST)
        user.password = make_password(new_password)
        user.must_change_password = False
        user.save()
        return Response({'status': 'password changed'})

    @action(detail=True, methods=['get'], url_path='session-check')
    def session_check(self, request, pk=None):
        user = self.get_object()
        if getattr(request.user, 'is_authenticated', False):
            valid = request.user.pk == user.pk
        else:
            # Older frontends send the token in the URL; accepted until enforcement.
            token = request.query_params.get('token') or ''
            valid = (
                not settings.API_AUTH_ENFORCED
                and bool(token) and bool(user.session_token)
                and secrets.compare_digest(token.encode(), user.session_token.encode())
            )
        return Response({'valid': valid})


class OperatorViewSet(RoleViewSetMixin, viewsets.ModelViewSet):
    queryset = Operator.objects.all()
    serializer_class = OperatorSerializer
    read_roles = ADMIN

    def get_permissions(self):
        # Adding an operator creates a Companion app login, so only an admin may,
        # even while API_AUTH_ENFORCED is off.
        if self.action == 'create':
            return [HasRole(
                *ADMIN,
                always_enforce=True,
                not_authenticated_message='A valid admin session is required.',
                message='Only an admin can add operators.',
            )()]
        return super().get_permissions()

    def create(self, request, *args, **kwargs):
        email = (request.data.get('email') or '').strip()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        operator = serializer.save()

        email_sent = None
        if email:
            if User.unarchived_with_email(email).exists():
                operator.delete()
                return Response({'error': f"{email} is already used by an account that isn't archived. Archive that account first."}, status=status.HTTP_400_BAD_REQUEST)
            temp_password = generate_temp_password()
            account = User.objects.create(
                name=operator.name,
                email=email,
                role='operator',
                status='active',
                password=make_password(temp_password),
                must_change_password=True,
            )
            email_sent = send_temp_password_email(account, temp_password)
            operator.user = account
            operator.save(update_fields=['user'])

        headers = self.get_success_headers(serializer.data)
        data = self.get_serializer(operator).data
        if email:
            data = dict(data)
            data['email_sent'] = email_sent
        return Response(data, status=status.HTTP_201_CREATED, headers=headers)

    def update(self, request, *args, **kwargs):
        operator = self.get_object()
        if operator.user and 'archived' in request.data:
            restoring = not serializers.BooleanField().to_internal_value(request.data['archived'])
            email = operator.user.email
            if restoring and User.unarchived_with_email(email).exclude(pk=operator.user.pk).exists():
                return Response({'error': f"{email} is already used by an account that isn't archived. Archive that account first."}, status=status.HTTP_400_BAD_REQUEST)
        response = super().update(request, *args, **kwargs)
        operator = self.get_object()
        if operator.user:
            # An archived operator shouldn't keep mobile-app access; reactivating restores it.
            target_status = 'archived' if operator.archived else 'active'
            if operator.user.status != target_status:
                operator.user.status = target_status
                operator.user.save(update_fields=['status'])
            response.data = self.get_serializer(operator).data
        return response


def merged_date_choices(requests):
    """The dates a merged cleanup can be on, from the preferred dates its requests asked for
    (YYYY-MM-DD; any without one are left out): the date when they all agree, the later of two,
    and with three or more, any of the dates in between (not the earliest or the latest).
    frontend/src/utils/requestFilters.js mergedDateChoices does the same in the browser."""
    days = set()
    for req in requests:
        day = (req.preferred_date or '').strip()
        try:
            if parse_date(day):
                days.add(day)
        except ValueError:
            pass
    days = sorted(days)
    if len(days) <= 2:
        return days[-1:]
    return days[1:-1]


class RequestViewSet(RoleViewSetMixin, viewsets.ModelViewSet):
    queryset = Request.objects.all()
    serializer_class = RequestSerializer
    lookup_field = 'request_id'
    action_roles = {
        'create': ADMIN + REQUESTERS,
        'mayor_approve': MAYOR,
        'unpark': ADMIN + MAYOR,
        'submit_trash_report': ADMIN + REQUESTERS,
        'troid_count': ADMIN + REQUESTERS,
        'redirect_area': ADMIN,
        'merge': ADMIN,
        'unmerge': ADMIN,
        'resend': REQUESTERS,
    }
    # Before the cleanup has started: the stages where an area can change or requests be merged.
    OPEN_STATUSES = ('pending_mayor_approval', 'pending_admin_approval', 'approved', 'parked')

    def get_queryset(self):
        queryset = (
            Request.objects.all().order_by('-date_submitted')
            .select_related('collection_area', 'merged_into__collection_area')
            .prefetch_related('merged_requests')
        )
        area_id = self.request.query_params.get('collection_area')
        if area_id:
            # The requests sent to one collection area (CENRO's Collection Areas page).
            queryset = queryset.filter(collection_area__area_id=area_id)
        if self.request.query_params.get('archived') == 'true':
            return queryset.filter(archived=True)
        return queryset.filter(archived=False)

    def create(self, request, *args, **kwargs):
        photos_data = request.data.get('photos', [])
        if not request.data.get('letter'):
            return Response({'error': 'A letter of request (PDF or Word) is required.'}, status=status.HTTP_400_BAD_REQUEST)
        letter_serializer = LetterUploadSerializer(data=request.data['letter'])
        letter_serializer.is_valid(raise_exception=True)
        letter = letter_serializer.validated_data
        # At least one photo of the area, so CENRO can see what is there before approving.
        if not isinstance(photos_data, list) or not any(
            isinstance(p, dict) and isinstance(p.get('image_data'), str) and p['image_data'].strip() for p in photos_data
        ):
            return Response({'photos': ['Attach at least one photo of the area.']}, status=status.HTTP_400_BAD_REQUEST)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        request_obj = serializer.save(
            letter_file_name=letter['file_name'],
            letter_size=letter['size'],
            letter_content_type=letter['content_type'],
        )
        LetterFile.objects.create(request=request_obj, data=letter['data'])
        for idx, photo in enumerate(photos_data):
            if isinstance(photo, dict) and isinstance(photo.get('image_data'), str) and photo['image_data'].strip():
                Photo.objects.create(
                    request=request_obj,
                    label=photo.get('label') or '',
                    date=photo.get('date') or '',
                    photo_id=photo.get('photo_id') or (idx + 1),
                    image_data=photo.get('image_data') or '',
                )
        if request_obj.status == 'pending_mayor_approval':
            notify_city_admins(request_obj, 'New request awaiting your approval')
        elif request_obj.status == 'pending_admin_approval' and getattr(request.user, 'role', None) != 'admin':
            notify_cenro_admins(request_obj, 'New request awaiting your approval')
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'])
    def letter(self, request, request_id=None):
        req = self.get_object()
        letter_file = LetterFile.objects.filter(request=req).first()
        if not letter_file:
            return Response({'error': 'This request has no letter file'}, status=status.HTTP_404_NOT_FOUND)
        return Response({
            'file_name': req.letter_file_name,
            'content_type': req.letter_content_type,
            'data': letter_file.data,
        })

    @action(detail=True, methods=['post'])
    def mayor_approve(self, request, request_id=None):
        req = self.get_object()
        if req.status != 'pending_mayor_approval':
            return Response({'error': 'Request is not pending City Admin approval'}, status=status.HTTP_400_BAD_REQUEST)
        req.status = 'pending_admin_approval'
        req.save()
        StatusHistory.objects.create(
            request=req,
            label='Approved by City Admin',
            date=timezone.now(),
            actor=request.user.name if hasattr(request, 'user') and hasattr(request.user, 'name') else 'City Admin',
            role='City Admin',
            state='current'
        )
        # It now waits on CENRO.
        notify_cenro_admins(req, 'New request awaiting your approval')
        return Response({'status': req.status})

    @action(detail=True, methods=['post'])
    def admin_approve(self, request, request_id=None):
        req = self.get_object()
        if req.status != 'pending_admin_approval':
            return Response({'error': 'Request is not pending admin approval'}, status=status.HTTP_400_BAD_REQUEST)
        area = req.collection_area
        if area is not None and (area.archived or area.status == 'declined'):
            return Response(
                {'error': f'Its collection area, {area.name} ({area.area_id}), was archived. Change the request\'s area before approving it.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        actor = request.user.name if hasattr(request, 'user') and hasattr(request.user, 'name') else 'Admin'
        with transaction.atomic():
            req.status = 'approved'
            req.save()
            StatusHistory.objects.create(
                request=req,
                label='Approved by Admin',
                date=timezone.now(),
                actor=actor,
                role='Admin',
                state='current'
            )
            # An unofficial area drawn with the request becomes official with it.
            approved_area = area is not None and area.status == 'pending'
            if approved_area:
                area.status = 'approved'
                area.reviewed_by = actor
                area.date_reviewed = timezone.now()
                area.save()
        if approved_area:
            notify_area_update(
                area, 'area_approved', 'Your collection area has been approved',
                f'CENRO approved {area.name} ({area.area_id}) with request {req.request_id}. It is now an official '
                'collection area and can be chosen for other TROID-supported requests.',
                barangay_accounts(area.barangay),
            )
        notify_request_update(
            req,
            'approved',
            'Your cleanup request has been approved',
            f'Your request {req.request_id} has been approved by CENRO.',
        )
        return Response({'status': req.status})

    @action(detail=True, methods=['post'])
    def reschedule(self, request, request_id=None):
        req = self.get_object()
        if req.status not in ('pending_admin_approval', 'approved'):
            return Response({'error': 'Request is not in a state that can be rescheduled'}, status=status.HTTP_400_BAD_REQUEST)
        new_date = (request.data.get('preferred_date') or '').strip()
        new_time = (request.data.get('preferred_time') or '').strip()
        reason = (request.data.get('reason') or '').strip()
        if not new_date:
            return Response({'error': 'A new preferred date is required'}, status=status.HTTP_400_BAD_REQUEST)
        req.preferred_date = new_date
        req.preferred_time = new_time
        req.save()
        StatusHistory.objects.create(
            request=req,
            label='Rescheduled by CENRO',
            date=timezone.now(),
            actor=request.user.name if hasattr(request, 'user') and hasattr(request.user, 'name') else 'Admin',
            role='Admin',
            state='current',
            details=reason,
        )
        notify_request_update(
            req,
            'rescheduled',
            'Your cleanup request has been rescheduled',
            f'CENRO rescheduled request {req.request_id} to {new_date}{f" at {new_time}" if new_time else ""}.'
            + (f' Reason: {reason}' if reason else ''),
        )
        return Response({'status': req.status, 'preferred_date': req.preferred_date, 'preferred_time': req.preferred_time})

    @action(detail=True, methods=['post'])
    def park(self, request, request_id=None):
        req = self.get_object()
        if req.merged_into_id:
            return Response({'error': f'This request was merged into {req.merged_into.request_id}. Park that one instead.'}, status=status.HTTP_400_BAD_REQUEST)
        reason = (request.data.get('reason') or '').strip()
        req.parked_from_status = req.status
        req.status = 'parked'
        req.decline_reason = reason
        req.save()
        StatusHistory.objects.create(
            request=req,
            label='Parked',
            date=timezone.now(),
            actor=request.user.name if hasattr(request, 'user') and hasattr(request.user, 'name') else 'User',
            role=request.user.role if hasattr(request, 'user') and hasattr(request.user, 'role') else 'Unknown',
            state='current',
            details=reason,
        )
        return Response({'status': req.status, 'decline_reason': req.decline_reason})

    @action(detail=True, methods=['post'])
    def unpark(self, request, request_id=None):
        req = self.get_object()
        if req.status != 'parked':
            return Response({'error': 'Request is not parked'}, status=status.HTTP_400_BAD_REQUEST)
        req.status = req.parked_from_status or 'pending_mayor_approval'
        req.parked_from_status = ''
        req.decline_reason = ''
        req.save()
        StatusHistory.objects.create(
            request=req,
            label='Unparked',
            date=timezone.now(),
            actor=request.user.name if hasattr(request, 'user') and hasattr(request.user, 'name') else 'User',
            role=request.user.role if hasattr(request, 'user') and hasattr(request.user, 'role') else 'Unknown',
            state='current',
            details='Returned to review',
        )
        # A City Admin who unparks it themselves doesn't need telling.
        if req.status == 'pending_mayor_approval' and getattr(request.user, 'role', None) != 'mayorsoffice':
            notify_city_admins(req, 'A request is back for your approval')
        elif req.status == 'pending_admin_approval' and getattr(request.user, 'role', None) != 'admin':
            notify_cenro_admins(req, 'A request is back for your approval')
        return Response({'status': req.status})

    @action(detail=True, methods=['post'])
    def submit_trash_report(self, request, request_id=None):
        """Finishes a cleanup session. The collected-garbage figures are mandatory, so a
        session can't be marked finished without them. 'processing' only remains for
        sessions that were finished before the figures were required."""
        req = self.get_object()
        if req.status not in ('approved', 'ongoing', 'processing'):
            return Response({'error': 'Request is not awaiting a trash report'}, status=status.HTTP_400_BAD_REQUEST)
        serializer = TrashReportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        report = serializer.validated_data

        session_just_finished = req.status in ('approved', 'ongoing')
        if session_just_finished:
            req.session_completed_at = timezone.now()
        req.bags = report['bags']
        req.weight_kg = report['weight_kg']
        req.non_usable_kg = report['non_usable_kg']
        req.recyclable_kg = report['recyclable_kg']
        # The class counts, which the robot's counts are compared with, are the items' sums.
        req.trash_categories = class_totals(report['trash_items'])
        for field in TRASH_REPORT_FIELDS:
            setattr(req, field, report[field])

        req.status = 'completed'
        req.save()
        actor = request.user.name if hasattr(request, 'user') and hasattr(request.user, 'name') else 'Admin'
        if session_just_finished:
            StatusHistory.objects.create(
                request=req,
                label='Session Completed by CENRO',
                date=timezone.now(),
                actor=actor,
                role='Admin',
                state='current',
            )
        StatusHistory.objects.create(
            request=req,
            label='Trash Report Filed by CENRO',
            date=timezone.now(),
            actor=actor,
            role='Admin',
            state='current',
            details=report['notes'],
        )
        if req.status == 'completed':
            notify_request_update(
                req,
                'report_filed',
                'Your cleanup request has been completed',
                f'CENRO has filed the trash collection report for request {req.request_id}.',
            )
        return Response({'status': req.status})

    @action(detail=True, methods=['get'])
    def troid_count(self, request, request_id=None):
        """What the robot counted on this cleanup, to pre-fill the trash report."""
        req = self.get_object()
        detections = list(req.detection_events.all())
        supported = DeploymentSchedule.objects.filter(
            request_id=req.request_id, cleanup_type='troid_supported',
        ).exists()
        counts = troid_counts(detections)
        return Response({
            'troid_assisted': supported or bool(detections),
            'categories': counts,
            'total': sum(counts.values()),
        })

    def destroy(self, request, *args, **kwargs):
        req = self.get_object()
        DeploymentSchedule.objects.filter(request_id=req.request_id).delete()
        req.archived = True
        req.save()
        # Its cleanup won't happen now, so the requests merged into it stand on their own again.
        actor, role = actor_of(request, 'Admin')
        for merged in list(req.merged_requests.filter(archived=False)):
            self._unmerge(merged, actor, role, f'{req.request_id} was archived, so this request is back in review.')
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'], url_path='redirect-area')
    def redirect_area(self, request, request_id=None):
        """CENRO sends the cleanup to a different collection area, e.g. where the trash
        has drifted to. The requester is told where, and why."""
        req = self.get_object()
        if req.merged_into_id:
            return Response({'error': f'This request was merged into {req.merged_into.request_id}. Change the area there.'}, status=status.HTTP_400_BAD_REQUEST)
        if req.cleanup_type != 'troid_supported':
            return Response({'error': 'Only TROID-supported cleanups are sent to a collection area.'}, status=status.HTTP_400_BAD_REQUEST)
        if req.status not in self.OPEN_STATUSES:
            return Response({'error': "The collection area can only be changed before the cleanup starts."}, status=status.HTTP_400_BAD_REQUEST)
        area = CollectionArea.objects.filter(
            pk=request.data.get('collection_area'), status='approved', archived=False,
        ).first() if str(request.data.get('collection_area') or '').isdigit() else None
        if area is None:
            return Response({'error': 'Choose an approved collection area.'}, status=status.HTTP_400_BAD_REQUEST)
        if area.pk == req.collection_area_id:
            return Response({'error': 'The request is already sent to that collection area.'}, status=status.HTTP_400_BAD_REQUEST)
        reason = (request.data.get('reason') or '').strip()
        if not reason:
            return Response({'error': 'Give a reason for changing the collection area.'}, status=status.HTTP_400_BAD_REQUEST)

        old = req.collection_area
        old_label = f'{old.area_id} ({old.name})' if old else 'no collection area'
        new_label = f'{area.area_id} ({area.name})'
        actor, role = actor_of(request, 'Admin')
        now = timezone.now()
        details = f'From {old_label} to {new_label}. Reason: {reason}'
        # Merged requests are for the same area as the one they were merged into, so they move with it.
        with transaction.atomic():
            for moved in [req, *req.merged_requests.filter(archived=False)]:
                moved.collection_area = area
                moved.save(update_fields=['collection_area'])
                StatusHistory.objects.create(
                    request=moved,
                    label='Collection Area Changed by CENRO',
                    date=now,
                    actor=actor,
                    role=role,
                    state='current',
                    details=details if moved is req else f'Moved with {req.request_id}, which it is merged into. {details}',
                )
        notify_request_update(
            req,
            'area_redirected',
            'Your cleanup was moved to another collection area',
            f'CENRO moved request {req.request_id} from {old_label} to {new_label}. Reason: {reason}',
        )
        return Response(self.get_serializer(self.get_queryset().get(pk=req.pk)).data)

    @action(detail=True, methods=['post'])
    def resend(self, request, request_id=None):
        """The requester sends a request again when nobody has decided on it for
        RESEND_AFTER_DAYS, reminding the City Admins or CENRO, whoever it's waiting on."""
        req = self.get_object()
        require(request, is_own_request(request.user, req), 'can only resend own request')
        available = req.resend_available_at()
        if available is None:
            return Response({'error': 'Only a request still waiting for approval can be resent.'}, status=status.HTTP_400_BAD_REQUEST)
        now = timezone.now()
        if now < available:
            when = timezone.localtime(available, APP_TIMEZONE).strftime('%b %d, %Y %I:%M %p')
            return Response(
                {'error': f'A request can be resent after {Request.RESEND_AFTER_DAYS} days without a decision. You can resend this one on {when}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # The date first asked for has likely passed or come too close while it waited, so the
        # requester chooses the preferred date and time again, at least a week ahead like a new request.
        try:
            new_date = parse_date(str(request.data.get('preferred_date') or '').strip())
        except ValueError:  # well formed but not a real day, e.g. 2026-02-30
            new_date = None
        new_time = str(request.data.get('preferred_time') or '').strip()
        earliest = timezone.localtime(now, APP_TIMEZONE).date() + timedelta(days=Request.MIN_NOTICE_DAYS)
        if new_date is None:
            return Response({'preferred_date': ['Choose a new preferred date for the cleanup.']}, status=status.HTTP_400_BAD_REQUEST)
        if new_date < earliest:
            return Response(
                {'preferred_date': [f'Choose a date at least {Request.MIN_NOTICE_DAYS} days from today ({earliest:%b %d, %Y} or later).']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', new_time):
            return Response({'preferred_time': ['Choose a new preferred time for the cleanup.']}, status=status.HTTP_400_BAD_REQUEST)
        old_when = ' '.join(filter(None, [req.preferred_date, req.preferred_time])) or 'none'
        waiting_on = 'City Admin' if req.status == 'pending_mayor_approval' else 'CENRO'
        req.resent_at = now
        req.preferred_date = new_date.isoformat()
        req.preferred_time = new_time
        req.save(update_fields=['resent_at', 'preferred_date', 'preferred_time'])
        actor, role = actor_of(request, 'Requester')
        StatusHistory.objects.create(
            request=req,
            label='Resent by Requester',
            date=now,
            actor=actor,
            role=role,
            state='current',
            details=(
                f'No decision after {Request.RESEND_AFTER_DAYS} days, so it was sent to the {waiting_on} again. '
                f'New preferred date: {req.preferred_date} {req.preferred_time} (was {old_when}).'
            ),
        )
        if req.status == 'pending_mayor_approval':
            notify_city_admins(req, 'A request was resent for your approval')
        else:
            notify_cenro_admins(req, 'A request was resent for your approval')
        return Response(self.get_serializer(req).data)

    @action(detail=True, methods=['post'])
    def merge(self, request, request_id=None):
        """Merges other requests for the same barangay and collection area into this one, so a
        single cleanup covers them all: a barangay's own request and an NGO's for the same stretch,
        say. The merged requests keep their requesters, who are told about every update to this
        one and get its progress, schedule and trash report on their own request. TROID and
        non-TROID cleanups can be merged with each other; a non-TROID one needs its collection area
        named (it's optional for them), since that is what tells the requests are for the same place."""
        primary = self.get_object()
        ids = request.data.get('request_ids')
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
            return Response({'error': 'Choose the requests to merge into this one.'}, status=status.HTTP_400_BAD_REQUEST)
        ids = list(dict.fromkeys(ids))
        if primary.request_id in ids:
            return Response({'error': "A request can't be merged into itself."}, status=status.HTTP_400_BAD_REQUEST)
        if primary.archived or primary.merged_into_id or primary.status not in self.OPEN_STATUSES:
            return Response({'error': 'Requests can only be merged into one whose cleanup has not started.'}, status=status.HTTP_400_BAD_REQUEST)
        if primary.collection_area_id is None:
            return Response({'error': 'Only requests for the same barangay and collection area can be merged. Choose a collection area for this one first.'}, status=status.HTTP_400_BAD_REQUEST)

        others = list(Request.objects.filter(request_id__in=ids, archived=False).prefetch_related('merged_requests'))
        missing = sorted(set(ids) - {other.request_id for other in others})
        if missing:
            return Response({'error': f'Not found or archived: {", ".join(missing)}.'}, status=status.HTTP_400_BAD_REQUEST)
        for other in others:
            problem = None
            if other.merged_into_id:
                problem = 'is already merged into another request'
            elif other.status not in self.OPEN_STATUSES:
                problem = 'has already started or finished its cleanup'
            elif other.collection_area_id != primary.collection_area_id:
                problem = f'is not for the same collection area as {primary.request_id}'
            elif (other.barangay or '').strip().lower() != (primary.barangay or '').strip().lower():
                problem = f'is not for the same barangay as {primary.request_id}'
            elif any(not child.archived for child in other.merged_requests.all()):
                problem = 'has requests merged into it. Unmerge them first'
            if problem:
                return Response({'error': f'{other.request_id} {problem}.'}, status=status.HTTP_400_BAD_REQUEST)

        # One cleanup covers them all, so it gets one date, from the dates they asked for.
        choices = merged_date_choices([primary, *others])
        chosen = str(request.data.get('preferred_date') or '').strip()
        if len(choices) > 1:
            if chosen not in choices:
                return Response(
                    {'preferred_date': [f'Choose the cleanup date from the dates in between: {", ".join(choices)}.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        elif choices and chosen and chosen != choices[0]:
            return Response(
                {'preferred_date': [f'With these requests the cleanup date is {choices[0]}.']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        else:
            chosen = choices[0] if choices else ''

        reason = (request.data.get('reason') or '').strip()
        actor, role = actor_of(request, 'Admin')
        now = timezone.now()
        others.sort(key=lambda other: other.request_id)
        old_when = ' '.join(filter(None, [primary.preferred_date, primary.preferred_time])) or 'none'
        date_note = ''
        if chosen:
            # The time asked for on that date: the main request's own if it is one of them.
            asked = next(r for r in [primary, *others] if (r.preferred_date or '').strip() == chosen)
            new_time = asked.preferred_time or primary.preferred_time
            if (chosen, new_time) != (primary.preferred_date, primary.preferred_time):
                date_note = f' Cleanup date set to {chosen} {new_time} (was {old_when}), from {asked.request_id}.'
                booked = DeploymentSchedule.objects.filter(request_id=primary.request_id).exclude(day=chosen).first()
                if booked:
                    date_note += f' Its deployment schedule is still on {booked.day}; reschedule it if needed.'
                primary.preferred_date, primary.preferred_time = chosen, new_time
        with transaction.atomic():
            if date_note:
                primary.save(update_fields=['preferred_date', 'preferred_time'])
            for other in others:
                # The cleanup happens under the main request, so a separate one isn't run.
                removed, _ = DeploymentSchedule.objects.filter(request_id=other.request_id).delete()
                other.merged_from_status = other.status
                other.status = 'merged'
                other.merged_into = primary
                other.merged_at = now
                other.save(update_fields=['merged_from_status', 'status', 'merged_into', 'merged_at'])
                details = f'Its cleanup is now done under {primary.request_id}.'
                if removed:
                    details += ' Its own deployment schedule was removed.'
                if reason:
                    details += f' Reason: {reason}'
                StatusHistory.objects.create(
                    request=other, label=f'Merged into {primary.request_id} by CENRO',
                    date=now, actor=actor, role=role, state='current', details=details,
                )
            StatusHistory.objects.create(
                request=primary, label='Requests Merged by CENRO',
                date=now, actor=actor, role=role, state='current',
                details=f'Merged into this request: {", ".join(o.request_id for o in others)}.' + date_note
                + (f' Reason: {reason}' if reason else ''),
            )
        for other in others:
            _notify_requester(
                other,
                'merged',
                'Your cleanup request was merged',
                f'CENRO merged your request {other.request_id} into {primary.request_id}, so one cleanup covers both. '
                f'You will still be told about its progress and can see its results from your request.'
                + (f' The cleanup is planned for {primary.preferred_date}.' if primary.preferred_date else '')
                + (f' Reason: {reason}' if reason else ''),
            )
        primary = self.get_queryset().get(pk=primary.pk)
        return Response(self.get_serializer(primary).data)

    @action(detail=True, methods=['post'])
    def unmerge(self, request, request_id=None):
        """Takes a merged request back out, to the stage it was at when it was merged."""
        req = self.get_object()
        if not req.merged_into_id:
            return Response({'error': 'This request is not merged.'}, status=status.HTTP_400_BAD_REQUEST)
        actor, role = actor_of(request, 'Admin')
        reason = (request.data.get('reason') or '').strip()
        self._unmerge(req, actor, role, f'Reason: {reason}' if reason else 'Returned to its own review.')
        return Response(self.get_serializer(self.get_queryset().get(pk=req.pk)).data)

    def _unmerge(self, req, actor, role, details):
        primary = req.merged_into
        now = timezone.now()
        req.status = req.merged_from_status or 'pending_mayor_approval'
        req.merged_into = None
        req.merged_from_status = ''
        req.merged_at = None
        req.save(update_fields=['status', 'merged_into', 'merged_from_status', 'merged_at'])
        StatusHistory.objects.create(
            request=req, label=f'Unmerged from {primary.request_id}',
            date=now, actor=actor, role=role, state='current', details=details,
        )
        StatusHistory.objects.create(
            request=primary, label=f'{req.request_id} Unmerged',
            date=now, actor=actor, role=role, state='current', details=details,
        )
        _notify_requester(
            req,
            'unmerged',
            'Your cleanup request is on its own again',
            f'Request {req.request_id} is no longer merged into {primary.request_id} and is back to '
            f'"{req.get_status_display()}". {details}',
        )

    @action(detail=True, methods=['post'])
    def restore(self, request, request_id=None):
        req = Request.objects.get(request_id=request_id)
        req.archived = False
        req.save()
        return Response({'status': req.status, 'archived': req.archived})


class NotificationViewSet(RoleViewSetMixin, viewsets.ModelViewSet):
    queryset = Notification.objects.all()
    serializer_class = NotificationSerializer
    read_roles = ANY_ROLE
    action_roles = {'mark_read': ANY_ROLE, 'mark_all_read': ANY_ROLE}

    def get_queryset(self):
        queryset = Notification.objects.all()
        user_id = own_user_id(self.request, self.request.query_params.get('user_id'))
        if user_id:
            queryset = queryset.filter(recipient_id=user_id)
        return queryset

    @action(detail=True, methods=['post'])
    def mark_read(self, request, pk=None):
        notif = self.get_object()
        notif.is_read = True
        notif.save()
        # The user's other tabs and devices clear the dot too.
        notifications_changed([notif.recipient_id])
        return Response({'is_read': True})

    @action(detail=False, methods=['post'], url_path='mark-all-read')
    def mark_all_read(self, request):
        user_id = own_user_id(request, request.data.get('user_id'))
        if Notification.objects.filter(recipient_id=user_id, is_read=False).update(is_read=True):
            notifications_changed([user_id])
        return Response({'status': 'ok'})


class CollectionAreaViewSet(RoleViewSetMixin, viewsets.ModelViewSet):
    queryset = CollectionArea.objects.all()
    serializer_class = CollectionAreaSerializer
    lookup_field = 'area_id'
    action_roles = {
        # An area's hotspot history and condition report are CENRO's (over the Collection Areas map).
        'history': ADMIN,
        'create': ADMIN + REQUESTERS,
        'partial_update': ADMIN + REQUESTERS,
        'destroy': ADMIN + REQUESTERS,
    }

    def get_queryset(self):
        queryset = CollectionArea.objects.annotate(
            request_count=Count('requests', filter=Q(requests__archived=False), distinct=True),
        ).order_by('-date_submitted')
        if self.request.query_params.get('archived') == 'true':
            queryset = queryset.filter(archived=True)
        else:
            queryset = queryset.filter(archived=False)
        barangay = self.request.query_params.get('barangay')
        if barangay:
            queryset = queryset.filter(barangay=barangay)
        status_param = self.request.query_params.get('status')
        if status_param:
            queryset = queryset.filter(status=status_param)
        if self.request.query_params.get('troid_supported') == 'true':
            # Areas a TROID-supported cleanup was sent to (the Heatmap compares coverage with these).
            queryset = queryset.filter(
                Q(requests__cleanup_type='troid_supported') | Q(requests__detection_events__isnull=False)
            ).distinct()
        return queryset

    def create(self, request, *args, **kwargs):
        user = request.user
        role = getattr(user, 'role', None)
        data = request.data.copy()
        # A barangay or NGO account draws areas for its own barangay only.
        if role in REQUESTERS and getattr(user, 'location', ''):
            data['barangay'] = user.location
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        if role == 'admin':
            # CENRO approves its own areas as it adds them.
            serializer.save(status='approved', reviewed_by=user.name, date_reviewed=timezone.now(),
                            submitted_by=serializer.validated_data.get('submitted_by') or user.name)
        else:
            area = serializer.save(status='pending')
            notify_area_update(
                area, 'area_submitted', 'New collection area awaiting your approval',
                f'{area.name} ({area.area_id}) in {area.barangay or "a barangay"} was submitted by '
                f'{area.submitted_by or user.name} and needs your approval.',
                User.objects.filter(role='admin', status='active'),
            )
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'])
    def history(self, request, area_id=None):
        """The area's last ?months= calendar months (default 12, at most 24), oldest first, split
        the way hotspots are decided (priority.area_history): whether it was a hotspot at each
        month's end and what its cleanups in the 30 days before brought in. CENRO only: barangay
        and NGO accounts compare hotspots on their Bot Tracking page instead."""
        area = self.get_object()
        try:
            months = int(request.query_params.get('months') or 12)
        except ValueError:
            return Response({'error': 'months must be a number.'}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'window_days': WINDOW_DAYS, 'months': area_history(area, months=months)})

    def _check_own_barangay(self, area):
        # A barangay or NGO account may only change its own barangay's areas; CENRO may change any.
        user = self.request.user
        if getattr(user, 'role', None) in REQUESTERS:
            own = own_barangay(user)
            require(self.request, bool(own) and area.barangay == own, 'area belongs to another barangay')

    def perform_update(self, serializer):
        self._check_own_barangay(serializer.instance)
        user = self.request.user
        serializer.save(updated_by=getattr(user, 'name', '') or 'Admin', date_updated=timezone.now())

    def _actor_name(self, request):
        return request.data.get('reviewed_by') or (request.user.name if hasattr(request, 'user') and hasattr(request.user, 'name') else 'Admin')

    @action(detail=True, methods=['post'])
    def approve(self, request, area_id=None):
        area = self.get_object()
        if area.status != 'pending':
            return Response({'error': 'Area is not pending approval'}, status=status.HTTP_400_BAD_REQUEST)
        area.status = 'approved'
        area.reviewed_by = self._actor_name(request)
        area.date_reviewed = timezone.now()
        area.save()
        notify_area_update(
            area, 'area_approved', 'Your collection area has been approved',
            f'CENRO approved {area.name} ({area.area_id}). It can now be chosen for TROID-supported requests.',
            barangay_accounts(area.barangay),
        )
        return Response(CollectionAreaSerializer(area).data)

    @action(detail=True, methods=['post'])
    def decline(self, request, area_id=None):
        area = self.get_object()
        if area.status != 'pending':
            return Response({'error': 'Area is not pending approval'}, status=status.HTTP_400_BAD_REQUEST)
        reason = (request.data.get('reason') or '').strip()
        area.status = 'declined'
        area.decline_reason = reason
        area.reviewed_by = self._actor_name(request)
        area.date_reviewed = timezone.now()
        area.save()
        notify_area_update(
            area, 'area_archived', 'Your collection area was archived',
            f'CENRO archived {area.name} ({area.area_id}).' + (f' Reason: {reason}' if reason else ''),
            barangay_accounts(area.barangay),
        )
        return Response(CollectionAreaSerializer(area).data)

    def destroy(self, request, *args, **kwargs):
        area = self.get_object()
        self._check_own_barangay(area)
        area.archived = True
        area.save()
        # A deleted area can't be opened, so its notifications would never clear.
        unread = Notification.objects.filter(collection_area=area, is_read=False)
        recipients = list(unread.values_list('recipient_id', flat=True).distinct())
        if unread.update(is_read=True):
            notifications_changed(recipients)
        return Response(status=status.HTTP_204_NO_CONTENT)


class DeploymentScheduleViewSet(RoleViewSetMixin, viewsets.ModelViewSet):
    queryset = DeploymentSchedule.objects.all()
    serializer_class = DeploymentScheduleSerializer


@api_view(['GET'])
@permission_classes([HasRole(*ADMIN, *MAYOR, *REQUESTERS)])
def priority_areas(request):
    """Each collection area with recent cleanups, and whether it is a priority: its average
    bags per cleanup over the last 30 days is higher than over the 30 days before (see
    priority.py). ?as_of=YYYY-MM-DD answers as of the end of that day in Manila;
    ?barangay= limits it to one barangay. Barangay and NGO accounts only get their own."""
    as_of = None
    if request.query_params.get('as_of'):
        day = parse_date(request.query_params['as_of'])
        if day is None:
            return Response({'error': 'as_of must be a date (YYYY-MM-DD).'}, status=status.HTTP_400_BAD_REQUEST)
        as_of = min(end_of_day(day), timezone.now())
    barangay = request.query_params.get('barangay') or None
    if getattr(request.user, 'role', None) in REQUESTERS:
        barangay = own_barangay(request.user)
        if not barangay:
            return Response([])
    return Response(evaluate_priority_areas(as_of=as_of, barangay=barangay))


@api_view(['GET'])
@permission_classes([HasRole(*ADMIN, *MAYOR, *REQUESTERS)])
def hotspots(request):
    """The collection areas that were hotspots (priority areas: more bags per cleanup than the
    month before) in each of the last ?months= calendar months (default 12, at most 24), oldest
    first. ?barangay= limits it to one barangay; barangay and NGO accounts only get their own."""
    try:
        months = int(request.query_params.get('months') or 12)
    except ValueError:
        return Response({'error': 'months must be a number.'}, status=status.HTTP_400_BAD_REQUEST)
    barangay = request.query_params.get('barangay') or None
    if getattr(request.user, 'role', None) in REQUESTERS:
        barangay = own_barangay(request.user)
        if not barangay:
            return Response({'window_days': WINDOW_DAYS, 'months': []})
    return Response({'window_days': WINDOW_DAYS, 'months': hotspot_history(months=months, barangay=barangay)})


class LandfillRecordViewSet(RoleViewSetMixin, viewsets.ReadOnlyModelViewSet):
    read_roles = ADMIN
    queryset = LandfillRecord.objects.all()
    serializer_class = LandfillRecordSerializer


class RecyclingRecordViewSet(RoleViewSetMixin, viewsets.ReadOnlyModelViewSet):
    read_roles = ADMIN
    queryset = RecyclingRecord.objects.all()
    serializer_class = RecyclingRecordSerializer


class SegregationRecordViewSet(RoleViewSetMixin, viewsets.ModelViewSet):
    read_roles = ADMIN
    action_roles = {'create': ADMIN + REQUESTERS}
    queryset = SegregationRecord.objects.all()
    serializer_class = SegregationRecordSerializer


class AuditLogViewSet(RoleViewSetMixin, viewsets.ModelViewSet):
    read_roles = ADMIN
    action_roles = {'create': STAFF}
    # Audit entries are never edited or deleted.
    http_method_names = ['get', 'post', 'head', 'options']
    queryset = AuditLog.objects.all().order_by('-id')
    serializer_class = AuditLogSerializer

    def perform_create(self, serializer):
        ip = self.request.META.get('REMOTE_ADDR') or '-'
        time_str = timezone.localtime().strftime('%b %d, %Y %I:%M %p')
        caller = self.request.user
        if getattr(caller, 'is_authenticated', False):
            # Don't trust the browser's claim of who did it, from where, or when.
            serializer.save(
                time=time_str, ip=ip, user=caller.name, role=ROLE_LABELS.get(caller.role, caller.role),
            )
            return
        serializer.save(
            time=serializer.validated_data.get('time') or time_str,
            ip=serializer.validated_data.get('ip') or ip,
        )


class HeatmapDataViewSet(RoleViewSetMixin, viewsets.ModelViewSet):
    read_roles = ADMIN
    queryset = HeatmapData.objects.all()
    serializer_class = HeatmapDataSerializer


router = DefaultRouter()
router.register(r'boats', BoatViewSet)
router.register(r'users', UserViewSet)
router.register(r'operators', OperatorViewSet)
router.register(r'requests', RequestViewSet)
router.register(r'deployment-schedules', DeploymentScheduleViewSet)
router.register(r'landfill-records', LandfillRecordViewSet)
router.register(r'recycling-records', RecyclingRecordViewSet)
router.register(r'segregation-records', SegregationRecordViewSet)
router.register(r'audit-logs', AuditLogViewSet)
router.register(r'heatmap-data', HeatmapDataViewSet)
router.register(r'collection-areas', CollectionAreaViewSet)
router.register(r'notifications', NotificationViewSet)
