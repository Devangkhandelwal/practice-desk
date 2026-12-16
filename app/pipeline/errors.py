"""Two kinds of failure, because they need different handling.

PermanentError: retrying cannot help (corrupt file, too many pages).
    The job fails immediately, recording the stage.
TransientError: might succeed later (network timeout, 503 from a model,
    simulated demo failure). The job is retried with backoff, up to
    max_attempts. Any other unexpected exception is treated as transient,
    which is safe because attempts are bounded.
"""


class PermanentError(Exception):
    pass


class TransientError(Exception):
    pass
