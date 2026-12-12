"""Promotion management: create, edit, pause, resume, start now, end,
cancel, and take a package out of a promotion.

A Promotion holds the terms; each package it covers has one PackageDiscount
row with a copy of those terms, and those rows are what pricing reads
(Price.get_active_discount -> is_active and the date window). So every action
here only changes PackageDiscount rows the way an admin already could by
hand, and the approved pricing rules stay as they are:
- paused, ended and cancelled promotions have their rows switched off;
- one package can't have two active discounts over the same dates;
- the discounted price must stay at or above the card minimum (EUR 0.50);
- a recurring package is discounted on its first payment only.

Every action is recorded in PromotionChange (history) and the audit log.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone

from api.audit.services import AuditLogService
from api.core.constants import AuditLogCategory

from .discount_services import retire_stripe_coupon
from .models import PackageDiscount, Price, Promotion, PromotionChange

TERM_FIELDS = ('label', 'discount_type', 'percent_off', 'amount_off', 'starts_at', 'ends_at')
# Changing any of these changes what a customer pays, so a Stripe coupon
# minted under the old terms must not be reused.
VALUE_FIELDS = {'discount_type', 'percent_off', 'amount_off', 'ends_at'}


class PromotionError(Exception):
    """A rule the requested change breaks. `packages` names the package(s)
    at fault ({package name: message}) when the problem is per package."""

    def __init__(self, message, packages=None, field=None):
        super().__init__(message)
        self.message = message
        self.packages = packages or {}
        self.field = field

    def as_response(self):
        body = {'detail': self.message}
        if self.packages:
            body['packages'] = self.packages
        if self.field:
            body[self.field] = [self.message]
        return body


# ── helpers ────────────────────────────────────────────────────────────────

def scope_packages(scope):
    queryset = Price.objects.filter(is_active=True)
    if scope != 'ALL':
        queryset = queryset.filter(target_user_type=scope)
    return list(queryset.order_by('target_user_type', 'unit_amount'))


def _plain(value):
    if isinstance(value, Decimal):
        return f"{value.normalize():f}"
    if hasattr(value, 'isoformat'):
        return value.isoformat()
    return value


def _record(promotion, action, user, changes=None, request=None):
    PromotionChange.objects.create(promotion=promotion, action=action, changes=changes or {}, user=user)
    AuditLogService.log(
        user=user,
        action=f'PROMOTION_{action}',
        category=AuditLogCategory.SUBSCRIPTION,
        description=f"Promotion {action.replace('_', ' ').lower()}: {promotion} ({promotion.describe()})",
        resource=promotion,
        data={'promotion': str(promotion.public_id), **(changes or {})},
        request=request,
    )


def _live_rows(promotion):
    """The promotion's rows that are still part of it (not taken out)."""
    return list(promotion.discounts.select_related('price').filter(removed_at__isnull=True))


def _switch_off(row, now=None, removed=False):
    retire_stripe_coupon(row)
    row.is_active = False
    fields = ['is_active', 'stripe_coupon_id', 'updated_at']
    if removed:
        row.removed_at = now or timezone.now()
        fields.append('removed_at')
    row.save(update_fields=fields)


def _normalise_terms(terms):
    terms = dict(terms)
    if terms.get('discount_type') == PackageDiscount.PERCENT:
        terms['amount_off'] = None
    elif terms.get('discount_type') == PackageDiscount.AMOUNT:
        terms['percent_off'] = None
    terms['label'] = (terms.get('label') or '').strip()
    return terms


def _check_rows(packages, terms, active, existing):
    """Build (unsaved) rows for `packages` under `terms` and run the shared
    discount rules on each. All or none: any problem raises PromotionError
    naming the package(s)."""
    candidates, problems = [], {}
    for price in packages:
        row = existing.get(price.pk)
        if row is None:
            row = PackageDiscount(price=price)
        for field in TERM_FIELDS:
            setattr(row, field, terms[field])
        row.is_active = active
        try:
            row.clean()
        except DjangoValidationError as exc:
            messages = [m for msgs in exc.message_dict.values() for m in msgs]
            problems[price.name] = messages[0]
            continue
        candidates.append(row)
    if problems:
        distinct = set(problems.values())
        # Field errors (percent, dates) are the same for every package:
        # report them once, not per package.
        if len(distinct) == 1 and len(problems) == len(packages):
            raise PromotionError(distinct.pop())
        first = next(iter(problems))
        raise PromotionError(f"{first}: {problems[first]}", packages=problems)
    return candidates


