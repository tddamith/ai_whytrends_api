"""Synthetic publisher pages + helpers shared by the Phase 3 tests. No real sites, no real article text."""
import json
from typing import List, Optional

STORM_A = [
    "The National Weather Service issued flash flood warnings for Los Angeles County on Monday as a strong storm moved onshore.",
    "Officials said three people were rescued from a swollen creek in the foothills near Pasadena during the morning.",
    "Forecasters expect up to four inches of rain in the mountains through Tuesday, with the heaviest bands arriving after midnight.",
    "The mayor urged residents in burn-scar areas to be ready to move to higher ground if evacuation orders are announced.",
    "Several freeway on-ramps were closed for flooding and transit agencies delayed some bus routes across the region.",
    "Utility crews reported scattered power outages affecting about two thousand customers in the San Fernando Valley.",
]
STORM_B = [
    "A powerful Pacific storm brought flash flood warnings to Los Angeles County on Monday, the National Weather Service said.",
    "Emergency crews pulled five people from a rising creek near Pasadena, according to fire department spokespeople.",
    "Rain totals could reach four inches in the mountains, forecasters said, with the worst conditions expected overnight into Tuesday.",
    "City leaders warned people living below recent wildfire burn scars to prepare for possible debris flows and evacuation orders.",
    "Road crews closed several freeway ramps and the transit authority adjusted bus service because of high water.",
    "About two thousand utility customers lost power in the San Fernando Valley, the electric company reported late Monday.",
]
STORM_G = [
    "Heavy rain soaked Southern California on Monday and the weather service posted flash flood warnings for Los Angeles County.",
    "Residents near Pasadena watched a creek swell quickly as rescue teams worked in the foothills during the morning hours.",
    "The storm is forecast to drop several inches of rain on mountain areas through Tuesday, forecasters told reporters.",
    "Officials in Los Angeles asked people in burn-scar neighborhoods to prepare for evacuation if the rain intensifies.",
    "Freeway ramps were closed because of flooding and some bus routes were delayed across the region on Monday.",
]
COOKING = [
    "This slow cooker chili recipe uses three kinds of beans and a spoonful of smoked paprika for a deep flavour.",
    "Brown the onions first, then add garlic, tomatoes and stock before letting the pot simmer for several hours.",
    "Serve with warm cornbread, grated cheese and a squeeze of lime to brighten the finished bowl of chili.",
    "Leftovers freeze well for up to three months and the flavour usually improves after a day in the fridge.",
]


def page(title: str, paras: List[str], *, publisher: Optional[str] = "Example News", author: Optional[str] = "Jane Doe", date: Optional[str] = "2026-12-01T10:00:00Z",
         paywall_ld: bool = False, head: str = "", body_extra: str = "", lang: str = "en", canonical: Optional[str] = None) -> bytes:
    ld = {"@context": "https://schema.org", "@type": "NewsArticle", "headline": title}
    if author:
        ld["author"] = {"@type": "Person", "name": author}
    if date:
        ld["datePublished"] = date
    if publisher:
        ld["publisher"] = {"@type": "Organization", "name": publisher}
    if paywall_ld:
        ld["isAccessibleForFree"] = "False"
    canon = f'<link rel="canonical" href="{canonical}">' if canonical else ""
    body = "".join(f"<p>{p}</p>" for p in paras)
    return (f'<html lang="{lang}"><head><title>{title} - {publisher}</title>{canon}<meta name="description" content="{paras[0][:120]}">'
            f'<script type="application/ld+json">{json.dumps(ld)}</script>{head}</head><body><nav>Home | World | Sport</nav>'
            f'<article><h1>{title}</h1>{body}</article>{body_extra}<footer>Subscribe to our newsletter</footer></body></html>').encode()
