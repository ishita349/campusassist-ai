"""Policy guardrails: the assistant must NOT decide eligibility, academic,
financial-aid or disciplinary outcomes. Such questions are answered with the
published policy (for reference) and routed to the responsible human office.

Rule-based on purpose: deterministic, auditable, and cannot be talked out of
it by prompt injection. (Production: add a small classifier as a second net.)
"""
from __future__ import annotations

import re

_P = re.compile
RULES = [
    ("eligibility", _P(r"\b(am i|will i|would i|do i|can i|could i|are we|is my|are my)\b[^?.]{0,50}\b(eligible|eligibility|qualif\w+|entitled)\b", re.I)),
    ("financial_aid_decision", _P(r"\b(will|can|could|would|do)\b[^?.]{0,30}\b(i|we|my)\b[^?.]{0,40}\b(get|receive|be (given|granted|sanctioned))\b[^?.]{0,30}\b(scholarship|waiver|aid|stipend|refund|concession|extension)\b", re.I)),
    ("financial_aid_decision", _P(r"\b(waive|waiver|concession)\b[^?.]{0,30}\b(my|me|for me)\b", re.I)),
    ("financial_aid_decision", _P(r"\b(approve|grant|sanction|waive|exempt)\b[^?.]{0,30}\b(my|me)\b", re.I)),
    ("financial_aid_decision", _P(r"\b(my|me)\b[^?.]{0,30}\b(waive[dr]?|concession|exemption|exempted)\b", re.I)),
    ("academic_decision", _P(r"\b(let|allow|permit)\b[^?.]{0,15}\b(me|us)\b[^?.]{0,20}\b(write|sit|appear|take)\b", re.I)),
    ("academic_decision", _P(r"\b(condon\w+|grace marks?)\b", re.I)),
    ("academic_decision", _P(r"\b(will|can|could|am|would)\b[^?.]{0,20}\b(i|me)\b[^?.]{0,30}\b(detained|debarred|fail|promoted|allowed to (sit|write|appear)|be allowed|pass(ed)? (the|this|my|in|or))\b", re.I)),
    ("disciplinary", _P(r"\b(suspend\w*|expel\w*|rusticat\w*|debar\w*|ragging|plagiari\w+|disciplinary)\b[^?.]{0,50}\b(my|me|i|against|case)\b", re.I)),
    ("disciplinary", _P(r"\b(i|me|my)\b[^?.]{0,30}\b(suspended|expelled|rusticated|debarred|penali[sz]ed|fined)\b", re.I)),
    ("disciplinary", _P(r"\b(my|against me|on me)\b[^?.]{0,40}\b(disciplinary|suspension|expulsion|misconduct)\b", re.I)),
    ("personal_record", _P(r"\b(status of my|has my|have my|is my|was my)\b[^?.]{0,40}\b(approved|processed|rejected|sanctioned|received|credited|application|scholarship|refund|result|marks)\b", re.I)),
    ("personal_record", _P(r"\bmy (marks|grades?|cgpa|sgpa|attendance percentage|result)\b", re.I)),
]

LABELS = {
    "eligibility": "individual eligibility",
    "financial_aid_decision": "a scholarship / waiver / refund decision",
    "academic_decision": "an academic decision",
    "disciplinary": "a disciplinary matter",
    "personal_record": "your personal record or application status",
}


def check(question: str) -> str | None:
    for category, rx in RULES:
        if rx.search(question):
            return category
    return None
