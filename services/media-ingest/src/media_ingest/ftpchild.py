"""`python -m media_ingest.ftpchild --config F`: streamscope.ftpserver that exits when its stdin closes.

The FTP pod must not stop this process with a signal: with the containerd default AppArmor profile (k3s on Ubuntu 26.04)
signals between the processes of a container are refused (PermissionError). The parent closes the pipe instead; a parent
that dies closes it too."""
from __future__ import annotations

import os
import threading

from streamscope import ftpserver


def exit_on_eof(fd: int = 0) -> None:
    try:
        while os.read(fd, 4096):
            pass
    finally:
        os._exit(0)      # the kernel closes the listener and every session


def main() -> None:
    threading.Thread(target=exit_on_eof, name="parent-watch", daemon=True).start()
    ftpserver.main()


if __name__ == "__main__":
    main()
