# claudusag

A small live terminal indicator of your Claude Code usage limits: the 5-hour
session and the week, as percentage bars.

<p align="center">
  <img src="media/demo.png"/>
</p>

## Install

On Linux or macOS, with Python 3.9+ and a Claude Code sign-in with a
subscription:

    git clone https://github.com/luca2040/claudusag.git
    cd claudusag
    ./install.sh

It asks for the default theme, light or dark, and installs for your user only.
Run it again to update or to change the theme. To remove everything:

    ./install.sh --uninstall

| What | Where |
| --- | --- |
| Program | `~/.local/bin/claudusag` |
| Default theme | `~/.config/claudusag/config.json` |
| Last reading | `~/.cache/claudusag/` |

## Use

    claudusag                  full-screen view
    claudusag --compact        one line per limit
    claudusag --theme light    light, dark, or auto to follow Claude Code
    claudusag --once           print one reading and exit

Keys: `r` refresh, `c` compact, `t` light/dark, `q` quit.

The view fills the terminal and adapts to it: thicker bars when there is room,
side by side when it is wide and short, one line per limit when it is small.
Light mode paints its own very light gray background, so it looks the same in a
dark terminal.

## When it asks the server

The countdowns move every second, but the percentages come from the server:

- every 130 seconds while Claude Code is being used on this computer
- every 15 minutes otherwise
- just after a limit resets
- on `r`, right away, or within 5 seconds if the last check was just now
- after an error, 1 minute later, then doubling up to 30 minutes, or longer if
  the server says so; `r` skips this wait, unless it was the server's request

The server accepts about one request every 2 minutes (measured, not documented),
so pressing `r` often can make it refuse for a while. The last reading stays on
screen meanwhile.

All running copies share one reading, kept in `~/.cache/claudusag`. The
intervals are constants at the top of `claudusag.py`.

It uses the same address as Claude Code itself, which is not a documented API
and may change. The sign-in token is read from where Claude Code keeps it
(its files, or the Keychain on macOS), sent only to `api.anthropic.com`, and
never stored or renewed here: if it expires, open Claude Code once.

## Tests

    python3 -m unittest discover tests
