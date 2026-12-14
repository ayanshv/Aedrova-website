"""Public, factual discovery metadata. Crawling never grants access to private data."""

from xml.sax.saxutils import escape

from aedrova_site.team import TEAM_MEMBERS, anchor

CANONICAL = "https://aedrova.com"
ALTERNATIVE = "/alternatives/slack-and-teams"
PUBLIC_ICONS = frozenset({"/favicon.ico", "/favicon.png", "/static/checkout-icon.png"})
DESCRIPTION = (
    "Aedrova is a collaborative AI workspace for startup teams, combining team chat, "
    "configurable AI teammates called Buds, and coding agents that build from shared context."
)
PUBLIC_PAGES = {
    "/team": (
        "Aedrova co-founders | Ayansh, Minh-Khoa and Abhinav",
        "Meet Aedrova’s co-founders Ayansh Varma, Minh-Khoa Nguyen and Abhinav Thirumala.",
    ),
    "/faq": (
        "Aedrova FAQ | Buds, building, access and pricing",
        "Answers about workspaces, AI teammates, connectors, privacy and Beta availability.",
    ),
    "/about": (
        "About Aedrova",
        "Learn what Aedrova does, who its co-founders are, and how to contact the team.",
    ),
    "/research/crawlability": (
        "Aedrova crawlability study | October 22, 2026",
        "A reproducible audit of public page availability, crawler access and indexing signals.",
    ),
    "/alternatives/slack-and-teams": (
        "Slack and Microsoft Teams alternative for startup teams | Aedrova",
        "Aedrova is a team chat workspace with AI teammates and coding agents, built for "
        "founders and small software teams that want chat and AI-assisted building in one place.",
    ),
    "/models": (
        "AI model leaderboard 2026: compare GPT, Claude, Gemini and more | Aedrova",
        "Compare 21 AI models from OpenAI, Anthropic, Google, DeepSeek, Qwen and more on "
        "price, context and benchmark scores, each linked to its original source.",
    ),
    "/refunds": (
        "Aedrova refund policy",
        "Cancellation, refund requests and preserved consumer rights.",
    ),
    "/": ("Aedrova | The workspace for your team and tools", DESCRIPTION),
    "/product": ("What is Aedrova? AI workspace, Buds and team building", DESCRIPTION),
    "/plans": (
        "Aedrova plans | Free, Pro, Teams and Enterprise",
        (
            "Compare Free, Pro, Teams and Enterprise. Pro and Teams are priced per person, "
            "with monthly and annual billing."
        ),
    ),
    "/waitlist": (
        "Join the Aedrova waitlist",
        (
            "Register for Aedrova launch updates: team collaboration, configurable Buds and "
            "AI-assisted software building."
        ),
    ),
    "/enterprise": (
        "Aedrova for your team | Enterprise inquiries",
        (
            "Discuss your team's workflows, scope and requirements with Aedrova. An inquiry "
            "does not create a subscription."
        ),
    ),
    "/support": (
        "Aedrova customer support",
        (
            "Contact Aedrova and find account, connector, billing and privacy troubleshooting "
            "guidance."
        ),
    ),
    "/privacy": (
        "Aedrova Privacy policy",
        (
            "How Aedrova handles workspace content, AI context, connected accounts, voice and "
            "meeting data, and privacy requests."
        ),
    ),
    "/terms": (
        "Aedrova Terms of service",
        (
            "Aedrova's service terms: team workspaces, AI responsibilities, software "
            "licensing, billing and liability."
        ),
    ),
    "/data-controls": (
        "Aedrova data and AI controls",
        (
            "Understand context permissions, disconnect connections and request access, "
            "export or deletion of Aedrova data."
        ),
    ),
    "/subprocessors": (
        "Aedrova service providers",
        (
            "Infrastructure, AI providers and optional connected services used by enabled "
            "Aedrova features."
        ),
    ),
    "/cookies": (
        "Aedrova cookies and browser storage",
        "Aedrova's functional browser storage, preferences and session information.",
    ),
    "/acceptable-use": (
        "Aedrova Acceptable Use policy",
        "Authorized, responsible use of Aedrova, Buds and connected tools.",
    ),
    "/security": (
        "Aedrova security and Beta availability",
        "Aedrova's access controls, vulnerability reporting and actual Beta availability.",
    ),
}
PRIVATE_PATHS = (
    "/api/",
    "/dots/",
    "/buds/",
    "/gateway/",
    "/unsubscribe",
    "/auth/",
    "/account",
    "/signin",
    "/signup",
    "/welcome",
    "/onboarding",
    "/download/",
    "/health",
    "/docs",
    "/redoc",
    "/openapi.json",
)


