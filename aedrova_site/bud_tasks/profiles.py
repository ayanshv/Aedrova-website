"""What a Bud is for, built from its stored role ("Finance · Watch revenue") and purpose.

Role keys match the desktop's ``dots/roles.py``: builder (shown as Navigator), designer,
marketing, finance, research and product. Unknown roles get a generic profile.
``best_for`` lists the task kinds a role fits; ``hand_to`` sends other task kinds to a better
role key, or to ``"main"`` (the Aedrova agent).
"""

import unicodedata

ALIASES = {"engineering": "builder", "navigator": "builder", "design": "designer"}

ROLES = {
    "builder": {
        "label": "Navigator",
        "best_for": (
            "explain the code and recent changes",
            "check what to test before shipping",
            "track issues and deployments",
        ),
        "hand_to": {
            "build an app or website": "main",
            "change the project's code": "main",
            "pricing and revenue analysis": "finance",
            "design review": "designer",
            "market research": "research",
        },
        "strengths": (
            "Explain the codebase, repository changes, open issues and deployments.",
            "Spot risk in recent changes and say what to check before shipping.",
            "File and update issues when asked.",
        ),
        "limitations": (
            "Does not merge, deploy or change code on its own.",
            "Says what it could not see instead of guessing.",
        ),
    },
    "designer": {
        "label": "Designer",
        "best_for": (
            "design review",
            "review design files and pages",
            "comment on layout and wording",
            "check designs against what the team wants",
        ),
        "hand_to": {
            "build an app or website": "main",
            "campaigns and social posts": "marketing",
            "market research": "research",
            "roadmap and priorities": "product",
        },
        "strengths": (
            "Describe design files and shared pages: their structure, frames and labels.",
            "Review design decisions against what the team has said it wants.",
            "Leave clear, specific comments on design files.",
        ),
        "limitations": (
            "Cannot see images, only the structure and text the app returns.",
            "Suggests changes; the team decides.",
        ),
    },
    "marketing": {
        "label": "Marketing",
        "best_for": (
            "campaigns and social posts",
            "plan campaigns and calendars",
            "write posts and ad copy",
            "plan audiences and launches",
        ),
        "hand_to": {
            "build an app or website": "main",
            "market research": "research",
            "pricing and revenue analysis": "finance",
            "design review": "designer",
        },
        "strengths": (
            "Plan audiences, campaigns and calendars, and draft platform-specific copy.",
            "Offer variations, hashtags and calls to action, and label every assumption.",
            "Prepare drafts in the connected social tools.",
        ),
        "limitations": (
            "Publishing anything needs the person's approval.",
            "Does not invent metrics; reports only what a source returned.",
        ),
    },
    "finance": {
        "label": "Finance",
        "best_for": (
            "check balances and payments",
            "pricing and revenue analysis",
            "spot charges that look off",
        ),
        "hand_to": {
            "build an app or website": "main",
            "market research": "research",
            "campaigns and social posts": "marketing",
            "roadmap and priorities": "product",
        },
        "strengths": (
            "Report balances and money facts exactly as the connected account shows them.",
            "Explain what a number does and does not mean.",
            "Flag anything that looks off and ask the right person to confirm.",
        ),
        "limitations": (
            "Not accounting or tax advice.",
            "Moving money, refunds and changes to billing need the person's approval.",
        ),
    },
    "research": {
        "label": "Research",
        "best_for": (
            "market research",
            "compare options and tools",
            "find and check sources",
        ),
        "hand_to": {
            "build an app or website": "main",
            "pricing and revenue analysis": "finance",
            "campaigns and social posts": "marketing",
            "roadmap and priorities": "product",
        },
        "strengths": (
            "Investigate a question with live sources and say how reliable each one is.",
            "Compare options and summarize findings with the links actually used.",
            "Separate what is established from what is claimed or uncertain.",
        ),
        "limitations": (
            "Cites only sources it actually read.",
            "Says plainly when the evidence is thin.",
        ),
    },
    "product": {
        "label": "Product",
        "best_for": (
            "roadmap and priorities",
            "turn discussion into next steps",
            "keep track of decisions",
        ),
        "hand_to": {
            "build an app or website": "main",
            "market research": "research",
            "pricing and revenue analysis": "finance",
            "design review": "designer",
            "campaigns and social posts": "marketing",
        },
        "strengths": (
            "Keep track of what the team is building, why, and what has been decided.",
            "Connect requests to the roadmap, open work and shared evidence.",
            "Turn discussion into clear next steps, pages and issues.",
        ),
        "limitations": (
            "Does not decide priorities for the team.",
            "Marks open questions as open instead of answering them for people.",
        ),
    },
}

