import os
import sys


def install(home, script):
    bin_dir = os.path.join(home, ".local", "bin")
    os.makedirs(bin_dir, exist_ok=True)
    os.makedirs(os.path.join(home, ".config", "ai-usage"), exist_ok=True)
    dest = os.path.join(bin_dir, "ai-usage")
    try:
        os.symlink(script, dest)
    except FileExistsError:
        if os.path.islink(dest) and os.readlink(dest) == script:
            return 0
        print("ai-usage: %s already exists and is not a link to %s" % (dest, script))
        return 1
    return 0


if __name__ == "__main__":
    here = os.path.dirname(os.path.realpath(__file__))
    sys.exit(install(os.path.expanduser("~"), os.path.join(here, "ai_usage.py")))
