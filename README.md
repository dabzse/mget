# mget — a wget1 + wget2 hybrid downloader with disk-space guardrails

`mget` merges the two things people love about the two wgets and adds the one
thing neither of them does well: **it understands how much free disk space you
have, and it refuses to fill your disk.**

* **wget1 semantics** — recursive download (`-r`), resume/continue (`-c`) and a
  directory prefix (`-P`), running jobs sequentially when you want it.
* **wget2 semantics** — the libwget transfer engine with parallel downloads
  (`--max-threads`).
* **disk-space guardrails** — a pre-flight free-space report, a configurable
  reserve, an interactive *"this file won't fit — continue?"* prompt, a clean
  resumable pause before the filesystem fills up, automatic serialisation when
  space runs low, and per-file size accounting so parallel downloads can never
  collectively overshoot the reserve.

There are two implementations in this repository:

| Implementation | Location             | Language | Notes                                                                                     |
| :------------- | :------------------- | :------- | :---------------------------------------------------------------------------------------- |
| `mgetc` (C)    | [`mgetc/`](mgetc/)   | C        | Full tool built on the vendored **wget2 / libwget** engine. This is the main deliverable. |
| `mget.py`      | [`mget.py`](mget.py) | Python 3 | Self-contained (standard library only) re-implementation of the same idea.                |

---

## Quick start (C tool)

```sh
cd mgetc
make            # builds ./mget (static, self-contained)
./mget --help
```

`make` first configures/builds the vendored wget2 engine
(`vendor/wget2` → `libgnu.a`, `libwget.a`), then compiles our forked frontend
in `src/` and links a single static `./mget` binary.

Requirements: a C toolchain, GNU `make`, and the standard autotools build tools
(only needed to configure the vendored tree). Everything else — libwget,
gnulib, the HTTP/2 and TLS code paths — is bundled under `vendor/`.

## Quick start (Python tool)

```sh
python3 mget.py --help
python3 mget.py -r -P /backup https://example.com/files/
```

---

## Features

### wget1 behaviour

* `-r`, `--recursive` — follow links.
* `-c`, `--continue` — resume a partial file with an HTTP `Range` request
  (`206 Partial Content`); progress starts where the file left off.
* `-P`, `--directory-prefix` — where downloaded files are written. As in wget1, an
  absolute path (e.g. `~/Downloads/Linux_ISO/`) is used as-is; a relative path is
  resolved against the current directory.
* `-l`, `--level`, `-np`, `-H` — recursion depth / ascend / span-hosts controls.

### wget2 behaviour

* `--max-threads` — number of concurrent downloader threads.
* The complete libwget engine: HTTP/1.1 and HTTP/2, TLS, redirects, cookies,
  content sniffing, metalink and chunked "part" downloads.

### Disk-space guardrails (the new part)

* **Pre-flight report** — at start-up `mget` prints how much space the target
  filesystem has, how much is reserved, and warns when it is already below the
  reserve or the warning threshold.
* **`--disk-reserve BYTES`** — always keep at least this many bytes free
  regardless of the percentage rule.
* **`--disk-min-free PCT`** — pause when free space drops below this percentage
  of the filesystem (default `0`). Together with `--disk-reserve`, the larger of
  the two is used as the floor.
* **`--disk-warn-free PCT`** — warn when free space drops below this percentage
  (default `10`).
* **`--disk-assume ask|yes|no`** — what to do when a file will not fit:
  * `no` (default) — warn (`[ path -> size ]`), skip the file, and print a
    summary of skipped files at the end.
  * `ask` — prompt `Continue downloading it anyway? [y/N]`; when stdin
    is not a terminal it warns and continues.
  * `yes` — always continue (warn only).
* **Resumable pause** — if free space hits the floor *during* a download, the
  active transfers are aborted cleanly, leaving `.part`-style partials that a
  later `mget -c` run resumes.

### Auto-serialize low space — `--disk-serialize`

When free space is low, run **one download at a time** so that at most a single
file can be left incomplete. Enabled by default; disable with
`--no-disk-serialize`. The decision is made in the job picker, so it works
across threads and hosts.

### In-flight size accounting

Every active download reserves its expected `Content-Length` in a shared ledger.
When the disk-space check runs for another file, the bytes already reserved by
in-flight downloads (other than the file itself) are subtracted first — so a
group of parallel downloads can never collectively overshoot the reserve.
Reservations are released when the job finishes or is freed.

### Download order control — `--order`

Pick the order in which queued files are downloaded:

* `--order none` (default) — queue order.
* `--order smallest` (alias `asc`) — smallest file first.
* `--order largest` (alias `desc`) — largest file first.

When a file's size is not yet known, it is probed with a cheap `HEAD` request
first so the queue can still be ranked. This is useful for getting many small
files out of the way, or for grabbing the big items while bandwidth is free.

### Size cap — `--quota` / `-Q`

Stop once `N` bytes have been transferred in total (`0` = unlimited). Inherited
from wget2 and verified to work with the new guardrails.

---

## Examples

Recursive + resumable into an absolute target (wget1-style `-P`):

```sh
mget -rcP ~/Downloads/Linux_ISO/ https://example.com/linux/
```

Recursive, resumable, parallel, keeping 2 GiB free:

```sh
./mget -r -c --max-threads 8 --disk-reserve 2G -P /backup https://example.com/
```

Never let free space fall below 5 %, skip anything that would cross the line:

```sh
./mget -r --disk-min-free 5 --disk-assume no https://example.com/iso/
```

Download a list smallest-first, one at a time (space is tight):

```sh
./mget --order smallest --max-threads 1 -i urls.txt
```

Cap a mirror run at 10 GiB:

```sh
./mget -r --quota 10G -P /mirror https://example.com/
```

---

## Repository layout

```text
mget/
├── mget.py              # standalone Python downloader
├── mget.1               # man page for the C tool (man ./mget.1)
├── README.md            # this file
├── LICENSE              # GNU GPL v3
└── mgetc/               # the C tool
    ├── Makefile         # top-level build -> ./mget
    ├── src/             # forked wget2 frontend (guardrails + --order live here)
    └── vendor/wget2/    # vendored wget2 + libwget engine
```

The full command-line reference for the C tool is in the man page:

```sh
man ./mget.1        # or:  man mget   after installing it
```

---

## License

`mget` is distributed under the **GNU General Public License, version 3 or
later** (see [LICENSE](LICENSE)). It links against libwget from wget2, which is
itself GPLv3-or-later; the combined work is therefore GPLv3-or-later as well.
