from rest_framework import viewsets, status
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from io import BytesIO
import uuid

from django.http import FileResponse, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
import stripe
from api.accounts.models import User
from api.core.constants import InvoiceStatus, Roles, SubscriptionStatus
from api.core.permisssions import IsAdminOrSuperAdmin, IsSuperAdmin, IsB2BUser, IsB2BTeamMember, RequireSetPayment, get_user_company
from api.payments.subscription_serializers import CancelSubscriptionSerializer, ChangePlanSerializer, SubscriptionListSerializer, UpdateQuantitySerializer
from meritlense import settings
from api.audit.services import AuditLogService
from api.core.constants import AuditLogCategory, AuditLogAction, AuditLogSeverity
from api.core.public_ids import PublicIdLookupMixin, get_by_identifier

from .models import Price, PackageDiscount, Promotion, Customer, PaymentMethod, Subscription, Payment, Invoice, ProcessedStripeEvent, DealRecord, PackageBalance, PackageRequest
from .serializers import (
    PriceSerializer, PublicPriceSerializer, PriceAdminSerializer, PackageDiscountSerializer, PackageDiscountBulkSerializer, PromotionSerializer, PromotionWriteSerializer, CustomerSerializer, PaymentMethodSerializer,
    SubscriptionSerializer, PaymentSerializer, InvoiceSerializer, AdminInvoiceSerializer,
    CreatePaymentIntentSerializer, AttachPaymentMethodSerializer, CreateSubscriptionSerializer,
    RefundPaymentSerializer, DealRecordSerializer, PackageBalanceSerializer, AdjustBalanceSerializer,
    PackageRequestSerializer, PackageRequestCreateSerializer, PackageRequestApproveSerializer, PackageRequestDenySerializer,
    PackageRequestConfirmBankTransferSerializer,
)
from .services import PaymentIntentInitializationError, StripeService, invoice_pdf_email_attachments
from .package_request_services import PackageRequestService, PackageRequestError


