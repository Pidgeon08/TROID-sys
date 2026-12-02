from datetime import timedelta

from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone
from django.contrib.auth.hashers import make_password

class Boat(models.Model):
    name = models.CharField(max_length=100)
    is_active = models.BooleanField(default=False)
    is_online = models.BooleanField(default=False)
    archived = models.BooleanField(default=False)
    last_latitude = models.FloatField(null=True, blank=True)
    last_longitude = models.FloatField(null=True, blank=True)
    battery_level = models.FloatField(null=True, blank=True)
    last_seen = models.DateTimeField(auto_now=True)
    # Secret the robot signs its MQTT messages with (troid_api/bot_auth.py). Never
    # sent over MQTT or returned by the API, except once when an admin creates it.
    device_key = models.CharField(max_length=64, blank=True, null=True, default=None)
    # The operator whose Companion app is connected to this robot (its Pi reachable
    # from their phone), refreshed every 10 s by the app (companion_bot_presence).
    # Written with queryset .update(), never save(), so last_seen (auto_now, which
    # is_connected reads) only ever moves on the robot's own heartbeats.
    in_use_by = models.ForeignKey('Operator', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    in_use_since = models.DateTimeField(null=True, blank=True)
    in_use_seen_at = models.DateTimeField(null=True, blank=True)

    # The robot sends a heartbeat every 5 s; this long without one means it's off.
    OFFLINE_AFTER = timedelta(seconds=15)
    # The app reports presence every 10 s; this long without one means it left.
    IN_USE_EXPIRES_AFTER = timedelta(seconds=30)

    @property
    def is_connected(self):
        """Online only while heartbeats keep arriving. Worked out on every read so a
        robot that was switched off shows Offline even if the offline checker
        (mqtt_client.start_offline_checker) isn't running to clear is_online."""
        return bool(self.is_online and self.last_seen
                    and timezone.now() - self.last_seen < self.OFFLINE_AFTER)

    @property
    def current_operator(self):
        """The operator using this robot right now, or None. Worked out on every read
        (like is_connected) so a phone that leaves stops counting without a cleanup job."""
        if not (self.in_use_by_id and self.in_use_seen_at):
            return None
        if timezone.now() - self.in_use_seen_at >= self.IN_USE_EXPIRES_AFTER:
            return None
        return self.in_use_by

    @property
    def label(self):
        """How the website shows the bot, e.g. "TRD-004"."""
        return f'TRD-{self.id:03d}'

    def __str__(self):
        return self.name

class DetectionEvent(models.Model):
    boat = models.ForeignKey(Boat, on_delete=models.CASCADE, related_name='detections')
    request = models.ForeignKey('Request', on_delete=models.SET_NULL, null=True, blank=True, related_name='detection_events')
    timestamp = models.DateTimeField(auto_now_add=True)
    latitude = models.FloatField()
    longitude = models.FloatField()
    trash_count = models.IntegerField(default=1)
    categories = models.JSONField(default=dict, blank=True)
    confidence = models.FloatField(default=0.0)
    is_verified = models.BooleanField(default=False)

    def __str__(self):
        return f"Detection by {self.boat.name} at {self.timestamp}"

class User(models.Model):
    ROLE_CHOICES = [
        ('admin', 'Admin'),
        ('mayorsoffice', 'City Admin'),
        ('barangay', 'Barangay'),
        ('ngo', 'NGO'),
        ('operator', 'Operator'),
    ]
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('active', 'Active'),
        ('offline', 'Offline'),
        ('archived', 'Archived'),
    ]
    user_id = models.CharField(max_length=10, unique=True, blank=True, null=True)
    name = models.CharField(max_length=100)
    # Several accounts may share an email, but only one of them may be anything other than
    # archived (see Meta), so an archived account doesn't block making a new one.
    email = models.EmailField()
    password = models.CharField(max_length=128, default='')
    role = models.CharField(max_length=20, choices=ROLE_CHOICES)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    location = models.CharField(max_length=100, blank=True)
    date_created = models.DateTimeField(auto_now_add=True)
    must_change_password = models.BooleanField(default=False)
    session_token = models.CharField(max_length=64, blank=True, null=True, default=None)
    # The TROID Companion mobile app's session, separate from the website's so
    # signing in on the phone doesn't end the operator's website session.
    companion_session_token = models.CharField(max_length=64, blank=True, null=True, default=None)

    # Accounts in these states may not sign in.
    INACTIVE_STATUSES = ('archived', 'pending')

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Lower('email'), condition=~Q(status='archived'), name='one_unarchived_account_per_email',
            ),
        ]

    @classmethod
    def with_email(cls, email):
        """Accounts using this email, ignoring case; at most one of them is not archived."""
        return cls.objects.filter(email__iexact=(email or '').strip())

    @classmethod
    def unarchived_with_email(cls, email):
        return cls.with_email(email).exclude(status='archived')

    @classmethod
    def for_email(cls, email):
        """The account an email signs in to and receives mail for: the one that isn't archived,
        or else the most recently created archived one (so it can be told it's archived)."""
        if not (email or '').strip():
            return None
        return cls.unarchived_with_email(email).first() or cls.with_email(email).order_by('-date_created', '-id').first()

    TYPE_CODE_MAP = {
        'admin': '03',
        'mayorsoffice': '04',
        'barangay': '05',
        'ngo': '06',
        'operator': '07',
    }

    def save(self, *args, **kwargs):
        if not self.user_id:
            type_code = self.TYPE_CODE_MAP.get(self.role, '00')
            from datetime import datetime
            year_code = str(datetime.now().year)[-2:]
            same_type_count = self.__class__.objects.filter(role=self.role).exclude(pk=self.pk).count()
            nth = str(same_type_count).zfill(3)
            self.user_id = f'{type_code}{year_code}{nth}'
        if self.password and not self.password.startswith('pbkdf2_'):
            self.password = make_password(self.password)
        # Archiving an account or changing it away from operator ends its mobile-app session.
        if self.companion_session_token and (self.role != 'operator' or self.status in self.INACTIVE_STATUSES):
            self.companion_session_token = None
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = {*kwargs['update_fields'], 'companion_session_token'}
        super().save(*args, **kwargs)

    # A User loaded by SessionTokenAuthentication is always a signed-in user;
    # DRF permissions check these the same way as on Django's own user model.
    @property
    def is_authenticated(self):
        return True

    @property
    def is_anonymous(self):
        return False

    def __str__(self):
        return self.name

