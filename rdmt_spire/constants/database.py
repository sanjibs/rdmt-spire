# Define all the fixed string lengths for the database column
# These numbers were taken from the rad repo on 12/18/25 (before v0.29.0 release)
from enum import IntEnum, StrEnum

FILENAME_LENGTH = 120
VISIT_ID_LENGTH = 19
OBSERVATION_ID_LENGTH = 28
DETECTOR_LENGTH = 5
OPTICAL_ELEMENT_LENGTH = 4
SOFTWARE_VERSION_LENGTH = 120
ARCHIVE_LENGTH = 120
DATA_RELEASE_ID_LENGTH = 16
EXPOSURE_TYPE_LENGTH = 16 # This has plenty of buffer for future exposure types
FILE_CHECKSUM_LENGTH = 32 
TARGET_APERTURE_LENGTH = 16
REPROCESS_STATE_LENGTH = 16

class MonitorStatus(IntEnum):
    """Integer values stored in monitor ``*_status`` columns."""
    PENDING_CHECK = -2
    NOT_APPLICABLE = -1
    NEEDS_TO_RUN = 0
    COMPLETE = 1

class ReprocessState(StrEnum):
    """String values representing the reprocessing state of a file. First 3 are strings stored in the database, the NONE value is to match the DMD SNS topic notification for prompt products."""
    PROMPT = 'prompt'
    REPROCESSED = 'reprocessed'
    DATA_RELEASE = 'data_release'
    NONE = 'none'