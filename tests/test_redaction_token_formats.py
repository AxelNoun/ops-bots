import pytest

from context_engine.formatter import scan_and_redact

# Fake tokens are assembled at runtime so no literal credential-shaped string lives in the repo.
_ALNUM = "aB3dE5gH7jK9mN1pQ2rS4tU6vW8xY0zA1cD3fG5hJ7kL9"


def _fake(prefix: str, n: int) -> str:
    return prefix + (_ALNUM * 3)[:n]


@pytest.mark.parametrize(
    "token",
    [
        _fake("gh" + "o_", 36),
        _fake("gh" + "s_", 36),
        _fake("gh" + "u_", 36),
        _fake("AI" + "za", 35),
        "https://discord.com/api/" + "webhooks/1234567890123456789/" + _fake("", 68),
        _fake("xo" + "xb-", 40),
    ],
)
def test_common_token_formats_are_redacted(token):
    redacted, count = scan_and_redact(f"pasted in #ops: {token} thanks", redact_emails=True)
    assert token not in redacted
    assert count >= 1


def test_bearer_and_password_assignments_are_redacted():
    secret = _fake("", 40)
    for line in (f"Authorization: Bearer {secret}", f"password={secret}"):
        redacted, _ = scan_and_redact(line)
        assert secret not in redacted


def test_discord_token_pattern_no_longer_matches_literal_pipe():
    text = "|" + "a" * 24 + "." + "b" * 6 + "." + "c" * 27
    redacted, count = scan_and_redact(text)
    assert redacted == text and count == 0


def test_plain_prose_is_left_untouched():
    text = "The bearer of this message is the ONR coordinator; see https://discord.com/channels/1/2/3."
    assert scan_and_redact(text) == (text, 0)
