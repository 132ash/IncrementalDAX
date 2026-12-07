from phase1 import run
run('xarray-6992', [
    ('poll20', {'IDAX_HANDOFF_BATCH':'on','IDAX_BUNDLE_BATCH_SYNC':'on'}),
    ('pollfast', {'IDAX_HANDOFF_BATCH':'on','IDAX_BUNDLE_BATCH_SYNC':'on','IDAX_BROKER_READY_POLL':'on'}),
],prefix_only=True)
