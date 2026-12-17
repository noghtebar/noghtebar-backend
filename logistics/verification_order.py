from django.db.models import Case, F, Q, Value, When
from django.db.models.functions import Coalesce

from .models import OwnerIdentity, User


ACCOUNT_REVIEW_FILTERS = {
    "pending": (
        Q(role=User.Role.OWNER, owner_identity__status=OwnerIdentity.Status.PENDING)
        | Q(role=User.Role.DRIVER, driver_profile__status="submitted")
    ),
    "rejected": (
        Q(role=User.Role.OWNER, owner_identity__status=OwnerIdentity.Status.REJECTED)
        | Q(role=User.Role.DRIVER, driver_profile__status="rejected")
    ),
    "approved": (
        Q(role=User.Role.OWNER, owner_identity__status=OwnerIdentity.Status.APPROVED)
        | Q(role=User.Role.DRIVER, driver_profile__status="approved", verified=True)
        | Q(role__in=(User.Role.INSPECTOR, User.Role.OPERATOR), verified=True)
    ),
}

DRIVER_CASE_TIME = Coalesce("submitted_at", "updated_at")


def verification_order(case_time, *, pending, rejected, approved):
    priority = Case(
        When(pending, then=Value(0)),
        When(rejected, then=Value(1)),
        When(approved, then=Value(3)),
        default=Value(2),
    )
    return priority.asc(), case_time.desc(nulls_last=True), "-pk"


def dossier_order(pending_status, case_time):
    return verification_order(
        case_time,
        pending=Q(status=pending_status),
        rejected=Q(status="rejected"),
        approved=Q(status="approved"),
    )


def account_review_order():
    submitted = Case(
        When(role=User.Role.DRIVER, then=Coalesce("driver_profile__submitted_at", "driver_profile__updated_at")),
        When(role=User.Role.OWNER, then=Coalesce("owner_identity__submitted_at", "owner_identity__updated_at")),
    )
    return verification_order(Coalesce(submitted, "date_joined"), **ACCOUNT_REVIEW_FILTERS)
