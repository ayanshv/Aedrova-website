"""Shared verified-connection presentation for every Bud provider."""

from pathlib import Path

from fastapi.templating import Jinja2Templates

from aedrova_site.bud_providers import CATALOG, is_browser

COPY = {
    "buffer": ("is linked to Buffer. Choose profiles in Social."),
    "github": "can now read your repository, issues, pull requests and deployments.",
    "supabase": "can now read your project’s tables, migrations, logs and advisors.",
    "figma": "can now explore the structure and labels in your selected design file.",
    "notion": "can now read the page you shared and its content.",
    "stripe": "can now check your account’s available and pending balance.",
    "search": "can now find web sources for your selected research topic.",
    "vercel": "can now check your project and recent deployments.",
    "linear": "can now read your Linear teams, projects, issues and comments.",
    "google": "can now use the Google files you pick and the ones it creates.",
    "google_docs": "can now use the Google Docs you pick and the ones it creates.",
    "google_slides": "can now use the Google Slides you pick and the ones it creates.",
    "google_sheets": "can now use the Google Sheets you pick and the ones it creates.",
}
COPY.update(
    {
        key: "can now open " + CATALOG[key][0] + " in your own browser on your computer."
        for key in CATALOG
        if is_browser(key)
    }
)


def consent(provider):
    """The line shown before a member connects a tool for the whole workspace."""
    name = CATALOG[provider][0]
    return "Connect " + name + " to this workspace. Buds that work with " + name + " can use it."


TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")


def confirmation(request, provider, bud, *, selecting=False):
    """``bud`` is None when a member connected the tool for the workspace, not from a Bud."""
    if bud is None:
        name = CATALOG[provider][0]
        return TEMPLATES.TemplateResponse(
            request=request,
            name="bud-connected.html",
            context={
                "provider": name,
                "bud_name": "",
                "workspace_line": "Buds that work with " + name + " can use it.",
                "selecting": selecting,
                "publishing": provider == "buffer",
            },
        )
    looks = ("builder", "designer", "marketing", "finance", "research", "product")
    look = bud.get("appearance", "auto")
    if look not in looks:
        role = str(bud.get("role", "builder")).lower().split(" · ")[0]
        look = role if role in looks else "builder"
    return TEMPLATES.TemplateResponse(
        request=request,
        name="bud-connected.html",
        context={
            "provider": CATALOG[provider][0],
            "bud_name": bud["name"],
            "look": look,
            "bud_color": str(bud.get("color", "")).upper(),
            "capability": COPY[provider],
            "selecting": selecting,
            "publishing": provider == "buffer",
        },
    )
