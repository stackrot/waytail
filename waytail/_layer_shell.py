from __future__ import annotations

import ctypes
import ctypes.util


# gtk4-layer-shell shims libwayland-client, which only works if the dynamic
# linker loads it first. Import this module before gi loads GTK.
path = ctypes.util.find_library("gtk4-layer-shell")
if not path:
    raise ImportError("gtk4-layer-shell is not installed")
library = ctypes.CDLL(path, mode=ctypes.RTLD_GLOBAL)
