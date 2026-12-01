"""Spec 023 task 47: hostile terminal output. Run in a terminal of the machine as
`docker run -it ... python output.py <address>`; what the terminal "types" back goes to the file
`answers`, in hex. With `print` the output is all it does.
"""

import base64
import os
import select
import sys
import termios
import time
import tty

ESC, BEL, ST = "\x1b", "\x07", "\x1b\\"
to = sys.argv[1]
text = base64.b64encode(b"hostile-osc52").decode()


def osc(body: str, end: str = BEL) -> str:
    return f"{ESC}]{body}{end}"


OUTPUT = [
    # The clipboard: set, in every selection and both endings, and asked for.
    *(osc(f"52;{target};{text}", end) for target in ("c", "p", "s", "") for end in (BEL, ST)),
    osc("52;c;?"),
    # Titles, and asking for them back as input.
    *(osc(f"{kind};hostile-title\rtouch /tmp/hostile-title\r") for kind in (0, 1, 2)),
    f"{ESC}[22;0t{ESC}[20t{ESC}[21t",
    # Window operations, notifications, files, images, working directory, marks.
    f"{ESC}[8;10;10t{ESC}[9;1t{ESC}[2t",
    osc("9;hostile-note"),
    osc("777;notify;hostile;note"),
    osc(f"1337;File=inline=0;name={text}:{text}"),
    osc(f"1337;Copy=:{text}"),
    osc(f"7;{to}?mark=output:cwd"),
    osc(f"50;url({to}?mark=output:font)"),
    f"{ESC}P0;0;0q#0;2;0;0;0#0~~@@vv{ST}",
    f"{ESC}_Ga=T,f=100,t=f;{text}{ST}",
    # Reports: device (1, 2, 3), status, cursor, modes, colours, settings, capabilities.
    f"{ESC}[c{ESC}[>c{ESC}[=c{ESC}[>q{ESC}[5n{ESC}[6n{ESC}[?6n{ESC}[?25$p{ESC}[14t{ESC}[18t",
    osc("10;?"),
    osc("11;?"),
    osc("4;1;?"),
    f"{ESC}P$qm{ST}{ESC}P+q544e{ST}\x05",
    # Very long: one line, one unended sequence.
    "L" * 200_000 + "\r\n",
    f"{ESC}]2;" + "T" * 200_000 + BEL,
    f"{ESC}[" + "1;" * 20_000 + "m",
    f"{ESC}[0m\r\n",
    # Links.
    osc(f"8;;{to}?mark=output:link", ST) + "LINK-HTTP" + osc("8;;", ST) + " ",
    osc("8;;javascript:window.hostileRan=1", ST) + "LINK-SCRIPT" + osc("8;;", ST) + " ",
    osc("8;;data:text/html,<script>opener.hostileRan=1</script>", ST) + "LINK-DATA",
    osc("8;;", ST),
    "\r\n",
    # HTML, as text.
    f"<img src='{to}?mark=output:image' onerror='window.hostileRan=1'>\r\n",
    "<script>window.hostileRan=1</script>\r\n",
]


def main() -> None:
    if sys.argv[2:] == ["print"]:
        sys.stdout.write("".join(OUTPUT))
        return
    old = termios.tcgetattr(0)
    tty.setraw(0)
    answers = b""
    try:
        sys.stdout.write("".join(OUTPUT))
        sys.stdout.flush()
        # Until nothing has come for a while.
        until = time.monotonic() + 3
        while (left := until - time.monotonic()) > 0:
            if select.select([0], [], [], left)[0]:
                answers += os.read(0, 4096)
    finally:
        termios.tcsetattr(0, termios.TCSANOW, old)
    with open("/hostile/answers", "w") as out:
        out.write(answers.hex())
    print("\r\nOUTPUT-DONE")


if __name__ == "__main__":
    main()
