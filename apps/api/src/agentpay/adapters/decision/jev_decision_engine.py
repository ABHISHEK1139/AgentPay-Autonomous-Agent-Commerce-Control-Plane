"""JEV Decision Engine Adapter (§23, §28, ADR-0015).

Implements the DecisionEngine port, communicating with an external JEV decision intelligence
service over HTTPS with:
- Strict SSRF outbound URL validation and IP pinning
- Minimized request payloads (no credentials, no free-form prompt text)
- Bounded response size (<= 16 KiB) and strict schema validation
- Deterministic fail-closed fallbacks on any network, timeout, or schema failure
- W3C traceparent propagation
"""

from __future__ import annotations

import json
import logging
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from typing import Final

from agentpay.application.ports.approval_port import DecisionEngine
from agentpay.domain.decision import (
    Decision,
    DecisionContext,
    DecisionFactor,
    DecisionRecommendation,
    RiskLevel,
)
from agentpay.security.ssrf import (
    DisallowedSchemeError,
    SSRFConfig,
    SSRFError,
    inject_traceparent_header,
    open_pinned_connection,
    validate_outbound_url,
)

logger: Final[logging.Logger] = logging.getLogger(__name__)

FACTOR_CODE_REGEX: Final[re.Pattern[str]] = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
MAX_RESPONSE_BYTES: Final[int] = 16384


