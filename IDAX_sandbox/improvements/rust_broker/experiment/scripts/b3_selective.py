from support import *
settings('rust',os.environ.get('IDAX_BENCH_COMBINED','on'));instrument_processes()
from compact import tradeoff_matrix
tradeoff_matrix()