def public_deployment(config):
    return (
        config.origin.rstrip("/") in {CANONICAL, "https://www.aedrova.com"}
        and getattr(config, "deployment_environment", "") != "staging"
    )


def organization(*, include_founders=False):
    brand = {
        "@type": "Organization",
        "@id": CANONICAL + "/#brand",
        "name": "Aedrova",
        "url": CANONICAL + "/",
        "description": DESCRIPTION,
        "logo": CANONICAL + "/favicon.png",
        "email": "contact@aedrova.com",
    }
    if include_founders:
        brand["founder"] = [
            {
                "@type": "Person",
                "@id": CANONICAL + "/team#" + anchor(member),
                "name": member["name"],
                "url": CANONICAL + "/team#" + anchor(member),
            }
            for member in TEAM_MEMBERS
            if member["tier"] == "founders"
        ]
    return brand


def model_dataset(title, description):
    """Describe the leaderboard as a dataset so search engines can show it as one."""
    from aedrova_site import model_board

    data = model_board.load()
    labels = [row["label"] for row in model_board.MODELS.values() if row.get("available")]
    return {
        "@context": "https://schema.org",
        "@type": "Dataset",
        "name": title,
        "description": description,
        "url": CANONICAL + "/models",
        "dateModified": data["updated"],
        "isAccessibleForFree": True,
        "license": "https://creativecommons.org/licenses/by/4.0/",
        "creator": {"@type": "Organization", "name": "Aedrova", "url": CANONICAL},
        "keywords": ["AI model leaderboard", "LLM comparison", "AI benchmarks", *labels],
        "variableMeasured": [b["name"] for b in data["benchmarks"]]
        + ["Price per million tokens", "Context window"],
        "citation": sorted({b["url"] for b in data["benchmarks"]}),
    }


