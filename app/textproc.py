"""Tiny text normaliser shared by indexing, querying and routing.

Lower-case, drop stop-words, crude stemming, and fold synonyms into one
canonical token (so "dorm", "accommodation" and "hostel" all match).
"""
from __future__ import annotations

import re

STOP = set(
    """a an the is are was were be been being am do does did of to in on at for from by with about as
    into than then that this these those it its i me my we our us you your can could would should will
    shall may might please pls hi hello hey kindly tell know want need get give how what when where which
    who whom whose why there here any some also just and or but if so not no yes regarding sir madam mam
    help info information details detail thanks thank many long take takes make makes without number""".split()
)

PHRASES = [
    (r"\blast date\b", " deadline "),
    (r"\bcut[- ]?off\b", " deadline "),
    (r"\b(by|till|until) when\b", " deadline "),
    (r"\bclosing date\b", " deadline "),
    (r"\bhow much\b", " fee "),
    (r"\bmark ?sheets?\b", " marksheet "),
    (r"\bgrade ?(card|sheet)s?\b", " marksheet "),
    (r"\bre[- ]?(evaluation|valuation|check(ing)?|totall?ing)\b", " revaluation "),
    (r"\bbus pass\b", " transport pass "),
    (r"\boffice hours?\b", " hours "),
    (r"\blast day\b", " deadline "),
    (r"\bdrop(ping)? ?out\b", " withdraw "),
    (r"\bcomes? out\b", " publish "),
]

CLASSES = {
    "hostel": "hostel hostels dorm dorms dormitory dormitories accommodation residence warden",
    "fee": "fee fees tuition payment payments pay paying paid dues cost price charge charges amount",
    "marksheet": "marksheet marksheets transcript transcripts",
    "transport": "transport transportation bus buses shuttle commute",
    "registration": "registration register registering enrol enroll enrolment enrollment",
    "scholarship": "scholarship scholarships stipend bursary",
    "deadline": "deadline deadlines due cutoff closes close closing",
    "revaluation": "revaluation revaluations",
    "contact": "contact contacts email mail phone telephone",
    "refund": "refund refunds reimbursement",
    "apply": "apply application applications applying applied submit submission submitted",
    "document": "document documents docs paperwork",
    "required": "required require requirement requirements needed mandatory checklist",
    "correction": "correction corrections correct rectify rectification fix",
    "withdraw": "withdraw withdrawal withdrawing cancel cancellation",
    "procedure": "process procedure procedures steps",
    "semester": "semester semesters term terms sem",
    "publish": "publish published publishes declare declared declaration announce announced release released displayed display",
    "percent": "percent percentage percentages",
    "eligibility": "eligible eligibility qualify qualifies qualified qualification",
}
SYN = {w: canon for canon, words in CLASSES.items() for w in words.split()}


def stem(w: str) -> str:
    if len(w) <= 4:
        return w
    if w.endswith("ies"):
        return w[:-3] + "y"
    if w.endswith("sses"):
        return w[:-2]
    for suf, minlen in (("ing", 7), ("ed", 6)):
        if w.endswith(suf) and len(w) >= minlen:
            w = w[: -len(suf)]
            if len(w) > 2 and w[-1] == w[-2] and w[-1] not in "ls":
                w = w[:-1]
            return w
    if w.endswith(("ches", "shes", "xes", "zes")) and len(w) > 5:
        return w[:-2]
    if w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def norm_token(w: str) -> str:
    if w in SYN:
        return SYN[w]
    s = stem(w)
    return SYN.get(s, s)


def tokenize(text: str) -> list[str]:
    t = text.lower()
    for pat, rep in PHRASES:
        t = re.sub(pat, rep, t)
    out = []
    for w in re.findall(r"[a-z0-9]+", t):
        if w in STOP or (len(w) == 1 and not w.isdigit()):
            continue
        out.append(norm_token(w))
    return out