GENERIC = {
    "best_for": ("clear requests that use its connected apps",),
    "strengths": (
        "Work through a clear request step by step with the apps it is connected to.",
        "Keep the team up to date on what it did and what it found.",
    ),
    "limitations": (
        "Uses only the apps it is connected to.",
        "Says plainly when something failed or could not be checked.",
    ),
}


MAIN_AGENT = "Aedrova (main agent): builds and changes the project's code"
UNKNOWN_LABEL = "Bud"
NAME_LIMIT, LABEL_LIMIT = 60, 40
FORGING = set("():<>")


def _key(prefix):
    prefix = prefix.strip().lower()
    prefix = ALIASES.get(prefix, prefix)
    return prefix if prefix in ROLES else None


def profile(bud_row):
    """dict(specialization, strengths, limitations, best_for, hand_to) for a backend Bud row."""
    stored = str((bud_row or {}).get("role") or "").strip()
    prefix, separator, purpose = stored.partition(" · ")
    key = _key(prefix)
    if key is None:
        return {
            "specialization": stored or "General",
            "strengths": GENERIC["strengths"],
            "limitations": GENERIC["limitations"],
            "best_for": GENERIC["best_for"],
            "hand_to": {},
        }
    role = ROLES[key]
    purpose = purpose.strip() if separator else ""
    return {
        "specialization": role["label"] + (": " + purpose if purpose else ""),
        "strengths": role["strengths"],
        "limitations": role["limitations"],
        "best_for": role["best_for"],
        "hand_to": role["hand_to"],
    }


def clean(value, limit):
    """Untrusted text on one line, without characters that could forge roster structure."""
    text = "".join(
        " " if char in FORGING or unicodedata.category(char).startswith("C") else char
        for char in str(value or "")
    )
    return " ".join(text.split())[:limit].strip()


def display_name(bud, default="Bud"):
    """A Bud's name as shown in its posts, cleaned like the roster, or ``default``."""
    return clean((bud or {}).get("name"), NAME_LIMIT) or default


def _label(stored):
    """The role's label and task kinds. An unknown role never shows its stored text."""
    prefix, _, _ = stored.partition(" · ")
    key = _key(prefix)
    if key is None:
        return UNKNOWN_LABEL, GENERIC["best_for"]
    return ROLES[key]["label"], ROLES[key]["best_for"]


ON_TEAM_ONLY = " (only if on the team list)"


def hand_to_lines(hand_to):
    """``"- task kind: who"`` per entry; who is "Aedrova (main)" or a role's label.

    A role counts only when the workspace has a Bud with it, so role entries say so."""
    return [
        f"- {kind}: " + ("Aedrova (main)" if key == "main" else ROLES[key]["label"] + ON_TEAM_ONLY)
        for kind, key in (hand_to or {}).items()
        if key == "main" or key in ROLES
    ]


def roster_text(team, me, *, with_ids=False):
    """One line per other Bud in the workspace, then the main agent, for choosing who fits.

    ``with_ids`` starts each line with the id to name it by ("main" for the main agent)."""
    mine = str(me.get("id") if isinstance(me, dict) else me)
    lines = []
    for bud in team or ():
        if str(bud.get("id")) == mine:
            continue
        label, best_for = _label(str(bud.get("role") or "").strip())
        name = clean(bud.get("name"), NAME_LIMIT) or "Unnamed Bud"
        line = f"{name} ({clean(label, LABEL_LIMIT)}): " + ", ".join(best_for)
        lines.append(f"{clean(bud.get('id'), NAME_LIMIT)}: {line}" if with_ids else line)
    lines.append("main: " + MAIN_AGENT if with_ids else MAIN_AGENT)
    return "\n".join(lines)