def metadata(config, path, fallback):
    title, description = PUBLIC_PAGES.get(path, (fallback + " · Aedrova", DESCRIPTION))
    indexable = public_deployment(config) and path in PUBLIC_PAGES
    graph = None
    if indexable and path in {"/", "/product"}:
        graph = {
            "@context": "https://schema.org",
            "@graph": [
                organization(include_founders=path == "/"),
                {
                    "@type": "WebSite",
                    "@id": CANONICAL + "/#website",
                    "name": "Aedrova",
                    "alternateName": ["Aedrova Inc", "aedrova"],
                    "url": CANONICAL + "/",
                    "publisher": {"@id": CANONICAL + "/#brand"},
                },
                {
                    "@type": "SoftwareApplication",
                    "@id": CANONICAL + "/#application",
                    "name": "Aedrova",
                    "url": CANONICAL + "/product",
                    "description": DESCRIPTION,
                    "applicationCategory": "BusinessApplication",
                    "publisher": {"@id": CANONICAL + "/#brand"},
                },
            ],
        }
    if indexable and path in {"/faq", "/research/crawlability", ALTERNATIVE}:
        graph = {
            "@context": "https://schema.org",
            "@type": "Article" if path == "/research/crawlability" else "WebPage",
            "headline": title,
            "name": title,
            "url": CANONICAL + path,
            "datePublished": "2026-12-06" if path == ALTERNATIVE else "2026-10-22",
            "author": {
                "@type": "Organization",
                "name": "Aedrova team",
                "url": CANONICAL + "/about",
            },
            "publisher": {"@type": "Organization", "name": "Aedrova", "url": CANONICAL},
        }
    if indexable and path in {"/team", "/about"}:
        people = []
        for member in TEAM_MEMBERS:
            person = {
                "@type": "Person",
                "@id": CANONICAL + "/team#" + anchor(member),
                "url": CANONICAL + "/team#" + anchor(member),
                "name": member["name"],
                "jobTitle": member["role"],
                "worksFor": {"@id": CANONICAL + "/#brand"},
            }
            if path == "/team":
                person["description"] = member["bio"]
                if member.get("photo"):
                    person["image"] = CANONICAL + member["photo"]
            people.append(person)
        graph = {
            "@context": "https://schema.org",
            "@graph": [
                organization(include_founders=True),
                {
                    "@type": "AboutPage",
                    "@id": CANONICAL + path + "#webpage",
                    "url": CANONICAL + path,
                    "name": title,
                    "description": description,
                    "about": {"@id": CANONICAL + "/#brand"},
                    "mainEntity": [{"@id": person["@id"]} for person in people],
                    "publisher": {"@id": CANONICAL + "/#brand"},
                    "author": {
                        "@type": "Organization",
                        "name": "Aedrova team",
                        "url": CANONICAL + "/about",
                    },
                    "datePublished": "2026-10-22" if path == "/about" else "2026-10-27",
                    "dateModified": "2026-10-27",
                },
                *people,
            ],
        }
    if indexable and path == "/models":
        graph = model_dataset(title, description)
    return {
        "title": title,
        "description": description,
        "canonical": CANONICAL + path,
        "robots": "index, follow, max-image-preview:large" if indexable else "noindex, follow",
        "graph": graph,
    }


def robots(config):
    if not public_deployment(config):
        return "User-agent: *\nDisallow: /\n"

    groups = ["User-agent: *\n" + "\n".join("Disallow: " + p for p in PRIVATE_PATHS)]
    for agent in (
        "OAI-SearchBot",
        "ChatGPT-User",
        "Claude-SearchBot",
        "Claude-User",
        "Google-Extended",
        "GPTBot",
        "ClaudeBot",
        "PerplexityBot",
        "Perplexity-User",
        "Applebot",
    ):
        groups.append(
            "User-agent: " + agent + "\n" + "\n".join("Disallow: " + p for p in PRIVATE_PATHS)
        )
    groups.append("Sitemap: " + CANONICAL + "/sitemap.xml")
    return "\n\n".join(groups) + "\n"


def llms(config):
    if not public_deployment(config):
        return ""
    return (
        "# Aedrova\n\n"
        "> " + DESCRIPTION + "\n\n"
        "Aedrova is built by co-founders Ayansh Varma, Minh-Khoa Nguyen and Abhinav "
        "Thirumala. It is in pre-launch; join the waitlist for launch updates. "
        "Contact: contact@aedrova.com.\n\n"
        "## Key pages\n\n"
        "- [What is Aedrova?](" + CANONICAL + "/product): product overview\n"
        "- [About](" + CANONICAL + "/about): who builds Aedrova and how to reach them\n"
        "- [Team](" + CANONICAL + "/team): co-founders and team\n"
        "- [Slack and Teams alternative](" + CANONICAL + ALTERNATIVE + "): "
        "when Aedrova fits a small software team looking beyond Slack or Microsoft Teams\n"
        "- [AI model leaderboard](" + CANONICAL + "/models): "
        "price and sourced benchmark scores for the models in Aedrova\n"
        "- [FAQ](" + CANONICAL + "/faq): Buds, building, access and pricing\n"
        "- [Plans](" + CANONICAL + "/plans): intended plans; availability is shown on the page\n"
        "- [Waitlist](" + CANONICAL + "/waitlist): launch updates\n"
        "- [Support](" + CANONICAL + "/support): customer support\n"
    )


def sitemap(config):
    pages = PUBLIC_PAGES if public_deployment(config) else {}
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join("<url><loc>" + escape(CANONICAL + p) + "</loc></url>" for p in pages)
        + "</urlset>"
    )
