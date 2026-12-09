"""Seven-dimension offline end-to-end matrix (S6 Phase 5 / P5-08).

Every module here drives *real* operating-system processes: the shipped CLI
entry points are launched with :mod:`subprocess`, and the only provider is a
``127.0.0.1:0`` ``ThreadingHTTPServer`` reached over a real TCP socket. Nothing
in this package patches a production module inside the pytest process to stand
in for a subprocess or for a network boundary.
"""