class Operator(models.Model):
    STATUS_CHOICES = [
        ('available', 'Available'),
        ('unavailable', 'Unavailable'),
    ]
    AVAILABILITY_CHOICES = [
        ('assigned', 'Assigned'),
        ('available', 'Available'),
        ('unavailable', 'Unavailable'),
    ]
    operator_id = models.CharField(max_length=10, unique=True)
    name = models.CharField(max_length=100)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='available')
    assigned_bot = models.ForeignKey(Boat, on_delete=models.SET_NULL, null=True, blank=True, related_name='operators')
    availability = models.CharField(max_length=20, choices=AVAILABILITY_CHOICES, default='available')
    archived = models.BooleanField(default=False)
    # The operator's mobile-app login. Nullable so existing roster-only operators (created
    # before accounts existed) keep working without one.
    user = models.OneToOneField(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='operator_profile')

    def save(self, *args, **kwargs):
        if not self.operator_id:
            last_id = Operator.objects.exclude(pk=self.pk).order_by('-id').first()
            next_num = (last_id.id + 1) if last_id else 1
            self.operator_id = f'OP-{str(next_num).zfill(4)}'
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name

class Request(models.Model):
    STATUS_CHOICES = [
        ('pending_mayor_approval', 'Pending City Admin Approval'),
        ('pending_admin_approval', 'Pending Admin Approval'),
        ('approved', 'Approved'),
        ('ongoing', 'Ongoing'),
        ('declined', 'Declined'),
        ('parked', 'Parked'),
        ('processing', 'Processing'),
        ('completed', 'Completed'),
        ('merged', 'Merged'),
    ]
    # Statuses of an earlier flow (sorting the trash, then CENRO checking the robot's counts) that
    # nothing sets any more: a cleanup is Completed once its trash report is filed. Old records and
    # backups with them are read as Completed (migration 0054, backup.restore_records).
    RETIRED_STATUSES = ('segregated', 'pending_verification', 'verified')
    CLEANUP_TYPE_CHOICES = [
        ('troid_supported', 'TROID Supported'),
        ('unsupported', 'Unsupported'),
    ]
    request_id = models.CharField(max_length=20, unique=True, blank=True)
    request_type = models.CharField(max_length=50, default='Cleanup')
    # Chosen by the requester: a TROID-supported cleanup is sent to a collection area; an
    # unsupported (manual) one gives its location, and may name the collection area it is in so
    # its trash report counts toward that area's priority and hotspots. Deployments follow it.
    cleanup_type = models.CharField(max_length=20, choices=CLEANUP_TYPE_CHOICES, default='troid_supported')
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='pending_mayor_approval')
    date_submitted = models.DateTimeField(auto_now_add=True)
    requested_by_name = models.CharField(max_length=100, blank=True)
    requested_by_role = models.CharField(max_length=50, default='barangay')
    requested_by_barangay = models.CharField(max_length=100, blank=True)
    contact = models.CharField(max_length=20, blank=True, default="")
    email = models.EmailField(blank=True, null=True, default="")
    location_name = models.CharField(max_length=100, blank=True)
    barangay = models.CharField(max_length=100, blank=True)
    municipality = models.CharField(max_length=100, blank=True)
    province = models.CharField(max_length=100, blank=True)
    preferred_date = models.CharField(max_length=20, blank=True, default="")
    preferred_time = models.CharField(max_length=10, blank=True, default="")
    archived = models.BooleanField(default=False)
    notes = models.TextField(blank=True)
    decline_reason = models.TextField(blank=True, default="")
    parked_from_status = models.CharField(max_length=30, blank=True, default="")
    letter_file_name = models.CharField(max_length=100, blank=True)
    letter_size = models.CharField(max_length=20, blank=True)
    letter_content_type = models.CharField(max_length=100, blank=True, default="")
    bot_id = models.ForeignKey(Boat, on_delete=models.SET_NULL, null=True, blank=True, related_name='requests', db_column='bot_id')
    operator = models.ForeignKey(Operator, on_delete=models.SET_NULL, null=True, blank=True, related_name='requests')
    collection_area = models.ForeignKey('CollectionArea', on_delete=models.SET_NULL, null=True, blank=True, related_name='requests')
    bags = models.IntegerField(null=True, blank=True)
    weight_kg = models.FloatField(null=True, blank=True)
    non_usable_kg = models.FloatField(null=True, blank=True)
    recyclable_kg = models.FloatField(null=True, blank=True)
    # When the operator pressed Start Cleanup Drive in the Companion app.
    drive_started_at = models.DateTimeField(null=True, blank=True)
    session_completed_at = models.DateTimeField(null=True, blank=True)
    # The trash report: pieces per TROID class (drives.TROID_CLASSES), the sum of the items counted
    # after the International Coastal Cleanup data card (trash_items, drives.TRASH_ITEMS), and
    # about the cleanup site and the people who worked it.
    trash_categories = models.JSONField(default=dict, blank=True)
    trash_items = models.JSONField(default=dict, blank=True)
    # TROID cleans waterways (rivers, creeks, canals, ponds), not the coast, so there is no
    # shoreline site (migration 0055 cleared the old ones).
    SITE_TYPE_CHOICES = [
        ('river', 'River, stream or tributary'),
        ('lake', 'Lake or pond'),
    ]
    site_type = models.CharField(max_length=20, choices=SITE_TYPE_CHOICES, blank=True, default='')
    people_count = models.PositiveIntegerField(null=True, blank=True)
    hours_spent = models.FloatField(null=True, blank=True)
    distance_km = models.FloatField(null=True, blank=True)
    # [{"animal": "Sea turtle", "condition": "alive" | "dead", "entangled_in": "Fishing line"}]
    entangled_animals = models.JSONField(default=list, blank=True)
    peculiar_item = models.CharField(max_length=200, blank=True, default='')
    verified_categories = models.JSONField(default=dict, blank=True)
    verification_notes = models.TextField(blank=True, default="")
    verified_at = models.DateTimeField(null=True, blank=True)
    # The requester sent it again after 20 days without a decision (see RESEND_AFTER_DAYS).
    resent_at = models.DateTimeField(null=True, blank=True)
    # CENRO merged this request into another; that one's cleanup covers both, and this
    # request shows its progress. merged_from_status is restored when it is unmerged.
    merged_into = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='merged_requests')
    merged_from_status = models.CharField(max_length=30, blank=True, default="")
    merged_at = models.DateTimeField(null=True, blank=True)

    # Waiting on the City Admin or CENRO. After RESEND_AFTER_DAYS without a decision the
    # requester may send it again, which reminds whoever it's waiting on.
    AWAITING_DECISION = ('pending_mayor_approval', 'pending_admin_approval')
    RESEND_AFTER_DAYS = 20
    # A cleanup's preferred date must be at least this many days ahead (the request form's rule,
    # and the server's when a request is resent with a new date).
    MIN_NOTICE_DAYS = 7

    def resend_available_at(self):
        """When the requester may resend it, or None if it isn't waiting on a decision."""
        if self.archived or self.status not in self.AWAITING_DECISION or not self.date_submitted:
            return None
        return (self.resent_at or self.date_submitted) + timedelta(days=self.RESEND_AFTER_DAYS)

    def save(self, *args, **kwargs):
        if not self.request_id:
            last_req = Request.objects.exclude(pk=self.pk).order_by('-id').first()
            next_num = (last_req.id + 1) if last_req else 1
            self.request_id = f'REQ-{str(next_num).zfill(4)}'
        super().save(*args, **kwargs)

    def __str__(self):
        return self.request_id

