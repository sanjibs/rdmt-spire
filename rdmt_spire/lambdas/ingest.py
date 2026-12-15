import json
import logging
import time
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, make_transient

from ..constants.codes import StatusCodes
from ..constants.database import ReprocessState
from ..constants.dmd import FileTypes
from ..constants.lambdas import (
    AWS_DBS,
    AWS_PARAMETER_PATH,
    DB_NAME,
    DB_SECRET_NAME,
    ESSENTIAL_L2_MONITOR_QUEUE,
    ESSENTIAL_MONITOR_FROM_EXPOSURE_TYPE,
    GUIDE_WINDOW_MONITOR_QUEUE,
    L2_SCIENCE_EXPOSURE_CONFIG,
    VALID_EXPOSURE_TYPES,
    VALID_FILE_SUFFIXES,
    VALID_L2_SCIENCE_EXPOSURE_TYPES,
    FunctionTypes,
    MessageKeys,
    MonitorGroupName,
    ProcessingAction,
)
from ..db_tables.gw_tables import L1GuideWindowMetaTable, L1GuideWindowResultsTable
from ..db_tables.sci_tables import (
    L2ScienceMetaTable,
    L2ScienceResultsTable,
    L4SourceCatalogL2MetaTable,
)
from ..utilities.aws_utils import (
    fetch_parameters_from_path,
    get_cached_sqs_url,
    get_sqs_client,
)
from ..utilities.db_utils import connect_to_db
from ..utilities.utils import get_info_from_filename, parse_dmd_timestamp

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

