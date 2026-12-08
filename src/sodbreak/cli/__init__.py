"""Command line tools for sodbreak.

Every module here exposes ``get_argparse(color=False, prog=...)``. Two callers use it,
and they want different output.

1. `sphinx-argparse` calls it with the defaults. ``color=False`` then keeps the generated
   documentation readable, because an ANSI escape in a help string renders as noise.
2. :func:`sodbreak.cli.main.main` calls it with ``color=True``. A person who runs
   ``--help`` in a terminal then gets a colored message.

Help text uses full sentences. A later reader, human or language model, has to be able to
act on it without reading the source.
"""
