from abc import ABC, abstractmethod
import os


class PaymentProvider(ABC):
    """Abstract payment provider interface for future Razorpay / Stripe billing."""

    code: str = "base"
    display_name: str = "Base"

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True only when real API credentials are configured."""

    @abstractmethod
    def create_checkout_session(
        self, user_id: int, plan_code: str, currency: str = "INR"
    ) -> dict:
        """Create a checkout session or raise RuntimeError when not activated."""

    @abstractmethod
    def verify_webhook_signature(self, payload: bytes, signature: str) -> bool:
        """Verify provider webhook signatures."""


class RazorpayProvider(PaymentProvider):
    code = "razorpay"
    display_name = "Razorpay (India)"

    def is_configured(self) -> bool:
        return bool(
            os.environ.get("RAZORPAY_KEY_ID")
            and os.environ.get("RAZORPAY_KEY_SECRET")
        )

    def create_checkout_session(
        self, user_id: int, plan_code: str, currency: str = "INR"
    ) -> dict:
        raise RuntimeError(
            "Live Razorpay payment collection is not activated in Phase 3A."
        )

    def verify_webhook_signature(self, payload: bytes, signature: str) -> bool:
        return False


class StripeProvider(PaymentProvider):
    code = "stripe"
    display_name = "Stripe (Global)"

    def is_configured(self) -> bool:
        return bool(
            os.environ.get("STRIPE_SECRET_KEY")
            and os.environ.get("STRIPE_WEBHOOK_SECRET")
        )

    def create_checkout_session(
        self, user_id: int, plan_code: str, currency: str = "USD"
    ) -> dict:
        raise RuntimeError(
            "Live Stripe payment collection is not activated in Phase 3A."
        )

    def verify_webhook_signature(self, payload: bytes, signature: str) -> bool:
        return False


def get_payment_providers() -> list[dict]:
    """Return status of configured payment provider adapters."""
    providers = [RazorpayProvider(), StripeProvider()]
    return [
        {
            "code": p.code,
            "name": p.display_name,
            "configured": p.is_configured(),
            "live_billing_enabled": False,
        }
        for p in providers
    ]