def ingest_single(message_dict, notification_datetime, aws_account_id):
    """
    Ingest a single SQS-originated message into the metadata store and (optionally)
    enqueue a follow-on monitor task.

    This function:
      1) Parses the incoming message into a metadata table object.
      2) Connects to the database and determines the appropriate reprocessing number
         for the file.
      3) Persists a new metadata row.
      4) Enriches the message with monitor fields and, if applicable, sends it to a
         testing monitor SQS queue.

    Parameters
    ----------
    message_dict : dict
        Message payload describing the file and its context. This is expected to contain
        at least:
          - ``'filename'`` : str
              Name of the file being ingested (used for logging and in the success message).
          - ``'fileType'`` : str
              File type indicator. When equal to ``'science_wfi_level_2'``, a message is
              sent to the testing monitor SQS queue.
        Additional fields are consumed by ``create_table_class_from_message`` and
        ``determine_reprocessing_num`` as needed.
    notification_datetime : datetime.datetime
        Timestamp to be recorded on the metadata row (assigned to
        ``meta_table.dmd_notify_datetime``).
    aws_account_id : str
        AWS account ID used to resolve SQS queue URLs.

    Returns
    -------
    dict
        A response object with the following structure:
        - ``'statusCode'`` : StatusCodes
            ``StatusCodes.SUCCESS`` on success or ``StatusCodes.INVALID_FILE_SUFFIX`` if the file suffix is not expected.
        - ``'body'`` : list of dict
            A list containing a single dict with the key ``'error_message'`` holding a
            human-readable message (success or error detail).

    """

    # TODO: this logging setup did not work smoothly on Lambda with many concurrent invocations. Revisit to figure out a reliable way to include the filename in log messages.
    #filename = message_dict.get('filename', '-')
    #safe_filename = filename.replace("%", "%%")

    # update logging prefix
    #global logger
    #formatter = logging.Formatter(f"[%(levelname)s] %(asctime)s.%(msecs)03dZ %(aws_request_id).8s {safe_filename}: %(message)s\n", "%Y-%m-%dT%H:%M:%S")
    
    #for handler in logger.handlers:
   #     handler.setFormatter(formatter)

    # Ensure the received file has a valid suffix (currently expected for _wcs.asdf files)
    if MessageKeys.FILENAME not in message_dict:
        raise ValueError("Ingest: 'filename' key is missing from message_dict.")
    elif not any(message_dict.get(MessageKeys.FILENAME).lower().endswith(suffix) for suffix in VALID_FILE_SUFFIXES):
        logger.info(f'File suffix is not yet valid: {message_dict.get(MessageKeys.FILENAME)}.')
        return {'statusCode': StatusCodes.INVALID_FILE_SUFFIX,
                'body': [{'error_message': f'Invalid file suffix for file: {message_dict.get(MessageKeys.FILENAME)}.'}]}

    # Ensure the received file has a valid exposure type for L2 science files
    if message_dict.get(MessageKeys.FILE_TYPE) == FileTypes.L2_SCIENCE:
        exposure_type = message_dict.get(MessageKeys.EXPOSURE_TYPE)
        if exposure_type is None:
            raise ValueError(f"Ingest: Exposure type is missing for L2 science file: {message_dict.get(MessageKeys.FILENAME)}.")
        elif exposure_type.upper() not in VALID_EXPOSURE_TYPES:
            logger.info(f'{message_dict.get(MessageKeys.FILENAME)}: Exposure type is missing or not valid: {exposure_type}.')
            return {'statusCode': StatusCodes.INVALID_EXPOSURE_TYPE,
                    'body': [{'error_message': f'Invalid exposure type for file: {message_dict.get(MessageKeys.FILENAME)}.'}]}

    # Unpack the message attributes into a table class
    meta_table = create_table_class_from_message(message_dict)
    meta_table.dmd_notify_datetime = notification_datetime

    # collect relevant parameters from AWS Parameter Store
    expected_parameters = AWS_DBS.copy()
    if message_dict[MessageKeys.FILE_TYPE] == FileTypes.L2_SCIENCE:
        expected_parameters.append(ESSENTIAL_L2_MONITOR_QUEUE)
    elif message_dict[MessageKeys.FILE_TYPE] == FileTypes.L1_GUIDE_WINDOW:
        expected_parameters.append(GUIDE_WINDOW_MONITOR_QUEUE)
    params = fetch_parameters_from_path(AWS_PARAMETER_PATH, expected_parameters=expected_parameters)

    # Connecting to the database
    logger.info('connecting to the database')
    sql_engine = connect_to_db(database_name=params[DB_NAME], secret_name=params[DB_SECRET_NAME])

    # Check for instances of the filename in the metadata table
    logger.info('getting previous instances of file')
    previous_metadata_rows = get_previous_file_metadata_row(sql_engine, [meta_table])

    # Determine reprocessing number
    logger.info('Determining reprocessing number.')
    reprocess_number, processing_action = determine_reprocessing_number(message_dict, previous_metadata_rows[0])

    if processing_action == ProcessingAction.SKIP:
        logger.info('Processing action is SKIP. Exiting ingestion.')
        return {'statusCode': StatusCodes.SKIP,
                'body': [{'error_message': f'File processing skipped for file: {message_dict.get("filename")}.'}]}
    elif processing_action == ProcessingAction.COPY:
        logger.info('Processing action is COPY. Copying metadata and results rows.')
        copy_metadata_and_results_rows(sql_engine, [previous_metadata_rows[0]])
        return {'statusCode': StatusCodes.COPY,
                'body': [{'error_message': f'File processing copied for file: {message_dict.get("filename")}.'}]}
    elif processing_action == ProcessingAction.PROCESS:
        logger.info('Processing action is PROCESS. Continuing ingestion.')
        # No action needed, continue with ingestion
        meta_table.reprocess_number = reprocess_number
    else:
        raise ValueError(f"Ingest: Unexpected processing action: {processing_action}")
    
    # We need to save the exposure type from the metadata table before we write the table and it gets detached
    exposure_type = getattr(meta_table, 'exposure_type', None)

    logger.info('Writing new row to metadata table.')
    write_new_metadata_table_rows(sql_engine, [meta_table])

    logger.info('Successfully wrote new metadata table row.')
    logger.info('Preparing message for monitor queue.')

    message_dict[MessageKeys.FUNCTION_TYPE] = FunctionTypes.MONITOR
    message_dict[MessageKeys.REPROCESS_NUMBER] = reprocess_number

    logger.info('Sending message...')
    sqs_client = get_sqs_client()

    if message_dict[MessageKeys.FILE_TYPE] == FileTypes.L2_SCIENCE:
        message_sqs_url = get_cached_sqs_url(
            params[ESSENTIAL_L2_MONITOR_QUEUE],
            account_id=aws_account_id,
            sqs_client=sqs_client
        )
        # Determine which essential monitor to use
        if exposure_type in ESSENTIAL_MONITOR_FROM_EXPOSURE_TYPE:
            essential_monitor_name = ESSENTIAL_MONITOR_FROM_EXPOSURE_TYPE[exposure_type]
        else:
            raise ValueError(f"Ingest: Unexpected exposure type for L2 science file: {exposure_type}")
            
        logger.info(f'Running {essential_monitor_name} on L2 science file.')
        message_dict[MessageKeys.MONITOR_NAME] = essential_monitor_name

    elif message_dict[MessageKeys.FILE_TYPE] == FileTypes.L1_GUIDE_WINDOW:
        message_sqs_url = get_cached_sqs_url(
            params[GUIDE_WINDOW_MONITOR_QUEUE],
            account_id=aws_account_id,
            sqs_client=sqs_client
        )
        logger.info('Ingesting L1 guide window file.')
        message_dict[MessageKeys.MONITOR_NAME] = MonitorGroupName.ESSENTIAL_GW
    
    elif message_dict[MessageKeys.FILE_TYPE] == FileTypes.L4_SOURCE_CATALOG_L2:
        message_sqs_url = None
        logger.info('No monitor message will be sent for L4 source catalog L2 file.')
    
    else:
        raise ValueError(f"Ingest: Unexpected file type: {message_dict[MessageKeys.FILE_TYPE]}. No monitor message will be sent.")

    if message_sqs_url is not None:
        started = time.monotonic()
        try:
            response = sqs_client.send_message(
                QueueUrl=message_sqs_url,
                MessageBody=json.dumps(message_dict)
            )
        except Exception as e:
            logger.error(
                "SQS send_message failed after %.3f seconds (%s)",
                time.monotonic() - started,
                type(e).__name__,
            )
            raise # raise the original exception
        expected_request_time = 1  # seconds, adjust as needed for your environment
        request_time = time.monotonic() - started
        if request_time > expected_request_time:
            logger.warning(f"SQS send_message took longer than expected: {request_time:.3f} seconds > {expected_request_time:.3f} seconds; retries={response.get('ResponseMetadata', {}).get('RetryAttempts', 'unknown')}")
        logger.info(f'Sent message. Response: {response}')

    logger.info(f'Successfully ingested {message_dict[MessageKeys.FILENAME]} (reprocess number = {reprocess_number}).')
    return {'statusCode': StatusCodes.SUCCESS,
                'body': [{'error_message': f'Ingested {message_dict[MessageKeys.FILENAME]} (reprocess number = {reprocess_number}) successfully.'}]}

