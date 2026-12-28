"""What an Agent reads when a folder does not answer. Words by Product; code only fills the named slots."""

READ = "Nothing was read: the folder {folder} did not answer within {n} seconds."
NOT_WRITTEN = "Nothing was written: the folder {folder} did not answer within {n} seconds."
WRITE_UNKNOWN = (
    "It is not known whether {file} was written: the folder {folder} stopped answering. "
    "Read the file before you write it again."
)
NOT_STARTED = "The command was not started: the folder {folder} did not answer within {n} seconds."
# Reserved: the undecided wrapper currently prevents this outcome.
START_UNKNOWN = (
    "It is not known whether the command started: the folder {folder} stopped answering. "
    "Check before you start it again."
)
#: Appended after one space on macOS.
MAC_QUESTION = "A question from macOS may be waiting on the Mac's screen."
