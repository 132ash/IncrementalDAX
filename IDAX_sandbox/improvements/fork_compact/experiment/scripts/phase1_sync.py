from phase1 import run
run('xarray-6992', [
    ('batch', {'IDAX_HANDOFF_BATCH':'on'}),
    ('bundle', {'IDAX_HANDOFF_BATCH':'on','IDAX_BUNDLE_BATCH_SYNC':'on'}),
    ('presync', {'IDAX_HANDOFF_BATCH':'on','IDAX_BUNDLE_BATCH_SYNC':'on','IDAX_PRE_FREEZE_SYNC':'on'}),
    ('queues2', {'IDAX_HANDOFF_BATCH':'on','IDAX_BUNDLE_BATCH_SYNC':'on','IDAX_NATIVE_QUEUES':'2'}),
],prefix_only=True)
