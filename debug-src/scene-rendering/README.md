# MME scene rendering archive

This source snapshot preserves the former scene renderer, including scene assignment, pass
ordering, native capture profiles, and diagnostic tools. The snapshot also includes earlier
versions of files that shared code with live FX. It is reference material and is excluded
from the add-on build.

The add-on still supports texture-only buffer passes used by live material graphs. The live
importers reject effects that require scene inputs or persistent render targets.