def _resolve_packages(prices=None, scope=None):
    """Packages chosen by id, or a whole section. Returns (scope, packages)."""
    from api.core.public_ids import get_by_identifier
    if bool(prices) == bool(scope):
        raise PromotionError("Choose the packages or a whole section, not both.")
    if scope:
        packages = scope_packages(scope)
        if not packages:
            raise PromotionError("There is no active package in this section.")
        return scope, packages
    packages, missing = [], []
    for identifier in dict.fromkeys(prices):
        try:
            packages.append(get_by_identifier(Price.objects.all(), identifier))
        except (Price.DoesNotExist, ValueError, DjangoValidationError):
            missing.append(identifier)
    if missing:
        raise PromotionError(f"Unknown package: {', '.join(missing)}", field='prices')
    inactive = [p.name for p in packages if not p.is_active]
    if inactive:
        raise PromotionError(f"Inactive package: {', '.join(inactive)}", field='prices')
    return Promotion.SELECTED, packages


def _locked(promotion):
    return Promotion.objects.select_for_update().get(pk=promotion.pk)


# ── actions ────────────────────────────────────────────────────────────────

def create_promotion(*, user, terms, prices=None, scope=None, request=None):
    terms = _normalise_terms(terms)
    scope, packages = _resolve_packages(prices, scope)
    candidates = _check_rows(packages, terms, active=True, existing={})
    with transaction.atomic():
        promotion = Promotion.objects.create(scope=scope, created_by=user, **terms)
        for row in candidates:
            row.promotion = promotion
            row.campaign = promotion.public_id
            row.created_by = user
            row.save()
        _record(promotion, PromotionChange.CREATED, user, {
            'terms': {f: _plain(terms[f]) for f in TERM_FIELDS},
            'scope': scope,
            'packages': [row.price.name for row in candidates],
        }, request)
    return promotion


def edit_promotion(*, user, promotion, terms, prices=None, scope=None, request=None):
    """Change the terms and/or the packages of a running, scheduled or
    paused promotion. Rows of packages kept are updated in place; packages
    added get a new row; packages taken out are switched off and kept."""
    now = timezone.now()
    with transaction.atomic():
        promotion = _locked(promotion)
        status = promotion.display_status(now)
        if status not in ('RUNNING', 'SCHEDULED', 'PAUSED'):
            raise PromotionError("This promotion has finished and can't be changed.")

        old = {f: getattr(promotion, f) for f in TERM_FIELDS}
        new = _normalise_terms({**old, **{k: v for k, v in terms.items() if k in TERM_FIELDS}})
        if new['ends_at'] <= now:
            raise PromotionError("The end must be in the future. To stop the promotion now, end it instead.",
                                 field='ends_at')

        live = _live_rows(promotion)
        if prices is None and scope is None:
            new_scope, packages = promotion.scope, [row.price for row in live]
        else:
            new_scope, packages = _resolve_packages(prices, scope)

        existing = {row.price_id: row for row in live}
        old_values = {row.price_id: {f: getattr(row, f) for f in TERM_FIELDS} for row in live}
        candidates = _check_rows(packages, new, active=promotion.state == Promotion.ACTIVE, existing=existing)

        kept_ids = {p.pk for p in packages}
        removed = [row for row in live if row.price_id not in kept_ids]
        added = [row for row in candidates if row.pk is None]

        changes = {
            f: {'from': _plain(old[f]), 'to': _plain(new[f])}
            for f in TERM_FIELDS if old[f] != new[f]
        }
        if new_scope != promotion.scope:
            changes['scope'] = {'from': promotion.scope, 'to': new_scope}
        if added:
            changes['packages_added'] = [row.price.name for row in added]
        if removed:
            changes['packages_removed'] = [row.price.name for row in removed]
        if not changes:
            return promotion, False

        for row in candidates:
            if row.pk is None:
                row.promotion = promotion
                row.campaign = promotion.public_id
                row.created_by = user
            elif any(old_values[row.price_id][f] != getattr(row, f) for f in VALUE_FIELDS):
                retire_stripe_coupon(row)
            row.save()
        for row in removed:
            _switch_off(row, now, removed=True)

        for field in TERM_FIELDS:
            setattr(promotion, field, new[field])
        promotion.scope = new_scope
        promotion.save()
        _record(promotion, PromotionChange.EDITED, user, changes, request)
    return promotion, True


def pause_promotion(*, user, promotion, request=None):
    with transaction.atomic():
        promotion = _locked(promotion)
        if promotion.display_status() not in ('RUNNING', 'SCHEDULED'):
            raise PromotionError("Only a running or scheduled promotion can be paused.")
        for row in _live_rows(promotion):
            _switch_off(row)
        promotion.state = Promotion.PAUSED
        promotion.save(update_fields=['state', 'updated_at'])
        _record(promotion, PromotionChange.PAUSED, user, request=request)
    return promotion


