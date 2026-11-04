import warnings

from legacy_bridge import log as _log

_log.QUIET = True
warnings.simplefilter("ignore", ResourceWarning)     # test writers keep their sqlite handles until garbage collection