class PriceViewSet(PublicIdLookupMixin, viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated, RequireSetPayment]
    serializer_class = PriceSerializer
    
    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Price.objects.none()

        queryset = Price.objects.filter(is_active=True)
        user = self.request.user
        
        if user.role == 'B2C':
            queryset = queryset.filter(
                Q(target_user_type='B2C') | Q(target_user_type='BOTH')
            )
        elif user.role in ['B2B', 'B2B_TEAM_MEMBER']:
            queryset = queryset.filter(
                Q(target_user_type='B2B') | Q(target_user_type='BOTH')
            )
        
        if user.role in ['B2B', 'B2B_TEAM_MEMBER'] and hasattr(user, 'company_profile'):
            allowed_ids = [
                price.id for price in queryset
                if price.is_available_for_user(user)
            ]
            queryset = queryset.filter(id__in=allowed_ids)
        
        return queryset
    
    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        
        AuditLogService.log(
            user=request.user,
            action='VIEW_PRICES_LIST',
            category=AuditLogCategory.SUBSCRIPTION,
            description="Price/plan list viewed",
            data={'count': len(response.data) if hasattr(response, 'data') else 0},
            request=request
        )
        
        return response
    
    @action(detail=False, methods=['get'])
    def for_user(self, request):
        queryset = self.get_queryset()
        
        interval = request.query_params.get('interval')
        if interval:
            queryset = queryset.filter(interval=interval)
        
        serializer = self.get_serializer(queryset, many=True)
        
        AuditLogService.log(
            user=request.user,
            action='VIEW_PRICES_FOR_USER',
            category=AuditLogCategory.SUBSCRIPTION,
            description="Filtered prices viewed",
            data={'interval': interval, 'count': len(serializer.data)},
            request=request
        )
        
        return Response(serializer.data)
    
    @action(detail=False, methods=['get'], permission_classes=[AllowAny])
    def public(self, request):
        """Unauthenticated price list for the public marketing pricing page
        (Commercial Package Alignment spec: the homepage must read live
        price/capacity data, not a separately hand-maintained copy that can
        drift out of sync). No per-user eligibility filtering - there's no
        user yet - just every active, publicly-priced plan. Starter/
        Enterprise are intentionally excluded when no such Price row exists
        (they're "Based on Scope"/"Custom" by design, not a fixed SKU) - the
        frontend keeps its existing static copy for those two cards."""
        queryset = Price.objects.filter(is_active=True).order_by('target_user_type', 'unit_amount')
        serializer = PublicPriceSerializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['post'], permission_classes=[IsAuthenticated, IsAdminOrSuperAdmin])
    def sync_from_stripe(self, request):
        try:
            import stripe
            from django.conf import settings
            stripe.api_key = settings.STRIPE_SECRET_KEY
            
            stripe_prices = stripe.Price.list(limit=100, active=True)
            
            created_count = 0
            updated_count = 0
            synced_prices = []
            
            for stripe_price in stripe_prices.data:
                product = stripe.Product.retrieve(stripe_price.product)
                
                user_type = product.metadata.get('user_type', 'BOTH')
                min_size = product.metadata.get('min_company_size')
                max_size = product.metadata.get('max_company_size')
                
                features = {}
                feature_limits = {}
                
                if product.metadata.get('candidate_limit'):
                    feature_limits['candidate_limit'] = int(product.metadata['candidate_limit'])
                
                if product.metadata.get('evaluation_limit'):
                    feature_limits['evaluation_limit'] = int(product.metadata['evaluation_limit'])
                
                if product.metadata.get('team_member_limit'):
                    feature_limits['team_member_limit'] = int(product.metadata['team_member_limit'])
                
                price, created = Price.objects.update_or_create(
                    stripe_price_id=stripe_price.id,
                    defaults={
                        'name': product.name,
                        'stripe_product_id': stripe_price.product,
                        'target_user_type': user_type,
                        'min_company_size': min_size if min_size != 'None' else None,
                        'max_company_size': max_size if max_size != 'None' else None,
                        'unit_amount': stripe_price.unit_amount / 100,
                        'currency': stripe_price.currency,
                        'interval': stripe_price.recurring['interval'].upper() if stripe_price.recurring else None,
                        'interval_count': stripe_price.recurring.get('interval_count', 1) if stripe_price.recurring else None,
                        'features': features,
                        'feature_limits': feature_limits,
                        'is_active': stripe_price.active,
                        'metadata': stripe_price.metadata
                    }
                )
                
                if created:
                    created_count += 1
                    synced_prices.append({'name': product.name, 'stripe_price_id': stripe_price.id})
                else:
                    updated_count += 1
            
            AuditLogService.log(
                user=request.user,
                action='SYNC_PRICES_FROM_STRIPE',
                category=AuditLogCategory.SUBSCRIPTION,
                description=f"Synced prices from Stripe: {created_count} created, {updated_count} updated",
                data={
                    'created_count': created_count,
                    'updated_count': updated_count,
                    'total': len(stripe_prices.data),
                    'synced_prices': synced_prices
                },
                request=request,
                severity=AuditLogSeverity.INFO
            )
            
            return Response({
                'message': f'Synced {created_count} new prices, updated {updated_count} existing prices',
                'total': len(stripe_prices.data)
            })
        except Exception as e:
            AuditLogService.log(
                user=request.user,
                action='SYNC_PRICES_FROM_STRIPE',
                category=AuditLogCategory.SUBSCRIPTION,
                description=f"Failed to sync prices from Stripe: {str(e)}",
                data={'error': str(e)},
                request=request,
                severity=AuditLogSeverity.ERROR
            )
            
            return Response(
                {'error': str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )


class CustomerViewSet(viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated, RequireSetPayment]
    serializer_class = CustomerSerializer
    
    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Customer.objects.none()
        return Customer.objects.filter(user=self.request.user)
    
    @action(detail=False, methods=['get'])
    def me(self, request):
        service = StripeService()
        customer = service.get_or_create_customer(request.user)
        
        if customer:
            serializer = self.get_serializer(customer)
            
            AuditLogService.log(
                user=request.user,
                action='CUSTOMER_RETRIEVED',
                category=AuditLogCategory.BILLING,
                description=f"Stripe customer retrieved: {customer.stripe_customer_id}",
                resource=customer,
                data={'stripe_customer_id': customer.stripe_customer_id},
                request=request
            )
            
            return Response(serializer.data)
        
        return Response(
            {'error': 'Could not create customer'},
            status=status.HTTP_400_BAD_REQUEST
        )


class PaymentMethodViewSet(PublicIdLookupMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated, RequireSetPayment]
    serializer_class = PaymentMethodSerializer
    queryset = PaymentMethod.objects.none()
    
    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return PaymentMethod.objects.none()
        return PaymentMethod.objects.filter(
            customer__user=self.request.user,
            is_active=True
        )
    
    def list(self, request):
        service = StripeService()
        payment_methods = service.list_payment_methods(request.user)
        serializer = self.get_serializer(payment_methods, many=True)
        
        AuditLogService.log(
            user=request.user,
            action='VIEW_PAYMENT_METHODS',
            category=AuditLogCategory.BILLING,
            description="Payment methods listed",
            data={'count': len(payment_methods)},
            request=request
        )
        
        return Response(serializer.data)
    
    @action(detail=False, methods=['post'])
    def create_setup_intent(self, request):
        service = StripeService()
        result = service.create_setup_intent(request.user)
        
        if result:
            AuditLogService.log(
                user=request.user,
                action='CREATE_SETUP_INTENT',
                category=AuditLogCategory.BILLING,
                description="Setup intent created for adding payment method",
                data={'setup_intent_id': result['setup_intent_id']},
                request=request
            )
            
            return Response(result)
        
        return Response(
            {'error': 'Could not create setup intent'},
            status=status.HTTP_400_BAD_REQUEST
        )
    
    @action(detail=False, methods=['post'])
    def attach(self, request):
        serializer = AttachPaymentMethodSerializer(data=request.data)
        if serializer.is_valid():
            service = StripeService()
            payment_method = service.attach_payment_method(
                request.user,
                serializer.validated_data['payment_method_id'],
                serializer.validated_data['set_default']
            )
            
            if payment_method:
                AuditLogService.log(
                    user=request.user,
                    action='ATTACH_PAYMENT_METHOD',
                    category=AuditLogCategory.BILLING,
                    description=f"Payment method attached: {payment_method.card_brand} ending in {payment_method.card_last4}",
                    resource=payment_method,
                    data={
                        'payment_method_id': payment_method.stripe_payment_method_id,
                        'card_brand': payment_method.card_brand,
                        'card_last4': payment_method.card_last4,
                        'is_default': payment_method.is_default
                    },
                    request=request
                )
                
                return Response(
                    PaymentMethodSerializer(payment_method).data,
                    status=status.HTTP_201_CREATED
                )
            
            return Response(
                {'error': 'Could not attach payment method'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    def destroy(self, request, id=None):
        payment_method = self.get_object()
        
        method_info = {
            'id': str(payment_method.public_id),
            'stripe_payment_method_id': payment_method.stripe_payment_method_id,
            'card_brand': payment_method.card_brand,
            'card_last4': payment_method.card_last4,
            'was_default': payment_method.is_default
        }
        
        service = StripeService()
        success = service.detach_payment_method(
            payment_method.stripe_payment_method_id
        )
        
        if success:
            AuditLogService.log(
                user=request.user,
                action='DETACH_PAYMENT_METHOD',
                category=AuditLogCategory.BILLING,
                description=f"Payment method detached: {payment_method.card_brand} ending in {payment_method.card_last4}",
                data=method_info,
                request=request,
                severity=AuditLogSeverity.WARNING
            )
            
            return Response(status=status.HTTP_204_NO_CONTENT)
        
        return Response(
            {'error': 'Could not detach payment method'},
            status=status.HTTP_400_BAD_REQUEST
        )
    
    @action(detail=True, methods=['post'])
    def set_default(self, request, id=None):
        payment_method = self.get_object()
        
        service = StripeService()
        customer = service.get_or_create_customer(request.user)
        
        stripe.Customer.modify(
            customer.stripe_customer_id,
            invoice_settings={
                'default_payment_method': payment_method.stripe_payment_method_id
            }
        )
        
        PaymentMethod.objects.filter(customer=customer).update(is_default=False)
        payment_method.is_default = True
        payment_method.save()
        
        customer.default_payment_method_id = payment_method.stripe_payment_method_id
        customer.save()
        
        AuditLogService.log(
            user=request.user,
            action='SET_DEFAULT_PAYMENT_METHOD',
            category=AuditLogCategory.BILLING,
            description=f"Default payment method changed to: {payment_method.card_brand} ending in {payment_method.card_last4}",
            resource=payment_method,
            data={
                'payment_method_id': str(payment_method.public_id),
                'card_brand': payment_method.card_brand,
                'card_last4': payment_method.card_last4
            },
            request=request
        )
        
        return Response({'message': 'Default payment method updated'})


class SubscriptionViewSet(PublicIdLookupMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]
    queryset = Subscription.objects.none()

    def get_permissions(self):
        return [IsAuthenticated(), RequireSetPayment()]

    def get_serializer_class(self):
        if self.action == 'list':
            return SubscriptionListSerializer
        return SubscriptionSerializer
    
    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Subscription.objects.none()

        user = self.request.user
        
        if user.role in [Roles.SUPERADMIN, Roles.ADMIN]:
            return Subscription.objects.all()
        
        if user.role == Roles.B2C:
            return Subscription.objects.filter(user=user)
        
        if user.role == Roles.B2B and hasattr(user, 'company_profile'):
            return Subscription.objects.filter(company=user.company_profile.company)
        
        if user.role == Roles.B2B_TEAM_MEMBER and hasattr(user, 'team_member_profile'):
            company = user.team_member_profile.company
            return Subscription.objects.filter(company=company)
        
        return Subscription.objects.none()
    
    def list(self, request):
        subscriptions = self.get_queryset()
        
        status_filter = request.query_params.get('status')
        if status_filter:
            subscriptions = subscriptions.filter(status=status_filter)
        
        active_only = request.query_params.get('active_only')
        if active_only and active_only.lower() == 'true':
            subscriptions = subscriptions.filter(
                status__in=[SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIALING]
            )
        
        serializer = self.get_serializer(subscriptions, many=True)
        
        AuditLogService.log(
            user=request.user,
            action='VIEW_SUBSCRIPTIONS_LIST',
            category=AuditLogCategory.SUBSCRIPTION,
            description="Subscriptions list viewed",
            data={'count': len(serializer.data)},
            request=request
        )
        
        return Response(serializer.data)
    
    def retrieve(self, request, id=None):
        subscription = self.get_object()
        serializer = self.get_serializer(subscription)
        
        AuditLogService.log(
            user=request.user,
            action='VIEW_SUBSCRIPTION_DETAILS',
            category=AuditLogCategory.SUBSCRIPTION,
            description=f"Subscription details viewed: {subscription.stripe_subscription_id}",
            resource=subscription,
            data={
                'plan': subscription.stripe_price.name if subscription.stripe_price else None,
                'status': subscription.status
            },
            request=request
        )
        
        return Response(serializer.data)
    
    def create(self, request):
        logger.info(f"Creating subscription for user {request.user.id}")
        logger.info(f"Request data: {request.data}")
        
        serializer = CreateSubscriptionSerializer(data=request.data, context={'request': request})
        
        if serializer.is_valid():
            try:
                service = StripeService()
                subscription = service.create_subscription(
                    user=request.user,
                    price_id=serializer.validated_data['price_id'],
                    payment_method_id=serializer.validated_data.get('payment_method_id'),
                    trial_period_days=serializer.validated_data.get('trial_period_days', 0),
                    quantity=serializer.validated_data.get('quantity', 1)
                )
                
                if subscription:
                    logger.info(f"Subscription created successfully: {subscription.id}")
                    
                    AuditLogService.log(
                        user=request.user,
                        action=AuditLogAction.SUBSCRIPTION_CREATED,
                        category=AuditLogCategory.SUBSCRIPTION,
                        description=f"Subscription created: {subscription.stripe_price.name if subscription.stripe_price else 'Unknown'}",
                        resource=subscription,
                        data={
                            'price_id': serializer.validated_data['price_id'],
                            'price_name': subscription.stripe_price.name if subscription.stripe_price else None,
                            'quantity': serializer.validated_data.get('quantity', 1),
                            'trial_days': serializer.validated_data.get('trial_period_days', 0)
                        },
                        request=request
                    )
                    
                    return Response(
                        SubscriptionSerializer(subscription).data,
                        status=status.HTTP_201_CREATED
                    )
                else:
                    logger.error("Failed to create subscription - service returned None")
                    return Response(
                        {'error': 'Failed to create subscription. Please check logs.'},
                        status=status.HTTP_400_BAD_REQUEST
                    )
            except stripe.error.StripeError as e:
                logger.error(f"Stripe error: {str(e)}")
                
                AuditLogService.log(
                    user=request.user,
                    action='SUBSCRIPTION_CREATION_FAILED',
                    category=AuditLogCategory.SUBSCRIPTION,
                    description=f"Subscription creation failed: {str(e)}",
                    data={'error': str(e)},
                    request=request,
                    severity=AuditLogSeverity.ERROR
                )
                
                return Response(
                    {'error': str(e)},
                    status=status.HTTP_400_BAD_REQUEST
                )
            except Exception as e:
                logger.error(f"Unexpected error: {str(e)}")
                import traceback
                logger.error(traceback.format_exc())
                return Response(
                    {'error': 'An unexpected error occurred'},
                    status=status.HTTP_400_BAD_REQUEST
                )
        
        logger.error(f"Serializer errors: {serializer.errors}")
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    @action(detail=True, methods=['post'])
    def change_plan(self, request, id=None):
        subscription = self.get_object()
        old_price = subscription.stripe_price
        old_plan = old_price.name if old_price else 'Unknown'

        serializer = ChangePlanSerializer(
            data=request.data,
            context={'request': request}
        )

        if serializer.is_valid():
            price_id = serializer.validated_data['price_id']
            prorate = serializer.validated_data['prorate']

            try:
                new_price = get_by_identifier(Price.objects.filter(is_active=True), price_id)

                stripe.api_key = settings.STRIPE_SECRET_KEY

                # Stripe's items[].id must be the Subscription Item ID (si_...),
                # not the Price ID — it identifies which line item to swap.
                stripe_subscription = stripe.Subscription.retrieve(subscription.stripe_subscription_id)
                subscription_item_id = stripe_subscription['items']['data'][0]['id']

                items = [{
                    'id': subscription_item_id,
                    'price': new_price.stripe_price_id,
                }]

                stripe.Subscription.modify(
                    subscription.stripe_subscription_id,
                    items=items,
                    proration_behavior='create_prorations' if prorate else 'none'
                )

                subscription.stripe_price = new_price
                subscription.save()
                subscription.refresh_from_db()

                # Per the Package Architecture memo (Section 5): "Creating an
                # invoice, Checkout Session, or Stripe Subscription does not
                # by itself grant or renew Points or Slots. Entitlements are
                # activated only according to the confirmed-payment rules of
                # the applicable billing model." The subscription-item swap
                # above only takes effect on Stripe's side - by itself it
                # never touched PackageBalance, so an upgrade silently gave
                # the new plan's price with none of its entitlement until
                # the next unrelated monthly renewal.
                #
                # Upgrade (strictly more expensive, and actually prorated -
                # otherwise there's no new payment to confirm): invoice and
                # collect the proration immediately, and on confirmed
                # payment, grant the new plan's entitlement right away via
                # EntitlementService.apply_upgrade_grant() - per the
                # Product/Business Decision Sign-Off (Section 3), this adds
                # the new plan's full entitlement on top of any unused
                # balance (not a reset/overwrite - that's reset_b2b_balances,
                # reserved for normal renewal), capped at one full grant per
                # billing cycle. Calling it here is safe even if the eventual
                # invoice.paid webhook also fires for the same invoice - both
                # the Invoice upsert and apply_upgrade_grant are idempotent.
                #
                # Downgrade (or an upgrade with prorate=False, so nothing
                # new was actually charged): per the memo's explicit
                # instruction, "No automatic entitlement reduction should
                # occur without an approved package-change rule" - leave
                # the current balance untouched. It naturally rolls over to
                # the new (lower) plan's amount at the next regular renewal,
                # which is the "next billing cycle" effective date the memo
                # lists as one of the allowed options.
                is_upsized = prorate and old_price is not None and new_price.unit_amount > old_price.unit_amount
                if is_upsized and subscription.company:
                    try:
                        pending_invoice = stripe.Invoice.create(
                            customer=subscription.customer.stripe_customer_id,
                            subscription=subscription.stripe_subscription_id,
                            auto_advance=False,
                        )
                        pending_invoice = pending_invoice.finalize_invoice()
                        paid_invoice = pending_invoice.pay()
                        if paid_invoice.status == 'paid':
                            from .entitlement_services import EntitlementService
                            EntitlementService.apply_upgrade_grant(subscription)
                    except stripe.error.StripeError as e:
                        # The plan change on Stripe's side already succeeded
                        # (matches Stripe's own behavior: a failed proration
                        # invoice doesn't revert the subscription price) -
                        # entitlements simply stay at the old amount until
                        # payment is actually confirmed, via Stripe's normal
                        # invoice retry/dunning firing invoice.paid later.
                        logger.warning(f"Could not immediately invoice upgrade proration for subscription {subscription.id}: {e}")

                AuditLogService.log(
                    user=request.user,
                    action='SUBSCRIPTION_PLAN_CHANGED',
                    category=AuditLogCategory.SUBSCRIPTION,
                    description=f"Subscription plan changed from {old_plan} to {new_price.name}",
                    resource=subscription,
                    data={
                        'old_plan': old_plan,
                        'new_plan': new_price.name,
                        'prorate': prorate
                    },
                    request=request
                )

                return Response(SubscriptionSerializer(subscription).data)

            except stripe.error.StripeError as e:
                return Response(
                    {'error': str(e)},
                    status=status.HTTP_400_BAD_REQUEST
                )
            except Price.DoesNotExist:
                return Response(
                    {'error': 'New price not found'},
                    status=status.HTTP_404_NOT_FOUND
                )

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    @action(detail=True, methods=['post'])
    def update_quantity(self, request, id=None):
        subscription = self.get_object()
        old_quantity = subscription.quantity
        
        serializer = UpdateQuantitySerializer(data=request.data)
        
        if serializer.is_valid():
            new_quantity = serializer.validated_data['quantity']
            
            try:
                stripe.api_key = settings.STRIPE_SECRET_KEY
                
                stripe.Subscription.modify(
                    subscription.stripe_subscription_id,
                    items=[{
                        'id': subscription.stripe_price.stripe_price_id,
                        'quantity': new_quantity
                    }]
                )
                
                subscription.quantity = new_quantity
                subscription.save()
                
                AuditLogService.log(
                    user=request.user,
                    action='SUBSCRIPTION_QUANTITY_UPDATED',
                    category=AuditLogCategory.SUBSCRIPTION,
                    description=f"Subscription quantity updated from {old_quantity} to {new_quantity}",
                    resource=subscription,
                    data={
                        'old_quantity': old_quantity,
                        'new_quantity': new_quantity
                    },
                    request=request
                )
                
                return Response({
                    'message': 'Quantity updated successfully',
                    'quantity': new_quantity
                })
                
            except stripe.error.StripeError as e:
                return Response(
                    {'error': str(e)},
                    status=status.HTTP_400_BAD_REQUEST
                )
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    @action(detail=True, methods=['post'])
    def cancel(self, request, id=None):
        subscription = self.get_object()
        serializer = CancelSubscriptionSerializer(data=request.data)
        
        if serializer.is_valid():
            at_period_end = serializer.validated_data['at_period_end']
            reason = serializer.validated_data.get('cancellation_reason', '')
            
            if reason:
                subscription.metadata['cancellation_reason'] = reason
                subscription.save()
            
            success = subscription.cancel(at_period_end)
            
            if success:
                subscription.refresh_from_db()
                
                AuditLogService.log(
                    user=request.user,
                    action=AuditLogAction.SUBSCRIPTION_CANCELLED,
                    category=AuditLogCategory.SUBSCRIPTION,
                    description=f"Subscription cancelled for {subscription.user.email}",
                    resource=subscription,
                    data={
                        'at_period_end': at_period_end,
                        'reason': reason
                    },
                    request=request,
                    severity=AuditLogSeverity.WARNING
                )
                
                return Response({
                    'message': 'Subscription cancelled successfully',
                    'subscription': SubscriptionSerializer(subscription).data
                })
            return Response(
                {'error': 'Failed to cancel subscription'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    @action(detail=True, methods=['post'])
    def reactivate(self, request, id=None):
        subscription = self.get_object()
        
        if subscription.status != SubscriptionStatus.CANCELED:
            return Response(
                {'error': 'Only cancelled subscriptions can be reactivated'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            stripe.api_key = settings.STRIPE_SECRET_KEY
            
            stripe.Subscription.modify(
                subscription.stripe_subscription_id,
                cancel_at_period_end=False
            )
            
            old_status = subscription.status
            subscription.cancel_at_period_end = False
            subscription.status = SubscriptionStatus.ACTIVE
            subscription.save()
            
            AuditLogService.log(
                user=request.user,
                action='SUBSCRIPTION_REACTIVATED',
                category=AuditLogCategory.SUBSCRIPTION,
                description=f"Subscription reactivated for {subscription.user.email}",
                resource=subscription,
                data={'old_status': old_status, 'new_status': subscription.status},
                request=request
            )
            
            return Response({
                'message': 'Subscription reactivated successfully',
                'subscription': SubscriptionSerializer(subscription).data
            })
            
        except stripe.error.StripeError as e:
            return Response(
                {'error': str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )
    
    @action(detail=True, methods=['get'])
    def upcoming_invoice(self, request, id=None):
        subscription = self.get_object()
        price_id = request.query_params.get('price_id')
        quantity = request.query_params.get('quantity')
        
        try:
            stripe.api_key = settings.STRIPE_SECRET_KEY
            
            items = [{
                'id': subscription.stripe_price.stripe_price_id,
                'price': subscription.stripe_price.stripe_price_id,
                'quantity': subscription.quantity
            }]
            
            preview_changes = {}
            if price_id:
                try:
                    new_price = get_by_identifier(Price.objects.filter(is_active=True), price_id)
                    items[0]['price'] = new_price.stripe_price_id
                    preview_changes['price'] = {'old': subscription.stripe_price.name, 'new': new_price.name}
                except Price.DoesNotExist:
                    pass
            
            if quantity:
                items[0]['quantity'] = int(quantity)
                preview_changes['quantity'] = {'old': subscription.quantity, 'new': int(quantity)}
            
            invoice = stripe.Invoice.upcoming(
                subscription=subscription.stripe_subscription_id,
                subscription_items=items
            )
            
            AuditLogService.log(
                user=request.user,
                action='VIEW_UPCOMING_INVOICE',
                category=AuditLogCategory.BILLING,
                description="Upcoming invoice preview viewed",
                resource=subscription,
                data={
                    'amount_due': invoice.amount_due / 100,
                    'preview_changes': preview_changes if preview_changes else None
                },
                request=request
            )
            
            return Response({
                'amount_due': invoice.amount_due / 100,
                'amount_paid': invoice.amount_paid / 100,
                'amount_remaining': invoice.amount_remaining / 100,
                'currency': invoice.currency,
                'next_payment_attempt': invoice.next_payment_attempt,
                'lines': [
                    {
                        'description': line.description,
                        'amount': line.amount / 100,
                        'period': {
                            'start': line.period.start,
                            'end': line.period.end
                        }
                    }
                    for line in invoice.lines.data
                ]
            })
        except stripe.error.StripeError as e:
            return Response(
                {'error': str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )
    
    @action(detail=True, methods=['get'])
    def usage(self, request, id=None):
        subscription = self.get_object()
        
        usage_data = {
            'current_usage': subscription.current_usage,
            'usage_percentages': subscription.get_usage_percentage(),
            'limits': subscription.get_feature_limits()
        }
        
        AuditLogService.log(
            user=request.user,
            action='VIEW_SUBSCRIPTION_USAGE',
            category=AuditLogCategory.SUBSCRIPTION,
            description="Subscription usage viewed",
            resource=subscription,
            data={'usage_data': subscription.current_usage},
            request=request
        )
        
        return Response(usage_data)
    
    @action(detail=False, methods=['get'])
    def active(self, request):
        user = request.user
        
        queryset = self.get_queryset().filter(
            status__in=[SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIALING]
        )
        
        serializer = SubscriptionListSerializer(queryset, many=True)
        
        AuditLogService.log(
            user=request.user,
            action='VIEW_ACTIVE_SUBSCRIPTIONS',
            category=AuditLogCategory.SUBSCRIPTION,
            description="Active subscriptions viewed",
            data={'count': len(serializer.data)},
            request=request
        )
        
        return Response(serializer.data)
    
    @action(detail=False, methods=['get'])
    def invoices(self, request):
        subscriptions = self.get_queryset()
        invoices = Invoice.objects.filter(
            subscription__in=subscriptions
        ).order_by('-created_at')
        
        from .serializers import InvoiceSerializer
        serializer = InvoiceSerializer(invoices, many=True)
        
        AuditLogService.log(
            user=request.user,
            action='VIEW_SUBSCRIPTION_INVOICES',
            category=AuditLogCategory.BILLING,
            description="Subscription invoices viewed",
            data={'count': len(serializer.data)},
            request=request
        )
        
        return Response(serializer.data)


class AdminPricePagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100


class AdminPriceViewSet(PublicIdLookupMixin, viewsets.ModelViewSet):
    """SuperAdmin-only CRUD over packages (Price rows).

    Distinct from the read-only, role-filtered PriceViewSet above, which
    regular authenticated users hit to see the packages available to them.
    This viewset is the only write path for packages and always keeps
    every Price row (including deactivated ones) visible to the SuperAdmin.
    """
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    serializer_class = PriceAdminSerializer
    pagination_class = AdminPricePagination

    # Fields that Stripe treats as immutable on a Price object — changing
    # any of these requires retiring the old Stripe Price and minting a new one.
    IMMUTABLE_PRICE_FIELDS = {'unit_amount', 'currency', 'billing_type', 'interval', 'interval_count'}

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Price.objects.none()

        queryset = Price.objects.all()

        target_user_type = self.request.query_params.get('target_user_type')
        if target_user_type:
            queryset = queryset.filter(target_user_type=target_user_type)

        billing_type = self.request.query_params.get('billing_type')
        if billing_type:
            queryset = queryset.filter(billing_type=billing_type)

        is_active = self.request.query_params.get('is_active')
        if is_active is not None:
            queryset = queryset.filter(is_active=is_active.lower() == 'true')

        return queryset.order_by('target_user_type', 'unit_amount')

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            stripe_price, product = StripeService().create_price_and_product(data)
        except stripe.error.StripeError as e:
            return Response({'error': f'Stripe error: {str(e)}'}, status=status.HTTP_400_BAD_REQUEST)

        price = Price.objects.create(
            stripe_price_id=stripe_price.id,
            stripe_product_id=product.id,
            **data
        )

        AuditLogService.log(
            user=request.user,
            action='PACKAGE_CREATED',
            category=AuditLogCategory.SUBSCRIPTION,
            description=f"Package created: {price.name}",
            resource=price,
            data={'name': price.name, 'target_user_type': price.target_user_type},
            request=request
        )

        return Response(self.get_serializer(price).data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        pricing_changed = any(field in data for field in self.IMMUTABLE_PRICE_FIELDS)

        try:
            service = StripeService()
            if pricing_changed:
                new_price = service.retire_and_replace_price(instance, data)
                result = new_price
            else:
                service.update_price_metadata(instance, data)
                for field, value in data.items():
                    setattr(instance, field, value)
                instance.save()
                result = instance
        except stripe.error.StripeError as e:
            return Response({'error': f'Stripe error: {str(e)}'}, status=status.HTTP_400_BAD_REQUEST)

        AuditLogService.log(
            user=request.user,
            action='PACKAGE_UPDATED',
            category=AuditLogCategory.SUBSCRIPTION,
            description=f"Package updated: {result.name}",
            resource=result,
            data={'changes': list(data.keys()), 'pricing_changed': pricing_changed},
            request=request
        )

        return Response(self.get_serializer(result).data)

    def partial_update(self, request, *args, **kwargs):
        kwargs['partial'] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()

        # Permanent delete is only offered for packages nobody was ever
        # subscribed to - Subscription.stripe_price is SET_NULL on delete,
        # so it wouldn't crash on a package with real history, but it
        # would silently erase which plan those subscriptions were on.
        # Deactivation (the default) is the only safe path once a package
        # has ever actually had a subscriber.
        permanent = request.query_params.get('permanent', '').lower() == 'true'
        if permanent:
            if instance.subscriptions.exists():
                return Response(
                    {'error': 'This package has subscription history and cannot be permanently deleted - deactivate it instead.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                stripe.api_key = settings.STRIPE_SECRET_KEY
                stripe.Price.modify(instance.stripe_price_id, active=False)
                stripe.Product.modify(instance.stripe_product_id, active=False)
            except stripe.error.StripeError as e:
                logger.warning(f"Could not archive Stripe price/product for {instance.stripe_price_id}: {e}")

            AuditLogService.log(
                user=request.user,
                action='PACKAGE_DELETED',
                category=AuditLogCategory.SUBSCRIPTION,
                description=f"Package permanently deleted: {instance.name}",
                resource=instance,
                request=request
            )
            instance.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)

        try:
            stripe.api_key = settings.STRIPE_SECRET_KEY
            stripe.Price.modify(instance.stripe_price_id, active=False)
        except stripe.error.StripeError as e:
            logger.warning(f"Could not archive Stripe price {instance.stripe_price_id}: {e}")

        instance.is_active = False
        instance.save(update_fields=['is_active'])

        AuditLogService.log(
            user=request.user,
            action='PACKAGE_DEACTIVATED',
            category=AuditLogCategory.SUBSCRIPTION,
            description=f"Package deactivated: {instance.name}",
            resource=instance,
            request=request
        )

        return Response(self.get_serializer(instance).data, status=status.HTTP_200_OK)


class AdminPackageDiscountViewSet(PublicIdLookupMixin, viewsets.ModelViewSet):
    """SuperAdmin-only CRUD over time-limited package discounts.

    ?price=<package id> filters to one package; ?campaign=<id> to one
    promotion; ?status=RUNNING|SCHEDULED|ENDED|DISABLED|CURRENT (running or
    scheduled) filters by state. Deleting a discount that has started
    switches it off instead, so payments made under it stay explainable.

    POST bulk creates one promotion over several packages or a whole
    section; POST end-campaign ends every running/scheduled discount of a
    promotion at once.
    """
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    serializer_class = PackageDiscountSerializer
    pagination_class = AdminPricePagination

    # Changing any of these changes what a customer pays, so a Stripe
    # coupon minted under the old terms must not be reused.
    VALUE_FIELDS = {'discount_type', 'percent_off', 'amount_off', 'ends_at'}

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return PackageDiscount.objects.none()
        queryset = PackageDiscount.objects.select_related('price', 'created_by')
        price = self.request.query_params.get('price')
        if price:
            queryset = queryset.filter(price__public_id=price)
        campaign = self.request.query_params.get('campaign')
        if campaign:
            queryset = queryset.filter(campaign=campaign)
        state = (self.request.query_params.get('status') or '').upper()
        now = timezone.now()
        if state == 'RUNNING':
            queryset = queryset.filter(is_active=True, starts_at__lte=now, ends_at__gt=now)
        elif state == 'SCHEDULED':
            queryset = queryset.filter(is_active=True, starts_at__gt=now)
        elif state == 'ENDED':
            queryset = queryset.filter(is_active=True, ends_at__lte=now)
        elif state == 'DISABLED':
            queryset = queryset.filter(is_active=False)
        elif state == 'CURRENT':
            queryset = queryset.filter(is_active=True, ends_at__gt=now)
        return queryset.order_by('-starts_at')

    def _audit(self, request, action, discount, data=None):
        AuditLogService.log(
            user=request.user,
            action=action,
            category=AuditLogCategory.SUBSCRIPTION,
            description=f"Package discount {action.split('_')[-1].lower()}: {discount}",
            resource=discount,
            data={'package': discount.price.name, 'discount': discount.describe(),
                  'starts_at': discount.starts_at.isoformat(), 'ends_at': discount.ends_at.isoformat(),
                  'is_active': discount.is_active, **(data or {})},
            request=request,
        )

    def create(self, request, *args, **kwargs):
        # A discount added on one package is a promotion of one package, so
        # it can be edited, paused and ended from the Promotions panel too.
        from .promotion_services import PromotionError, create_promotion
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        terms = {f: data.get(f) for f in ('label', 'discount_type', 'percent_off', 'amount_off', 'starts_at', 'ends_at')}
        try:
            promotion = create_promotion(user=request.user, terms=terms,
                                         prices=[str(data['price'].public_id)], request=request)
        except PromotionError as exc:
            return Response(exc.as_response(), status=status.HTTP_400_BAD_REQUEST)
        discount = promotion.discounts.get()
        if data.get('is_active') is False:
            from .promotion_services import pause_promotion
            pause_promotion(user=request.user, promotion=promotion, request=request)
            discount.refresh_from_db()
        return Response(self.get_serializer(discount).data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.promotion_id:
            return Response(
                {'detail': "This discount is part of a promotion: change it from the Promotions panel."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        from .discount_services import retire_stripe_coupon
        instance = serializer.instance
        changed = {
            field for field, value in serializer.validated_data.items()
            if getattr(instance, field) != value
        }
        if changed & self.VALUE_FIELDS or ('is_active' in changed and not serializer.validated_data['is_active']):
            retire_stripe_coupon(instance)
        discount = serializer.save()
        self._audit(self.request, 'PACKAGE_DISCOUNT_UPDATED', discount, {'changes': sorted(changed)})

    def _end(self, request, instance):
        """Switch off a started discount, delete a scheduled one. Returns
        True when the row still exists (switched off)."""
        from .discount_services import retire_stripe_coupon
        retire_stripe_coupon(instance)
        if instance.starts_at <= timezone.now():
            instance.is_active = False
            instance.save(update_fields=['is_active', 'stripe_coupon_id', 'updated_at'])
            self._audit(request, 'PACKAGE_DISCOUNT_DISABLED', instance)
            return True
        self._audit(request, 'PACKAGE_DISCOUNT_DELETED', instance)
        instance.delete()
        return False

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.promotion_id:
            # Takes the package out of its promotion; the row is kept,
            # switched off, so payments made under it stay explainable.
            from .promotion_services import PromotionError, remove_package
            try:
                row = remove_package(user=request.user, discount=instance, request=request)
            except PromotionError as exc:
                return Response(exc.as_response(), status=status.HTTP_400_BAD_REQUEST)
            return Response(self.get_serializer(row).data, status=status.HTTP_200_OK)
        if self._end(request, instance):
            return Response(self.get_serializer(instance).data, status=status.HTTP_200_OK)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['post'], url_path='bulk')
    def bulk(self, request):
        """Kept for older admin pages: the same as POST admin/promotions."""
        from .promotion_services import PromotionError, create_promotion
        serializer = PackageDiscountBulkSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        terms = {f: data.get(f) for f in ('label', 'discount_type', 'percent_off', 'amount_off', 'starts_at', 'ends_at')}
        try:
            promotion = create_promotion(user=request.user, terms=terms, prices=data.get('prices'),
                                         scope=data.get('scope'), request=request)
        except PromotionError as exc:
            return Response(exc.as_response(), status=status.HTTP_400_BAD_REQUEST)
        rows = list(promotion.discounts.select_related('price'))
        return Response({
            'campaign': str(promotion.public_id),
            'promotion': str(promotion.public_id),
            'results': self.get_serializer(rows, many=True).data,
        }, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'], url_path='end-campaign')
    def end_campaign(self, request):
        """Kept for older admin pages: ends (or, before its start, cancels)
        the promotion."""
        from .promotion_services import PromotionError, cancel_promotion, end_promotion
        campaign = request.data.get('campaign')
        try:
            campaign = uuid.UUID(str(campaign))
        except (TypeError, ValueError):
            return Response({'campaign': ["Give the promotion id."]}, status=status.HTTP_400_BAD_REQUEST)
        promotion = Promotion.objects.filter(public_id=campaign).first()
        if promotion is None or promotion.display_status() not in ('RUNNING', 'SCHEDULED', 'PAUSED'):
            return Response({'detail': "This promotion has nothing running or scheduled."},
                            status=status.HTTP_404_NOT_FOUND)
        ended = promotion.discounts.filter(removed_at__isnull=True).count()
        try:
            if promotion.has_started():
                end_promotion(user=request.user, promotion=promotion, request=request)
            else:
                cancel_promotion(user=request.user, promotion=promotion, request=request)
        except PromotionError as exc:
            return Response(exc.as_response(), status=status.HTTP_400_BAD_REQUEST)
        return Response({'campaign': str(campaign), 'ended': ended}, status=status.HTTP_200_OK)


class AdminPromotionViewSet(PublicIdLookupMixin, viewsets.GenericViewSet):
    """SuperAdmin management of promotions.

    GET    admin/promotions                 list (?status=RUNNING|SCHEDULED|PAUSED|ENDED|CANCELLED|CURRENT|PAST)
    POST   admin/promotions                 create
    GET    admin/promotions/{id}            one promotion with its history
    PATCH  admin/promotions/{id}            edit terms, dates, label and/or packages
    POST   admin/promotions/{id}/pause      pause (running or scheduled)
    POST   admin/promotions/{id}/resume     resume a paused promotion
    POST   admin/promotions/{id}/start-now  start a scheduled promotion now
    POST   admin/promotions/{id}/end        end a promotion that has started
    POST   admin/promotions/{id}/cancel     cancel a promotion that hasn't started

    The rules live in promotion_services; each action is allowed only in
    the states listed in the promotion's `actions`.
    """
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    serializer_class = PromotionSerializer
    pagination_class = AdminPricePagination

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Promotion.objects.none()
        from django.db.models import Prefetch
        from .models import PromotionChange
        queryset = Promotion.objects.select_related('created_by').prefetch_related(
            Prefetch('discounts', queryset=PackageDiscount.objects.select_related('price')),
            Prefetch('changes', queryset=PromotionChange.objects.select_related('user')),
        )
        state = (self.request.query_params.get('status') or '').upper()
        now = timezone.now()
        live = Q(state__in=[Promotion.ACTIVE, Promotion.PAUSED], ends_at__gt=now)
        if state == 'RUNNING':
            queryset = queryset.filter(live, state=Promotion.ACTIVE, starts_at__lte=now)
        elif state == 'SCHEDULED':
            queryset = queryset.filter(live, state=Promotion.ACTIVE, starts_at__gt=now)
        elif state == 'PAUSED':
            queryset = queryset.filter(live, state=Promotion.PAUSED)
        elif state == 'CANCELLED':
            queryset = queryset.filter(state=Promotion.CANCELLED)
        elif state == 'ENDED':
            queryset = queryset.filter(Q(state=Promotion.ENDED) | Q(state__in=[Promotion.ACTIVE, Promotion.PAUSED], ends_at__lte=now))
        elif state == 'CURRENT':
            queryset = queryset.filter(live)
        elif state == 'PAST':
            queryset = queryset.exclude(live)
        return queryset.order_by('-starts_at', '-created_at')

    def list(self, request):
        page = self.paginate_queryset(self.get_queryset())
        return self.get_paginated_response(self.get_serializer(page, many=True).data)

    def retrieve(self, request, id=None):
        return Response(self.get_serializer(self.get_object()).data)

    def _fresh(self, promotion):
        return self.get_serializer(self.get_queryset().get(pk=promotion.pk)).data

    @staticmethod
    def _terms(data):
        return {f: data[f] for f in ('label', 'discount_type', 'percent_off', 'amount_off', 'starts_at', 'ends_at')
                if f in data}

    def create(self, request):
        from .promotion_services import PromotionError, create_promotion
        serializer = PromotionWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        terms = {'label': '', 'percent_off': None, 'amount_off': None, **self._terms(data)}
        try:
            promotion = create_promotion(user=request.user, terms=terms, prices=data.get('prices'),
                                         scope=data.get('scope'), request=request)
        except PromotionError as exc:
            return Response(exc.as_response(), status=status.HTTP_400_BAD_REQUEST)
        return Response(self._fresh(promotion), status=status.HTTP_201_CREATED)

    def partial_update(self, request, id=None):
        from .promotion_services import PromotionError, edit_promotion
        promotion = self.get_object()
        serializer = PromotionWriteSerializer(promotion, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            promotion, changed = edit_promotion(
                user=request.user, promotion=promotion, terms=self._terms(data),
                prices=data.get('prices'), scope=data.get('scope'), request=request,
            )
        except PromotionError as exc:
            return Response(exc.as_response(), status=status.HTTP_400_BAD_REQUEST)
        body = self._fresh(promotion)
        body['changed'] = changed
        return Response(body)

    def _act(self, request, func):
        from .promotion_services import PromotionError
        promotion = self.get_object()
        try:
            promotion = func(user=request.user, promotion=promotion, request=request)
        except PromotionError as exc:
            return Response(exc.as_response(), status=status.HTTP_400_BAD_REQUEST)
        return Response(self._fresh(promotion))

    @action(detail=True, methods=['post'])
    def pause(self, request, id=None):
        from .promotion_services import pause_promotion
        return self._act(request, pause_promotion)

    @action(detail=True, methods=['post'])
    def resume(self, request, id=None):
        from .promotion_services import resume_promotion
        return self._act(request, resume_promotion)

    @action(detail=True, methods=['post'], url_path='start-now')
    def start_now(self, request, id=None):
        from .promotion_services import start_promotion_now
        return self._act(request, start_promotion_now)

    @action(detail=True, methods=['post'])
    def end(self, request, id=None):
        from .promotion_services import end_promotion
        return self._act(request, end_promotion)

    @action(detail=True, methods=['post'])
    def cancel(self, request, id=None):
        from .promotion_services import cancel_promotion
        return self._act(request, cancel_promotion)


class AdminPaymentViewSet(PublicIdLookupMixin, viewsets.ReadOnlyModelViewSet):
    """Admin/SuperAdmin-only visibility over ALL payments (unlike the
    user-facing PaymentViewSet above, which is scoped to request.user's own
    payments) - manual refund and Stripe-verified reconciliation actions live here."""
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]
    serializer_class = PaymentSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Payment.objects.none()
        return Payment.objects.all().order_by('-created_at')

    @action(detail=True, methods=['post'])
    def reconcile(self, request, id=None):
        payment = self.get_object()
        if payment.status not in {'PENDING', 'SUCCEEDED'}:
            return Response(
                {'error': f'Cannot reconcile a payment with status {payment.status}.'},
                status=status.HTTP_409_CONFLICT,
            )

        stripe.api_key = settings.STRIPE_SECRET_KEY
        try:
            intent = stripe.PaymentIntent.retrieve(payment.stripe_payment_intent_id)
        except stripe.error.StripeError:
            logger.exception(
                "Failed to retrieve PaymentIntent %s during admin reconciliation",
                payment.stripe_payment_intent_id,
            )
            return Response(
                {'error': 'Could not verify this payment with Stripe. Please retry later.'},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        if intent.get('status') != 'succeeded':
            return Response(
                {'error': f'Stripe reports this payment as {intent.get("status", "unknown")}; no changes were made.'},
                status=status.HTTP_409_CONFLICT,
            )

        expected_amount = int(payment.amount * 100)
        if intent.get('amount_received', intent.get('amount')) != expected_amount:
            return Response(
                {'error': 'The amount confirmed by Stripe does not match the recorded payment; no changes were made.'},
                status=status.HTTP_409_CONFLICT,
            )

        stripe_customer_id = intent.get('customer')
        if isinstance(stripe_customer_id, dict):
            stripe_customer_id = stripe_customer_id.get('id')
        if stripe_customer_id != payment.customer.stripe_customer_id:
            return Response(
                {'error': 'The Stripe customer does not match the recorded payment; no changes were made.'},
                status=status.HTTP_409_CONFLICT,
            )

        if intent.get('currency', '').lower() != payment.currency.lower():
            return Response(
                {'error': 'The currency confirmed by Stripe does not match the recorded payment; no changes were made.'},
                status=status.HTTP_409_CONFLICT,
            )

        result = StripeService().handle_payment_succeeded(intent)
        payment.refresh_from_db()
        if result is None or payment.status != 'SUCCEEDED':
            return Response(
                {'error': 'Stripe confirmed payment, but MeritLense could not finish reconciliation. Please contact support.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        invoice = Invoice.objects.filter(stripe_payment_intent=payment).first()
        return Response({
            'payment': self.get_serializer(payment).data,
            'invoice_id': str(invoice.public_id) if invoice else None,
        })

    @action(detail=True, methods=['post'])
    def refund(self, request, id=None):
        payment = self.get_object()
        serializer = RefundPaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            from .refund_services import RefundService
            RefundService.refund_payment(
                payment=payment, actor=request.user,
                override_reason_code=serializer.validated_data.get('override_reason_code'),
            )
        except (stripe.error.StripeError, ValueError) as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(PaymentSerializer(payment).data)


class AdminDealRecordViewSet(PublicIdLookupMixin, viewsets.ModelViewSet):
    """SuperAdmin-only CRUD for negotiated Custom Enterprise/Starter/Trial
    deals ("How Custom / Per Agreement Works" memo). SuperAdmin-only for
    the same reason as AdminPriceViewSet and CreateAdminView - defining a
    company's negotiated entitlements is at least as sensitive as either.

    No in-place immutability enforcement on financial fields: unlike Price
    (which has a live Stripe object to keep in sync), a DealRecord is our
    own record - "changes require a new signed Addendum" is a process rule
    Ops must follow, not something the system can verify since addendum
    content itself isn't stored. Every write is audit-logged instead.
    """
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    serializer_class = DealRecordSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return DealRecord.objects.none()
        return DealRecord.objects.select_related('company', 'price').order_by('-created_at')

    def perform_create(self, serializer):
        deal = serializer.save(created_by=self.request.user)
        AuditLogService.log(
            user=self.request.user,
            action='DEAL_RECORD_CREATED',
            category=AuditLogCategory.SUBSCRIPTION,
            description=f"Deal Record created: {deal.company.name} ({deal.deal_type})",
            resource=deal,
            data={'deal_type': deal.deal_type, 'slot_grant': deal.slot_grant, 'points_grant': deal.points_grant},
            request=self.request,
        )

    def perform_update(self, serializer):
        deal = serializer.save()
        AuditLogService.log(
            user=self.request.user,
            action='DEAL_RECORD_UPDATED',
            category=AuditLogCategory.SUBSCRIPTION,
            description=f"Deal Record updated: {deal.company.name} ({deal.deal_type})",
            resource=deal,
            data={'changes': list(serializer.validated_data.keys())},
            request=self.request,
        )


class PackageRequestViewSet(PublicIdLookupMixin, viewsets.ReadOnlyModelViewSet):
    """B2B-facing: a company admin submits a Starter/Enterprise ask and can
    see their own company's requests and their decisions. No update/delete
    - a submitted request is reviewed by a SuperAdmin (AdminPackageRequestViewSet),
    never edited by the requester after the fact."""
    permission_classes = [IsAuthenticated, (IsB2BUser | IsB2BTeamMember), RequireSetPayment]
    serializer_class = PackageRequestSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return PackageRequest.objects.none()
        company = get_user_company(self.request.user)
        if not company:
            return PackageRequest.objects.none()
        return PackageRequest.objects.filter(company=company).select_related(
            'company', 'requested_by', 'reviewed_by', 'deal_record'
        ).order_by('-created_at')

    def create(self, request):
        company = get_user_company(request.user)
        if not company:
            return Response({'error': 'No company found for this account.'}, status=status.HTTP_400_BAD_REQUEST)

        serializer = PackageRequestCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        package_request = PackageRequestService.submit(
            company=company,
            requested_by=request.user,
            **serializer.validated_data,
        )
        return Response(PackageRequestSerializer(package_request).data, status=status.HTTP_201_CREATED)


class AdminPackageRequestViewSet(PublicIdLookupMixin, viewsets.ReadOnlyModelViewSet):
    """SuperAdmin-only review queue for Starter/Enterprise requests - same
    sensitivity precedent as AdminDealRecordViewSet. Approving one sends a
    Stripe Payment Link for the SuperAdmin's agreed terms; the real
    DealRecord is only created once Stripe confirms payment (see
    PackageRequestService.activate_after_payment)."""
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    serializer_class = PackageRequestSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return PackageRequest.objects.none()
        queryset = PackageRequest.objects.select_related(
            'company', 'requested_by', 'reviewed_by', 'deal_record'
        ).order_by('-created_at')
        status_filter = self.request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(status__iexact=status_filter)
        return queryset

    @action(detail=True, methods=['post'])
    def approve(self, request, id=None):
        package_request = self.get_object()
        serializer = PackageRequestApproveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            package_request = PackageRequestService.approve(
                package_request=package_request, actor=request.user, **serializer.validated_data,
            )
        except PackageRequestError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(PackageRequestSerializer(package_request).data)

    @action(detail=True, methods=['post'])
    def deny(self, request, id=None):
        package_request = self.get_object()
        serializer = PackageRequestDenySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            package_request = PackageRequestService.deny(
                package_request=package_request, actor=request.user, **serializer.validated_data,
            )
        except PackageRequestError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(PackageRequestSerializer(package_request).data)

    @action(detail=True, methods=['post'], url_path='confirm-bank-transfer')
    def confirm_bank_transfer(self, request, id=None):
        """The manual counterpart to Pay Online's automatic Stripe-webhook
        confirmation - for a company that paid an approved request by bank
        transfer instead. No automatic bank reconciliation exists; a
        SuperAdmin/Ops user confirms it here once the transfer is verified."""
        package_request = self.get_object()
        serializer = PackageRequestConfirmBankTransferSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        payment_date = serializer.validated_data.get('payment_date')
        if payment_date is not None:
            payment_date = timezone.make_aware(timezone.datetime.combine(payment_date, timezone.datetime.min.time()))

        try:
            package_request = PackageRequestService.confirm_bank_transfer(
                package_request=package_request, actor=request.user,
                payment_date=payment_date, note=serializer.validated_data.get('note', ''),
            )
        except PackageRequestError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(PackageRequestSerializer(package_request).data)


class AdminPackageBalanceViewSet(PublicIdLookupMixin, viewsets.ReadOnlyModelViewSet):
    """SuperAdmin-only visibility and manual correction of any Slots/Points
    balance - same sensitivity precedent as AdminPriceViewSet/
    AdminDealRecordViewSet/CreateAdminView, since this directly manipulates
    a customer's paid-for balance."""
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    serializer_class = PackageBalanceSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return PackageBalance.objects.none()
        return PackageBalance.objects.all().order_by('-updated_at')

    @action(detail=True, methods=['post'])
    def adjust(self, request, id=None):
        balance = self.get_object()
        serializer = AdjustBalanceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            from .entitlement_services import EntitlementService
            EntitlementService.admin_adjust_balance(
                balance=balance, delta=serializer.validated_data['delta'],
                reason=serializer.validated_data['reason'], actor=request.user,
            )
        except ValueError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        AuditLogService.log(
            user=request.user,
            action='BALANCE_ADJUSTED',
            category=AuditLogCategory.SUBSCRIPTION,
            description=f"Balance manually adjusted: {balance}",
            resource=balance,
            data={'delta': serializer.validated_data['delta'], 'reason': serializer.validated_data['reason']},
            request=request,
        )
        return Response(PackageBalanceSerializer(balance).data)


class AdminSubscriptionPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 100


class AdminSubscriptionViewSet(PublicIdLookupMixin, viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]
    serializer_class = SubscriptionSerializer
    pagination_class = AdminSubscriptionPagination

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Subscription.objects.none()

        queryset = Subscription.objects.select_related('user', 'company', 'stripe_price').all()

        status_filter = self.request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(status__iexact=status_filter)

        search = self.request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(user__email__icontains=search) |
                Q(user__first_name__icontains=search) |
                Q(user__last_name__icontains=search) |
                Q(company__name__icontains=search)
            )

        return queryset.order_by('-created_at')
    
    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)

        if hasattr(response, 'data') and isinstance(response.data, dict):
            result_count = response.data.get('count', 0)
        elif hasattr(response, 'data'):
            result_count = len(response.data)
        else:
            result_count = 0

        AuditLogService.log(
            user=request.user,
            action='ADMIN_VIEW_ALL_SUBSCRIPTIONS',
            category=AuditLogCategory.SUBSCRIPTION,
            description="Admin viewed all subscriptions",
            data={'count': result_count},
            request=request
        )

        return response
    
    def retrieve(self, request, *args, **kwargs):
        response = super().retrieve(request, *args, **kwargs)
        
        subscription = self.get_object()
        AuditLogService.log(
            user=request.user,
            action='ADMIN_VIEW_SUBSCRIPTION_DETAILS',
            category=AuditLogCategory.SUBSCRIPTION,
            description=f"Admin viewed subscription details for {subscription.user.email}",
            resource=subscription,
            request=request
        )
        
        return response
    
    @action(detail=False, methods=['get'])
    def stats(self, request):
        total_subscriptions = Subscription.objects.count()
        
        active_subscriptions = Subscription.objects.filter(
            Q(status__iexact='active') | Q(status__iexact='trialing')
        ).count()
        
        active_subs = Subscription.objects.filter(
            Q(status__iexact='active') | Q(status__iexact='trialing')
        ).select_related('stripe_price')
        
        monthly_revenue = 0
        by_plan = {}
        plan_details = []
        
        for sub in active_subs:
            if sub.stripe_price and sub.stripe_price.currency.lower() == 'eur':
                plan_name = sub.stripe_price.name if sub.stripe_price else 'Unknown'
                
                by_plan[plan_name] = by_plan.get(plan_name, 0) + 1
                
                if sub.stripe_price.interval in ['MONTH', 'MONTHLY']:
                    revenue = float(sub.stripe_price.unit_amount) * sub.quantity
                elif sub.stripe_price.interval in ['YEAR', 'YEARLY']:
                    revenue = (float(sub.stripe_price.unit_amount) / 12) * sub.quantity
                elif sub.stripe_price.interval in ['QUARTER', 'QUARTERLY']:
                    revenue = (float(sub.stripe_price.unit_amount) / 3) * sub.quantity
                else:
                    revenue = float(sub.stripe_price.unit_amount) * sub.quantity
                
                monthly_revenue += revenue
                
                plan_details.append({
                    'plan_name': plan_name,
                    'user_email': sub.user.email,
                    'revenue_contribution': revenue
                })
        
        recent_expiring = Subscription.objects.filter(
            Q(status__iexact='active') | Q(status__iexact='trialing'),
            current_period_end__lte=timezone.now() + timezone.timedelta(days=7)
        ).count()
        
        stats_data = {
            'total_subscriptions': total_subscriptions,
            'active_subscriptions': active_subscriptions,
            'monthly_revenue': round(monthly_revenue, 2),
            'by_plan': by_plan,
            'recent_expiring': recent_expiring
        }
        
        AuditLogService.log(
            user=request.user,
            action='ADMIN_VIEW_SUBSCRIPTION_STATS',
            category=AuditLogCategory.SUBSCRIPTION,
            description="Admin viewed subscription statistics",
            data={
                'total_subscriptions': total_subscriptions,
                'active_subscriptions': active_subscriptions,
                'monthly_revenue': round(monthly_revenue, 2),
                'recent_expiring': recent_expiring,
                'plan_details': plan_details[:10]
            },
            request=request
        )
        
        return Response(stats_data)


class PaymentViewSet(PublicIdLookupMixin, viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated, RequireSetPayment]
    serializer_class = PaymentSerializer
    
    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Payment.objects.none()
        return Payment.objects.filter(user=self.request.user)
    
    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        
        AuditLogService.log(
            user=request.user,
            action='VIEW_PAYMENTS_LIST',
            category=AuditLogCategory.PAYMENT,
            description="Payments history viewed",
            data={'count': len(response.data) if hasattr(response, 'data') else 0},
            request=request
        )
        
        return response
    
    def retrieve(self, request, *args, **kwargs):
        response = super().retrieve(request, *args, **kwargs)
        
        payment = self.get_object()
        AuditLogService.log(
            user=request.user,
            action='VIEW_PAYMENT_DETAILS',
            category=AuditLogCategory.PAYMENT,
            description=f"Payment details viewed: {payment.stripe_payment_intent_id}",
            resource=payment,
            data={'amount': float(payment.amount), 'status': payment.status},
            request=request
        )
        
        return response
    
    @action(detail=False, methods=['post'])
    def create_payment_intent(self, request):
        serializer = CreatePaymentIntentSerializer(data=request.data)
        if serializer.is_valid():
            service = StripeService()
            try:
                result = service.create_payment_intent(
                    request.user,
                    serializer.validated_data.get('amount'),
                    serializer.validated_data.get('price_id'),
                    serializer.validated_data.get('currency', 'eur')
                )
            except PaymentIntentInitializationError as exc:
                return Response(
                    {'error': str(exc)},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            if result:
                AuditLogService.log(
                    user=request.user,
                    action='CREATE_PAYMENT_INTENT',
                    category=AuditLogCategory.PAYMENT,
                    description=f"Payment intent created: {result['payment_intent_id']}",
                    data={
                        'amount': float(serializer.validated_data.get('amount', 0)),
                        'price_id': serializer.validated_data.get('price_id'),
                        'currency': serializer.validated_data.get('currency', 'eur')
                    },
                    request=request
                )
                
                return Response({
                    'client_secret': result['client_secret'],
                    'payment_intent_id': result['payment_intent_id'],
                    'payment': PaymentSerializer(result['payment']).data
                })
            
            return Response(
                {'error': 'Could not create payment intent'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class InvoicePdfDownloadMixin:
    """Shared "download-pdf" action for InvoiceViewSet/AdminInvoiceViewSet -
    serves the locally-rendered PDF (see api/payments/invoice_services.py)
    directly when already generated, else rebuilds it from the invoice's
    stored render snapshot rather than failing outright."""

    @action(detail=True, methods=["get"], url_path="download-pdf")
    def download_pdf(self, request, id=None):
        from .invoice_services import InvoicePdfError, render_existing_invoice_pdf

        invoice = self.get_object()
        filename = f"{invoice.number or invoice.stripe_invoice_id}.pdf"

        if invoice.local_pdf_file and invoice.local_pdf_file.storage.exists(invoice.local_pdf_file.name):
            invoice.local_pdf_file.open("rb")
            return FileResponse(
                invoice.local_pdf_file,
                content_type="application/pdf",
                as_attachment=True,
                filename=filename,
            )

        try:
            pdf_bytes, _pdf_hash = render_existing_invoice_pdf(invoice)
        except InvoicePdfError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)

        pdf_stream = BytesIO(pdf_bytes)
        pdf_stream.seek(0)
        return FileResponse(
            pdf_stream,
            content_type="application/pdf",
            as_attachment=True,
            filename=filename,
        )


class InvoiceViewSet(InvoicePdfDownloadMixin, PublicIdLookupMixin, viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated, RequireSetPayment]
    serializer_class = InvoiceSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Invoice.objects.none()

        user = self.request.user
        
        if user.role in [Roles.SUPERADMIN, Roles.ADMIN]:
            return Invoice.objects.all()
        
        if user.role == Roles.B2C:
            return Invoice.objects.filter(user=user)
        
        if user.role == Roles.B2B and hasattr(user, 'company_profile'):
            company = user.company_profile.company
            company_users = User.objects.filter(
                Q(company=company) |
                Q(managed_company=company)
            )
            return Invoice.objects.filter(user__in=company_users)
        
        if user.role == Roles.B2B_TEAM_MEMBER and hasattr(user, 'team_member_profile'):
            company = user.team_member_profile.company
            company_users = User.objects.filter(
                Q(company=company) |
                Q(managed_company=company)
            )
            return Invoice.objects.filter(user__in=company_users)
        
        return Invoice.objects.none()
    
    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        
        AuditLogService.log(
            user=request.user,
            action='VIEW_INVOICES_LIST',
            category=AuditLogCategory.BILLING,
            description="Invoices list viewed",
            data={'count': len(response.data) if hasattr(response, 'data') else 0},
            request=request
        )
        
        return response
    
    def retrieve(self, request, *args, **kwargs):
        response = super().retrieve(request, *args, **kwargs)
        
        invoice = self.get_object()
        AuditLogService.log(
            user=request.user,
            action='VIEW_INVOICE_DETAILS',
            category=AuditLogCategory.BILLING,
            description=f"Invoice details viewed: {invoice.number}",
            resource=invoice,
            data={'amount': float(invoice.amount_due), 'status': invoice.status},
            request=request
        )
        
        return response


class AdminInvoiceViewSet(InvoicePdfDownloadMixin, PublicIdLookupMixin, viewsets.ReadOnlyModelViewSet):
    """Admin/SuperAdmin-only visibility over ALL invoices, with search/status
    filtering and a manual "send to customer" action - the user-facing
    InvoiceViewSet above only ever shows a customer their own invoices, and
    has no send action. Invoice PDFs are generated locally (see
    api/payments/invoice_services.py) at payment time, falling back to
    Stripe's own hosted/generated PDF (Invoice.invoice_pdf /
    hosted_invoice_url) only for invoices that predate this feature and
    haven't been backfilled yet (see the generate_invoice_pdfs management
    command)."""
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]
    serializer_class = AdminInvoiceSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Invoice.objects.none()

        queryset = Invoice.objects.select_related(
            'user', 'referral_commission__influencer',
        ).order_by('-created_at')

        search = self.request.query_params.get('search', '').strip()
        if search:
            queryset = queryset.filter(
                Q(user__email__icontains=search) |
                Q(user__first_name__icontains=search) |
                Q(user__last_name__icontains=search) |
                Q(number__icontains=search) |
                Q(stripe_invoice_id__icontains=search)
            )

        status_filter = self.request.query_params.get('status', '').strip()
        if status_filter:
            queryset = queryset.filter(status=status_filter)

        # Paid-date period, used by the finance report (YYYY-MM-DD, inclusive).
        from django.utils.dateparse import parse_date
        paid_from = parse_date(self.request.query_params.get('paid_from', '') or '')
        paid_to = parse_date(self.request.query_params.get('paid_to', '') or '')
        if paid_from:
            queryset = queryset.filter(paid_at__date__gte=paid_from)
        if paid_to:
            queryset = queryset.filter(paid_at__date__lte=paid_to)

        return queryset

    @action(detail=False, methods=['get'], url_path='finance-report')
    def finance_report(self, request):
        """CSV of paid invoices: package price, customer discount, amount
        collected (excl. VAT) and the referral commission on each - the same
        figures as the influencer statements."""
        import csv
        import io
        from decimal import Decimal
        from .discount_services import invoice_amounts
        from .serializers import invoice_referral_commission

        invoices = self.get_queryset().filter(status=InvoiceStatus.PAID).order_by('paid_at')
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow([
            'Invoice', 'Paid on', 'Customer', 'Email', 'Currency',
            'Package price', 'Customer discount', 'Discount name', 'Amount collected (excl. VAT)', 'VAT',
            'Referral partner', 'Customer type', 'Commission rate %', 'Commission', 'Commission status',
        ])
        totals = {'list': Decimal('0'), 'discount': Decimal('0'), 'collected': Decimal('0'), 'commission': Decimal('0')}
        for invoice in invoices:
            amounts = invoice_amounts(invoice)
            commission = invoice_referral_commission(invoice) or {}
            totals['list'] += amounts['list_amount']
            totals['discount'] += amounts['discount_amount']
            totals['collected'] += amounts['collected_amount']
            totals['commission'] += Decimal(commission.get('amount') or '0')
            writer.writerow([
                invoice.number or invoice.stripe_invoice_id,
                invoice.paid_at.date().isoformat() if invoice.paid_at else '',
                invoice.user.get_full_name(), invoice.user.email, invoice.currency.upper(),
                amounts['list_amount'], amounts['discount_amount'], amounts['discount_label'],
                amounts['collected_amount'], '0.00',
                commission.get('influencer_code', ''), commission.get('customer_type', ''),
                commission.get('rate', ''), commission.get('amount', ''), commission.get('status', ''),
            ])
        writer.writerow([
            'Total', '', '', '', '', totals['list'], totals['discount'], '', totals['collected'], '0.00',
            '', '', '', totals['commission'], '',
        ])
        import re
        period = '_'.join(
            re.sub(r'[^0-9-]', '', request.query_params.get(key, ''))[:10] for key in ('paid_from', 'paid_to')
        ).strip('_') or 'all'
        response = HttpResponse(out.getvalue(), content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="meritlense-finance-report-{period}.csv"'
        return response

    @action(detail=True, methods=['post'])
    def send(self, request, id=None):
        invoice = self.get_object()
        pdf_link = (
            (invoice.local_pdf_file.url if invoice.local_pdf_file else None)
            or invoice.invoice_pdf
            or invoice.hosted_invoice_url
        )
        if not pdf_link:
            return Response(
                {'error': 'This invoice has no PDF or hosted link yet - it may still be pending from Stripe.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from api.accounts.utils import safe_send_mail
        from .short_links import email_button_html, short_url

        reference = invoice.number or invoice.stripe_invoice_id
        attachments = invoice_pdf_email_attachments(invoice)
        is_payable = invoice.status in (InvoiceStatus.OPEN, InvoiceStatus.DRAFT) and bool(invoice.hosted_invoice_url)
        # A local PDF's .url is a server-relative path an email client can't
        # open - the PDF is attached instead, so only absolute links are shown.
        link = invoice.hosted_invoice_url if is_payable else pdf_link
        link = short_url(link, purpose="invoice_payment" if is_payable else "invoice_view") if link.startswith("http") else ""
        from api.core.email_i18n import ARABIC, INVOICE_STATUS_AR, SIGNATURE, user_language

        if user_language(invoice.user) == ARABIC:
            name = invoice.user.get_full_name()
            label = "ادفع الآن" if is_payable else "عرض الفاتورة"
            status_ar = INVOICE_STATUS_AR.get(invoice.status, invoice.get_status_display())
            amount = f"{invoice.amount_due} {invoice.currency.upper()}"
            attached = " مرفق نسخة PDF منها." if attachments else ""
            ar_link_line = f"{'الدفع عبر الإنترنت' if is_payable else 'عرض الفاتورة'}: {link}\n" if link else ""
            ar_message = f"""مرحبًا {name}،

فاتورتك من MeritLense جاهزة.{attached}

المبلغ المستحق: {amount}
الحالة: {status_ar}
{ar_link_line}
إذا كانت لديك أي أسئلة حول هذه الفاتورة، يمكنك الرد على هذه الرسالة أو التواصل معنا عبر info@meritlense.com.

{SIGNATURE[ARABIC]}
"""
            ar_html = email_button_html(
                greeting=f"مرحبًا {name}،",
                paragraphs=[
                    f"فاتورتك رقم {reference} من MeritLense جاهزة.{attached}",
                    f"المبلغ المستحق: {amount} · الحالة: {status_ar}",
                ],
                button_label=label,
                button_url=link,
                icon="💳" if is_payable else "📄",
                footer_lines=[
                    "إذا كانت لديك أي أسئلة حول هذه الفاتورة، يمكنك الرد على هذه الرسالة أو التواصل معنا عبر info@meritlense.com.",
                    "",
                    *SIGNATURE[ARABIC].split("\n"),
                ],
                language=ARABIC,
            ) if link else None
            safe_send_mail(f"فاتورتك من MeritLense رقم {reference}", ar_message, [invoice.user.email], action="billing",
                           attachments=attachments, html_message=ar_html)
            AuditLogService.log(
                user=request.user,
                action='INVOICE_SENT',
                category=AuditLogCategory.BILLING,
                description=f"Invoice {reference} sent to {invoice.user.email}",
                resource=invoice,
                data={'recipient': invoice.user.email},
                request=request,
            )
            return Response({'message': f'Invoice sent to {invoice.user.email}.'})

        button_label = "Pay now" if is_payable else "View invoice"
        link_line = f"{'Pay online' if is_payable else 'View invoice'}: {link}\n" if link else ""
        subject = f"Your MeritLense invoice {reference}"
        message = f"""Hello {invoice.user.get_full_name()},

Your invoice from MeritLense is ready.{" A PDF copy is attached." if attachments else ""}

Amount due: {invoice.amount_due} {invoice.currency.upper()}
Status: {invoice.get_status_display()}
{link_line}
If you have any questions about this invoice, reply to this email
or contact us at info@meritlense.com.

Best regards,
MeritLense Team
"""
        html_message = email_button_html(
            greeting=f"Hello {invoice.user.get_full_name()},",
            paragraphs=[
                f"Your invoice {reference} from MeritLense is ready." + (" A PDF copy is attached." if attachments else ""),
                f"Amount due: {invoice.amount_due} {invoice.currency.upper()} · Status: {invoice.get_status_display()}",
            ],
            button_label=button_label,
            button_url=link,
            icon="💳" if is_payable else "📄",
            footer_lines=[
                "If you have any questions about this invoice, reply to this email or contact us at info@meritlense.com.",
                "",
                "Best regards,",
                "MeritLense Team",
            ],
        ) if link else None
        safe_send_mail(subject, message, [invoice.user.email], action="billing", attachments=attachments, html_message=html_message)

        AuditLogService.log(
            user=request.user,
            action='INVOICE_SENT',
            category=AuditLogCategory.BILLING,
            description=f"Invoice {reference} sent to {invoice.user.email}",
            resource=invoice,
            data={'recipient': invoice.user.email},
            request=request,
        )

        return Response({'message': f'Invoice sent to {invoice.user.email}.'})


import logging
logger = logging.getLogger(__name__)

@method_decorator(csrf_exempt, name='dispatch')
class StripeWebhookView(viewsets.GenericViewSet):
    permission_classes = [AllowAny]
    
    def post(self, request):
        payload = request.body
        sig_header = request.META.get('HTTP_STRIPE_SIGNATURE')
        
        logger.info(f"Received webhook with signature: {sig_header}")
        
        if not sig_header:
            logger.error("No signature header found")
            return HttpResponse(status=400)
        
        try:
            # The same endpoint URL can be registered twice in the Stripe
            # dashboard - once under Live mode, once under Test mode - each
            # with its own signing secret. construct_event() only verifies
            # against one secret at a time, so a Test Mode event is tried
            # against STRIPE_WEBHOOK_SECRET_TEST (if configured) before
            # giving up, rather than always failing signature verification
            # whenever the primary secret happens to be the other mode's.
            try:
                event = stripe.Webhook.construct_event(
                    payload, sig_header, settings.STRIPE_WEBHOOK_SECRET
                )
            except stripe.error.SignatureVerificationError:
                if not settings.STRIPE_WEBHOOK_SECRET_TEST:
                    raise
                event = stripe.Webhook.construct_event(
                    payload, sig_header, settings.STRIPE_WEBHOOK_SECRET_TEST
                )

            logger.info(f"Webhook verified: {event['type']}")

            # Stripe explicitly documents that a webhook may be delivered
            # more than once for the same event (retries, manual replays) -
            # handlers like EntitlementService.reset_b2b_balances() reset a
            # balance to the full grant amount unconditionally, so
            # reprocessing the same event would wipe out whatever was
            # already consumed since the first delivery. get_or_create is
            # the atomic check-and-insert; only a genuinely new event
            # proceeds to handle_webhook_event.
            processed_event, created = ProcessedStripeEvent.objects.get_or_create(
                stripe_event_id=event['id'],
                defaults={'event_type': event['type']},
            )
            if not created:
                logger.info(f"Skipping already-processed webhook event: {event['id']} ({event['type']})")
                return JsonResponse({'received': True, 'type': event['type'], 'duplicate': True})

            try:
                service = StripeService()
                result = service.handle_webhook_event(event)
            except Exception:
                # A genuine processing failure must not be mistaken for an
                # already-handled duplicate - remove the marker so Stripe's
                # automatic retry actually reprocesses this event, then let
                # the existing outer except Exception below log/500 it.
                processed_event.delete()
                raise

            AuditLogService.log_system(
                action='STRIPE_WEBHOOK_RECEIVED',
                category=AuditLogCategory.SYSTEM,
                description=f"Stripe webhook received: {event['type']}",
                data={
                    'event_type': event['type'],
                    'event_id': event['id'],
                    'result': 'handled' if result else 'unhandled'
                },
                severity=AuditLogSeverity.INFO
            )
            
            if result is not None:
                return JsonResponse({'received': True, 'type': event['type']})
            else:
                logger.warning(f"Unhandled event type: {event['type']}")
                return JsonResponse({'received': True, 'type': event['type']})
                
        except ValueError as e:
            logger.error(f"Invalid payload: {e}")
            
            AuditLogService.log_system(
                action='STRIPE_WEBHOOK_ERROR',
                category=AuditLogCategory.SYSTEM,
                description=f"Invalid webhook payload: {str(e)}",
                severity=AuditLogSeverity.ERROR
            )
            
            return HttpResponse(status=400)
        except stripe.error.SignatureVerificationError as e:
            logger.error(f"Invalid signature: {e}")
            
            AuditLogService.log_system(
                action='STRIPE_WEBHOOK_ERROR',
                category=AuditLogCategory.SYSTEM,
                description=f"Invalid webhook signature: {str(e)}",
                severity=AuditLogSeverity.ERROR
            )
            
            return HttpResponse(status=400)
        except Exception as e:
            logger.error(f"Unexpected error: {e}")
            
            AuditLogService.log_system(
                action='STRIPE_WEBHOOK_ERROR',
                category=AuditLogCategory.SYSTEM,
                description=f"Unexpected webhook error: {str(e)}",
                severity=AuditLogSeverity.CRITICAL
            )
            
            return HttpResponse(status=500)



@api_view(['GET'])
@permission_classes([IsAuthenticated, RequireSetPayment])
def debug_subscription_data(request):
    """Debug endpoint to see raw subscription data"""
    user = request.user
    subscriptions = Subscription.objects.filter(user=user).select_related('stripe_price')
    
    data = []
    for sub in subscriptions:
        data.append({
            'id': str(sub.public_id),
            'stripe_price_id': sub.stripe_price_id,
            'stripe_price': {
                'id': str(sub.stripe_price.public_id) if sub.stripe_price else None,
                'name': sub.stripe_price.name if sub.stripe_price else None,
                'unit_amount': str(sub.stripe_price.unit_amount) if sub.stripe_price else None,
                'currency': sub.stripe_price.currency if sub.stripe_price else None,
                'interval': sub.stripe_price.interval if sub.stripe_price else None,
            } if sub.stripe_price else None,
            'status': sub.status,
            'current_period_end': sub.current_period_end,
            'serialized': SubscriptionSerializer(sub).data
        })
    
    AuditLogService.log(
        user=request.user,
        action='DEBUG_SUBSCRIPTION_DATA',
        category=AuditLogCategory.SUBSCRIPTION,
        description="Debug subscription data accessed",
        data={'count': len(data)},
        request=request
    )
    
    return Response(data)


@api_view(['POST'])
@permission_classes([IsAuthenticated, RequireSetPayment])
def retry_subscription_payment(request):
    subscription_id = request.data.get('subscription_id')
    
    try:
        subscription = get_by_identifier(
            Subscription.objects.filter(user=request.user),
            subscription_id,
        )
        
        stripe.api_key = settings.STRIPE_SECRET_KEY
        stripe_sub = stripe.Subscription.retrieve(
            subscription.stripe_subscription_id,
            expand=['latest_invoice']
        )
        
        result = {}
        if stripe_sub.latest_invoice and stripe_sub.latest_invoice.status == 'open':
            invoice = stripe_sub.latest_invoice
            result = {
                'requires_action': True,
                'hosted_invoice_url': invoice.hosted_invoice_url,
                'invoice_id': invoice.id
            }
            
            AuditLogService.log(
                user=request.user,
                action='RETRY_SUBSCRIPTION_PAYMENT',
                category=AuditLogCategory.PAYMENT,
                description=f"Payment retry initiated for subscription {subscription_id}",
                resource=subscription,
                data={'invoice_id': invoice.id},
                request=request
            )
        else:
            result = {
                'requires_action': False,
                'message': 'No action needed'
            }
        
        return Response(result)
            
    except Subscription.DoesNotExist:
        return Response({'error': 'Subscription not found'}, status=404)
    except Exception as e:
        return Response({'error': str(e)}, status=400)


@api_view(['GET'])
@permission_classes([IsAuthenticated, RequireSetPayment])
def debug_subscription_payment(request):
    user = request.user
    subscriptions = Subscription.objects.filter(user=user)
    
    results = []
    for sub in subscriptions:
        if not sub.stripe_subscription_id:
            continue
        stripe.api_key = settings.STRIPE_SECRET_KEY
        records_only = {
            'subscription_id': str(sub.public_id),
            'stripe_status': (sub.status or '').lower() or None,
            'invoice_status': None,
            'payment_intent_status': None,
            'payment_intent_last_error': None,
            'hosted_invoice_url': None,
            'from_records': True,
        }
        # Packages bought through an approved package request are not
        # Stripe subscriptions; our own record is the status.
        if sub.stripe_subscription_id.startswith("package_request_"):
            results.append(records_only)
            continue
        # A one-time package purchase is stored as "one_time_<payment intent>":
        # there is no Stripe subscription, so report its payment instead.
        if sub.stripe_subscription_id.startswith("one_time_"):
            intent_id = sub.stripe_subscription_id[len("one_time_"):]
            try:
                intent = stripe.PaymentIntent.retrieve(intent_id)
            except Exception:
                # Same as below: Stripe has no such payment (older or
                # test-mode record), so report our own record.
                logger.exception("Payment check: could not retrieve payment %s", intent_id)
                results.append(records_only)
                continue
            results.append({
                'subscription_id': str(sub.public_id),
                'stripe_status': (sub.status or '').lower() or None,
                'invoice_status': 'paid' if intent.status == 'succeeded' else None,
                'payment_intent_status': intent.status,
                'payment_intent_last_error': intent.last_payment_error,
                'hosted_invoice_url': None,
                'one_time': True,
            })
            continue
        try:
            stripe_sub = stripe.Subscription.retrieve(
                sub.stripe_subscription_id,
                expand=['latest_invoice.payment_intent', 'latest_invoice.payments.data.payment']
            )
        except Exception:
            # Stripe has no such subscription (e.g. an older or test-mode
            # record): report what our own record says, marked as such.
            logger.exception("Payment check: could not retrieve subscription %s", sub.public_id)
            results.append(records_only)
            continue

        invoice = stripe_sub.latest_invoice if hasattr(stripe_sub, 'latest_invoice') else None
        payment_intent = None
        if invoice and hasattr(invoice, 'payment_intent') and invoice.payment_intent:
            payment_intent = invoice.payment_intent
        elif invoice and getattr(invoice, 'payments', None) and invoice.payments.data:
            pi_ref = getattr(invoice.payments.data[0].payment, 'payment_intent', None)
            if isinstance(pi_ref, str):
                payment_intent = stripe.PaymentIntent.retrieve(pi_ref)
            else:
                payment_intent = pi_ref
        
        results.append({
            'subscription_id': str(sub.public_id),
            'stripe_status': stripe_sub.status,
            'invoice_status': invoice.status if invoice else None,
            'payment_intent_status': payment_intent.status if payment_intent else None,
            'payment_intent_last_error': payment_intent.last_payment_error if payment_intent else None,
            'hosted_invoice_url': invoice.hosted_invoice_url if invoice else None,
        })
    
    AuditLogService.log(
        user=request.user,
        action='DEBUG_PAYMENT_DATA',
        category=AuditLogCategory.PAYMENT,
        description="Debug payment data accessed",
        data={'count': len(results)},
        request=request
    )
    
    return Response(results)


@api_view(['POST'])
@permission_classes([IsAuthenticated, RequireSetPayment])
def sync_subscription_status(request):
    subscription_id = request.data.get('subscription_id')
    
    if not subscription_id:
        return Response({'error': 'subscription_id required'}, status=400)
    
    try:
        subscription = get_by_identifier(
            Subscription.objects.filter(user=request.user),
            subscription_id,
        )
        
        stripe.api_key = settings.STRIPE_SECRET_KEY
        stripe_sub = stripe.Subscription.retrieve(
            subscription.stripe_subscription_id,
            expand=['latest_invoice.payment_intent']
        )
        
        old_status = subscription.status

        if subscription.status != stripe_sub.status.upper():
            subscription.status = stripe_sub.status.upper()
            subscription.save()
        
        if hasattr(stripe_sub, 'current_period_start') and stripe_sub.current_period_start:
            subscription.current_period_start = timezone.datetime.fromtimestamp(
                stripe_sub.current_period_start
            )
        if hasattr(stripe_sub, 'current_period_end') and stripe_sub.current_period_end:
            subscription.current_period_end = timezone.datetime.fromtimestamp(
                stripe_sub.current_period_end
            )
        subscription.save()
        
        AuditLogService.log(
            user=request.user,
            action='SYNC_SUBSCRIPTION_STATUS',
            category=AuditLogCategory.SUBSCRIPTION,
            description=f"Subscription status synced from Stripe",
            resource=subscription,
            data={
                'old_status': old_status,
                'new_status': stripe_sub.status,
                'stripe_status': stripe_sub.status
            },
            request=request
        )
        
        return Response({
            'message': 'Subscription synced successfully',
            'old_status': old_status,
            'new_status': stripe_sub.status,
            'stripe_status': stripe_sub.status
        })
        
    except Subscription.DoesNotExist:
        return Response({'error': 'Subscription not found'}, status=404)
    except Exception as e:
        return Response({'error': str(e)}, status=400)


@api_view(['GET'])
@permission_classes([IsAuthenticated, RequireSetPayment])
def check_all_subscriptions(request):
    user = request.user
    subscriptions = Subscription.objects.filter(user=user)
    
    results = []
    for sub in subscriptions:
        try:
            stripe.api_key = settings.STRIPE_SECRET_KEY
            stripe_sub = stripe.Subscription.retrieve(sub.stripe_subscription_id)
            
            results.append({
                'id': str(sub.public_id),
                'db_status': sub.status,
                'stripe_status': stripe_sub.status,
                'stripe_id': sub.stripe_subscription_id,
                'needs_sync': sub.status != stripe_sub.status
            })
        except Exception as e:
            results.append({
                'id': str(sub.public_id),
                'db_status': sub.status,
                'error': str(e)
            })
    
    AuditLogService.log(
        user=request.user,
        action='CHECK_ALL_SUBSCRIPTIONS',
        category=AuditLogCategory.SUBSCRIPTION,
        description="Checked all subscriptions status",
        data={'count': len(results)},
        request=request
    )
    
    return Response(results)


@api_view(['POST'])
@permission_classes([IsAuthenticated, RequireSetPayment])
def sync_all_subscriptions(request):
    """Sync all subscriptions for the current user"""
    user = request.user
    subscriptions = Subscription.objects.filter(user=user)
    
    synced_count = 0
    synced_details = []
    
    for sub in subscriptions:
        try:
            stripe.api_key = settings.STRIPE_SECRET_KEY
            stripe_sub = stripe.Subscription.retrieve(sub.stripe_subscription_id)
            
            old_status = sub.status
            if sub.status != stripe_sub.status.upper():
                sub.status = stripe_sub.status.upper()
                sub.save()
                synced_count += 1
                synced_details.append({
                    'id': str(sub.public_id),
                    'old_status': old_status,
                    'new_status': stripe_sub.status.upper()
                })
        except Exception as e:
            print(f"Error syncing subscription {sub.public_id}: {e}")
    
    AuditLogService.log(
        user=request.user,
        action='SYNC_ALL_SUBSCRIPTIONS',
        category=AuditLogCategory.SUBSCRIPTION,
        description=f"Synced all subscriptions: {synced_count} updated",
        data={
            'synced_count': synced_count,
            'total': subscriptions.count(),
            'synced_details': synced_details
        },
        request=request
    )
    
    return Response({
        'message': f'Synced {synced_count} subscriptions',
        'total': subscriptions.count()
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated, RequireSetPayment])
def spend_points(request):
    from .entitlement_serializers import AddonSpendSerializer
    from .entitlement_services import EntitlementService

    serializer = AddonSpendSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    addon_code = serializer.validated_data['addon_code']

    try:
        balance = EntitlementService.spend_points(user=request.user, addon_code=addon_code, actor=request.user)
    except ValueError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response({
        'addon_code': addon_code,
        'remaining_points': balance.current_balance if balance else None,
    })


def payment_short_link_redirect(request, code):
    """GET /p/<code> - the short link shown in payment and invoice emails.
    Redirects to the stored payment/invoice URL (see short_links.py)."""
    from django.db.models import F
    from django.http import Http404, HttpResponseRedirect
    from django.utils import timezone

    from .models import PaymentShortLink

    link = PaymentShortLink.objects.filter(code=code).first()
    if link is None:
        raise Http404("Link not found")
    PaymentShortLink.objects.filter(pk=link.pk).update(click_count=F("click_count") + 1, last_clicked_at=timezone.now())
    return HttpResponseRedirect(link.target_url)
