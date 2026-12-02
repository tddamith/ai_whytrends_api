"""High-impact / sensitive-news detection. Matching reports are NOT auto-published: they get status `needs_review`."""
import re
from typing import Iterable, List

RULES = [
    ("deaths_or_injuries", r"\b(killed|dead|deaths?|dies|died|fatalit\w+|casualt\w+|injur\w+|wounded|missing persons?|bodies)\b"),
    ("violence_or_terror", r"\b(shooting|gunman|terror\w*|attack(s|ed)?|bomb(ing|ed)?|explosion|hostage|massacre|stabbing|assault)\b"),
    ("war_or_security", r"\b(war|invasion|airstrikes?|missile|military|ceasefire|troops|sanctions|coup|martial law)\b"),
    ("elections_or_government", r"\b(election|ballot|vote[sr]?|polling|parliament|president|prime minister|impeach\w*|referendum|resign\w*)\b"),
    ("public_health", r"\b(outbreak|epidemic|pandemic|virus|vaccine|disease|infection|quarantine|public health|cancer|overdose)\b"),
    ("disaster_or_evacuation", r"\b(evacuat\w+|earthquake|tsunami|hurricane|cyclone|typhoon|wildfire|landslide|flash flood\w*|state of emergency|collapse[sd]?)\b"),
    ("financial_stability", r"\b(market crash|bank (run|failure|collapse)|default|bankruptcy|insolven\w+|recession|currency crisis|stock plunge)\b"),
    ("allegations_or_legal", r"\b(arrest(ed)?|charged with|indict\w*|lawsuit|sued|allegation\w*|accused|convicted|trial|sentenced|fraud|corruption)\b"),
    ("minors_or_self_harm", r"\b(child(ren)?|minor|teen(ager)?|student|suicide|self-harm|abuse[sd]?)\b"),
]
_COMPILED = [(name, re.compile(rx, re.I)) for name, rx in RULES]
# 'minors' alone is too common; it only counts together with another high-impact reason
_WEAK = {"minors_or_self_harm", "elections_or_government"}


def assess(texts: Iterable[str]) -> List[str]:
    blob = " \n ".join(t for t in texts if t)
    hits = [name for name, rx in _COMPILED if rx.search(blob)]
    strong = [h for h in hits if h not in _WEAK]
    return hits if strong else []
