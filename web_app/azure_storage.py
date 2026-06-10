"""
web_app/azure_storage.py — Optional Azure File Share upload helper.

Setup:
  1. pip install azure-storage-file-share
  2. Set env vars (or put them in .env):
       AZURE_STORAGE_ACCOUNT  = satradingbot2026
       AZURE_STORAGE_KEY      = <your-storage-account-key>   # from Azure Portal
       AZURE_SHARE_NAME       = cloudtradingbotv2
       AZURE_RESULTS_DIR      = BotResults

Usage:
  from web_app.azure_storage import upload_result
  upload_result("/tmp/live_trade_result/backtest_20260529.csv")

The function is a no-op (returns False) when Azure credentials are not set,
so local testing works unchanged.
"""

import os

AZURE_ACCOUNT   = os.environ.get("AZURE_STORAGE_ACCOUNT", "")
AZURE_KEY       = os.environ.get("AZURE_STORAGE_KEY", "")
AZURE_SHARE     = os.environ.get("AZURE_SHARE_NAME", "cloudtradingbotv2")
AZURE_DIR       = os.environ.get("AZURE_RESULTS_DIR", "BotResults")

_sdk_available = False
try:
    from azure.storage.fileshare import ShareServiceClient   # type: ignore
    _sdk_available = True
except ImportError:
    pass


def is_configured() -> bool:
    return _sdk_available and bool(AZURE_ACCOUNT) and bool(AZURE_KEY)


def upload_result(local_path: str, remote_name: str | None = None) -> bool:
    """
    Upload *local_path* to the Azure File Share under AZURE_DIR/.
    Returns True on success, False if not configured or on error.
    """
    if not is_configured():
        return False
    if not os.path.isfile(local_path):
        print(f"[Azure] File not found: {local_path}")
        return False

    dest = remote_name or os.path.basename(local_path)
    conn_str = (
        f"DefaultEndpointsProtocol=https;"
        f"AccountName={AZURE_ACCOUNT};"
        f"AccountKey={AZURE_KEY};"
        f"EndpointSuffix=core.windows.net"
    )
    try:
        svc = ShareServiceClient.from_connection_string(conn_str)
        share = svc.get_share_client(AZURE_SHARE)
        dir_client = share.get_directory_client(AZURE_DIR)
        # Create directory tree if needed (no-op when already exists)
        try:
            dir_client.create_directory()
        except Exception:
            pass
        file_client = dir_client.get_file_client(dest)
        with open(local_path, "rb") as fh:
            file_client.upload_file(fh)
        print(f"[Azure] Uploaded → {AZURE_SHARE}/{AZURE_DIR}/{dest}")
        return True
    except Exception as exc:
        print(f"[Azure] Upload failed: {exc}")
        return False


def upload_folder(local_folder: str) -> list[str]:
    """
    Upload every file directly inside *local_folder* (non-recursive).
    Returns list of successfully uploaded filenames.
    """
    if not is_configured():
        return []
    ok = []
    try:
        for fname in os.listdir(local_folder):
            fpath = os.path.join(local_folder, fname)
            if os.path.isfile(fpath):
                if upload_result(fpath):
                    ok.append(fname)
    except Exception as exc:
        print(f"[Azure] Folder upload error: {exc}")
    return ok
