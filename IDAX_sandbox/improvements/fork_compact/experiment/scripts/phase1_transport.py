from phase1 import run
run('xarray-6992', [('legacy', {'IDAX_GUEST_REPLY_BATCH':'off'}),
    ('reply', {}), ('reply-batch', {'IDAX_HANDOFF_BATCH':'on'})],prefix_only=True)
