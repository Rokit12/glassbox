"""Held-out relevance probes: each asked as the agents ask today (keywords) and as a plain question.
They are never used to choose fixes in the self-learning loop (mekokit/learning.py)."""
from mekokit.learning import Probe

DP = "glassbox-lending"
# datapacks whose real agent searches the self-learning loop works through
LEARN_DPS = ['glassbox-lending']
PROBES = [
    Probe("What's the minimum credit score for a personal loan?", 'LP-1 credit score minimum', DP, 'LP-1|620'),
    Probe('At what debt-to-income ratio is an application declined?', 'LP-2 DTI decline', DP, 'LP-2|DTI|50%'),
    Probe('How long must an applicant have been with their employer?', 'LP-3 employment months', DP, 'LP-3|6 months'),
    Probe('How large can the requested loan be relative to income?', 'LP-4 loan size income', DP, 'LP-4|40%'),
    Probe('What happens on a sanctions-list match?', 'LP-5 sanctions identity', DP, 'LP-5|sanctions'),
    Probe("How recent must the applicant's payslip be?", 'LP-6 documents payslip', DP, 'LP-6|60 days'),
    Probe('What must every applicant be told about the outcome?', 'LP-7 plain-language notice', DP, 'LP-7|plain language'),
    Probe("What happens when the address doesn't match the bureau file?", 'LP-5 address mismatch', DP, 'address mismatch|LP-5'),
]
