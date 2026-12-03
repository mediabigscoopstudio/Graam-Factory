from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.db import models
from django.db.models import Q
from django.utils import timezone

from . import seller_states as states
from .validators import validate_e164_phone, validate_gstin, validate_pan, validate_pincode


class UserManager(BaseUserManager):
    use_in_migrations = True

    def _create_user(self, email, password, **extra_fields):
        if not email:
            raise ValueError('Users must have an email address.')
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, email, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', False)
        extra_fields.setdefault('is_superuser', False)
        return self._create_user(email, password, **extra_fields)

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        if extra_fields.get('is_staff') is not True:
            raise ValueError('Superuser must have is_staff=True.')
        if extra_fields.get('is_superuser') is not True:
            raise ValueError('Superuser must have is_superuser=True.')
        return self._create_user(email, password, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    """Canonical identity for every Graam Factory user, shared across all portals."""

    email = models.EmailField(unique=True)
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)

    google_sub = models.CharField(max_length=255, unique=True, null=True, blank=True)
    avatar_url = models.URLField(blank=True)
    email_verified = models.BooleanField(default=False)

    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)

    date_joined = models.DateTimeField(auto_now_add=True)
    last_login_at = models.DateTimeField(null=True, blank=True)

    objects = UserManager()

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = []

    class Meta:
        verbose_name = 'user'
        verbose_name_plural = 'users'

    def __str__(self):
        return self.email

    def get_full_name(self):
        return f'{self.first_name} {self.last_name}'.strip() or self.email

    def get_short_name(self):
        return self.first_name or self.email

    @property
    def is_customer(self):
        return hasattr(self, 'customer_profile')

    @property
    def is_seller(self):
        return hasattr(self, 'seller_profile')

    @property
    def staff_role(self):
        return self.staff_profile.role if hasattr(self, 'staff_profile') else None


class CustomerProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='customer_profile')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'Customer profile for {self.user.email}'


class SellerProfile(models.Model):
    # DEPRECATED (data foundation, Phase 1): superseded by `approval_status`.
    # Kept only so the 0002 data migration can read it. Nothing in application
    # code reads it; it will be removed by a later migration.
    NOT_STARTED = 'NOT_STARTED'
    IN_PROGRESS = 'IN_PROGRESS'
    COMPLETED = 'COMPLETED'
    BLOCKED = 'BLOCKED'
    ONBOARDING_STATE_CHOICES = [
        (NOT_STARTED, 'Not started'),
        (IN_PROGRESS, 'In progress'),
        (COMPLETED, 'Completed'),
        (BLOCKED, 'Blocked'),
    ]

    ENTITY_SHG = 'SHG'
    ENTITY_ARTISAN_INDIVIDUAL = 'ARTISAN_INDIVIDUAL'
    ENTITY_PROPRIETOR = 'PROPRIETOR'
    ENTITY_PARTNERSHIP = 'PARTNERSHIP'
    ENTITY_LLP = 'LLP'
    ENTITY_PRIVATE_LTD = 'PRIVATE_LTD'
    ENTITY_OTHER = 'OTHER'
    ENTITY_TYPE_CHOICES = [
        (ENTITY_SHG, 'Self-help group'),
        (ENTITY_ARTISAN_INDIVIDUAL, 'Artisan (individual)'),
        (ENTITY_PROPRIETOR, 'Proprietorship'),
        (ENTITY_PARTNERSHIP, 'Partnership'),
        (ENTITY_LLP, 'LLP'),
        (ENTITY_PRIVATE_LTD, 'Private limited company'),
        (ENTITY_OTHER, 'Other'),
    ]

    APPROVAL_DRAFT = states.DRAFT
    APPROVAL_DOCS_SUBMITTED = states.DOCS_SUBMITTED
    APPROVAL_UNDER_REVIEW = states.UNDER_REVIEW
    APPROVAL_NEEDS_INFO = states.NEEDS_INFO
    APPROVAL_APPROVED = states.APPROVED
    APPROVAL_REJECTED = states.REJECTED
    APPROVAL_SUSPENDED = states.SUSPENDED

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='seller_profile')
    onboarding_state = models.CharField(
        max_length=20,
        choices=ONBOARDING_STATE_CHOICES,
        default=NOT_STARTED,
        help_text='DEPRECATED. Use approval_status. Retained until the follow-up removal migration.',
    )
    approval_status = models.CharField(
        max_length=20,
        choices=states.APPROVAL_STATUS_CHOICES,
        default=states.DRAFT,
        db_index=True,
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
    )

    business_name = models.CharField(max_length=150, blank=True)
    legal_name = models.CharField(max_length=150, blank=True)
    entity_type = models.CharField(max_length=20, choices=ENTITY_TYPE_CHOICES, blank=True)
    pan = models.CharField(max_length=10, blank=True, validators=[validate_pan])
    gstin = models.CharField(max_length=15, blank=True, validators=[validate_gstin])
    phone = models.CharField(max_length=16, blank=True, validators=[validate_e164_phone])
    phone_verified_at = models.DateTimeField(null=True, blank=True)
    maker_story = models.TextField(blank=True, help_text='Who makes the products and how. Shown to the reviewer.')
    state = models.CharField(max_length=80, blank=True)
    pincode = models.CharField(max_length=6, blank=True, validators=[validate_pincode])

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['phone'],
                condition=Q(phone_verified_at__isnull=False),
                name='uniq_verified_seller_phone',
            ),
        ]

    def __str__(self):
        return f'Seller profile for {self.user.email} ({self.approval_status})'

    @property
    def onboarding_complete(self):
        return self.approval_status == states.APPROVED

    @property
    def pan_masked(self):
        """Last 4 characters only. Use this anywhere a PAN could be displayed."""
        return f'******{self.pan[-4:]}' if self.pan else ''