class LetterFile(models.Model):
    """The uploaded letter, in its own table so listing requests doesn't load it."""
    request = models.OneToOneField(Request, on_delete=models.CASCADE, related_name='letter_file')
    data = models.TextField()  # base64

    def __str__(self):
        return f"Letter for {self.request.request_id}"

class StatusHistory(models.Model):
    request = models.ForeignKey(Request, on_delete=models.CASCADE, related_name='status_history')
    label = models.CharField(max_length=50)
    date = models.DateTimeField()
    actor = models.CharField(max_length=100)
    role = models.CharField(max_length=50)
    state = models.CharField(max_length=20, default='done')
    details = models.TextField(blank=True, default="")

    def __str__(self):
        return f"{self.request.request_id} - {self.label}"

class Notification(models.Model):
    TYPE_CHOICES = [
        ('approved', 'Approved'),
        ('rescheduled', 'Rescheduled'),
        ('report_filed', 'Report Filed'),
        ('verified', 'Verified'),
        ('awaiting_approval', 'Awaiting Approval'),
        ('area_redirected', 'Collection Area Changed'),
        ('merged', 'Merged'),
        ('unmerged', 'Unmerged'),
        ('area_submitted', 'Collection Area Submitted'),
        ('area_approved', 'Collection Area Approved'),
        ('area_archived', 'Collection Area Archived'),
    ]
    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    request = models.ForeignKey(Request, on_delete=models.CASCADE, null=True, blank=True, related_name='notifications')
    # A notification about a collection area (submitted, approved or archived) rather than a request.
    collection_area = models.ForeignKey('CollectionArea', on_delete=models.CASCADE, null=True, blank=True, related_name='notifications')
    notif_type = models.CharField(max_length=20, choices=TYPE_CHOICES)
    title = models.CharField(max_length=150)
    message = models.TextField(blank=True, default="")
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.recipient.email} - {self.title}"

