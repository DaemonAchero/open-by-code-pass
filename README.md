# open-by-code-pass

MAHI is a prompt composer for the opencode web interface. It starts its own
`opencode serve` instance, launches Firefox under the WebDriver BiDi protocol,
and injects a fixed input bar at the bottom of the window. The bar talks to the
opencode HTTP API directly, so it does not depend on the application's own
composer or DOM.

Repository: https://github.com/DaemonAchero/open-by-code-pass

## Features

- Fixed composer pinned to the bottom of the window, styled after the opencode
  input surface.
- Textarea, agent picker, model picker, and a send button.
- Enter inserts a newline; only the send button submits.
- Agent and model changes are mirrored into the opencode session.
- Draft text is stored per session and survives a reload.
- Optional rotation of Cloudflare WARP when a provider limit is detected.
- Self-test mode that exercises the composer end to end.

## Requirements

- Windows.
- Python 3.9 or newer.
- The `opencode` executable available on `PATH` (install step below).
- Firefox installed in one of the standard locations.
- Python packages: `requests`, `websocket-client`.

Optional:

- Cloudflare WARP and `warp-cli.exe` for automatic egress rotation.

## Install

### 1. Install the opencode CLI

```
curl -fsSL https://opencode.ai | bash
opencode --version
```

The version command must print a version number before continuing. On Windows,
run the same command in Git Bash, WSL, or another bash shell.

### 2. Install MAHI

```
git clone https://github.com/DaemonAchero/open-by-code-pass.git
cd open-by-code-pass
pip install requests websocket-client
```

## Usage

```
python MAHI.py
```

On start, the program resets WARP, starts `opencode serve` on port 4097,
launches Firefox, logs in to the web interface, and injects the composer. Open
a session in the web interface and the composer appears at the bottom.

```
python MAHI.py --no-warp
```

Never touches WARP. Use this while testing or when WARP is not installed.

```
python MAHI.py --smoke
```

Runs the end-to-end self-test, prints a pass or fail line, then exits.

## Options

| Option | Default | Description |
| --- | --- | --- |
| `--port` | 4097 | Port for the managed `opencode serve` instance |
| `--browser-port` | 9333 | Firefox remote debugging port |
| `--profile` | `D:\Downloads\mahi_firefox_profile` | Firefox profile directory |
| `--proxy-port` | 40000 | WARP proxy port |
| `--warp-cli` | `C:\Program Files\Cloudflare\Cloudflare WARP\warp-cli.exe` | Path to `warp-cli.exe` |
| `--firefox` | auto | Explicit path to `firefox.exe` |
| `--no-warp` | off | Never touch WARP |
| `--smoke` | off | Run the self-test and exit |
| `--smoke-dir` | `D:\Downloads` | Working directory for the self-test session |

## How it works

1. WARP is reset once at startup unless `--no-warp` is set.
2. `opencode serve` starts on the configured port. The server password is
   captured from its output. If WARP proxy mode is active, the server is given
   proxy environment variables.
3. Firefox starts with remote debugging enabled and a persistent profile.
4. A BiDi session is created, the web interface is loaded, and the login form is
   completed with the captured password.
5. A preload script seeds the server entry into local storage and injects the
   composer on every document.
6. The composer polls the current session and mirrors agent and model changes
   through the opencode HTTP API.
7. When a turn ends on a provider limit, the composer asks the host process to
   rotate WARP and then resends the prompt.

## Notes

- The managed server uses port 4097 by default and does not touch a server on
  port 4096.
- The Firefox profile and the opencode server are left running when the program
  exits. Stop them manually if needed.
- WARP rotation is only attempted when a limit is detected and WARP is enabled.

## License

MIT. See `LICENSE`.

## Notice

Copyright (c) 2026 DaemonAchero. See `NOTICE` for build identification.
