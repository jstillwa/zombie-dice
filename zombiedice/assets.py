"""Public URLs for static assets bundled with the app.

Flask serves `zombiedice/static/` at `/static/` (see web.py). Chat images
(Slack accessories, Mattermost thumbnails) can't reference a file path — they
need a reachable https URL — so `static_url` returns an absolute URL, or None
when the service's public base URL isn't configured (callers then omit the
image and fall back to text)."""

import os

ASH_IMAGE = "evildead_ash.png"


def public_base_url():
    """Where this service is reachable, for button callbacks, the register
    page, and static assets. PUBLIC_BASE_URL wins; falls back to the domain
    Railway injects."""
    url = os.environ.get("PUBLIC_BASE_URL")
    if not url:
        domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN")
        url = f"https://{domain}" if domain else ""
    return url.rstrip("/")


def static_url(filename):
    base = public_base_url()
    return f"{base}/static/{filename}" if base else None
