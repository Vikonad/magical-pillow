import sys

from .app import main

# The guard matters: helper processes for slow filters (jobs.py) import the main module
# again, and must not start a second copy of the app.
if __name__ == "__main__":
    sys.exit(main())
