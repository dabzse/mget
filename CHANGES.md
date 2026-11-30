# This project uses sources from `wget2` – version 2.3.0

Some of the original sources are modified:

- mgetc/src/host.c
- mgetc/src/job.c
- mgetc/src/log.c
- mgetc/src/options.c
- mgetc/src/wget.c
- mgetc/src/wget_job.h
- mgetc/src/wget_options.h
- mgetc/vendor/wget2/po/hu.po
- mgetc/Makefile: Added `touch` for generated autotools files (`aclocal.m4`, `config.h.in`, `Makefile.in`, `configure`) before `./configure` — Git checkouts do not preserve file timestamps, which can cause `make` to think `configure.ac` or `m4/*.m4` are newer and attempt to re-run `aclocal-1.18` (missing on Ubuntu 24.04).

... and hopefully more are coming!
