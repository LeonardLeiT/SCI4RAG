"""
MinerU parser API - Loads configuration from config.py
"""
import os
import time
import shutil
import requests
import zipfile
from pathlib import Path
from src.core.logger import get_user_logger
from src.core.config import config
from src.core.paths import (
    parse_dir, parse_zip, ensure_dir
)
from src.core.states import ParseStatus, CleanStatus
from src.service.document.load_document import (
    update_document_metadata, load_document_metadata, parse_path_info
)
from src.service.parse.mineru.api.pdf_split import (
    count_pdf_pages, split_pdf, merge_parse_outputs
)


def get_api_token():
    """
    Get MinerU API token from config
    
    Raises:
        ValueError: If API key is missing
    """
    cfg = config.get_parser_config()
    return cfg['api_key']


# Configuration
BATCH_URL = "https://mineru.net/api/v4/file-urls/batch"
STATUS_URL = "https://mineru.net/api/v4/extract-results/batch/{batch_id}"
MODEL_VERSION = "vlm"
REQUEST_TIMEOUT = 30  # seconds
MAX_RETRIES = 3
RETRY_DELAY = 2  # seconds
# MinerU rejects uploads exceeding this many pages. Oversized PDFs are split
# into <=MAX_PAGES-page parts, parsed separately, then merged.
MAX_PAGES = 200


def get_headers():
    """Get request headers with API token"""
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {get_api_token()}"
    }


def mineru_upload_name(file_data):
    """
    Build the filename sent to MinerU.

    ``file_name`` is stored as a stem (no extension). If the stem itself
    contains dots (e.g. ``10.1103.PhysRevLett.127``), MinerU treats the
    last segment as the format and rejects the upload. Always append the
    real extension from ``file_type``.
    """
    name = file_data["file_name"]
    ext = (file_data.get("file_type") or "pdf").lstrip(".").lower()
    if name.lower().endswith(f".{ext}"):
        return name
    return f"{name}.{ext}"


def mineru_parse(file_data):
    """
    Upload file to MinerU for parsing.
    
    Args:
        file_data: Dictionary containing file metadata
        
    Returns:
        int: 0 if already parsed/in progress, 1 if upload successful, -1 if failed
    """
    username, dataset_name = parse_path_info(file_data["file_path"])
    logger = get_user_logger(username, dataset_name)
    
    # Check if already parsed or in progress
    if file_data["parsing_status"] not in (ParseStatus.NOT_PARSED, ParseStatus.FAILED):
        logger.info(
            "File already parsed or in progress: {name}, status: {status}",
            name=file_data['file_name'],
            status=file_data['parsing_status']
        )
        return 0
    
    data = {
        "files": [{
            "name": mineru_upload_name(file_data),
            "data_id": file_data["file_id"],
        }],
        "model_version": MODEL_VERSION
    }
    file_path = [file_data['file_path']]
    
    try:
        # Request upload URL with retry
        for attempt in range(MAX_RETRIES):
            try:
                response = requests.post(
                    BATCH_URL, 
                    headers=get_headers(), 
                    json=data,
                    timeout=REQUEST_TIMEOUT
                )
                response.raise_for_status()
                break
            except requests.RequestException as e:
                if attempt < MAX_RETRIES - 1:
                    logger.warning(
                        "Upload request failed (attempt {attempt}/{max}), retrying in {delay}s: {error}",
                        attempt=attempt + 1,
                        max=MAX_RETRIES,
                        delay=RETRY_DELAY,
                        error=str(e)
                    )
                    time.sleep(RETRY_DELAY)
                else:
                    raise
        
        result = response.json()
        logger.info("Upload request successful for: {name}", name=file_data['file_name'])
        
        if result["code"] == 0:
            batch_id = result["data"]["batch_id"]
            urls = result["data"]["file_urls"]
            
            # Upload file to presigned URL
            for i in range(len(urls)):
                with open(file_path[i], 'rb') as f:
                    res_upload = requests.put(urls[i], data=f, timeout=REQUEST_TIMEOUT)
                    
                    if res_upload.status_code == 200:
                        logger.info("File uploaded successfully: {name}", name=file_data['file_name'])
                        
                        # Update metadata using helper function
                        metadata = file_data.copy()
                        metadata["parsing_status"] = ParseStatus.PROCESSING
                        metadata["batch_id"] = batch_id
                        update_document_metadata(username, dataset_name, metadata, info=False)
                        return 1
                    else:
                        logger.error(
                            "File upload failed: {name}, status: {status}",
                            name=file_data['file_name'],
                            status=res_upload.status_code
                        )
                        return -1
        else:
            logger.error(
                "Apply upload URL failed: {reason}",
                reason=result.get('msg', 'Unknown error')
            )
            return -1
            
    except requests.RequestException as e:
        logger.exception("Network error during upload: {name}", name=file_data['file_name'])
        return -1
    except Exception as e:
        logger.exception("Unexpected error during upload: {name}", name=file_data['file_name'])
        return -1