def create_table_class_from_message(message_dict):
    """
    Create and populate a metadata table object from a DMD message.

    This function interprets a message dictionary produced by the DMD
    notification system, constructs the appropriate metadata table class
    (currently only for L2 science and L1 guide window files), and populates its fields using
    both message contents and parsed filename information.

    Parameters
    ----------
    message_dict : dict
        Dictionary containing metadata extracted from the DMD notification.
        Expected keys include:
        - 'fileType' : FileTypes enum
            Indicates the type of file received.
        - 'filename' : str
            The name of the file.
        - 'archiveBucket' : str
            The storage bucket where the file is archived.
        - 'archiveObjectKey' : str
            The key/path of the archived file.
        - 'fileCreationTimestamp' : str
            ISO‑8601 timestamp indicating when the file was created,
            e.g., ``'2024-05-12T18:23:45.123Z'``.

    Returns
    -------
    meta_table : L2ScienceMetaTable or L1GuideWindowMetaTable
        Populated metadata table instance containing:
        - filename
        - archive bucket and key
        - file creation datetime (UTC)
        - program number
        - exposure number
        - visit ID
        - detector
        - optical element

    """
    if message_dict[MessageKeys.FILE_TYPE] == FileTypes.L2_SCIENCE:
        # Confirm the exposure type is expected values
        exposure_type = message_dict[MessageKeys.EXPOSURE_TYPE]
        if exposure_type not in VALID_L2_SCIENCE_EXPOSURE_TYPES:
            raise ValueError(f"Unexpected exposure type in L2 science file message: {exposure_type}")
        meta_table = L2ScienceMetaTable()
        # Save metadata from DMD notification
        meta_table.filename = message_dict[MessageKeys.FILENAME]
        meta_table.archive_bucket = message_dict[MessageKeys.ARCHIVE_BUCKET]
        meta_table.archive_key = message_dict[MessageKeys.ARCHIVE_OBJECT_KEY]
        meta_table.file_created_datetime = parse_dmd_timestamp(message_dict[MessageKeys.FILE_CREATION_TIMESTAMP])
        meta_table.reprocess_state = message_dict.get(MessageKeys.REPROCESSING_STATE, ReprocessState.PROMPT)
        if meta_table.reprocess_state == ReprocessState.NONE:
            meta_table.reprocess_state = ReprocessState.PROMPT
        meta_table.reprocess_id = message_dict.get(MessageKeys.REPROCESSING_ID)
        meta_table.file_checksum = message_dict.get(MessageKeys.CHECKSUM)

        exposure_config = L2_SCIENCE_EXPOSURE_CONFIG[exposure_type]
        meta_table.exposure_type = exposure_config["exposure_type"]
        for status_column, status_value in exposure_config["status_values"].items():
            setattr(meta_table, status_column, int(status_value))

        # Save metadata from the filename
        obs_info = get_info_from_filename(message_dict[MessageKeys.FILENAME], FileTypes.L2_SCIENCE)
        meta_table.program_number = obs_info['program_num']
        meta_table.execution_number = obs_info['execution_num']
        meta_table.pass_number = obs_info['pass_num']
        meta_table.segment_number = obs_info['segment_num']
        meta_table.observation_number = obs_info['obs_num']
        meta_table.visit_number = obs_info['visit_num']
        meta_table.exposure_number = obs_info['exposure_num']
        meta_table.visit_id = obs_info['visit_id']
        meta_table.detector = obs_info['detector']
        meta_table.optical_element = obs_info['optical_element']

    elif message_dict[MessageKeys.FILE_TYPE] == FileTypes.L1_GUIDE_WINDOW:
        meta_table = L1GuideWindowMetaTable()
        # Save metadata from DMD notification
        meta_table.filename = message_dict[MessageKeys.FILENAME]
        meta_table.archive_bucket = message_dict[MessageKeys.ARCHIVE_BUCKET]
        meta_table.archive_key = message_dict[MessageKeys.ARCHIVE_OBJECT_KEY]
        meta_table.file_created_datetime = parse_dmd_timestamp(message_dict[MessageKeys.FILE_CREATION_TIMESTAMP])
        meta_table.file_checksum = message_dict.get(MessageKeys.CHECKSUM)

        # Save metadata from the filename
        obs_info = get_info_from_filename(message_dict[MessageKeys.FILENAME], FileTypes.L1_GUIDE_WINDOW)
        meta_table.program_number = obs_info['program_num']
        meta_table.gw_acquisition_number = obs_info['gw_acquisition_num']
        meta_table.acquisition_id = f"{obs_info['visit_id']}_{obs_info['gw_acquisition_num']}"
        meta_table.visit_id = obs_info['visit_id']
        meta_table.detector = obs_info['detector']
        meta_table.optical_element = obs_info['optical_element']
    
    elif message_dict[MessageKeys.FILE_TYPE] == FileTypes.L4_SOURCE_CATALOG_L2:
        meta_table = L4SourceCatalogL2MetaTable()
        # Save metadata from DMD notification
        meta_table.filename = message_dict[MessageKeys.FILENAME]
        meta_table.filename_l2 = message_dict[MessageKeys.FILENAME].removesuffix("_cat.parquet")+'_cal.asdf'
        meta_table.archive_bucket = message_dict[MessageKeys.ARCHIVE_BUCKET]
        meta_table.archive_key = message_dict[MessageKeys.ARCHIVE_OBJECT_KEY]
        meta_table.file_checksum = message_dict.get(MessageKeys.CHECKSUM)
        meta_table.file_created_datetime = parse_dmd_timestamp(message_dict[MessageKeys.FILE_CREATION_TIMESTAMP])

    else:
        raise ValueError(f"Ingest: Metadata table cannot be created. Unsupported file type: {message_dict[MessageKeys.FILE_TYPE]}")

    return meta_table

