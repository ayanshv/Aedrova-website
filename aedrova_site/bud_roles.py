"""The role key of a Bud from its stored role text, as the desktop app decides it.

Mirrors ``role_for`` in the desktop app (``src/aedrova/dots/roles.py``): saved Buds store
"<Label> · <purpose>", so the prefix names the role; older or free-text roles fall back to
keywords, then to builder."""

ROLES = ("builder", "designer", "marketing", "finance", "research", "product")
ALIASES = {"engineering": "builder", "navigator": "builder", "design": "designer"}
KEYWORDS = {
    "designer": ("design", "creative"),
    "marketing": ("marketing", "social", "sales"),
    "finance": ("finance", "revenue", "billing", "accounting"),
    "research": ("research", "analyst"),
    "product": ("product", "roadmap"),
}


def role_for(text):
    text = str(text or "").lower()
    prefix = text.split(" · ", 1)[0].strip()
    if prefix in ROLES:
        return prefix
    if prefix in ALIASES:
        return ALIASES[prefix]
    for key, words in KEYWORDS.items():
        if any(word in text for word in words):
            return key
    return "builder"
