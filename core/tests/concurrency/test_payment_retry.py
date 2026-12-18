import threading

import pytest

from payment.enums import PaymentAttemptStatus, PaymentGateway
from payment.exceptions import (
    PaymentGatewayError,
    PaymentIdempotencyConflictError,
)
from payment.models import PaymentAttempt
from payment.providers.base import GatewayPaymentResult
from payment.services.retry import RetryPaymentService
from tests.concurrency._helpers import run_concurrently
from tests.factories.payment import PaymentAttemptFactory


pytestmark = pytest.mark.django_db(transaction=True)


def test_concurrent_retries_create_at_most_one_new_attempt(payment, mocker):
    PaymentAttemptFactory(
        payment=payment,
        attempt_number=1,
        retry_count=1,
        status=PaymentAttemptStatus.FAILED,
    )

    initiate = mocker.patch(
        "payment.services.retry.GatewayService.initiate_payment",
        return_value=GatewayPaymentResult(
            success=True,
            gateway=PaymentGateway.ZARINPAL,
            authority="AUTH-2",
        ),
    )
    mocker.patch(
        "payment.services.retry.GatewayService.payment_url",
        return_value="https://gateway.test/AUTH-2",
    )

    results: list = []
    results_lock = threading.Lock()

    def worker() -> None:
        try:
            result = RetryPaymentService.retry(
                order=payment.order,
                callback_url="https://shop.test/payment/verify/",
            )
        except PaymentGatewayError as exc:
            result = exc
        with results_lock:
            results.append(result)

    errors = run_concurrently(worker, worker)

    assert errors == []
    assert len(results) == 2

    attempts = list(
        PaymentAttempt.objects.filter(payment=payment).order_by("attempt_number")
    )

    # Exactly one new retry attempt must be created.
    assert len(attempts) == 2
    assert [attempt.attempt_number for attempt in attempts] == [1, 2]
    assert attempts[1].retry_of_id == attempts[0].pk
    assert attempts[1].retry_count == 2

    # Gateway initiation must never be duplicated.
    assert initiate.call_count == 1

    # The concurrent caller either receives the already-created payment URL
    # or gets an explicit retryable "initiation in progress" response.
    assert all(
        isinstance(result, (str, PaymentGatewayError))
        for result in results
    )
    assert any(isinstance(result, str) for result in results)

    for result in results:
        if isinstance(result, PaymentGatewayError):
            assert result.retryable is True
            assert "already in progress" in str(result).lower()


def test_concurrent_same_retry_key_creates_one_attempt(payment, mocker):
    PaymentAttemptFactory(
        payment=payment,
        attempt_number=1,
        retry_count=1,
        status=PaymentAttemptStatus.FAILED,
    )

    initiate = mocker.patch(
        "payment.services.retry.GatewayService.initiate_payment",
        return_value=GatewayPaymentResult(
            success=True,
            gateway=PaymentGateway.ZARINPAL,
            authority="AUTH-RETRY",
        ),
    )
    mocker.patch(
        "payment.services.retry.GatewayService.payment_url",
        return_value="https://gateway.test/AUTH-RETRY",
    )

    results: list = []
    results_lock = threading.Lock()

    def worker() -> None:
        try:
            result = RetryPaymentService.retry(
                order=payment.order,
                callback_url="https://shop.test/payment/verify/",
                idempotency_key="concurrent-retry-1",
            )
        except Exception as exc:
            result = exc
        with results_lock:
            results.append(result)

    errors = run_concurrently(worker, worker)

    assert errors == []
    assert len(results) == 2

    attempts = list(
        PaymentAttempt.objects.filter(payment=payment).order_by("attempt_number")
    )

    assert len(attempts) == 2
    assert attempts[1].retry_idempotency_key == "concurrent-retry-1"
    assert initiate.call_count == 1

    # Same key implies either one returns the payment URL and the other
    # either returns the same URL (idempotent read) or raises an
    # idempotency / gateway-in-progress error. Both outcomes are valid.
    assert all(
        isinstance(
            result,
            (str, PaymentGatewayError, PaymentIdempotencyConflictError),
        )
        for result in results
    )
    assert any(isinstance(result, str) for result in results) or any(
        isinstance(result, PaymentGatewayError) for result in results
    )


def test_concurrent_different_retry_keys_create_at_most_one_attempt(
    payment,
    mocker,
):
    PaymentAttemptFactory(
        payment=payment,
        attempt_number=1,
        retry_count=1,
        status=PaymentAttemptStatus.FAILED,
    )

    mocker.patch(
        "payment.services.retry.GatewayService.initiate_payment",
        return_value=GatewayPaymentResult(
            success=True,
            gateway=PaymentGateway.ZARINPAL,
            authority="AUTH-RETRY",
        ),
    )
    mocker.patch(
        "payment.services.retry.GatewayService.payment_url",
        return_value="https://gateway.test/AUTH-RETRY",
    )

    results: list = []
    results_lock = threading.Lock()

    def make_worker(key: str):
        def worker() -> None:
            try:
                result = RetryPaymentService.retry(
                    order=payment.order,
                    callback_url="https://shop.test/payment/verify/",
                    idempotency_key=key,
                )
            except Exception as exc:
                result = exc
            with results_lock:
                results.append(result)
        return worker

    errors = run_concurrently(
        make_worker("concurrent-retry-a"),
        make_worker("concurrent-retry-b"),
    )

    assert errors == []
    assert len(results) == 2

    attempts = list(
        PaymentAttempt.objects.filter(payment=payment).order_by("attempt_number")
    )

    assert len(attempts) == 2
    assert len({attempt.retry_idempotency_key for attempt in attempts[1:]}) == 1
    assert any(
        isinstance(result, PaymentIdempotencyConflictError)
        for result in results
    )