class JEVDecisionEngine(DecisionEngine):
    """External JEV Decision Intelligence HTTP client (ADR-0015)."""

    def __init__(
        self,
        endpoint_url: str,
        api_key: str | None = None,
        timeout_seconds: float = 10.0,
        transport: Callable[[urllib.request.Request], tuple[int, bytes, Mapping[str, str]]]
        | None = None,
        allow_private_network: bool = False,
        resolve_dns: bool = True,
    ) -> None:
        self.endpoint_url = endpoint_url.strip()
        self.api_key = api_key.strip() if api_key else None
        self.timeout_seconds = timeout_seconds
        self._transport = transport
        self.allow_private_network = allow_private_network
        self.resolve_dns = resolve_dns

    def _fallback_decision(
        self,
        factor_code: str,
        description: str,
    ) -> Decision:
        """Deterministic fail-closed fallback decision with confidence=0.0 (§2.4, §23, ADR-0015)."""
        return Decision(
            decision_id=f"dec_jev_fb_{uuid.uuid4().hex[:16]}",
            recommendation=DecisionRecommendation.REVIEW,
            risk_level=RiskLevel.HIGH,
            confidence=0.0,
            fallback=True,
            factors=(
                DecisionFactor(
                    code=factor_code,
                    description=description,
                    weight=1.0,
                ),
            ),
            model_provider="jev",
            model_version="jev-fallback-v1",
            prompt_version="agentpay.jev.request.v0",
            tool_policy_version="tool-policy-v1",
            policy_version="spending-policy-v1",
        )

    def evaluate(self, context: DecisionContext) -> Decision:
        """Evaluates advisory risk via external JEV decision engine (ADR-0015)."""
        # 1. SSRF pre-flight validation
        validated_target = None
        if self._transport is None:
            try:
                validation_config = SSRFConfig(resolve_dns=self.resolve_dns)
                if self.allow_private_network:
                    validation_config = SSRFConfig(
                        allowed_schemes=frozenset({"http", "https"}),
                        allowed_ports=frozenset({80, 443, 8000, 8080}),
                        blocked_hosts=frozenset(),
                        allow_private_ips=True,
                        resolve_dns=self.resolve_dns,
                    )
                validated_target = validate_outbound_url(
                    self.endpoint_url, config=validation_config
                )
            except (SSRFError, DisallowedSchemeError, Exception) as ssrf_err:
                logger.warning(
                    "SSRF check rejected JEV endpoint '%s': %s", self.endpoint_url, ssrf_err
                )
                return self._fallback_decision(
                    factor_code="JEV_SSRF_BLOCKED",
                    description=f"JEV endpoint failed SSRF validation: {ssrf_err}",
                )

        # 2. Build minimized request payload (ADR-0015 §4)
        req_payload = {
            "schema_version": "agentpay.jev.request.v0",
            "action_id": context.action_id,
            "tenant_id": context.tenant_id,
            "agent_id": context.agent_id,
            "amount": (
                {"minor_units": context.amount.minor_units, "currency": context.amount.currency}
                if context.amount is not None
                else None
            ),
            "merchant_id": context.merchant_id,
            "category": context.category,
        }
        req_bytes = json.dumps(req_payload).encode("utf-8")

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        headers = inject_traceparent_header(headers)

        # 3. Dispatch HTTP request
        try:
            if self._transport is not None:
                req = urllib.request.Request(  # noqa: S310
                    self.endpoint_url,
                    data=req_bytes,
                    headers=headers,
                    method="POST",
                )
                status_code, resp_bytes, _ = self._transport(req)
            else:
                if validated_target is None:
                    raise RuntimeError("validated_target is required")
                conn = open_pinned_connection(validated_target, timeout=self.timeout_seconds)
                try:
                    conn_headers = dict(headers)
                    conn_headers["Host"] = (
                        f"{validated_target.host}:{validated_target.port}"
                        if (
                            (validated_target.scheme == "http" and validated_target.port != 80)
                            or (validated_target.scheme == "https" and validated_target.port != 443)
                        )
                        else validated_target.host
                    )
                    conn.request(
                        "POST",
                        validated_target.path_with_query,
                        body=req_bytes,
                        headers=conn_headers,
                    )
                    resp = conn.getresponse()
                    status_code = resp.status
                    resp_bytes = resp.read()
                finally:
                    conn.close()
        except TimeoutError as timeout_err:
            logger.warning("JEV request timed out after %ss: %s", self.timeout_seconds, timeout_err)
            return self._fallback_decision(
                factor_code="JEV_TIMEOUT",
                description=f"JEV request timed out after {self.timeout_seconds}s",
            )
        except urllib.error.URLError as url_err:
            if isinstance(url_err.reason, (socket.timeout, TimeoutError)):
                return self._fallback_decision(
                    factor_code="JEV_TIMEOUT",
                    description=f"JEV request timed out after {self.timeout_seconds}s",
                )
            logger.warning("JEV network failure: %s", url_err)
            return self._fallback_decision(
                factor_code="JEV_NETWORK_FAILURE",
                description=f"JEV network failure: {url_err.reason}",
            )
        except Exception as net_err:
            logger.warning("JEV connection failure: %s", net_err)
            return self._fallback_decision(
                factor_code="JEV_NETWORK_FAILURE",
                description=f"JEV network failure: {net_err}",
            )

        # 4. Check HTTP status code
        if not (200 <= status_code < 300):
            logger.warning("JEV endpoint returned HTTP %d", status_code)
            return self._fallback_decision(
                factor_code="JEV_HTTP_ERROR",
                description=f"JEV endpoint returned HTTP {status_code}",
            )

        # 5. Check response size bound (16 KiB)
        if len(resp_bytes) > MAX_RESPONSE_BYTES:
            logger.warning("JEV response exceeded 16 KiB: %d bytes", len(resp_bytes))
            return self._fallback_decision(
                factor_code="JEV_MALFORMED_RESPONSE",
                description="JEV returned malformed response or body exceeds 16KiB",
            )

        # 6. Parse JSON body
        try:
            body_str = resp_bytes.decode("utf-8")
            data = json.loads(body_str)
        except Exception as json_err:
            logger.warning("JEV response is not valid JSON: %s", json_err)
            return self._fallback_decision(
                factor_code="JEV_MALFORMED_RESPONSE",
                description="JEV returned malformed response or body exceeds 16KiB",
            )

        if not isinstance(data, dict):
            return self._fallback_decision(
                factor_code="JEV_MALFORMED_RESPONSE",
                description="JEV returned malformed response or body exceeds 16KiB",
            )

        # 7. Validate response schema (ADR-0015 §5)
        raw_rec = data.get("recommendation")
        if raw_rec not in ("ALLOW", "REVIEW", "DENY", "ESCALATE"):
            return self._fallback_decision(
                factor_code="JEV_SCHEMA_INVALID",
                description=f"Invalid recommendation: {raw_rec!r}",
            )

        raw_risk = data.get("risk_level")
        if raw_risk not in ("LOW", "MEDIUM", "HIGH", "CRITICAL"):
            return self._fallback_decision(
                factor_code="JEV_SCHEMA_INVALID",
                description=f"Invalid risk_level: {raw_risk!r}",
            )

        raw_factors = data.get("factors")
        if not isinstance(raw_factors, list) or not (0 <= len(raw_factors) <= 16):
            return self._fallback_decision(
                factor_code="JEV_SCHEMA_INVALID",
                description="factors must be a list of 0 to 16 items",
            )

        factors_list: list[DecisionFactor] = []
        for idx, f in enumerate(raw_factors):
            if not isinstance(f, dict):
                return self._fallback_decision(
                    factor_code="JEV_SCHEMA_INVALID",
                    description=f"Factor at index {idx} must be an object",
                )
            code = f.get("code")
            if not isinstance(code, str) or not FACTOR_CODE_REGEX.match(code):
                return self._fallback_decision(
                    factor_code="JEV_SCHEMA_INVALID",
                    description=f"Factor at index {idx} has invalid code: {code!r}",
                )
            desc = f.get("description")
            if not isinstance(desc, str) or not (1 <= len(desc) <= 200):
                return self._fallback_decision(
                    factor_code="JEV_SCHEMA_INVALID",
                    description=f"Factor at index {idx} description must be 1-200 characters",
                )
            weight = f.get("weight")
            if isinstance(weight, bool) or not isinstance(weight, (int, float)):
                return self._fallback_decision(
                    factor_code="JEV_SCHEMA_INVALID",
                    description=f"Factor at index {idx} weight must be a number",
                )
            factors_list.append(
                DecisionFactor(
                    code=code,
                    description=desc,
                    weight=float(weight),
                )
            )

        engine_version = data.get("engine_version")
        if not isinstance(engine_version, str) or not (1 <= len(engine_version) <= 64):
            return self._fallback_decision(
                factor_code="JEV_SCHEMA_INVALID",
                description="engine_version must be a string of 1 to 64 characters",
            )

        confidence_val = data.get("confidence", 0.0)
        if (
            isinstance(confidence_val, bool)
            or not isinstance(confidence_val, (int, float))
            or not (0.0 <= confidence_val <= 1.0)
        ):
            return self._fallback_decision(
                factor_code="JEV_SCHEMA_INVALID",
                description=f"confidence must be a number between 0.0 and 1.0, got {confidence_val!r}",
            )

        resp_action_id = data.get("action_id")
        if resp_action_id is not None and (
            not isinstance(resp_action_id, str)
            or (context.action_id and resp_action_id != context.action_id)
        ):
            return self._fallback_decision(
                factor_code="JEV_SCHEMA_INVALID",
                description=f"action_id in response ({resp_action_id!r}) does not match request ({context.action_id!r})",
            )

        return Decision(
            decision_id=f"dec_jev_{uuid.uuid4().hex[:16]}",
            recommendation=DecisionRecommendation(raw_rec),
            risk_level=RiskLevel(raw_risk),
            confidence=float(confidence_val),
            factors=tuple(factors_list),
            model_provider="jev",
            model_version=engine_version,
            prompt_version="agentpay.jev.request.v0",
            tool_policy_version="tool-policy-v1",
            policy_version="spending-policy-v1",
            fallback=False,
        )


__all__ = ["JEVDecisionEngine"]