def get_previous_file_metadata_row(engine, meta_tables):
    """
    Retrieve most recent metadata table row instance.

    This function groups the provided metadata table objects by their SQLAlchemy table class,
    queries the database for all previous rows associated with each file (based on filename),
    and returns a list containing the most recent metadata table row for each
    corresponding metadata table in the input list.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        SQLAlchemy engine used to create database sessions and execute queries.
    meta_tables : list of Base
        A list of SQLAlchemy ORM-mapped table instances. Each instance must have
        `filename` and `reprocess_number` attributes.

    Returns
    -------
    list of Base
        A list where each element corresponds to one input metadata table. Each element
        is the most recent metadata table row retrieved from the database for rows
        sharing the same filename as that metadata table.

    """
    # identify which table classes need to be queried
    table_classes = [mt.__class__ for mt in meta_tables]
    unique_classes = list(set(table_classes))

    # generate the SQLalchemy statements for the queries to get all previous iterations of the files
    stmts = []
    for unique_table_class in unique_classes:
        filenames = [mt.filename for mt in meta_tables if isinstance(mt, unique_table_class)]
        stmts.append(select(unique_table_class).where(unique_table_class.filename.in_(filenames)))

    # execute the statements and save the resulting rows in a list
    db_rows = []
    with Session(engine) as session:
        for stmt in stmts:
            result_rows = session.scalars(stmt).all()
            db_rows += result_rows

    # isolate last metadata row for each input metadata table using reprocess_number
    latest_rows_list = []
    for mt in meta_tables:
        matching_rows = [row for row in db_rows if row.filename == mt.filename]
        if matching_rows:
            latest_rows_list.append(max(matching_rows, key=lambda row: row.reprocess_number))
        else:
            latest_rows_list.append(None)

    return latest_rows_list

