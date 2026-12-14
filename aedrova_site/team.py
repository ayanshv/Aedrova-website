"""Owner-confirmed roles with role-based bios requested by the owner."""

TEAM_MEMBERS = (
    {
        "name": "Ayansh Varma",
        "email": "ayanshv@aedrova.com",
        "role": "Co-Founder & CEO / CTO",
        "bio": (
            "Guides Aedrova’s product vision and technical direction, with a focus on "
            "bringing team collaboration, AI teammates and building tools into one "
            "thoughtful workspace."
        ),
        "initials": "AV",
        "photo": "/static/team/ayansh-varma.jpg",
        "photo_width": 1008,
        "photo_height": 1344,
        "tier": "founders",
    },
    {
        "name": "Minh-Khoa Nguyen",
        "role": "Co-Founder & CMO",
        "bio": (
            "Shapes Aedrova’s brand and marketing direction, helping teams understand "
            "the product through clear messaging, thoughtful storytelling and a "
            "consistent public presence."
        ),
        "initials": "MN",
        "photo": "/static/team/minh-khoa-nguyen.jpg",
        "photo_width": 1008,
        "photo_height": 1344,
        "tier": "founders",
    },
    {
        "name": "Abhinav Thirumala",
        "email": "abhinavt@aedrova.com",
        "role": "Co-Founder & CGO",
        "bio": (
            "Focuses on growth and product adoption, exploring how Aedrova can reach "
            "new teams, understand their needs and turn early interest into lasting "
            "use."
        ),
        "initials": "AT",
        "photo": "/static/team/abhinav-thirumala.jpg",
        "photo_width": 810,
        "photo_height": 1080,
        "tier": "founders",
    },
)


def anchor(member):
    """Stable public anchors for the owner-confirmed roster."""
    return member["name"].lower().replace(" ", "-")
