"""Procotol constants."""

# Tuning constants
MAX_LEN = 65535 - 14  # Maximum data size per message

from enum import IntEnum

class COMMAND(IntEnum):
    ID = 1     # query / inform tag ID - data is tagname bytes string
    SET = 2    # set a tag
    GET = 3    # get a tag
    RTA = 4    # request to author
    SUB = 5    # subscribe to a tag
    UNSUB = 6  # unsubscribe from a tag
    LIST = 7   # bus list tags
    ERR = 8    # action failed
    LOG = 9    # bus print a logging message

    @staticmethod
    def text(cmd) -> str:
        """Return command text description for enum or int."""
        return COMMAND(cmd).name

class TYPE(IntEnum):
    INT = 1    # 64 bit signed integer
    FLOAT = 2  # 64 bit IEEE float
    STR = 3    # string
    BYTES = 4  # raw bytes
    JSON = 5   # JSON encoded data
