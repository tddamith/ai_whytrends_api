"""Settings read from env files."""
from app.core.config import Settings


def test_a_comment_after_an_empty_value_is_not_the_value(monkeypatch):
    monkeypatch.setenv("DISTRIBUTION_REDIRECT_URL", "      # e.g. https://example.com/callback")
    monkeypatch.setenv("MAIL_FROM", "BuzzWhy <no-reply@example.com>")
    s = Settings(_env_file=None)
    assert s.distribution_redirect_url == "" and s.mail_from == "BuzzWhy <no-reply@example.com>"


def test_shared_secret_fills_the_website_secrets_unless_they_are_set():
    from app.core.config import Settings
    s = Settings(_env_file=None, shared_secret="one", web_revalidate_secret="", og_render_secret="")
    assert s.web_revalidate_secret == s.og_render_secret == "one"
    assert Settings(_env_file=None, shared_secret="one", og_render_secret="own", web_revalidate_secret="").og_render_secret == "own"
