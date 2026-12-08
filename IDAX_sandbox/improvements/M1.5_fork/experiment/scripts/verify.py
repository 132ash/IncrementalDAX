"""Formal R1 OverlayBD→IDAX, R2 IDAX→OverlayBD, with identical timing."""
import os
from workload import instrument, p4

os.environ['IDAX_VSOCK_RECONNECT']='fast'
os.environ['IDAX_RESTORE_PREFAULT_BYTES']=str(128<<10)
instrument()
p4.main()
