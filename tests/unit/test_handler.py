"""Unit tests for OpenAPIConnectorHandler.preflight_check (CONNECT-812).

The handler exists so the injected gate stops returning a vacuous READY with
zero checks (``missing_check`` on connector-pulse). These tests pin the
registry rules it was built against:

* PF-11 — a failed probe still returns a check row with a typed error.
* PF-12 — the verdict comes from mandatory checks, never ``all(c.passed)``.
* PF-18 — check messages carry no raw exception text and no raw spec URL.

Plus the two gate-semantics rules the handler must not get wrong:

* a transient (429 / 5xx / no answer) is **raised** as a retryable
  ``SOURCE_UNAVAILABLE`` leaf, not returned as a verdict — the gate records
  the source as unverifiable and never blocks on that category, while a ``NOT_READY``
  would abort a healthy run once the app opts into hard mode and a ``READY``
  would carry a failed mandatory row nothing verified;
* the probe's timeout stays strictly inside the enforced budget.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
import respx
from application_sdk.errors import FailureCategory, SourceUnavailableError
from application_sdk.handler import (
    BaseConnectionConfig,
    HandlerCredential,
    PreflightInput,
    PreflightStatus,
)

from app.cloud_store import classify_store_failure
from app.errors import CloudSpecAccessDeniedError, CloudSpecCredentialRejectedError
from app.handler import (
    OpenAPIConnectorHandler,
    _probe_timeout,
    _read_object_store,
)

# DNS is stubbed suite-wide (tests/unit/conftest.py) so the SSRF check in
# app.api_client never touches a real resolver here; its own logic is tested
# directly in test_api_client.py.


def _input(**config: object) -> PreflightInput:
    return PreflightInput(
        connection_config=BaseConnectionConfig(**config),
        timeout_seconds=60,
    )


class TestUrlMode:
    @pytest.mark.asyncio
    @respx.mock
    async def test_reachable_url_is_ready(self) -> None:
        respx.get("https://example.com/api.json").mock(
            return_value=httpx.Response(
                200, content=b"{}", headers={"content-type": "application/json"}
            )
        )
        out = await OpenAPIConnectorHandler().preflight_check(
            _input(import_type="URL", spec_url="https://example.com/api.json")
        )
        assert out.status == PreflightStatus.READY
        names = {c.name: c.passed for c in out.checks}
        assert names == {
            "spec_url_configured": True,
            "spec_source_reachable": True,
            "spec_content_type_plausible": True,
        }

    @pytest.mark.asyncio
    @respx.mock
    async def test_403_returns_not_ready_with_typed_check_row(self) -> None:
        """PF-11: the failed connect returns a populated check row — typed
        error, non-empty checks list — never an empty matrix."""
        respx.get("https://example.com/api.json").mock(return_value=httpx.Response(403))
        out = await OpenAPIConnectorHandler().preflight_check(
            _input(import_type="URL", spec_url="https://example.com/api.json")
        )
        assert out.status == PreflightStatus.NOT_READY
        assert out.checks, "PF-11: checks must never be empty on failure"
        failed = [c for c in out.checks if not c.passed]
        assert len(failed) == 1
        assert failed[0].name == "spec_source_reachable"
        assert failed[0].error is not None
        assert failed[0].error.code == "PERMISSION_OPENAPI_SPEC_FETCH"

    @pytest.mark.asyncio
    @respx.mock
    async def test_403_on_presigned_url_does_not_leak_the_signature(self) -> None:
        """PF-18: FailureDetails.message is not redacted on the wire, so the
        query string of a pre-signed spec URL must never reach it."""
        url = "https://acct.blob.core.windows.net/specs/openapi.json"
        respx.get(url + "?sig=SUPERSECRET&se=2026-01-01").mock(
            return_value=httpx.Response(403)
        )
        out = await OpenAPIConnectorHandler().preflight_check(
            _input(
                import_type="URL",
                spec_url=url + "?sig=SUPERSECRET&se=2026-01-01",
            )
        )
        failed = [c for c in out.checks if not c.passed][0]
        assert failed.error is not None
        rendered = failed.error.model_dump_json()
        assert "SUPERSECRET" not in rendered
        assert "sig=" not in rendered
        # ...while still naming the endpoint well enough to act on.
        assert "acct.blob.core.windows.net/specs/openapi.json" in failed.error.message

    @pytest.mark.asyncio
    @respx.mock
    async def test_connect_error_returns_not_ready_typed(self) -> None:
        respx.get("https://example.com/api.json").mock(
            side_effect=httpx.ConnectError("boom")
        )
        out = await OpenAPIConnectorHandler().preflight_check(
            _input(import_type="URL", spec_url="https://example.com/api.json")
        )
        assert out.status == PreflightStatus.NOT_READY
        failed = [c for c in out.checks if not c.passed]
        assert failed[0].error is not None
        assert failed[0].error.code == "SOURCE_UNAVAILABLE_OPENAPI_SPEC"

    @pytest.mark.asyncio
    @respx.mock
    async def test_redirect_is_not_ready_with_its_own_code(self) -> None:
        """Redirects are not followed (the target escapes the SSRF check), so a
        3xx is a terminal answer and must not read as a generic 4xx."""
        respx.get("https://example.com/api.json").mock(
            return_value=httpx.Response(302, headers={"location": "https://x/y.json"})
        )
        out = await OpenAPIConnectorHandler().preflight_check(
            _input(import_type="URL", spec_url="https://example.com/api.json")
        )
        assert out.status == PreflightStatus.NOT_READY
        failed = [c for c in out.checks if not c.passed][0]
        assert failed.error is not None
        assert failed.error.code == "INVALID_INPUT_OPENAPI_SPEC_REDIRECT"

    @pytest.mark.asyncio
    async def test_missing_spec_url_is_not_ready_without_probing(self) -> None:
        out = await OpenAPIConnectorHandler().preflight_check(
            _input(import_type="URL", spec_url="")
        )
        assert out.status == PreflightStatus.NOT_READY
        assert [c.name for c in out.checks] == ["spec_url_configured"]
        assert out.checks[0].error is not None
        assert out.checks[0].error.code == "INVALID_INPUT_OPENAPI_SPEC_URL_REQUIRED"
        assert out.checks[0].error.suggested_action == (
            "Set spec_url to the OpenAPI spec's HTTPS URL when import_type is 'URL'."
        )

    @pytest.mark.asyncio
    async def test_existing_local_path_spec_url_skips_probe(
        self, tmp_path: Path
    ) -> None:
        """A scheme-less spec_url that exists is the CLOUD-downloaded artifact
        shape — fetch_spec reads it directly, so there is nothing to probe."""
        spec = tmp_path / "spec.json"
        spec.write_bytes(b"{}")
        out = await OpenAPIConnectorHandler().preflight_check(
            _input(import_type="URL", spec_url=str(spec))
        )
        assert out.status == PreflightStatus.READY
        reach = [c for c in out.checks if c.name == "spec_source_reachable"][0]
        assert reach.passed is True
        assert "skipped" in reach.message

    @pytest.mark.asyncio
    async def test_missing_local_path_spec_url_is_not_ready(
        self, tmp_path: Path
    ) -> None:
        """A scheme-less spec_url that does not exist fails the run
        deterministically: fetch_spec stats it, misses, falls through to the
        HTTP path, and validate_spec_url rejects the non-HTTPS string. Green
        here would be the false green the handler exists to remove — and the
        leaf must match the one extraction raises for the same input."""
        out = await OpenAPIConnectorHandler().preflight_check(
            _input(import_type="URL", spec_url=str(tmp_path / "nope.json"))
        )
        assert out.status == PreflightStatus.NOT_READY
        reach = [c for c in out.checks if c.name == "spec_source_reachable"][0]
        assert reach.passed is False
        assert reach.error is not None
        assert reach.error.code == "INVALID_INPUT_OPENAPI_SPEC_URL_INVALID"
        assert reach.error.suggested_action
        # PF-18: the raw path never reaches the wire-visible message.
        assert str(tmp_path) not in reach.error.message
        # The advisory content-type row cannot run without a response.
        assert not [c for c in out.checks if c.name == "spec_content_type_plausible"]


def _assert_retryable_source_leaf(error: Exception, code: str) -> None:
    """A transient leaves as a leaf the gate never blocks on: retryable
    SOURCE_UNAVAILABLE, not one of its deprecated fail-open categories, and with a
    next step for the connection owner."""
    assert isinstance(error, SourceUnavailableError)
    assert error.category == FailureCategory.SOURCE_UNAVAILABLE
    assert error.to_failure_details().retryable is True
    assert error.code == code
    assert error.to_failure_details().suggested_action


class TestTransientsAreRaisedNotVoted:
    """A transient means 'ask me later', not 'the source is not ready'.

    The handler raises a retryable SOURCE_UNAVAILABLE leaf: the gate records the
    source as unverifiable and never blocks on that category. RATE_LIMITED and
    DEPENDENCY_UNAVAILABLE are the gate's deprecated fail-open categories, so a
    429 is mapped onto the same leaf. Returning NOT_READY instead would abort a
    healthy run on a spec-host blip the moment the app goes hard.
    """

    URL = "https://example.com/api.json"

    @pytest.mark.asyncio
    @respx.mock
    async def test_429_raises_a_retryable_source_unavailable_leaf(self) -> None:
        respx.get(self.URL).mock(return_value=httpx.Response(429))
        with pytest.raises(SourceUnavailableError) as excinfo:
            await OpenAPIConnectorHandler().preflight_check(
                _input(import_type="URL", spec_url=self.URL)
            )
        _assert_retryable_source_leaf(
            excinfo.value, "SOURCE_UNAVAILABLE_OPENAPI_SPEC_SOURCE"
        )

    @pytest.mark.asyncio
    @respx.mock
    async def test_5xx_raises_a_retryable_source_unavailable_leaf(self) -> None:
        respx.get(self.URL).mock(return_value=httpx.Response(503))
        with pytest.raises(SourceUnavailableError) as excinfo:
            await OpenAPIConnectorHandler().preflight_check(
                _input(import_type="URL", spec_url=self.URL)
            )
        _assert_retryable_source_leaf(
            excinfo.value, "SOURCE_UNAVAILABLE_OPENAPI_SPEC_SOURCE"
        )

    @pytest.mark.asyncio
    @respx.mock
    async def test_read_timeout_raises_a_retryable_source_unavailable_leaf(
        self,
    ) -> None:
        respx.get(self.URL).mock(side_effect=httpx.ReadTimeout("slow"))
        with pytest.raises(SourceUnavailableError) as excinfo:
            await OpenAPIConnectorHandler().preflight_check(
                _input(import_type="URL", spec_url=self.URL)
            )
        _assert_retryable_source_leaf(
            excinfo.value, "SOURCE_UNAVAILABLE_OPENAPI_SPEC_SOURCE"
        )

    @pytest.mark.asyncio
    @respx.mock
    async def test_connect_timeout_is_a_verdict_not_a_transient(self) -> None:
        """Connectivity is the canonical NOT_READY tier — a refused or
        unroutable host is a stable, customer-fixable fact."""
        respx.get(self.URL).mock(side_effect=httpx.ConnectTimeout("no route"))
        out = await OpenAPIConnectorHandler().preflight_check(
            _input(import_type="URL", spec_url=self.URL)
        )
        assert out.status == PreflightStatus.NOT_READY


class TestAdvisoryCheck:
    URL = "https://example.com/api.json"

    @pytest.mark.asyncio
    @respx.mock
    async def test_html_response_is_advisory_not_blocking(self) -> None:
        """PF-12: an advisory failure leaves the verdict READY and the run
        proceeds — it must never produce NOT_READY. The failure is not lost:
        it stays visible in the check rows and in the summary message, which
        is where it lives now that PreflightStatus.PARTIAL is deprecated
        (removed in SDK v3.40.0)."""
        respx.get(self.URL).mock(
            return_value=httpx.Response(
                200,
                content=b"<html>login</html>",
                headers={"content-type": "text/html"},
            )
        )
        out = await OpenAPIConnectorHandler().preflight_check(
            _input(import_type="URL", spec_url=self.URL)
        )
        assert out.status == PreflightStatus.READY
        advisory = [c for c in out.checks if c.name == "spec_content_type_plausible"][0]
        assert advisory.passed is False
        assert advisory.error is not None
        assert "spec_content_type_plausible" in out.message
        reachable = [c for c in out.checks if c.name == "spec_source_reachable"][0]
        assert reachable.passed is True

    @pytest.mark.asyncio
    @respx.mock
    async def test_missing_content_type_does_not_trip_the_advisory(self) -> None:
        """Plenty of endpoints serve a good spec with no content-type; a false
        advisory failure is worse than no advisory check."""
        respx.get(self.URL).mock(return_value=httpx.Response(200, content=b"{}"))
        out = await OpenAPIConnectorHandler().preflight_check(
            _input(import_type="URL", spec_url=self.URL)
        )
        assert out.status == PreflightStatus.READY


class TestCloudMode:
    @pytest.mark.asyncio
    async def test_location_configured_is_ready(self) -> None:
        out = await OpenAPIConnectorHandler().preflight_check(
            _input(import_type="CLOUD", spec_prefix="specs", spec_key="a.json")
        )
        assert out.status == PreflightStatus.READY
        # PF-15: the check row states what it does NOT probe.
        assert "does not probe" in out.checks[0].message

    @pytest.mark.asyncio
    async def test_missing_location_is_not_ready(self) -> None:
        out = await OpenAPIConnectorHandler().preflight_check(
            _input(import_type="CLOUD", spec_prefix="", spec_key="")
        )
        assert out.status == PreflightStatus.NOT_READY
        assert out.checks[0].error is not None
        assert out.checks[0].error.code == (
            "INVALID_INPUT_OPENAPI_CLOUD_SPEC_LOCATION_REQUIRED"
        )
        assert out.checks[0].error.suggested_action == (
            "Set spec_prefix or spec_key in the connection configuration "
            "when import_type is 'CLOUD'."
        )


class TestCloudCredentialProbe:
    """The CLOUD path's object-store credential probe.

    Motivated by a production run whose gate returned READY and then failed in
    ``download_cloud_spec`` on an AssumeRole rejection: the readiness surface
    the gate reported did not include the credential extraction depends on.
    """

    @staticmethod
    def _cloud_input(**creds: list[HandlerCredential]) -> PreflightInput:
        return PreflightInput(
            connection_config=BaseConnectionConfig(
                import_type="CLOUD", spec_prefix="specs", spec_key="a.json"
            ),
            timeout_seconds=60,
            credentials_by_name=creds,
        )

    @staticmethod
    def _creds() -> list[HandlerCredential]:
        return [
            HandlerCredential(key="authType", value="s3"),
            HandlerCredential(key="extra.aws_role_arn", value="arn:aws:iam::1:role/r"),
            HandlerCredential(key="extra.region", value="ap-southeast-2"),
        ]

    @pytest.mark.asyncio
    async def test_readable_store_is_ready(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _ok(raw: dict, prefix: str, key: str) -> bool:
            assert prefix == "specs"
            assert key == "a.json"
            return True

        monkeypatch.setattr("app.handler._read_object_store", _ok)
        out = await OpenAPIConnectorHandler().preflight_check(
            self._cloud_input(object_store=self._creds())
        )
        assert out.status == PreflightStatus.READY
        assert {c.name: c.passed for c in out.checks}["cloud_spec_credential_valid"]

    @pytest.mark.asyncio
    async def test_unresolved_credential_does_not_false_fail(self) -> None:
        """An empty group means "no credential reached the gate", which the gate
        also returns for a trigger carrying no metadata. Failing on it would
        block runs whose credential extraction resolves perfectly well."""
        out = await OpenAPIConnectorHandler().preflight_check(self._cloud_input())
        assert out.status == PreflightStatus.READY
        row = next(c for c in out.checks if c.name == "cloud_spec_credential_valid")
        assert row.passed
        assert "not probed" in row.message

    @pytest.mark.parametrize(
        ("exc", "code"),
        [
            ("UnauthenticatedError", "AUTH_OPENAPI_CLOUD_SPEC_CREDENTIAL"),
            ("PermissionDeniedError", "PERMISSION_OPENAPI_CLOUD_SPEC"),
            ("NotFoundError", "NOT_FOUND_OPENAPI_CLOUD_SPEC"),
        ],
    )
    @pytest.mark.asyncio
    async def test_attributable_failure_is_not_ready_and_typed(
        self, monkeypatch: pytest.MonkeyPatch, exc: str, code: str
    ) -> None:
        import obstore.exceptions as obstore_exceptions

        raised = getattr(obstore_exceptions, exc)("store said no")
        debug_calls: list[tuple[object, ...]] = []
        sanitized_cause = "sanitized cause"
        monkeypatch.setattr(
            "app.handler.sanitize_cause_repr", lambda _exc: sanitized_cause
        )

        class _CaptureLogger:
            def debug(self, *args: object) -> None:
                debug_calls.append(args)

        monkeypatch.setattr("app.handler.logger", _CaptureLogger())

        async def _fail(raw: dict, prefix: str, key: str) -> None:
            raise raised

        monkeypatch.setattr("app.handler._read_object_store", _fail)
        out = await OpenAPIConnectorHandler().preflight_check(
            self._cloud_input(object_store=self._creds())
        )
        assert out.status == PreflightStatus.NOT_READY
        row = next(c for c in out.checks if c.name == "cloud_spec_credential_valid")
        assert row.passed is False
        assert row.error is not None
        assert row.error.code == code
        assert debug_calls == [
            ("cloud_spec_credential_valid failed: %s", sanitized_cause)
        ]

    @pytest.mark.asyncio
    async def test_generic_status_401_blocks_as_rejected_credential(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A rejected Azure secret surfaces as a GenericError carrying only the
        status text. Before it was read, this case reported a transient and the
        gate let a run through that could only fail on the same 401."""
        from obstore.exceptions import GenericError

        async def _fail(raw: dict, prefix: str, key: str) -> None:
            raise GenericError(
                "Generic MicrosoftAzure error: Error performing token request: "
                "Server returned non-2xx status code: 401 Unauthorized: "
                '{"error":"invalid_client"}'
            )

        monkeypatch.setattr("app.handler._read_object_store", _fail)
        out = await OpenAPIConnectorHandler().preflight_check(
            self._cloud_input(object_store=self._creds())
        )
        assert out.status == PreflightStatus.NOT_READY
        row = next(c for c in out.checks if c.name == "cloud_spec_credential_valid")
        assert row.error is not None
        assert row.error.code == "AUTH_OPENAPI_CLOUD_SPEC_CREDENTIAL"
        assert row.error.category == FailureCategory.AUTH
        assert row.error.retryable is False

    @pytest.mark.asyncio
    async def test_wrapped_cause_is_still_classified(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The SDK wraps object-store failures in StorageError, whose leaf is
        PLATFORM. Classification must read the cause, or the probe fails open on
        the exact case it exists to catch."""
        from application_sdk.storage.errors import StorageError
        from obstore.exceptions import UnauthenticatedError

        async def _fail(raw: dict, prefix: str, key: str) -> None:
            try:
                raise UnauthenticatedError("assume role rejected")
            except UnauthenticatedError as inner:
                raise StorageError("Failed to head key", cause=inner) from inner

        monkeypatch.setattr("app.handler._read_object_store", _fail)
        out = await OpenAPIConnectorHandler().preflight_check(
            self._cloud_input(object_store=self._creds())
        )
        assert out.status == PreflightStatus.NOT_READY
        row = next(c for c in out.checks if c.name == "cloud_spec_credential_valid")
        assert row.error is not None
        assert row.error.code == "AUTH_OPENAPI_CLOUD_SPEC_CREDENTIAL"
        assert row.error.audience.value == "USER"
        assert row.error.retryable is False

    @pytest.mark.asyncio
    async def test_unattributable_failure_is_raised_not_voted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _fail(raw: dict, prefix: str, key: str) -> None:
            raise RuntimeError("something else entirely")

        monkeypatch.setattr("app.handler._read_object_store", _fail)
        with pytest.raises(SourceUnavailableError) as caught:
            await OpenAPIConnectorHandler().preflight_check(
                self._cloud_input(object_store=self._creds())
            )
        _assert_retryable_source_leaf(
            caught.value, "SOURCE_UNAVAILABLE_OPENAPI_CLOUD_SPEC_STORE"
        )
        # PF-17: the chain out of the credential-holding frame is severed.
        assert caught.value.__suppress_context__ is True
        assert (
            "something else entirely" not in caught.value.to_failure_details().message
        )

    @pytest.mark.asyncio
    async def test_overrun_is_a_transient_not_a_verdict(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _hang(raw: dict, prefix: str, key: str) -> None:
            await asyncio.sleep(10)

        monkeypatch.setattr("app.handler._read_object_store", _hang)
        monkeypatch.setattr("app.handler._probe_timeout", lambda _budget: 0.01)
        with pytest.raises(SourceUnavailableError) as caught:
            await OpenAPIConnectorHandler().preflight_check(
                self._cloud_input(object_store=self._creds())
            )
        _assert_retryable_source_leaf(
            caught.value, "SOURCE_UNAVAILABLE_OPENAPI_CLOUD_SPEC_STORE"
        )
        assert caught.value.__suppress_context__ is True

    @pytest.mark.asyncio
    async def test_missing_location_short_circuits_the_probe(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _boom(raw: dict, prefix: str, key: str) -> None:
            raise AssertionError("probe must not run when the location is invalid")

        monkeypatch.setattr("app.handler._read_object_store", _boom)
        out = await OpenAPIConnectorHandler().preflight_check(
            PreflightInput(
                connection_config=BaseConnectionConfig(
                    import_type="CLOUD", spec_prefix="", spec_key=""
                ),
                timeout_seconds=60,
                credentials_by_name={"object_store": TestCloudCredentialProbe._creds()},
            )
        )
        assert out.status == PreflightStatus.NOT_READY
        assert [c.name for c in out.checks] == ["cloud_spec_location_configured"]

    @pytest.mark.asyncio
    async def test_inline_credentials_are_probed_on_the_ui_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A direct handler call (tests, local dev) passes credentials inline,
        not through the gate's named ref; the probe still runs on them."""
        seen: dict[str, object] = {}

        async def _capture(raw: dict, prefix: str, key: str) -> bool:
            seen["raw"] = raw
            return True

        monkeypatch.setattr("app.handler._read_object_store", _capture)
        out = await OpenAPIConnectorHandler().preflight_check(
            PreflightInput(
                connection_config=BaseConnectionConfig(
                    import_type="CLOUD", spec_prefix="specs", spec_key="a.json"
                ),
                timeout_seconds=60,
                credentials=self._creds(),
            )
        )
        assert out.status == PreflightStatus.READY
        assert seen["raw"] == {
            "authType": "s3",
            "extra": {
                "aws_role_arn": "arn:aws:iam::1:role/r",
                "region": "ap-southeast-2",
            },
        }

    def test_severed_context_is_not_walked(self) -> None:
        """A `raise ... from None` upstream means that context is not the cause.
        Walking it anyway would attribute an unrelated earlier failure to the
        credential."""
        from obstore.exceptions import UnauthenticatedError

        try:
            raise UnauthenticatedError("an unrelated earlier failure")
        except UnauthenticatedError:
            severed = RuntimeError("the actual failure")
            try:
                raise severed from None
            except RuntimeError as exc:
                assert exc.__context__ is not None
                assert classify_store_failure(exc) is None

    def test_azure_token_401_is_a_rejected_credential(self) -> None:
        """An Azure secret the identity provider refuses arrives as a
        GenericError from the token request — only its text says 401."""
        from obstore.exceptions import GenericError

        failure = classify_store_failure(
            GenericError(
                "Generic MicrosoftAzure error: Error performing token request: "
                "Error performing POST https://login.microsoftonline.com/"
                "example-tenant/oauth2/v2.0/token in 77ms - Server returned "
                "non-2xx status code: 401 Unauthorized: "
                '{"error":"invalid_client","error_codes":[7000215]}'
            )
        )
        assert isinstance(failure, CloudSpecCredentialRejectedError)
        assert failure.audience.name == "USER"
        assert failure.effective_retryable is False
        assert "secret value, not the secret ID" in (failure.suggested_action or "")

    def test_wrapped_status_403_is_access_denied(self) -> None:
        """The SDK wraps the driver error; the walk still reaches its status."""
        try:
            raise RuntimeError(
                "Generic GCS error: Client error with status 403 Forbidden: "
                "<Error><Code>AccessDenied</Code></Error>"
            )
        except RuntimeError as driver:
            try:
                raise ValueError("Failed to head key 'specs/a.json'") from driver
            except ValueError as exc:
                failure = classify_store_failure(exc)
        assert isinstance(failure, CloudSpecAccessDeniedError)
        assert failure.effective_retryable is False

    def test_status_503_stays_unattributed(self) -> None:
        """An outage status is not the connection owner's to fix."""
        assert (
            classify_store_failure(
                RuntimeError("non-2xx status code: 503 Service Unavailable")
            )
            is None
        )

    def test_unknown_failure_stays_unattributed(self) -> None:
        """None is what reports a transient. Guessing here would make the gate
        fail closed on an object-store outage."""
        assert classify_store_failure(RuntimeError("who knows")) is None

    @staticmethod
    def _no_probe(monkeypatch: pytest.MonkeyPatch) -> None:
        async def _boom(raw: dict, prefix: str, key: str) -> bool:
            raise AssertionError("must not probe a store the run will not read")

        monkeypatch.setattr("app.handler._read_object_store", _boom)

    @pytest.mark.asyncio
    async def test_credential_without_key_or_role_auth_is_not_probed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A GCS service account or ADLS access key travels in ``password`` with
        no ``username``. has_valid_auth reads that as no auth, so
        download_cloud_spec reads the tenant store, and a verdict on the
        customer bucket would describe a store the run never touches."""
        self._no_probe(monkeypatch)
        out = await OpenAPIConnectorHandler().preflight_check(
            self._cloud_input(
                object_store=[
                    HandlerCredential(key="authType", value="gcs"),
                    HandlerCredential(key="password", value="{}"),
                    HandlerCredential(key="extra.gcs_bucket", value="b"),
                ]
            )
        )
        assert out.status == PreflightStatus.READY
        row = next(c for c in out.checks if c.name == "cloud_spec_credential_valid")
        assert row.passed
        assert "tenant store" in row.message
        assert "not probed" in row.message

    @pytest.mark.asyncio
    async def test_malformed_extra_is_named_in_the_unprobed_row(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A credential whose ``extra`` is not JSON reads as no role auth, so the
        run reads the tenant store. The row has to say why, because the run's log
        line for it is DEBUG and the row is what the connection owner sees."""
        self._no_probe(monkeypatch)
        out = await OpenAPIConnectorHandler().preflight_check(
            self._cloud_input(
                object_store=[
                    HandlerCredential(key="authType", value="s3"),
                    HandlerCredential(key="extra", value="{not json"),
                ]
            )
        )
        assert out.status == PreflightStatus.READY
        row = next(c for c in out.checks if c.name == "cloud_spec_credential_valid")
        assert row.passed
        assert "extra" in row.message
        assert "not valid JSON" in row.message
        assert "{not json" not in row.message

    @pytest.mark.asyncio
    async def test_openapi_credential_takes_precedence_and_is_not_probed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Extraction routes a pre-built openapi_credential ahead of
        cloud_source, so probing cloud_source would check the wrong store."""
        self._no_probe(monkeypatch)
        out = await OpenAPIConnectorHandler().preflight_check(
            PreflightInput(
                connection_config=BaseConnectionConfig(
                    import_type="CLOUD",
                    spec_key="a.json",
                    openapi_credential={"credential_guid": "other-guid"},
                ),
                timeout_seconds=60,
                credentials_by_name={"object_store": self._creds()},
            )
        )
        assert out.status == PreflightStatus.READY
        row = next(c for c in out.checks if c.name == "cloud_spec_credential_valid")
        assert row.passed
        assert "openapi_credential" in row.message

    @pytest.mark.asyncio
    async def test_prefix_with_no_spec_is_not_ready(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _empty(raw: dict, prefix: str, key: str) -> bool:
            return False

        monkeypatch.setattr("app.handler._read_object_store", _empty)
        out = await OpenAPIConnectorHandler().preflight_check(
            PreflightInput(
                connection_config=BaseConnectionConfig(
                    import_type="CLOUD", spec_prefix="specs"
                ),
                timeout_seconds=60,
                credentials_by_name={"object_store": self._creds()},
            )
        )
        assert out.status == PreflightStatus.NOT_READY
        row = next(c for c in out.checks if c.name == "cloud_spec_credential_valid")
        assert row.error is not None
        assert row.error.code == "NOT_FOUND_OPENAPI_CLOUD_SPEC"


class TestReadObjectStore:
    """The prefix-only listing must prove what extraction will find, using the
    suffix filter download_cloud_spec downloads with."""

    @staticmethod
    async def _read_prefix(
        monkeypatch: pytest.MonkeyPatch, listing: dict[str, list]
    ) -> bool:
        import obstore
        from application_sdk.storage.cloud import CloudStore

        class _Store:
            store = object()

        async def _list(store: object, prefix: str | None) -> dict[str, list]:
            assert prefix == "specs"
            return listing

        monkeypatch.setattr(CloudStore, "from_credentials", lambda raw: _Store())
        monkeypatch.setattr(obstore, "list_with_delimiter_async", _list)
        return await _read_object_store({}, "specs", "")

    @pytest.mark.parametrize(
        ("listing", "found"),
        [
            ({"common_prefixes": [], "objects": []}, False),
            ({"common_prefixes": [], "objects": [{"path": "specs/a.txt"}]}, False),
            ({"common_prefixes": [], "objects": [{"path": "specs/A.JSON"}]}, True),
            ({"common_prefixes": [], "objects": [{"path": "specs/a.yml"}]}, True),
            # A subdirectory may hold a spec one level deeper than this listing
            # sees, and extraction recurses into it, so it is not a miss.
            ({"common_prefixes": ["specs/v1/"], "objects": []}, True),
        ],
    )
    @pytest.mark.asyncio
    async def test_prefix_listing_verdict(
        self,
        monkeypatch: pytest.MonkeyPatch,
        listing: dict[str, list],
        found: bool,
    ) -> None:
        assert await self._read_prefix(monkeypatch, listing) is found


class TestNamedCredentialRef:
    def test_gate_resolves_the_object_store_credential(self) -> None:
        """``cloud_source`` is the CLOUD path's credential widget, so the guid
        arrives there and never on the top-level triple. Without the declared
        ref the gate resolves nothing and the probe can never run."""
        # Asserting on what the gate actually builds is the only way to prove the
        # named ref is read. Raised with the SDK team; drop once it is public.
        # conformance: ignore[P005] the gate envelope has no public re-export, absent from application_sdk.execution / .app / .handler
        from application_sdk.execution._temporal.preflight_gate import (
            PreflightGateInput,
        )

        from app.contracts import OpenAPIConnectorInput

        gate_input = PreflightGateInput.from_extraction_input(
            OpenAPIConnectorInput.model_validate(
                {
                    "workflow_id": "w",
                    "import_type": "CLOUD",
                    "spec_key": "a.json",
                    "cloud_source": "some-guid",
                }
            ),
            "crawler",
        )
        assert gate_input.credential_ref_fields == {"object_store": "cloud_source"}
        assert gate_input.extraction_snapshot["cloud_source"] == "some-guid"

    @pytest.mark.asyncio
    async def test_openapi_credential_reaches_the_handler_on_the_gate_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The precedence guard reads openapi_credential off the config the gate
        builds. If the gate ever strips it the way it strips the routing
        fields, the guard goes blind and the probe checks cloud_source while
        the run reads openapi_credential."""
        # conformance: ignore[P005] the gate envelope has no public re-export, absent from application_sdk.execution / .app / .handler
        from application_sdk.execution._temporal.preflight_gate import (
            PreflightGateInput,
            _gate_preflight_input,
        )

        from app.contracts import OpenAPIConnectorInput

        async def _boom(raw: dict, prefix: str, key: str) -> bool:
            raise AssertionError("must not probe cloud_source")

        monkeypatch.setattr("app.handler._read_object_store", _boom)
        gate_input = PreflightGateInput.from_extraction_input(
            OpenAPIConnectorInput.model_validate(
                {
                    "workflow_id": "w",
                    "import_type": "CLOUD",
                    "spec_key": "a.json",
                    "cloud_source": "some-guid",
                    "openapi_credential": {
                        "name": "openapi",
                        "credential_type": "unknown",
                        "credential_guid": "other-guid",
                    },
                }
            ),
            "crawler",
        )
        by_name = {"object_store": TestCloudCredentialProbe._creds()}
        try:  # application-sdk#5540 and later
            from application_sdk.preflight.runner import ResolvedCredentials
        except ImportError:
            # Remove once the SDK pin includes application-sdk#5540 (FND-6208).
            preflight_input, _ = _gate_preflight_input(gate_input, [], by_name, 60)
        else:
            preflight_input = _gate_preflight_input(
                gate_input, ResolvedCredentials(by_name=by_name), 60
            )
        out = await OpenAPIConnectorHandler().preflight_check(preflight_input)
        row = next(c for c in out.checks if c.name == "cloud_spec_credential_valid")
        assert row.passed
        assert "openapi_credential" in row.message

    def test_run_input_subclasses_the_sdk_input(self) -> None:
        """Backs the P013 suppression in app/connector.py: the static check
        cannot follow the base through the generated module, so the guarantee it
        would have given is asserted here instead."""
        import typing

        from application_sdk.contracts import Input

        from app.connector import OpenAPIConnector

        resolved = typing.get_type_hints(OpenAPIConnector.run)["input"]
        assert issubclass(resolved, Input)

    def test_ref_map_is_a_classvar_not_a_field(self) -> None:
        """Declared as a pydantic field the gate reads {} and silently falls
        back to single-credential resolution."""
        from app.contracts import OpenAPIConnectorInput

        assert "preflight_credential_refs" not in OpenAPIConnectorInput.model_fields


class TestProbeTimeout:
    def test_always_strictly_inside_the_enforced_budget(self) -> None:
        assert _probe_timeout(150) == 30.0  # ceiling
        assert _probe_timeout(60) == 30.0  # ceiling
        assert _probe_timeout(20) == 16.0  # 80% of the remaining budget
        # The old floor returned 5.0 here — larger than the budget itself,
        # which makes the enforced deadline decorative.
        assert _probe_timeout(6) == pytest.approx(4.8)
        assert _probe_timeout(1) == 1.0


class TestGateWiring:
    def test_handler_is_discoverable_from_the_app_module(self) -> None:
        """The gate finds the handler by convention ({AppClassName}Handler in
        the App class's module), which this app satisfies with a re-export in
        app/connector.py. Without this test an import cleanup silently drops
        every check back to the SDK no-op handler and nothing fails."""
        from application_sdk.discovery import load_handler_class

        assert (
            load_handler_class("app.connector:OpenAPIConnector")
            is OpenAPIConnectorHandler
        )