class Photo(models.Model):
    request = models.ForeignKey(Request, on_delete=models.CASCADE, related_name='photos')
    label = models.CharField(max_length=100)
    date = models.CharField(max_length=50)
    photo_id = models.IntegerField()
    image_data = models.TextField(blank=True)

    def __str__(self):
        return f"{self.request.request_id} - Photo {self.photo_id}"

class DeploymentSchedule(models.Model):
    STATUS_CHOICES = [
        ('scheduled', 'Scheduled'),
        ('available', 'Available'),
        ('maintenance', 'Maintenance'),
        ('none', 'None'),
    ]
    CLEANUP_TYPE_CHOICES = [
        ('troid_supported', 'TROID Supported'),
        ('unsupported', 'Unsupported'),
    ]
    # Only TROID-supported cleanups (and bot maintenance) have a bot; an unsupported
    # (manual) cleanup is scheduled with just a date and time.
    bot = models.ForeignKey(Boat, on_delete=models.CASCADE, related_name='deployments', null=True, blank=True)
    day = models.CharField(max_length=20)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='none')
    label = models.CharField(max_length=20, default='Available')
    zone = models.CharField(max_length=100, blank=True)
    request_id = models.CharField(max_length=20, blank=True, null=True)
    cleanup_type = models.CharField(max_length=20, choices=CLEANUP_TYPE_CHOICES, default='troid_supported')

    class Meta:
        unique_together = ['bot', 'day']

    def __str__(self):
        return f"{self.bot.name if self.bot else 'Manual cleanup'} - {self.day}"

class LandfillRecord(models.Model):
    record_id = models.CharField(max_length=20, unique=True)
    barangay = models.CharField(max_length=100)
    date = models.CharField(max_length=20)
    bags = models.IntegerField()
    weight_kg = models.FloatField()
    bot = models.ForeignKey(Boat, on_delete=models.SET_NULL, null=True, related_name='landfill_records')
    operator = models.ForeignKey(Operator, on_delete=models.SET_NULL, null=True, related_name='landfill_records')
    vehicle = models.CharField(max_length=20)
    disposed_by = models.CharField(max_length=100)

    def __str__(self):
        return self.record_id

