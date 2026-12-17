"""Find mapped file handles within the selected service cgroup."""
from pathlib import Path
import stat

from host_file_monitor import pids


def opened_regular_files(service_group):
    opened={}
    for pid in pids(service_group):
        try:
            for fd in (Path('/proc')/str(pid)/'fd').iterdir():
                try:
                    info=fd.stat()
                    if stat.S_ISREG(info.st_mode):opened.setdefault((info.st_dev,info.st_ino),[]).append(dict(pid=pid,fd=fd.name))
                except FileNotFoundError:continue
        except FileNotFoundError:continue
    return opened
