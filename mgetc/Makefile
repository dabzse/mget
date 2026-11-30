# Top-level build for 'mget' - a wget1+wget2 hybrid downloader.
#
# mget combines:
#   * wget1 behaviour : recursive (-r), resume/continue (-c), directory prefix (-P)
#   * wget2 behaviour : parallel downloads (--max-threads)
#   * new disk-space guardrails: preflight report, --disk-reserve /
#     --disk-min-free / --disk-warn-free, and an interactive "won't fit, continue?"
#     prompt, plus a clean, resumable pause before the filesystem fills up.
#
# The transport engine is the bundled (vendored) libwget from wget2 under
# vendor/wget2. This Makefile builds that engine once, then syncs our forked
# frontend sources (src/) into the vendored src/ tree and links ./mget.

VENDOR   := vendor/wget2
VS       := $(VENDOR)/src
SRC      := src
BIN      := mget
JOBS     ?= $(shell nproc 2>/dev/null || echo 2)

.DEFAULT_GOAL := all

.PHONY: all sync clean distclean FORCE

all: $(BIN)

# --------------------------------------------------------------------------
# 1) Vendored engine: gnulib + libwget (only configured/built if not yet done)
# --------------------------------------------------------------------------

$(VENDOR)/config.h:
	cd $(VENDOR) && touch aclocal.m4 config.h.in && find . -name Makefile.in -exec touch {} + && touch configure && ./configure --disable-docs --disable-man

$(VENDOR)/lib/.libs/libgnu.a: $(VENDOR)/config.h
	$(MAKE) -j$(JOBS) -C $(VENDOR)/lib

$(VENDOR)/libwget/.libs/libwget.a: $(VENDOR)/lib/.libs/libgnu.a
	$(MAKE) -j$(JOBS) -C $(VENDOR)/libwget

# --------------------------------------------------------------------------
# 2) Our forked frontend: sync sources, compile, link
# --------------------------------------------------------------------------

# mget's own version comes from the top-level VERSION file (independent of the
# vendored wget2 engine version). Regenerated whenever VERSION changes.
$(SRC)/mget_version.h: ../VERSION
	@printf '#define MGET_VERSION "%s"\n' "$$(tr -d '[:space:]' < $<)" > $@

sync: $(VENDOR)/libwget/.libs/libwget.a $(SRC)/mget_version.h
	cp -f $(SRC)/*.c $(SRC)/*.h $(VS)/

$(BIN): sync
	# LDFLAGS=-static makes libtool link libwget/libgnu statically, so ./mget
	# is a single self-contained executable (no libwget.so dependency).
	$(MAKE) -C $(VS) wget2 LDFLAGS=-static
	cp -f $(VS)/wget2 $@
	@echo "==> built ./$(BIN)"

# --------------------------------------------------------------------------
# Housekeeping
# --------------------------------------------------------------------------

clean:
	-$(MAKE) -C $(VS) clean
	-rm -f $(BIN)

distclean:
	-$(MAKE) -C $(VENDOR) distclean
	-rm -f $(BIN)
