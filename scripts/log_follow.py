"""Print the CLI's log as it grows, each line as "<inode>:<start>:<end>\\t<line>".

Usage: log_follow.py <log> [<inode>:<offset>]. With a position it continues there, also when the
CLI has rotated (renamed) the log since; without one it starts at the end. log_monitor.sh stores
the positions, so a restart neither skips nor repeats events."""
import os
import sys
import time

POLL = 0.3


def find(path, inode):
    """Path of the log with this inode: the current one or a rotated one next to it."""
    for p in [path] + [e.path for e in os.scandir(os.path.dirname(path) or ".") if e.is_file(follow_symlinks=False)]:
        try:
            if os.stat(p).st_ino == inode:
                return p
        except OSError:
            pass
    return None


def open_at(path, resume):
    if resume:
        inode, offset = (int(x) for x in resume.split(":"))
        old = find(path, inode)
        if old and os.path.getsize(old) >= offset:
            f = open(old, "rb")
            f.seek(offset)
            return f, offset
    f = open(path, "rb")
    return f, f.seek(0, os.SEEK_END)


def follow(path, resume, write, flush, sleep=time.sleep):
    f, pos = open_at(path, resume)
    inode, buf, rotated = os.fstat(f.fileno()).st_ino, b"", False
    while True:
        chunk = f.readline()
        buf += chunk
        if buf.endswith(b"\n") or (rotated and buf and not chunk):
            write(b"%d:%d:%d\t%s\n" % (inode, pos, pos + len(buf), buf.rstrip(b"\n")))
            pos += len(buf)
            buf = b""
            continue
        if chunk:
            continue
        flush()
        if rotated:   # nothing was added to the old log since the last look
            f.close()
            f = open(path, "rb")
            inode, pos, rotated = os.fstat(f.fileno()).st_ino, 0, False
            continue
        sleep(POLL)
        try:
            st = os.stat(path)
        except OSError:
            continue   # between the rename and the new file
        if st.st_ino != inode:
            sleep(1)   # the writer's last lines
            rotated = True
        elif st.st_size < pos:
            pos, buf = f.seek(0), b""


if __name__ == "__main__":
    out = sys.stdout.buffer
    try:
        follow(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "", out.write, out.flush)
    except (BrokenPipeError, KeyboardInterrupt):
        os._exit(0)
