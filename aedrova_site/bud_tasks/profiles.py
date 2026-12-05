"""What a Bud is for, built from its stored role ("Finance · Watch revenue") and purpose.

Role keys match the desktop's ``dots/roles.py``: builder (shown as Navigator), designer,
marketing, finance, research and product. Unknown roles get a generic profile.
"""

ALIASES = {"engineering": "builder", "navigator": "builder", "design": "designer"}

ROLES = {
    "builder": {
        "label": "Navigator",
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
    "strengths": (
        "Work through a clear request step by step with the apps it is connected to.",
        "Keep the team up to date on what it did and what it found.",
    ),
    "limitations": (
        "Uses only the apps it is connected to.",
        "Says plainly when something failed or could not be checked.",
    ),
}


def _key(prefix):
    prefix = prefix.strip().lower()
    prefix = ALIASES.get(prefix, prefix)
    return prefix if prefix in ROLES else None


def profile(bud_row):
    """dict(specialization, strengths, limitations) for a Bud row from the backend."""
    stored = str((bud_row or {}).get("role") or "").strip()
    prefix, separator, purpose = stored.partition(" · ")
    key = _key(prefix)
    if key is None:
        return {
            "specialization": stored or "General",
            "strengths": GENERIC["strengths"],
            "limitations": GENERIC["limitations"],
        }
    role = ROLES[key]
    purpose = purpose.strip() if separator else ""
    return {
        "specialization": role["label"] + (": " + purpose if purpose else ""),
        "strengths": role["strengths"],
        "limitations": role["limitations"],
    }
