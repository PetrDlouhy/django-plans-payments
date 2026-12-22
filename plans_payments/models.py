import json
import logging
import warnings
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import models, transaction
from django.dispatch.dispatcher import receiver
from django.urls import reverse
from django.utils import timezone
from payments import PaymentStatus, PurchasedItem, RedirectNeeded
from payments.models import BasePayment
from payments.signals import status_changed
from plans.base.models import AbstractRecurringUserPlan
from plans.contrib import get_user_language, send_template_email
from plans.models import Order
from plans.signals import account_automatic_renewal

from .signals import renew_token_invalidated
from .views import create_payment_object

logger = logging.getLogger(__name__)


class Payment(BasePayment):
    order: Order = models.ForeignKey(
        "plans.Order",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    transaction_fee: models.DecimalField = models.DecimalField(
        max_digits=9,
        decimal_places=2,
        default=Decimal("0.0"),
    )
    autorenewed_payment: models.BooleanField = models.BooleanField(
        default=False,
    )
    # Nullable so that code which predates the column can still insert payments
    # while a new version is being deployed next to it.
    replace_renew_token: models.BooleanField = models.BooleanField(
        default=False,
        null=True,
        help_text="Collect new payment details instead of the stored renew token; replace it once confirmed.",
    )
    new_renew_token: models.JSONField = models.JSONField(
        null=True,
        blank=True,
        help_text="Renew token received by a payment that replaces it, stored on confirmation.",
    )

    class Meta:
        indexes = [
            models.Index(fields=["status"]),
            models.Index(fields=["status", "transaction_id"]),
        ]

    def save(self, **kwargs):
        if "payu" in self.variant:
            # TODO: base this on actual payment methods and currency fees on PayU
            # or even better on real PayU info
            self.transaction_fee = self.total * Decimal("0.029") + Decimal("0.05")
        elif hasattr(self, "extra_data") and self.extra_data:
            extra_data = json.loads(self.extra_data)
            if "response" in extra_data:
                transaction_fee_missing = False
                try:
                    transactions = extra_data["response"]["transactions"]
                except KeyError:
                    transaction_fee_missing = self.transaction_fee == 0
                else:
                    for paypal_transaction in transactions:
                        related_resources = paypal_transaction["related_resources"]
                        if len(related_resources) == 1:
                            sale = related_resources[0]["sale"]
                            if "transaction_fee" in sale:
                                self.transaction_fee = Decimal(sale["transaction_fee"]["value"])
                            else:
                                transaction_fee_missing = True
                if transaction_fee_missing:
                    logger.warning("Payment fee not included", extra={"extra_data": extra_data})
        ret_val = super().save(**kwargs)
        return ret_val

    def get_failure_url(self):
        return reverse("order_payment_failure", kwargs={"pk": self.order.pk})

    def get_success_url(self):
        return reverse("order_payment_success", kwargs={"pk": self.order.pk})

    def get_payment_url(self):
        return reverse("payment_details", kwargs={"payment_id": self.pk})

    def get_purchased_items(self):
        yield PurchasedItem(
            name=self.description,
            sku=self.order.pk,
            quantity=1,
            price=self.order.amount,
            tax_rate=(1 + self.order.tax / 100) if self.order.tax else 1,
            currency=self.currency,
        )

    def get_renew_token(self):
        """
        Get the recurring payments renew token for user of this payment
        Used by PayU provider for now
        """
        if self.replace_renew_token:
            return None
        try:
            recurring_plan = self.order.user.userplan.recurring
            if recurring_plan.token_verified and self.variant == recurring_plan.payment_provider:
                return recurring_plan.token
        except ObjectDoesNotExist:
            pass
        return None

    def invalidate_renew_token(self):
        """Mark the stored recurring token as unusable.

        Called by payment providers (e.g. django-payments-payu) when the
        gateway reports a permanent token error - retrying it can never
        succeed. The token is marked unverified so renewal tasks stop
        selecting the account and get_renew_token() returns None; the card
        metadata is kept for the UI. Sends renew_token_invalidated so host
        apps can prompt the user to update their payment method.
        """
        try:
            recurring_plan = self.order.user.userplan.recurring
        except ObjectDoesNotExist:
            return
        recurring_plan.token_verified = False
        recurring_plan.save()
        renew_token_invalidated.send(sender=self.__class__, payment=self, recurring_user_plan=recurring_plan)

    def get_renew_data(self):
        """
        Get all data needed for recurring payment charge.

        Returns dict with token and provider-specific data from extra_data.
        Returns None if wallet is not verified or does not exist.

        Example:
            >>> payment.get_renew_data()
            {'token': 'tok_123', 'customer_id': 'cus_456'}

        Returns:
            dict: Contains 'token' and any provider-specific keys from extra_data
            None: If wallet is not verified or doesn't exist, or the payment replaces it
        """
        if self.replace_renew_token:
            return None
        try:
            recurring_plan = self.order.user.userplan.recurring
            if not (recurring_plan.token_verified and self.variant == recurring_plan.payment_provider):
                return None

            data = {"token": recurring_plan.token}

            # Add provider-specific data from extra_data (if field exists)
            # This allows any provider to store additional data (e.g., customer_id for Stripe)
            if hasattr(recurring_plan, "extra_data"):
                if not isinstance(recurring_plan.extra_data, dict):
                    raise ValueError(f"extra_data must be dict, got {type(recurring_plan.extra_data)}")
                # Merge all extra_data into the result (provider-agnostic)
                data.update(recurring_plan.extra_data)

            return data

        except ObjectDoesNotExist:
            return None

    def set_renew_token(
        self,
        token,
        card_expire_year=None,
        card_expire_month=None,
        card_masked_number=None,
        **kwargs,
    ):
        """
        Store the recurring payments renew token for user of this payment
        The renew token is string defined by the provider

        A payment that replaces the renew token holds the new one until it is
        confirmed: providers send it before the payment is authorized, and a
        declined replacement must leave the stored token working.
        """
        if self.replace_renew_token:
            self.new_renew_token = {
                "token": token,
                "card_expire_year": card_expire_year,
                "card_expire_month": card_expire_month,
                "card_masked_number": card_masked_number,
                **kwargs,
            }
            self.save(update_fields=["new_renew_token"])
            return
        self.store_renew_token(token, card_expire_year, card_expire_month, card_masked_number, **kwargs)

    def store_renew_token(
        self,
        token,
        card_expire_year=None,
        card_expire_month=None,
        card_masked_number=None,
        **kwargs,
    ):
        """Write the renew token to the user's RecurringUserPlan."""
        # Extract implementation-specific parameters
        automatic_renewal = kwargs.get("automatic_renewal")
        renewal_triggered_by = kwargs.get("renewal_triggered_by")

        # Handle defaults and deprecation
        if automatic_renewal is None and renewal_triggered_by is None:
            automatic_renewal = True
        if automatic_renewal is not None:
            warnings.warn(
                "automatic_renewal is deprecated. Use renewal_triggered_by instead.",
                DeprecationWarning,
            )
        if renewal_triggered_by == "user":
            renewal_triggered_by = AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.USER
        elif renewal_triggered_by == "task":
            renewal_triggered_by = AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK
        elif renewal_triggered_by == "other":
            renewal_triggered_by = AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.OTHER
        elif renewal_triggered_by is None:
            warnings.warn(
                "renewal_triggered_by=None is deprecated. "
                "Set an AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY instead.",
                DeprecationWarning,
            )
            renewal_triggered_by = (
                AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK
                if automatic_renewal
                else AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.USER
            )
        else:
            raise ValueError(f"Invalid renewal_triggered_by: {renewal_triggered_by}")

        userplan = self.order.user.userplan
        if self.order.pricing_id is None and hasattr(userplan, "recurring"):
            # A plan-change order has no pricing: it changed the plan, not how
            # the account renews. Re-arming from it would set pricing=None and
            # the one-off difference as the renewal amount, so only the token
            # side is stored; the subscription's own terms stay untouched.
            recurring = userplan.recurring
            recurring.token = token
            recurring.payment_provider = self.variant
            recurring.card_expire_year = card_expire_year
            recurring.card_expire_month = card_expire_month
            recurring.card_masked_number = card_masked_number
            recurring.renewal_triggered_by = renewal_triggered_by
            recurring.save()
        else:
            userplan.set_plan_renewal(
                order=self.order,
                token=token,
                payment_provider=self.variant,
                card_expire_year=card_expire_year,
                card_expire_month=card_expire_month,
                card_masked_number=card_masked_number,
                renewal_triggered_by=renewal_triggered_by,
            )

        # Store provider-specific data in RecurringUserPlan.extra_data (if field exists)
        # This allows any provider to store additional data via kwargs (e.g., customer_id for Stripe)
        if hasattr(self.order.user.userplan.recurring, "extra_data"):
            recurring_plan = self.order.user.userplan.recurring
            if not isinstance(recurring_plan.extra_data, dict):
                raise ValueError(f"extra_data must be dict, got {type(recurring_plan.extra_data)}")
            # Store any provider-specific kwargs in extra_data (excluding already processed ones)
            processed_keys = {"automatic_renewal", "renewal_triggered_by"}
            for key, value in kwargs.items():
                if key not in processed_keys:
                    recurring_plan.extra_data[key] = value
            if recurring_plan.extra_data:
                recurring_plan.save(update_fields=["extra_data"])


@receiver(status_changed, sender=Payment)
def change_payment_status(sender, *args, **kwargs):
    payment = kwargs["instance"]
    order = payment.order
    if payment.status == PaymentStatus.CONFIRMED:
        if payment.new_renew_token:
            payment.store_renew_token(**payment.new_renew_token)
        userplan = order.user.userplan
        # A payment never ends the subscription: buying something else (a one-off
        # period, an upgrade) with another payment method must keep it renewing.
        # It only changes when a new renew token is stored above.
        if hasattr(userplan, "recurring") and userplan.recurring.payment_provider == payment.variant:
            userplan.recurring.token_verified = True
            userplan.recurring.save()
        if getattr(settings, "PLANS_PAYMENTS_COMPLETE_ORDER_AFTER_COMMIT", False):
            # The provider may already hold the money (a captured PayPal checkout):
            # commit the confirmed Payment before anything that can fail rolls it back.
            transaction.on_commit(order.complete_order)
        else:
            order.complete_order()
    if (
        getattr(settings, "PLANS_PAYMENTS_RETURN_ORDER_WHEN_PAYMENT_REFUNDED", False)
        and payment.status == PaymentStatus.REFUNDED
    ):
        order._change_reason = f"Django-plans-payments: Payment status changed to {payment.status}"
        order.return_order()
    elif payment.status not in (
        PaymentStatus.CONFIRMED,
        PaymentStatus.WAITING,
        PaymentStatus.INPUT,
    ):
        # Decide on the stored row, locked, and write only the status: the
        # order in memory can be stale, and saving it whole turned a
        # concurrently completed order into CANCELED and erased its completion.
        with transaction.atomic():
            stored = type(order).objects.select_for_update().get(pk=order.pk)
            if stored.status != Order.STATUS.COMPLETED:
                stored.status = order.status = Order.STATUS.CANCELED
                # In case django-simples-history is installed
                stored._change_reason = f"Django-plans-payments: Payment status changed to {payment.status}"
                stored.save(update_fields=["status"])
        # Maybe we would like to re-enable this for payments statuses that will not be ever renewed
        # (like "SAC - Account closed (do not try again)" on PayU)
        # if hasattr(order.user.userplan, "recurring"):
        #     order.user.userplan.recurring.token_verified = False
        #     order.user.userplan.recurring.save()


def renewal_payment_unsettled(user):
    """Whether a renewal charge of ``user`` is held by the provider and may still settle.

    A PayPal capture can stay PENDING for days (eCheck, risk review) while the
    renewal task's next slot opens; charging again then takes the money twice.
    One still unsettled after ``PLANS_PAYMENTS_RENEWAL_CLEARING_DAYS`` has failed.
    """
    clearing_days = getattr(settings, "PLANS_PAYMENTS_RENEWAL_CLEARING_DAYS", 21)
    return (
        Payment.objects.filter(
            order__user=user,
            autorenewed_payment=True,
            status__in=(PaymentStatus.WAITING, PaymentStatus.INPUT, PaymentStatus.PREAUTH),
            created__gte=timezone.now() - timedelta(days=clearing_days),
        )
        .exclude(transaction_id="")
        .exists()
    )


RENEWAL_ATTEMPT_IN_PROGRESS = timedelta(hours=1)


@receiver(status_changed, sender=Payment)
def reopen_renewal_slots_skipped_for_rejected_charge(sender, instance, **kwargs):
    """Let the renewal task retry once a held renewal charge it waited for is rejected.

    Slots skipped while the charge was held have recorded their attempt, so a
    charge PayPal denies after the last slot would never be retried. Moving the
    attempt back to the charge reopens only the slots that opened after it; the
    retry records a new attempt, so a rejected retry reopens nothing. An attempt
    younger than ``RENEWAL_ATTEMPT_IN_PROGRESS`` may still be charging: reopening
    its slot would let an overlapping task run charge the same renewal again, so
    a rejection within that hour after the last slot's skip is not retried.
    """
    if not (instance.status == PaymentStatus.REJECTED and instance.autorenewed_payment and instance.transaction_id):
        return
    user_id = instance.order.user_id
    recurring_model = AbstractRecurringUserPlan.get_concrete_model()
    recurring = recurring_model.objects.filter(user_plan__user_id=user_id).first()
    if (
        recurring is None
        or recurring.last_renewal_attempt is None
        or recurring.last_renewal_attempt <= instance.created
        or recurring.last_renewal_attempt > timezone.now() - RENEWAL_ATTEMPT_IN_PROGRESS
        or Payment.objects.filter(
            order__user_id=user_id, autorenewed_payment=True, created__gt=instance.created
        ).exists()
    ):
        return
    recurring_model.objects.filter(pk=recurring.pk, last_renewal_attempt=recurring.last_renewal_attempt).update(
        last_renewal_attempt=instance.created
    )


@receiver(account_automatic_renewal)
def renew_accounts(sender, user, *args, **kwargs):
    userplan = user.userplan
    if userplan.plan.is_free():
        # A plan without pricing has nothing to renew: charging would take
        # the customer's money and extend nothing (complete_order() sets
        # plan_extended_from/until to None on free plans). Reaching this
        # means an armed RecurringUserPlan survived a switch to a free
        # plan -- skip the charge and leave the stale row to inspection.
        logger.warning(
            "Skipping automatic renewal for user %s: plan %s is free but "
            "RecurringUserPlan is still armed (provider=%s)",
            user.pk,
            userplan.plan_id,
            userplan.recurring.payment_provider,
        )
        return
    if renewal_payment_unsettled(user):
        logger.info(
            "Skipping automatic renewal of user %s: the provider has not settled the previous renewal charge yet",
            user.pk,
        )
        return
    if (
        userplan.recurring.payment_provider in settings.PAYMENT_VARIANTS
        and userplan.recurring.renewal_triggered_by == AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK
    ):
        order = userplan.recurring.create_renew_order()

        payment = create_payment_object(userplan.recurring.payment_provider, order, autorenewed_payment=True)

        try:
            payment.autocomplete_with_wallet()
        except RedirectNeeded as redirect_to:
            logger.info(
                "Automatic renewal of user %s needs 3-D Secure; the payment link is e-mailed to the member",
                user.pk,
            )
            send_template_email(
                [payment.order.user.email],
                "mail/renew_cvv_3ds_title.txt",
                "mail/renew_cvv_3ds_body.txt",
                {
                    "redirect_url": str(redirect_to),
                    "user": user,
                    "userplan": userplan,
                },
                get_user_language(payment.order.user),
            )
        if payment.status == PaymentStatus.CONFIRMED:
            order.complete_order()
