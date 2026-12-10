import base64
import json
import time
from unittest.mock import Mock, patch

from django.core.cache import cache
from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory

from excel_mapper.services.bom_pattern_identity import (
    BomPatternIdentityError,
    local_bom_pattern_actor,
    resolve_bom_pattern_actor,
)


class BomPatternIdentityTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.factory = APIRequestFactory()

    def _request(self, token, entity_id="entity-a", enterprise_id="enterprise-a"):
        return self.factory.post(
            "/api/bom/field-patterns/apply/",
            {},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
            HTTP_X_FACTWISE_ENTITY_ID=entity_id,
            HTTP_X_FACTWISE_ENTERPRISE_ID=enterprise_id,
            HTTP_X_FACTWISE_API_URL="https://factwise.example.test",
        )

    @patch("excel_mapper.services.bom_pattern_identity.requests.get")
    def test_dev_actor_is_verified_against_selected_entity(self, get):
        get.return_value = Mock(
            status_code=200,
            json=lambda: [{"entity_id": "entity-a"}],
        )
        actor = resolve_bom_pattern_actor(
            self._request("dev.enterprise-a.user-a"),
            required=True,
        )

        self.assertEqual(actor.user_id, "user-a")
        self.assertEqual(actor.entity_id, "entity-a")
        self.assertEqual(actor.enterprise_id, "enterprise-a")

    @patch("excel_mapper.services.bom_pattern_identity.requests.get")
    def test_verified_actor_is_cached_until_token_expiry(self, get):
        payload = {
            "extension_EnterpriseId": "enterprise-a",
            "extension_EnterpriseUserId": "user-a",
            "exp": int(time.time()) + 600,
        }
        encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        token = f"header.{encoded}.signature"
        get.return_value = Mock(
            status_code=200,
            json=lambda: [{"entity_id": "entity-a"}],
        )
        request = self._request(token)

        resolve_bom_pattern_actor(request, required=True)
        resolve_bom_pattern_actor(request, required=True)

        self.assertEqual(get.call_count, 1)

    @patch("excel_mapper.services.bom_pattern_identity.requests.get")
    def test_entity_not_available_to_token_is_rejected(self, get):
        get.return_value = Mock(
            status_code=200,
            json=lambda: [{"entity_id": "entity-b"}, {"entity_id": "entity-c"}],
        )
        with self.assertRaises(BomPatternIdentityError):
            resolve_bom_pattern_actor(
                self._request("dev.enterprise-a.user-a"),
                required=True,
            )

    @patch("excel_mapper.services.bom_pattern_identity.requests.get")
    def test_enterprise_launch_resolves_single_available_entity(self, get):
        get.return_value = Mock(
            status_code=200,
            json=lambda: {"items": [{"entity_id": "entity-a"}]},
        )

        actor = resolve_bom_pattern_actor(
            self._request(
                "dev.enterprise-a.user-a",
                entity_id="stale-launch-entity",
                enterprise_id="enterprise-a",
            ),
            required=True,
        )

        self.assertEqual(actor.entity_id, "entity-a")

    @patch("excel_mapper.services.bom_pattern_identity.requests.get")
    def test_enterprise_launch_with_multiple_entities_requires_selection(self, get):
        get.return_value = Mock(
            status_code=200,
            json=lambda: [{"entity_id": "entity-a"}, {"entity_id": "entity-b"}],
        )

        with self.assertRaises(BomPatternIdentityError):
            resolve_bom_pattern_actor(
                self._request(
                    "dev.enterprise-a.user-a",
                    entity_id="enterprise-a",
                    enterprise_id="enterprise-a",
                ),
                required=True,
            )

    def test_missing_identity_is_allowed_for_read_but_not_apply(self):
        request = self.factory.post("/api/bom/field-patterns/infer/", {}, format="json")
        self.assertIsNone(resolve_bom_pattern_actor(request, required=False))
        with self.assertRaises(BomPatternIdentityError):
            resolve_bom_pattern_actor(request, required=True)

    def test_local_actor_keeps_signed_in_launch_ownership(self):
        actor = local_bom_pattern_actor(
            self._request(
                "dev.enterprise-a.user-a",
                entity_id="launch-entity-a",
                enterprise_id="enterprise-a",
            )
        )

        self.assertEqual(actor.user_id, "user-a")
        self.assertEqual(actor.entity_id, "launch-entity-a")
        self.assertEqual(actor.enterprise_id, "enterprise-a")