def resume_promotion(*, user, promotion, request=None):
    with transaction.atomic():
        promotion = _locked(promotion)
        if promotion.display_status() != 'PAUSED':
            raise PromotionError("Only a paused promotion can be resumed.")
        live = _live_rows(promotion)
        terms = {f: getattr(promotion, f) for f in TERM_FIELDS}
        # Another discount may have been set on one of the packages while
        # this one was paused: the overlap rule decides, as on create.
        rows = _check_rows([row.price for row in live], terms, active=True,
                           existing={row.price_id: row for row in live})
        for row in rows:
            row.save()
        promotion.state = Promotion.ACTIVE
        promotion.save(update_fields=['state', 'updated_at'])
        _record(promotion, PromotionChange.RESUMED, user, request=request)
    return promotion


def start_promotion_now(*, user, promotion, request=None):
    now = timezone.now().replace(microsecond=0)
    with transaction.atomic():
        promotion = _locked(promotion)
        if promotion.display_status(now) != 'SCHEDULED':
            raise PromotionError("Only a scheduled promotion can be started now.")
        old_start = promotion.starts_at
        live = _live_rows(promotion)
        terms = {f: getattr(promotion, f) for f in TERM_FIELDS}
        terms['starts_at'] = now
        rows = _check_rows([row.price for row in live], terms, active=True,
                           existing={row.price_id: row for row in live})
        for row in rows:
            row.save()
        promotion.starts_at = now
        promotion.save(update_fields=['starts_at', 'updated_at'])
        _record(promotion, PromotionChange.STARTED_NOW, user,
                {'starts_at': {'from': _plain(old_start), 'to': _plain(now)}}, request)
    return promotion


def end_promotion(*, user, promotion, request=None):
    """Stop a promotion that has started (running or paused). The planned
    end date is kept; closed_at records when it was ended."""
    now = timezone.now()
    with transaction.atomic():
        promotion = _locked(promotion)
        status = promotion.display_status(now)
        if status not in ('RUNNING', 'PAUSED') or not promotion.has_started(now):
            raise PromotionError("Only a promotion that has started can be ended. "
                                 "A scheduled one can be cancelled instead.")
        for row in _live_rows(promotion):
            _switch_off(row)
        promotion.state = Promotion.ENDED
        promotion.closed_at = now
        promotion.save(update_fields=['state', 'closed_at', 'updated_at'])
        _record(promotion, PromotionChange.ENDED, user, request=request)
    return promotion


def cancel_promotion(*, user, promotion, request=None):
    """Call off a promotion that hasn't started yet (scheduled, or paused
    before its start). No customer has been charged under it."""
    now = timezone.now()
    with transaction.atomic():
        promotion = _locked(promotion)
        status = promotion.display_status(now)
        if status not in ('SCHEDULED', 'PAUSED') or promotion.has_started(now):
            raise PromotionError("Only a promotion that hasn't started yet can be cancelled. "
                                 "A running one can be ended instead.")
        for row in _live_rows(promotion):
            _switch_off(row)
        promotion.state = Promotion.CANCELLED
        promotion.closed_at = now
        promotion.save(update_fields=['state', 'closed_at', 'updated_at'])
        _record(promotion, PromotionChange.CANCELLED, user, request=request)
    return promotion


def remove_package(*, user, discount, request=None):
    """Take one package out of its promotion. When it was the last package,
    the promotion is ended (if it had started) or cancelled."""
    now = timezone.now()
    with transaction.atomic():
        promotion = _locked(discount.promotion)
        row = PackageDiscount.objects.select_related('price').get(pk=discount.pk)
        if row.removed_at is not None:
            raise PromotionError("This package is no longer part of the promotion.")
        if promotion.display_status(now) not in ('RUNNING', 'SCHEDULED', 'PAUSED'):
            raise PromotionError("This promotion has finished and can't be changed.")
        _switch_off(row, now, removed=True)
        _record(promotion, PromotionChange.PACKAGE_REMOVED, user,
                {'packages_removed': [row.price.name]}, request)
        if not _live_rows(promotion):
            started = promotion.has_started(now)
            promotion.state = Promotion.ENDED if started else Promotion.CANCELLED
            promotion.closed_at = now
            promotion.save(update_fields=['state', 'closed_at', 'updated_at'])
            _record(promotion, PromotionChange.ENDED if started else PromotionChange.CANCELLED, user,
                    {'reason': 'last package removed'}, request)
    return row
