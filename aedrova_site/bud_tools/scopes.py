"""The OAuth scopes each Bud connection requests and the scopes it may store.

Most write access comes from the provider's app configuration rather than a per-token scope
(GitHub App, Notion, the Stripe App, the Vercel integration). When the owner has enabled that
access, a connection records the synthetic ``aedrova:write`` scope so the registry can tell
write-capable grants from older read-only ones. Figma uses real comment scopes instead, and
requests them only while its write flag is on.

GitHub App repository permissions the Bud tools need (set in the app's settings, not here):
Issues: Read & write (issues, labels, comments); Pull requests: Read & write (list, read,
open, comment on and request reviews of pull requests); Checks: Read (the checks summary in
a pull request read; without it the read says "Not available"); Metadata: Read. Merging
through the API also needs Contents: Read & write by our reading of GitHub's permission
reference (a merge writes a commit to the base branch); Contents: Read is not enough to
merge. Check that against GitHub's "Permissions required for GitHub Apps" before enabling.
"""

from aedrova_site.bud_tools.registry import WRITE_FLAGS
from aedrova_site.social.providers import BufferAdapter

WRITE_SCOPE = "aedrova:write"
SYNTHETIC = frozenset({"github", "notion", "stripe", "vercel"})
REQUESTED = {
    "buffer": BufferAdapter.SCOPES,
    "github": "offline_access",
    "figma": "file_content:read",
    # Only files a member picks in Google's Picker, and files Aedrova creates.
    "google": "openid email https://www.googleapis.com/auth/drive.file",
}
WRITE_REQUESTS = {"figma": "file_comments:read,file_comments:write"}


def writes_enabled(config, provider):
    flag = WRITE_FLAGS.get(provider)
    return bool(flag and getattr(config, flag, False))


def requested(config, provider):
    """The scope parameter sent to the provider under this configuration."""
    scope = REQUESTED.get(provider, "")
    if provider in WRITE_REQUESTS and writes_enabled(config, provider):
        scope += "," + WRITE_REQUESTS[provider]
    return scope


def grantable_scopes(config, provider):
    """Every scope a new connection for this provider can store under this configuration."""
    result = set(requested(config, provider).replace(",", " ").split())
    if provider in SYNTHETIC and writes_enabled(config, provider):
        result.add(WRITE_SCOPE)
    return frozenset(result)
