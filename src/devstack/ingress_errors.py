"""Shared ingress rejection identity for both module entrypoints.

The public gateway runs as __main__ under systemd (python -m). Keep the
exception type in a canonical imported module so the streaming proxy and
the ingress socket client catch exactly the same class in either process.
"""


class IngressRejected(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)
