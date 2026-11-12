import re
p = "xarray/core/dataset.py"
s = open(p).read()
old = "        coord_names = set(new_variables) | self._coord_names\n\n        return self._replace(variables, coord_names=coord_names, indexes=indexes)"
new = "        coord_names = set(new_variables) | self._coord_names\n\n        return self._replace(variables, coord_names=coord_names, indexes=indexes)"
# Actually fix: intersect coord_names with variables keys
new = ("        coord_names = set(new_variables) | self._coord_names\n"
       "        coord_names &= variables.keys()\n\n"
       "        return self._replace(variables, coord_names=coord_names, indexes=indexes)")
assert old in s
s = s.replace(old, new)
open(p, "w").write(s)
print("patched")
