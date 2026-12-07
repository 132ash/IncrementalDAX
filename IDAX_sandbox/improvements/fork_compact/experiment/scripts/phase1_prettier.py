from phase1 import run
run('prettier-6604', [('legacy', {'IDAX_GUEST_REPLY_BATCH':'off'}),
    ('optimized', {'IDAX_HANDOFF_BATCH':'on','IDAX_BUNDLE_BATCH_SYNC':'on','IDAX_BROKER_READY_POLL':'on'})])