def determine_reprocessing_number(message_dict, previous_meta_row):
    """
    Determine the next reprocessing number and any consistency error.

    This function inspects the incoming message's ``reprocessingState`` and the
    history of previously used reprocessing numbers to compute the appropriate
    next ``reprocess_num`` or return an error message describing an
    inconsistency.

    Parameters
    ----------
    message_dict : dict
        A dictionary that must contain the key ``'reprocessingState'`` whose value
        is a member of ``ReprocessingStates`` (e.g., ``ReprocessingStates.PROMPT``,
        ``ReprocessingStates.REPROCESSED``, ``ReprocessingStates.DATA_RELEASE``).
    previous_meta_row : Optional[MetaTableClass]
        The most recent metadata row for the file, or ``None`` if the file has not been previously monitored. This object should provide access to attributes like ``reprocess_number``, ``checksum``, and ``file_creation_time``.

    Returns
    -------
    reprocess_num : int
        The computed reprocessing number. Defaults to ``0`` for prompt/initial
        state or when no increment applies. If an inconsistency is detected,
        this will be the best-effort computed value (often ``0``) and
        the error will be described in ``rep_num_err``.
    rep_num_action : str
        ``ProcessingAction.PROCESS`` if no inconsistency is found; otherwise, a string indicating the action to take:
        - ``ProcessingAction.SKIP``: File should be skipped (e.g., same checksum as last recorded).
        - ``ProcessingAction.COPY``: File should be copied with a new reprocess number (e.g., same checksum but different creation time).

    """
    rep_num_action = ProcessingAction.PROCESS
    reprocess_num = None
    # If file previously monitored
    if previous_meta_row:
        # If the checksum matches the last recorded checksum
        if message_dict[MessageKeys.CHECKSUM] == previous_meta_row.file_checksum:
            # If the file has a similar file creation time as the last recorded file
            new_file_created_datetime = parse_dmd_timestamp(message_dict[MessageKeys.FILE_CREATION_TIMESTAMP])
            if abs(new_file_created_datetime - previous_meta_row.file_created_datetime) < timedelta(seconds=1):
                logger.warning('File is already in metadata table with the same checksum and similar creation time. Skipping.')
                rep_num_action = ProcessingAction.SKIP
            # If the file creation time differs significantly but checksums match
            else:
                logger.warning('File has the same checksum as the last recorded file but a different creation time. Copying row with new reprocess number.')
                rep_num_action = ProcessingAction.COPY
                reprocess_num = previous_meta_row.reprocess_number + 1
        # If the checksum does not match the last recorded checksum, proceed with normal processing.
        else:
            logger.info('File has a different checksum than the last recorded file. Proceeding with normal processing.')
            rep_num_action = ProcessingAction.PROCESS
            reprocess_num = previous_meta_row.reprocess_number + 1
    # if the file was not previously monitored, proceed with normal processing.
    else:
        logger.info('File has not been previously monitored. Proceeding with normal processing.')
        rep_num_action = ProcessingAction.PROCESS
        reprocess_num = 0

    return reprocess_num, rep_num_action

