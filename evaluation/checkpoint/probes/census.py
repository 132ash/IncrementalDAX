"""W-specific census states and candidate rejection reasons."""
from evaluation.checkpoint.probes.stream import PAGE
from evaluation.checkpoint.probes.writeback import Cut as WriteCut, Page as WritePage

# C.extra from ownership.h
(DIRTY, WB, BUSY, UNMAPPED, DELAY, UNWRITTEN, LARGE, EXCLUSIVE, VALID, BH_DIRTY,
 ALIAS, REF, RACE, BH_BUSY) = (1 << bit for bit in range(14))


class Page(WritePage):
    __slots__ = ()

    def status(self, end):
        if not self.census:
            return "nonresident"
        if self.state & (BUSY | RACE | LARGE):
            return "unknown_state"
        if self.state & WB:
            return "writeback"
        if not self.state & VALID:
            return "unknown_state"
        if not self.state & DIRTY:
            return "clean"
        if self.bio and self.bio <= end:
            return "dirty_started"
        return "dirty_pending"

    def rejection(self, inode_flags):
        """Partition dirty_pending only. This cannot establish host safety."""
        if self.size != PAGE:
            return "partial"
        if self.replaced:
            return "replaced"
        if self.state & DELAY:
            return "delayed"
        if self.state & UNWRITTEN:
            return "unwritten"
        if not self.disk or self.state & (UNMAPPED | BH_BUSY) or not self.state & BH_DIRTY:
            return "no_layout"
        if inode_flags or self.state & (ALIAS | REF) or not self.state & EXCLUSIVE:
            return "guest_busy"
        if not self.verified_io or self.disk != self.sector or self.conversion:
            return "unconfirmed"
        if not (self.mapping == self.disk and 0 < self.initialized < self.version):
            return "unconfirmed"
        return "guest_upper"


class Cut(WriteCut):
    page_type = Page
