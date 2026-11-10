"""Anti-SSRF URL validation (SEC-31): only public https URLs reach the extraction API."""

import pytest

from atalaya_agent.security.urls import UnsafeUrlError, validate_public_url

PUBLIC_IP = "93.184.215.14"


def resolver_to(*addresses: str):  # type: ignore[no-untyped-def]
    calls: list[str] = []

    async def resolve(host: str) -> list[str]:
        calls.append(host)
        return list(addresses)

    resolve.calls = calls  # type: ignore[attr-defined]
    return resolve


async def test_accepts_public_https_url() -> None:
    resolve = resolver_to(PUBLIC_IP)
    url = await validate_public_url("https://Example.COM/about?x=1#team", resolve=resolve)
    assert url == "https://example.com/about?x=1"
    assert resolve.calls == ["example.com"]


async def test_accepts_explicit_443_and_idn() -> None:
    resolve = resolver_to(PUBLIC_IP)
    assert await validate_public_url("https://example.com:443/", resolve=resolve) == (
        "https://example.com/"
    )
    assert await validate_public_url("https://bücher.example/", resolve=resolve) == (
        "https://xn--bcher-kva.example/"
    )


@pytest.mark.parametrize(
    "url",
    [
        # schemes
        "http://example.com/",
        "file:///etc/passwd",
        "ftp://example.com/",
        "gopher://example.com/",
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "//example.com/",
        "example.com",
        # loopback / localhost
        "https://localhost/",
        "https://LOCALHOST./",
        "https://api.localhost/",
        "https://127.0.0.1/",
        "https://127.1/",
        "https://2130706433/",
        "https://0x7f000001/",
        "https://0177.0.0.1/",
        "https://0/",
        "https://0.0.0.0/",
        # private / link-local / metadata
        "https://10.0.0.1/",
        "https://172.16.5.4/",
        "https://192.168.1.1/",
        "https://169.254.169.254/latest/meta-data/",
        "https://100.64.0.1/",
        # IPv6
        "https://[::1]/",
        "https://[::]/",
        "https://[fe80::1]/",
        "https://[fc00::1]/",
        "https://[fd12:3456::1]/",
        "https://[::ffff:127.0.0.1]/",
        "https://[::ffff:169.254.169.254]/",
        "https://[64:ff9b::7f00:1]/",
        "https://[2002:7f00:1::]/",
        # internal names
        "https://intranet/",
        "https://printer.local/",
        "https://db.internal/",
        "https://nas.home.arpa/",
        "https://metadata.google.internal/",
        # ports
        "https://example.com:8443/",
        "https://example.com:22/",
        "https://example.com:0/",
        # credentials in URL, malformed
        "https://user:pass@example.com/",
        "https://user@example.com/",
        "https://exa mple.com/",
        "https://example.com/\npath",
        "https:///nohost",
        "https://" + "a" * 2050 + ".com/",
    ],
)
async def test_rejects_unsafe_urls_without_resolving_or_calling_out(url: str) -> None:
    resolve = resolver_to(PUBLIC_IP)
    with pytest.raises(UnsafeUrlError):
        await validate_public_url(url, resolve=resolve)
    assert resolve.calls == []


@pytest.mark.parametrize(
    "addresses",
    [
        ("10.1.2.3",),
        ("127.0.0.1",),
        ("169.254.169.254",),
        ("::1",),
        ("fd00::5",),
        (PUBLIC_IP, "192.168.0.10"),  # any private answer is enough to reject (rebinding)
    ],
)
async def test_rejects_domain_resolving_to_private_ip(addresses: tuple[str, ...]) -> None:
    with pytest.raises(UnsafeUrlError, match="non-public"):
        await validate_public_url("https://evil.example/", resolve=resolver_to(*addresses))


async def test_rejects_unresolvable_domain() -> None:
    with pytest.raises(UnsafeUrlError, match="resolve"):
        await validate_public_url("https://nx.example/", resolve=resolver_to())


async def test_error_message_does_not_echo_long_urls() -> None:
    url = "https://user:supersecretpassword@example.com/"
    with pytest.raises(UnsafeUrlError) as exc:
        await validate_public_url(url, resolve=resolver_to(PUBLIC_IP))
    assert "supersecretpassword" not in str(exc.value)
