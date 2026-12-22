=====
Usage
=====

To use Django plans payments in a project, add it to your `INSTALLED_APPS`:

.. code-block:: python

    INSTALLED_APPS = (
        ...
        'plans_payments.apps.PlansPaymentsConfig',
        ...
    )

Add Django plans payments's URL patterns:

.. code-block:: python

    from plans_payments import urls as plans_payments_urls


    urlpatterns = [
        ...
        url(r'^', include(plans_payments_urls)),
        ...
    ]

To enable returning orders when payments are refunded, set `PLANS_PAYMENTS_RETURN_ORDER_WHEN_PAYMENT_REFUNDED` to `True` in your settings.

.. code-block:: python

    PLANS_PAYMENTS_RETURN_ORDER_WHEN_PAYMENT_REFUNDED = True

To complete orders only after the confirmed payment has been committed, set `PLANS_PAYMENTS_COMPLETE_ORDER_AFTER_COMMIT` to `True`.

.. code-block:: python

    PLANS_PAYMENTS_COMPLETE_ORDER_AFTER_COMMIT = True

By default the order is completed inside the transaction that confirms the payment, so a failure while completing it (for example a lock timeout while numbering the invoice) rolls back the payment's confirmation too. For a provider that has already captured the money, such as a PayPal checkout, that leaves the buyer charged with no confirmed payment on record. With this setting the confirmed payment commits first and the order is completed right after. If completion fails, the payment stays confirmed, the exception still propagates, and the provider's next confirmation (a notification retry) completes the order.

An automatic renewal is skipped while an earlier renewal charge of the same user is held by the provider (``waiting``, ``input`` or ``preauth`` with a transaction id), such as a PayPal capture pending an eCheck or a risk review. Charging again in the renewal task's next slot would take the money twice. After `PLANS_PAYMENTS_RENEWAL_CLEARING_DAYS` (21 by default) the held charge no longer blocks slots that open later. A PayU renewal waiting for the member's 3-D Secure confirmation is held the same way. When the held charge is rejected, the slots skipped meanwhile reopen and the task retries the charge once. A charge the provider never finalizes leaves the skipped slots used: retrying a charge that may still settle could take the money twice. ``plans_payments.models.renewal_payment_unsettled(user)`` answers whether a charge is held, for example before a manual "pay now" sends ``account_automatic_renewal``: the renewal is skipped then and creates no order.

.. code-block:: python

    PLANS_PAYMENTS_RENEWAL_CLEARING_DAYS = 21
