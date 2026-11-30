import json

import httpx

from domain_discovery.verification import cloudflare_check, dns_check, fetch_checks, porkbun_check, rdap_check


def test_registrar_does_not_treat_unavailable_as_registered():
    assert cloudflare_check({"registrable": False, "reason": "domain_unavailable"}, "example.com").status == "UNAVAILABLE"
    assert cloudflare_check({"registrable": False, "reason": "domain_premium"}, "sample.ai").status == "INCONCLUSIVE"
    assert porkbun_check({"avail": "no"}, "sample.ai").status == "UNAVAILABLE"
    assert porkbun_check({"avail": "no", "note": "This domain is registered."}, "sample.ai").status == "REGISTERED"


def test_exact_availability_parses_price_and_billing_term():
    result = cloudflare_check({"registrable": True, "tier": "standard", "pricing": {
        "currency": "USD", "registration_cost": "80.00", "renewal_cost": "80.00"}}, "sample.ai")
    assert result.status == "CONFIRMED_AVAILABLE"
    assert result.minimum_years == 2
    assert result.registration_price == 80
    result = porkbun_check({"avail": "yes", "price": "500", "minDuration": 2, "premium": "yes"}, "sample.ai")
    assert result.status == "PREMIUM_AVAILABLE"
    assert result.renewal_price is None


def test_negative_dns_and_rdap_remain_nondecisive():
    assert dns_check({"Status": 3}, "sample.ai").status == "DNS_NEGATIVE"
    assert rdap_check(httpx.Response(404), {"errorCode": 404}, "sample.ai").status == "RDAP_NOT_FOUND"
    assert rdap_check(httpx.Response(404), {}, "sample.ai").status == "VERIFICATION_FAILED"
    assert rdap_check(httpx.Response(404, headers={"Content-Type": "application/rdap+json"}), {}, "sample.com").status == "RDAP_NOT_FOUND"
    assert rdap_check(httpx.Response(200), {"objectClassName": "domain", "ldhName": "different.ai"}, "sample.ai").status == "VERIFICATION_FAILED"


def test_read_only_endpoint_preserves_batch_and_retry_after():
    domains = ("sample.ai", "second-sample.ai")

    def mock(request):
        assert str(request.url) == "https://api.cloudflare.com/client/v4/accounts/test/registrar/domain-check"
        assert request.method == "POST"
        assert json.loads(request.content) == {"domains": list(domains)}
        return httpx.Response(429, headers={"Retry-After": "42"}, json={})

    credentials = {"CLOUDFLARE_ACCOUNT_ID": "test", "CLOUDFLARE_API_TOKEN": "test"}
    with httpx.Client(transport=httpx.MockTransport(mock)) as client:
        response = fetch_checks(client, "cloudflare", domains, credentials, {})

    assert response.retry and response.delay == 42
    assert {domain: check.status for domain, check in response.records.items()} == dict.fromkeys(
        domains, "VERIFICATION_FAILED"
    )
