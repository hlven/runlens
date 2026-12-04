"""Error hierarchy. Each error carries the process exit code documented in README.md."""


class RunLensError(Exception):
    exit_code = 1


class UsageError(RunLensError):
    """Bad command-line usage that argparse cannot detect."""

    exit_code = 2


class InvalidInputError(RunLensError):
    """The input was readable but contains no usable stream-json records."""

    exit_code = 3


class InputIOError(RunLensError):
    """The input could not be opened or read."""

    exit_code = 4


class OutputError(RunLensError):
    """The output file or standard output could not be written.

    Shares exit code 4 with input I/O errors but is deliberately *not* an InputIOError:
    a batch ``import`` keeps going after an unreadable input, but stops on an output error.
    """

    exit_code = 4


class DatabaseError(RunLensError):
    """SQLite open, schema-version, lock or write failure."""

    exit_code = 5