class RecyclingRecord(models.Model):
    record_id = models.CharField(max_length=20, unique=True)
    barangay = models.CharField(max_length=100)
    date = models.CharField(max_length=20)
    bags = models.IntegerField()
    weight_kg = models.FloatField()
    category = models.CharField(max_length=50)
    bot = models.ForeignKey(Boat, on_delete=models.SET_NULL, null=True, related_name='recycling_records')
    operator = models.ForeignKey(Operator, on_delete=models.SET_NULL, null=True, related_name='recycling_records')
    buyer = models.CharField(max_length=100)
    sold_at = models.CharField(max_length=20)

    def __str__(self):
        return self.record_id

class SegregationRecord(models.Model):
    zone = models.CharField(max_length=100)
    date = models.CharField(max_length=20)
    total_bags = models.IntegerField()
    total_weight_kg = models.FloatField()
    non_usable_weight_kg = models.FloatField()
    recyclable_weight_kg = models.FloatField()
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.zone} - {self.date}"

class AuditLog(models.Model):
    STATUS_CHOICES = [
        ('success', 'Success'),
        ('failed', 'Failed'),
        ('warning', 'Warning'),
    ]

    time = models.CharField(max_length=50)
    user = models.CharField(max_length=100)
    role = models.CharField(max_length=50)
    action = models.CharField(max_length=100)
    details = models.CharField(max_length=500)
    module = models.CharField(max_length=50)
    ip = models.CharField(max_length=20)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='success')

    def __str__(self):
        return f"{self.time} - {self.action}"

class CollectionArea(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('declined', 'Declined'),
    ]
    # Waterways only: TROID works rivers, creeks and canals, not the coast or shoreline
    # (migration 0055 made the old coast areas 'other').
    WATER_BODY_CHOICES = [
        ('river', 'River'),
        ('creek', 'Creek'),
        ('estuary', 'Estuary or river mouth'),
        ('canal', 'Drainage canal'),
        ('pond', 'Pond or lagoon'),
        ('other', 'Other'),
    ]
    area_id = models.CharField(max_length=20, unique=True, blank=True)
    name = models.CharField(max_length=100)
    barangay = models.CharField(max_length=100, blank=True)
    submitted_by = models.CharField(max_length=100, blank=True)
    points = models.JSONField(default=list)
    closed = models.BooleanField(default=True)
    color = models.CharField(max_length=7, default='#1b4de4', blank=True)
    # Details for the operator and the workers who go there.
    description = models.TextField(blank=True, default='')
    water_body_type = models.CharField(max_length=20, choices=WATER_BODY_CHOICES, blank=True, default='')
    water_body_name = models.CharField(max_length=100, blank=True, default='')
    hazards = models.TextField(blank=True, default='')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    decline_reason = models.TextField(blank=True, default="")
    reviewed_by = models.CharField(max_length=100, blank=True, default="")
    date_submitted = models.DateTimeField(auto_now_add=True)
    date_reviewed = models.DateTimeField(null=True, blank=True)
    updated_by = models.CharField(max_length=100, blank=True, default='')
    date_updated = models.DateTimeField(null=True, blank=True)
    archived = models.BooleanField(default=False)

    def save(self, *args, **kwargs):
        if not self.area_id:
            last = CollectionArea.objects.exclude(pk=self.pk).order_by('-id').first()
            next_num = (last.id + 1) if last else 1
            self.area_id = f'CA-{str(next_num).zfill(4)}'
        super().save(*args, **kwargs)

    def __str__(self):
        return self.area_id

class HeatmapData(models.Model):
    latitude = models.FloatField()
    longitude = models.FloatField()
    weight = models.FloatField()
    source_type = models.CharField(max_length=20, default='waste')
    timestamp = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.latitude}, {self.longitude}"


class SystemPause(models.Model):
    """While this (single) row exists, the system is paused for a backup or restore: every
    change from anyone else is refused, and the other pages show that the system is paused.
    The admin's page keeps it alive; it lapses if that page stops (see maintenance.py).
    It is never part of a backup, and a restore leaves it alone."""
    KIND_CHOICES = [
        ('backup', 'Backup'),
        ('restore', 'Restore'),
    ]
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    # Not a ForeignKey: a restore may replace the accounts while the pause lasts.
    user_id = models.IntegerField()
    user_name = models.CharField(max_length=100)
    user_email = models.CharField(max_length=254)
    started_at = models.DateTimeField()
    heartbeat_at = models.DateTimeField()

    def __str__(self):
        return f"{self.get_kind_display()} by {self.user_name}"


class LiveVersion(models.Model):
    """How many times each kind of data has changed (see live.py), so open pages notice."""
    topic = models.CharField(max_length=30, primary_key=True)
    version = models.PositiveBigIntegerField(default=0)

    def __str__(self):
        return f"{self.topic} v{self.version}"