class Notification(models.Model):
    """A message shown under the bell in the seller dashboard. Created by the system, read by the owner."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    title = models.CharField(max_length=120)
    body = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        indexes = [models.Index(fields=['user', 'read_at'], name='notification_user_read_idx')]

    def __str__(self):
        return f'{self.title} for {self.user.email}'


class ConsentRecord(models.Model):
    """Append-only consent history. Changing consent creates a new row."""

    PURPOSE_ORDER_MESSAGES = 'ORDER_MESSAGES'
    PURPOSE_MARKETING = 'MARKETING'
    PURPOSE_ANALYTICS = 'ANALYTICS'
    PURPOSE_CHOICES = [
        (PURPOSE_ORDER_MESSAGES, 'Order messages'),
        (PURPOSE_MARKETING, 'Marketing'),
        (PURPOSE_ANALYTICS, 'Analytics'),
    ]

    SOURCE_SIGNUP = 'SIGNUP'
    SOURCE_FOOTER = 'FOOTER'
    SOURCE_CHECKOUT = 'CHECKOUT'
    SOURCE_SETTINGS = 'SETTINGS'
    SOURCE_CHOICES = [
        (SOURCE_SIGNUP, 'Sign-up'),
        (SOURCE_FOOTER, 'Footer link'),
        (SOURCE_CHECKOUT, 'Checkout'),
        (SOURCE_SETTINGS, 'Account settings'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='consent_records')
    purpose = models.CharField(max_length=20, choices=PURPOSE_CHOICES)
    granted = models.BooleanField()
    policy_version = models.CharField(max_length=16)
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES)
    granted_at = models.DateTimeField(default=timezone.now)
    withdrawn_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-granted_at', '-pk']
        indexes = [models.Index(fields=['user', 'purpose'], name='consent_user_purpose_idx')]

    def __str__(self):
        state = 'granted' if self.granted else 'withdrawn'
        return f'{self.user.email} {self.purpose} {state}'


class StaffProfile(models.Model):
    SUPPORT_AGENT = 'SUPPORT_AGENT'
    SUPPORT_MANAGER = 'SUPPORT_MANAGER'
    ADMIN = 'ADMIN'
    SUPER_ADMIN = 'SUPER_ADMIN'
    ROLE_CHOICES = [
        (SUPPORT_AGENT, 'Support agent'),
        (SUPPORT_MANAGER, 'Support manager'),
        (ADMIN, 'Admin'),
        (SUPER_ADMIN, 'Super admin'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='staff_profile')
    role = models.CharField(max_length=20, choices=ROLE_CHOICES)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.get_role_display()} ({self.user.email})'
