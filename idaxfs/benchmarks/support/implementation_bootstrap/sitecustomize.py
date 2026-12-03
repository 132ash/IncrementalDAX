"""Select guest support modules before the frozen entry point adjusts sys.path."""
import os
import sys

scripts=os.environ.get('IDAX_GUEST_SCRIPTS')
if scripts:
    support=scripts.rsplit('/performance/scripts',1)[0]+'/benchmarks/support'
    common=__file__.rsplit('/',2)[0]
    sys.path.insert(0,common)
    from implementation_imports import install
    try:install(support)
    except BaseException:
        os._exit(76)
