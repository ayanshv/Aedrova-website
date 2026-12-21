"""Short research replies grounded in the links actually returned."""

import re
from urllib.parse import urlsplit


def research_reply(topic, rows, *, watch=False, followup=False):
    """Rows are ranked (title, public URL, optional page excerpt) triples."""
    opportunities = bool(
        re.search(r"\b(accelerators?|incubators?|grants?|fellowships?)\b", topic, re.I)
    )
    hiring = re.compile(r"\b(jobs?|careers?|salaries|hiring)\b", re.I)
    directory = re.compile(
        r"\b(top|best|list|guide|directory|accelerators|incubators|grants|fellowships)\b", re.I
    )
    direct = re.compile(r"\b(accelerator|incubator|grant|fellowship|apply|application)\b", re.I)
    seen = set()
    picks = []
    for title, url, excerpt in rows:
        host = (urlsplit(url).hostname or "").removeprefix("www.")
        label = " ".join(re.sub(r"[^\w .,!?+:/’'–-]", " ", title).split())[:105]
        if (
            not label
            or host in seen
            or (opportunities and hiring.search(label) and not hiring.search(topic))
        ):
            continue
        seen.add(host)
        program = bool(direct.search(label) and not directory.search(label))
        if label.endswith(("...", "…")):
            label = label.split(" - ")[0].rstrip(".… ") or host
        link = f"[{label}]({url})"
        short = f"[{host}]({url})"
        picks.append((program, link, short, excerpt))
    if not picks:
        return "" if watch else "I couldn’t find a close match this time."
    if opportunities:

        def actionable(row):
            return bool(
                re.search(
                    r"\b(deadline|apply by|applications? (?:open|close|due)|"
                    r"eligibility|equity[- ]free)\b",
                    row[3],
                    re.I,
                )
            )

        picks.sort(key=lambda row: (not actionable(row), not row[0]))
        program, link, short, detail = picks[0]
        if watch and actionable(picks[0]):
            lead = f"One detail worth checking on {short} — “{detail}”"
        elif program:
            if watch:
                lead = f"{link} might be a fit. I haven’t verified the deadline yet."
            else:
                lead = (
                    f"I’d check {link} first. It looks like a direct lead, "
                    "but I haven’t confirmed whether applications are open."
                )
        elif followup:
            return ""
        else:
            lead = (
                f"{short} looks useful for building our shortlist. "
                "I’d check each program’s own page before we spend time applying."
            )
        others = [row[2] for row in picks[1:3]]
        if others and not followup:
            lead += "\n\nWe can cross-check the list against " + join_links(others) + "."
        return lead
    lead = ("This one caught my eye. " if watch else "I’d start here. ") + picks[0][1]
    if picks[0][3]:
        lead += "\n\n" + picks[0][3]
    if len(picks) > 1:
        lead += "\n\nAlso worth a look — " + join_links([row[1] for row in picks[1:3]]) + "."
    return lead


def join_links(links):
    if len(links) == 1:
        return links[0]
    return ", ".join(links[:-1]) + " and " + links[-1]
