"""Resolve catalog algorithms from the explicitly selected immutable snapshot."""
from importlib.machinery import PathFinder
import sys

MODULES=('catalog_wire','catalog_native','catalog_query')


def install(directory):
    class SelectedCatalog:
        def find_spec(self,name,path=None,target=None):
            if name not in MODULES:return None
            spec=PathFinder.find_spec(name,[str(directory)])
            if spec is None:raise ModuleNotFoundError('selected implementation lacks '+name)
            return spec
    for name in MODULES:
        if name in sys.modules:raise RuntimeError('catalog algorithm already imported: '+name)
    finder=SelectedCatalog();sys.meta_path.insert(0,finder)
    sys._idax_support_root=str(directory)
    return finder