def copy_metadata_and_results_rows(engine, meta_rows_to_copy):
    """
    Copy existing metadata and results rows to create new entries with updated reprocess numbers.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine or sqlalchemy.engine.base.Engine
        A SQLAlchemy Engine bound to the target database.
    meta_rows_to_copy : Iterable[sqlalchemy.orm.DeclarativeBase] or Iterable[Any]
        An iterable of SQLAlchemy ORM-mapped instances to be copied. Each element should be a transient or
        pending instance appropriate for insertion.

    Returns
    -------
    None
        This function has no return value. On success, the rows are copied in the database.

    """
    with Session(engine) as session:
        for rc in meta_rows_to_copy:
            if isinstance(rc, L2ScienceMetaTable):
                results_row_class = L2ScienceResultsTable
            elif isinstance(rc, L1GuideWindowMetaTable):
                results_row_class = L1GuideWindowResultsTable
            elif isinstance(rc, L4SourceCatalogL2MetaTable):
                results_row_class = None
            else:
                raise ValueError(f'Unsupported metadata row type: {type(rc)}')

            new_reprocess_number = rc.reprocess_number + 1
            if results_row_class is not None:
                # find the results table row that corresponds to this metadata row and copy it as well
                results_row = session.query(results_row_class).filter_by(filename=rc.filename, reprocess_number=rc.reprocess_number).first()

                # if a corresponding results row exists, copy it and update the reprocess number to match metadata row
                if results_row:
                    make_transient(results_row)
                    results_row.reprocess_number = new_reprocess_number
                    session.add(results_row)
                else:
                    raise ValueError(f'No corresponding results row found for metadata row with filename: {rc.filename} and reprocess_number: {rc.reprocess_number}')

            make_transient(rc)
            rc.reprocess_number = new_reprocess_number
            session.add(rc)
        session.commit()
        logger.info(f'Copied metadata and results rows for filename: {rc.filename} and reprocess_number: {new_reprocess_number}')

def write_new_metadata_table_rows(engine, rows_to_add):
    """
    Add new ORM rows to the metadata table and commit the transaction.

    Opens a short-lived SQLAlchemy session bound to the provided engine,
    adds each ORM-mapped instance from ``rows_to_add`` to the session, and
    commits the transaction. This function does not return a value; it
    persists the provided instances to the database.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine or sqlalchemy.engine.base.Engine
        A SQLAlchemy Engine bound to the target database.
    rows_to_add : Iterable[sqlalchemy.orm.DeclarativeBase] or Iterable[Any]
        An iterable of SQLAlchemy ORM-mapped instances (e.g., declarative
        model objects) to be inserted. Each element should be a transient or
        pending instance appropriate for insertion.

    Returns
    -------
    None
        This function has no return value. On success, the rows are written
        to the database.

    """
    with Session(engine) as session:
        for rc in rows_to_add:
            session.add(rc)
        session.commit()

#### TODO: NOT YET IMPLEMENTED. Error handling when processing batched messages needs to be better understood.
def ingest_batch(message_dicts, notification_datetimes):
    """
    A still to be implemented version of ingest_single that handles a larger batch size of messages.

    """
    raise NotImplementedError("ingest_batch() is not yet implemented.")
    # # Unpack the message attributes into a table class
    # meta_tables = [create_table_class_from_message(md) for md in message_dicts]
    # for i, mt in enumerate(meta_tables):
    #     mt.dmd_notify_datetime = notification_datetimes[i]

    # logger.info(f'dmd notify times: {[mt.dmd_notify_datetime for mt in meta_tables]}')

    # # Connecting to the database
    # # collect relevant parameters from AWS Parameter Store
    # params = fetch_parameters_from_path(AWS_PARAMETER_PATH, expected_parameters=AWS_DBS)

    # # Connecting to the database
    # logger.info('connecting to the database')
    # sql_engine = connect_to_db(database_name=params[DB_NAME], secret_name=params[DB_SECRET_NAME])

    # # Check for instances of the filenames in the metadata tables
    # logger.info('Retrieving previous instances of the files')
    # previous_reprocess_num_list = get_previous_file_reprocess_numbers(sql_engine, meta_tables)

    # logger.info(f'reprocess_nums_list: {previous_reprocess_num_list}')
    # logger.info('Determining reprocessing number')
    # for message_dict, meta_table, previous_reprocess_nums in zip(message_dicts, meta_tables,previous_reprocess_num_list):
    #    reprocess_num, rep_num_err = determine_reprocessing_num(message_dict, previous_reprocess_nums)
    #    if rep_num_err is None:
    #        meta_table.reprocess_number = reprocess_num
    #    else:
    #        logger.error(rep_num_err)
    #        return {'statusCode': StatusCodes.REPROCESS_NUM_DETERMINATION_FAIL,
    #            'body': [{'error_message': rep_num_err}]}

    # return {'statusCode': StatusCodes.NOT_YET_IMPLEMENTED,
    #         'body': [{'error_message':'ingest_batch() is not yet implemented.'}]}
