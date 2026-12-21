import os
import subprocess
import sys
import time

fd = int([a for a in sys.argv if a.startswith("--fetch-fd=")][0].split("=", 1)[1])
mode = os.environ["REPLY_MODE"]
here = os.environ["REPLY_DIR"]
with open(os.path.join(here, "pid"), "w") as handle:
    handle.write(str(os.getpid()))
with open(os.environ["REPLY_FILE"], "rb") as handle:
    data = handle.read()


def send():
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


if mode == "sleep":
    time.sleep(30)
elif mode == "exit2":
    sys.exit(2)
elif mode == "file":
    send()
    os.close(fd)
elif mode == "linger":
    send()
    sleeper = subprocess.Popen(["sleep", "30"], pass_fds=(fd,))
    with open(os.path.join(here, "pid2"), "w") as handle:
        handle.write(str(sleeper.pid))
elif mode == "slow0":
    send()
    os.close(fd)
    time.sleep(0.3)
    open(os.path.join(here, "finished"), "w").close()
elif mode == "exit3":
    send()
    os.close(fd)
    sys.exit(3)
elif mode == "stay":
    send()
    os.close(fd)
    time.sleep(30)
