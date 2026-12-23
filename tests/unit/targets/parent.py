"""Starts a child process on request, in every way Python code usually does.

Usage: parent.py DIRECTORY. A file named "<way>.ask" there asks for one child; the child
writes "<way>.ran" once its own code runs.
"""

import multiprocessing
import os
import subprocess
import sys
import time
from pathlib import Path


def run(path):
    Path(path).write_text("ran", encoding="utf-8")


def by_subprocess(path):
    subprocess.Popen([sys.executable, "-c", "import sys; open(sys.argv[1], 'w').close()", path])


def by_multiprocessing(path):
    multiprocessing.get_context("spawn").Process(target=run, args=(path,)).start()


def by_fork(path):
    if os.fork() == 0:
        run(path)
        os._exit(0)


WAYS = {"subprocess": by_subprocess, "multiprocessing": by_multiprocessing}
if hasattr(os, "fork"):
    WAYS["fork"] = by_fork

if __name__ == "__main__":
    asked = Path(sys.argv[1])
    print("ready", flush=True)
    while True:
        for way, begin in WAYS.items():
            if (asked / f"{way}.ask").exists():
                (asked / f"{way}.ask").unlink()
                begin(str(asked / f"{way}.ran"))
        time.sleep(0.05)