def mineru_state(file_data):
    """
    Check MinerU parsing status, download, unzip, and clean up zip file.
    
    Args:
        file_data: Dictionary containing file metadata
        
    Returns:
        int: 0 if already downloaded, 1 if download successful, -1 if failed
    """
    username, dataset_name = parse_path_info(file_data["file_path"])
    logger = get_user_logger(username, dataset_name)
    
    # Check if already downloaded
    if file_data.get("parsing_status") == ParseStatus.DOWNLOADED:
        logger.info(
            "File already parsed and downloaded: {name}",
            name=file_data['file_name']
        )
        return 1
    
    time.sleep(0.5)
    batch_id = file_data.get('batch_id')
    if not batch_id:
        logger.warning(
            "No batch_id found for {name}, cannot check status",
            name=file_data['file_name']
        )
        return -1

    url = STATUS_URL.format(batch_id=batch_id)
    
    try:
        # Check status with retry
        for attempt in range(MAX_RETRIES):
            try:
                res = requests.get(url, headers=get_headers(), timeout=REQUEST_TIMEOUT)
                res.raise_for_status()
                break
            except requests.RequestException as e:
                if attempt < MAX_RETRIES - 1:
                    logger.warning(
                        "Status check failed (attempt {attempt}/{max}), retrying in {delay}s: {error}",
                        attempt=attempt + 1,
                        max=MAX_RETRIES,
                        delay=RETRY_DELAY,
                        error=str(e)
                    )
                    time.sleep(RETRY_DELAY)
                else:
                    raise
        
        data = res.json()["data"]['extract_result'][0]
        status = data['state']
        
        logger.info(
            "File parsing status: {status} for {name}",
            status=status,
            name=file_data['file_name']
        )

        # Update metadata with current status
        metadata = file_data.copy()
        metadata["parsing_status"] = ParseStatus.PROCESSING

        # MinerU reports "failed" as a terminal state. Do NOT keep polling —
        # mark the file as FAILED and return -1 so the caller skips it instead
        # of looping until poll_timeout. err_msg (when present) explains why
        # MinerU rejected the file (e.g. corrupted/encrypted PDF, unsupported
        # content, size limit).
        if status == "failed":
            err_msg = data.get('err_msg') or data.get('errMsg') or 'no error message returned'
            logger.error(
                "MinerU parsing failed for {name}: {err}",
                name=file_data['file_name'],
                err=err_msg
            )
            metadata["parsing_status"] = ParseStatus.FAILED
            update_document_metadata(username, dataset_name, metadata, info=False)
            return -1

        # Only download if done and full_zip_url exists
        if status == "done" and data.get('full_zip_url'):
            zip_url = data['full_zip_url']

            # Ensure download folder exists using paths module
            download_dir = parse_dir(username, dataset_name, file_data["file_id"])
            ensure_dir(download_dir)

            # Save zip file — file_name is already a stem; do not use
            # splitext (dots in the stem would be treated as extensions).
            zip_path = parse_zip(
                username, dataset_name, file_data["file_id"], file_data["file_name"]
            )

            # Download with retry
            for attempt in range(MAX_RETRIES):
                try:
                    response = requests.get(zip_url, timeout=REQUEST_TIMEOUT)
                    response.raise_for_status()
                    
                    with open(zip_path, 'wb') as f:
                        f.write(response.content)
                    logger.info(
                        "Downloaded zip for {name} to {path}",
                        name=file_data['file_name'],
                        path=str(zip_path)
                    )
                    break
                except requests.RequestException as e:
                    if attempt < MAX_RETRIES - 1:
                        logger.warning(
                            "Download failed (attempt {attempt}/{max}), retrying in {delay}s: {error}",
                            attempt=attempt + 1,
                            max=MAX_RETRIES,
                            delay=RETRY_DELAY,
                            error=str(e)
                        )
                        time.sleep(RETRY_DELAY)
                    else:
                        logger.error(
                            "Failed to download zip for {name} after {max} attempts",
                            name=file_data['file_name'],
                            max=MAX_RETRIES
                        )
                        return -1

            # Extract the zip
            try:
                with zipfile.ZipFile(zip_path, 'r') as zip_ref:
                    zip_ref.extractall(download_dir)
                logger.info(
                    "Extracted {name} into {dir}",
                    name=file_data['file_name'],
                    dir=str(download_dir)
                )

                # Delete the zip file
                os.remove(zip_path)
                logger.info("Deleted zip file: {path}", path=str(zip_path))

                # Update status to Download
                metadata["parsing_status"] = ParseStatus.DOWNLOADED
                update_document_metadata(username, dataset_name, metadata, info=False)
                return 1
                
            except zipfile.BadZipFile:
                logger.error(
                    "Corrupted zip file for {name}, deleting",
                    name=file_data['file_name']
                )
                if os.path.exists(zip_path):
                    os.remove(zip_path)
                return -1
            except Exception as e:
                logger.exception(
                    "Error extracting zip for {name}",
                    name=file_data['file_name']
                )
                return -1
        else:
            # Status not done yet, just update metadata
            update_document_metadata(username, dataset_name, metadata)
            return 0

    except requests.RequestException:
        logger.exception(
            "Network error while checking status for {name}",
            name=file_data['file_name']
        )
        return -1
    except Exception:
        logger.exception(
            "Unexpected error while processing {name}",
            name=file_data['file_name']
        )
        return -1