class TokenWithoutIdentityClaimsTests(SimpleTestCase):
    """FactWise 4.0 tokens carry a subject, not the 3.0 extension_* claims."""

    def setUp(self):
        cache.clear()
        self.factory = APIRequestFactory()

    def _token(self):
        payload = {"sub": "b2c-object-id", "exp": int(time.time()) + 600}
        encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        return f"header.{encoded}.signature"

    def _request(self):
        return self.factory.post(
            "/api/bom/field-patterns/apply/",
            {},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {self._token()}",
            HTTP_X_FACTWISE_ENTITY_ID="entity-a",
            HTTP_X_FACTWISE_ENTERPRISE_ID="enterprise-a",
            HTTP_X_FACTWISE_API_URL="https://factwise.example.test",
        )

    @patch("excel_mapper.services.bom_pattern_identity.requests.get")
    def test_the_user_comes_from_the_factwise_session_endpoint(self, get):
        def respond(url, **_kwargs):
            if url.endswith("/me/session"):
                return Mock(status_code=200, json=lambda: {
                    "user_id": "user-a", "enterprise_id": "enterprise-a", "has_membership": True,
                })
            return Mock(status_code=200, json=lambda: [{"entity_id": "entity-a"}])

        get.side_effect = respond
        actor = resolve_bom_pattern_actor(self._request(), required=True)

        self.assertEqual(actor.user_id, "user-a")
        self.assertEqual(actor.entity_id, "entity-a")
        self.assertEqual(actor.enterprise_id, "enterprise-a")

    @patch("excel_mapper.services.bom_pattern_identity.requests.get")
    def test_a_user_with_no_membership_is_refused(self, get):
        get.return_value = Mock(status_code=200, json=lambda: {
            "user_id": "user-a", "enterprise_id": "enterprise-a", "has_membership": False,
        })
        with self.assertRaises(BomPatternIdentityError):
            resolve_bom_pattern_actor(self._request(), required=True)

    @patch("excel_mapper.services.bom_pattern_identity.requests.get")
    def test_a_session_with_no_user_is_still_refused(self, get):
        get.return_value = Mock(status_code=200, json=lambda: {"has_membership": True})
        with self.assertRaises(BomPatternIdentityError):
            resolve_bom_pattern_actor(self._request(), required=True)

    @patch("excel_mapper.services.bom_pattern_identity.requests.get")
    def test_a_rejected_token_is_refused(self, get):
        get.return_value = Mock(status_code=401, json=lambda: {})
        with self.assertRaises(BomPatternIdentityError):
            resolve_bom_pattern_actor(self._request(), required=True)

    @patch("excel_mapper.services.bom_pattern_identity.requests.get")
    def test_tokens_that_do_carry_the_claims_never_call_the_session_endpoint(self, get):
        payload = {
            "extension_EnterpriseId": "enterprise-a",
            "extension_EnterpriseUserId": "user-a",
            "exp": int(time.time()) + 600,
        }
        encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        get.return_value = Mock(status_code=200, json=lambda: [{"entity_id": "entity-a"}])
        request = self.factory.post(
            "/api/bom/field-patterns/apply/", {}, format="json",
            HTTP_AUTHORIZATION=f"Bearer header.{encoded}.signature",
            HTTP_X_FACTWISE_ENTITY_ID="entity-a",
            HTTP_X_FACTWISE_ENTERPRISE_ID="enterprise-a",
            HTTP_X_FACTWISE_API_URL="https://factwise.example.test",
        )
        resolve_bom_pattern_actor(request, required=True)
        urls = [call.args[0] for call in get.call_args_list]
        self.assertFalse(any(url.endswith("/me/session") for url in urls), urls)
