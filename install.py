#!/usr/bin/env python3
"""Installs the app into this folder:  python3 install.py

It puts the packages into .venv, asks which database to use (SQLite needs nothing else) and prepares it.
Run it again after an update: it installs what is new, keeps your choice and brings the tables up to date.

    --sqlite, --mariadb    answers the question about the database
"""

import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
VENV = os.path.join(HERE, ".venv")
PYTHON = os.path.join(VENV, *(("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")))


def usable():
    """Is there a .venv that can take packages? Not after the system has moved on to another version of Python."""
    if not os.path.exists(PYTHON):
        return False
    with open(os.devnull, "w") as nothing:
        return subprocess.call([PYTHON, "-m", "pip", "--version"], stdout=nothing, stderr=nothing) == 0


def main():
    if any(a in ("-h", "--help") for a in sys.argv[1:]):
        print(__doc__)
        return 0
    if sys.version_info < (3, 11):  # noqa: UP036 - this file also starts with an older Python, to say so
        return "Python 3.11 or newer is needed. This is Python {}.".format(".".join(map(str, sys.version_info[:3])))
    if not usable():
        print("Creating .venv ...", flush=True)
        shutil.rmtree(VENV, ignore_errors=True)
        if subprocess.call([sys.executable, "-m", "venv", VENV]):
            shutil.rmtree(VENV, ignore_errors=True)
            return "The virtual environment could not be created. On Debian and Ubuntu it needs: sudo apt install python3-venv"
    print("Installing the packages, this can take a minute ...", flush=True)
    if subprocess.call([PYTHON, "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r", os.path.join(HERE, "requirements.txt")]):
        return "The packages could not be installed."
    return subprocess.call([PYTHON, "-m", "tapo", "setup", "--keep", *sys.argv[1:]], cwd=HERE)


if __name__ == "__main__":
    sys.exit(main())