def _parse_pdf_part(part_path, upload_name, part_out_dir, logger,
                    poll_interval, poll_timeout):
    """
    Upload one local PDF part to MinerU, poll to completion, and extract the
    result into ``part_out_dir``.

    Unlike ``mineru_parse``/``mineru_state`` this is fully self-contained: it
    works on an arbitrary local file and output directory and never touches
    documents.json. Used by ``parse_large_doc`` for split parts.

    Returns:
        int: 1 on success, -1 on failure or timeout.
    """
    part_out_dir = Path(part_out_dir)
    ensure_dir(part_out_dir)

    data = {
        "files": [{"name": upload_name, "data_id": part_path.stem}],
        "model_version": MODEL_VERSION,
    }

    # ---- Step 1: request upload URL ----
    try:
        for attempt in range(MAX_RETRIES):
            try:
                response = requests.post(
                    BATCH_URL, headers=get_headers(), json=data,
                    timeout=REQUEST_TIMEOUT
                )
                response.raise_for_status()
                break
            except requests.RequestException as e:
                if attempt < MAX_RETRIES - 1:
                    time.sleep(RETRY_DELAY)
                else:
                    raise
        result = response.json()
    except requests.RequestException:
        logger.exception("Network error requesting upload URL for {name}", name=upload_name)
        return -1

    if result.get("code") != 0:
        logger.error(
            "Apply upload URL failed for {name}: {reason}",
            name=upload_name, reason=result.get('msg', 'Unknown error')
        )
        return -1

    batch_id = result["data"]["batch_id"]
    upload_url = result["data"]["file_urls"][0]

    # ---- Step 2: upload the file ----
    try:
        with open(part_path, "rb") as f:
            res_upload = requests.put(upload_url, data=f, timeout=REQUEST_TIMEOUT)
        if res_upload.status_code != 200:
            logger.error(
                "Part upload failed for {name}, status: {status}",
                name=upload_name, status=res_upload.status_code
            )
            return -1
    except requests.RequestException:
        logger.exception("Network error uploading part {name}", name=upload_name)
        return -1

    logger.info("Uploaded part {name}, polling...", name=upload_name)

    # ---- Step 3: poll batch status ----
    status_url = STATUS_URL.format(batch_id=batch_id)
    max_rounds = max(1, poll_timeout // poll_interval)
    for _round in range(max_rounds):
        time.sleep(poll_interval)
        try:
            res = requests.get(status_url, headers=get_headers(), timeout=REQUEST_TIMEOUT)
            res.raise_for_status()
            data = res.json()["data"]["extract_result"][0]
        except (requests.RequestException, KeyError, IndexError):
            logger.warning("Status check failed for {name}, retrying next round", name=upload_name)
            continue

        status = data.get("state")
        if status == "failed":
            err_msg = data.get('err_msg') or data.get('errMsg') or 'no error message returned'
            logger.error("MinerU failed on part {name}: {err}", name=upload_name, err=err_msg)
            return -1

        if status == "done" and data.get("full_zip_url"):
            # ---- Step 4: download + extract ----
            zip_path = part_out_dir / f"{part_path.stem}.zip"
            try:
                for attempt in range(MAX_RETRIES):
                    try:
                        zresp = requests.get(data["full_zip_url"], timeout=REQUEST_TIMEOUT)
                        zresp.raise_for_status()
                        with open(zip_path, "wb") as f:
                            f.write(zresp.content)
                        break
                    except requests.RequestException:
                        if attempt < MAX_RETRIES - 1:
                            time.sleep(RETRY_DELAY)
                        else:
                            raise
                with zipfile.ZipFile(zip_path, "r") as zip_ref:
                    zip_ref.extractall(part_out_dir)
                os.remove(zip_path)
                logger.info("Extracted part {name}", name=upload_name)
                return 1
            except (requests.RequestException, zipfile.BadZipFile):
                logger.exception("Failed to download/extract part {name}", name=upload_name)
                if zip_path.exists():
                    os.remove(zip_path)
                return -1

    logger.error("Polling timeout for part {name}", name=upload_name)
    return -1


def parse_large_doc(file_data, poll_interval=15, poll_timeout=3600):
    """
    Parse a PDF that exceeds MinerU's page limit by splitting it into
    <=MAX_PAGES-page parts, parsing each part, and merging the outputs into the
    file's parse directory so the result is indistinguishable from a normal
    single-file parse.

    Returns:
        int: 1 on success, -1 on failure.
    """
    username, dataset_name = parse_path_info(file_data["file_path"])
    logger = get_user_logger(username, dataset_name)

    dest_dir = parse_dir(username, dataset_name, file_data["file_id"])
    ensure_dir(dest_dir)
    parts_dir = dest_dir / "_parts"
    # Start clean in case a previous attempt left partial data behind.
    if parts_dir.exists():
        shutil.rmtree(parts_dir, ignore_errors=True)
    ensure_dir(parts_dir)

    # Mark as processing while the (potentially long) split parse runs.
    processing = file_data.copy()
    processing["parsing_status"] = ParseStatus.PROCESSING
    update_document_metadata(username, dataset_name, processing, info=False)

    try:
        part_paths = split_pdf(file_data["file_path"], MAX_PAGES, parts_dir)
    except Exception:
        logger.exception("Failed to split oversized PDF {name}", name=file_data['file_name'])
        shutil.rmtree(parts_dir, ignore_errors=True)
        failed = file_data.copy()
        failed["parsing_status"] = ParseStatus.FAILED
        update_document_metadata(username, dataset_name, failed, info=False)
        return -1

    logger.info(
        "Split {name} into {n} parts (<= {limit} pages each)",
        name=file_data['file_name'], n=len(part_paths), limit=MAX_PAGES
    )

    base_ext = (file_data.get("file_type") or "pdf").lstrip(".").lower()
    part_out_dirs = []
    for idx, part_path in enumerate(part_paths, start=1):
        part_out_dir = parts_dir / f"out_{idx:03d}"
        upload_name = f"{file_data['file_name']}_part{idx}.{base_ext}"
        ret = _parse_pdf_part(
            part_path, upload_name, part_out_dir, logger,
            poll_interval, poll_timeout
        )
        if ret != 1:
            logger.error(
                "Part {idx}/{total} failed for {name}, aborting split parse",
                idx=idx, total=len(part_paths), name=file_data['file_name']
            )
            shutil.rmtree(parts_dir, ignore_errors=True)
            failed = file_data.copy()
            failed["parsing_status"] = ParseStatus.FAILED
            update_document_metadata(username, dataset_name, failed, info=False)
            return -1
        part_out_dirs.append(part_out_dir)

    # ---- merge all parts into the file's parse dir ----
    try:
        merge_parse_outputs(part_out_dirs, dest_dir)
    except Exception:
        logger.exception("Failed to merge parsed parts for {name}", name=file_data['file_name'])
        shutil.rmtree(parts_dir, ignore_errors=True)
        failed = file_data.copy()
        failed["parsing_status"] = ParseStatus.FAILED
        update_document_metadata(username, dataset_name, failed, info=False)
        return -1

    shutil.rmtree(parts_dir, ignore_errors=True)

    done = file_data.copy()
    done["parsing_status"] = ParseStatus.DOWNLOADED
    update_document_metadata(username, dataset_name, done, info=False)
    logger.info(
        "Merged {n} parts into parse result for {name}",
        n=len(part_out_dirs), name=file_data['file_name']
    )
    return 1


def parse_doc(file_data, poll_interval=15, poll_timeout=3600):
    """
    Upload, poll, and download a single PDF from MinerU in one call.

    Polls the MinerU server repeatedly until parsing completes or fails.
    Blocks until done, making it safe to submit to a ThreadPoolExecutor
    for parallel or background execution.

    Args:
        file_data: File metadata dict conforming to FileData schema.
        poll_interval: Seconds between polling attempts (default 30).
        poll_timeout: Max total seconds to keep polling (default 3600 = 1hr).

    Returns:
        int: 1 on success, 0 if already processed, -1 on failure or timeout.
    """
    username, dataset_name = parse_path_info(file_data["file_path"])
    logger = get_user_logger(username, dataset_name)
    if file_data.get("parsing_status") == ParseStatus.DOWNLOADED:
        logger.info(
            "File already parsed and downloaded: {name}",
            name=file_data['file_name']
        )
        return 1

    logger.info("Start parsing: {name}", name=file_data['file_name'])

    # Step 0: Pre-check page count. MinerU rejects PDFs over MAX_PAGES pages,
    # so oversized files are split, parsed part-by-part, and merged instead of
    # wasting an upload + poll cycle that would only fail.
    try:
        page_count = count_pdf_pages(file_data["file_path"])
    except Exception:
        # If page count can't be determined, fall through to the normal flow.
        page_count = None
    if page_count is not None and page_count > MAX_PAGES:
        logger.info(
            "{name} has {pages} pages (> {limit}), using split parsing",
            name=file_data['file_name'], pages=page_count, limit=MAX_PAGES
        )
        return parse_large_doc(file_data, poll_interval=poll_interval, poll_timeout=poll_timeout)

    # Step 1: Upload — mineru_parse handles state check internally
    ret = mineru_parse(file_data)
    if ret == -1:
        return -1

    # Step 2: Multi-round polling
    max_rounds = poll_timeout // poll_interval
    for _round in range(max_rounds):
        time.sleep(poll_interval)

        fresh = load_document_metadata(username, dataset_name)
        current = fresh.get(file_data["file_id"], file_data)

        ret = mineru_state(current)
        if ret == 1:
            return 1
        if ret == -1:
            return -1

    logger.error("Polling timeout for {name}", name=file_data['file_name'])
    return -1
