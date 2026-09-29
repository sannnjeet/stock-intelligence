"""Entity layer: text in, one security out - or an honest "cannot tell".

Spec section 13: "Reliance Industries", "RELIANCE" and "500325" must resolve
to one internal security identity, keyed on ISIN. Section 17 adds the rule
that matters most: "If the input is ambiguous, show the matching candidates
and let the user choose; never silently guess."
"""

from backend.entities.linker import EntityLinker, LinkReport
from backend.entities.master import MasterSyncReport, SecurityMaster
from backend.entities.resolver import (
    MATCH_ALIAS,
    MATCH_BSE_CODE,
    MATCH_ISIN,
    MATCH_NAME,
    MATCH_SYMBOL,
    EntityResolver,
    Resolution,
    SecurityCandidate,
)

__all__ = [
    "EntityResolver",
    "EntityLinker",
    "LinkReport",
    "SecurityMaster",
    "MasterSyncReport",
    "Resolution",
    "SecurityCandidate",
    "MATCH_ISIN",
    "MATCH_SYMBOL",
    "MATCH_BSE_CODE",
    "MATCH_NAME",
    "MATCH_ALIAS",
]
