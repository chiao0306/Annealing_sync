"""Firebase / Firestore initialization supporting Cloud Run and local development."""

import json
import os
from functools import lru_cache
from typing import Optional

import firebase_admin
from firebase_admin import credentials, firestore


def _load_credentials() -> Optional[credentials.Base]:
    """Resolve Firebase credentials from environment variables or fall back to ADC.

    Priority:
      1. FIREBASE_SERVICE_ACCOUNT_JSON or GCP_SERVICE_ACCOUNT_JSON (JSON string, ideal for Cloud Run Secret Manager)
      2. FIREBASE_SERVICE_ACCOUNT_PATH or GOOGLE_APPLICATION_CREDENTIALS (path to service account key file)
      3. None -> Firebase Admin uses Application Default Credentials (Cloud Run Service Account IAM)
    """
    raw_json = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON") or os.getenv("GCP_SERVICE_ACCOUNT_JSON")
    if raw_json:
        creds_dict = json.loads(raw_json)
        return credentials.Certificate(creds_dict)

    key_path = os.getenv("FIREBASE_SERVICE_ACCOUNT_PATH") or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    if key_path and os.path.isfile(key_path):
        return credentials.Certificate(key_path)

    return None


@lru_cache(maxsize=1)
def get_db() -> firestore.Client:
    """Return a cached Firestore client instance."""
    if not firebase_admin._apps:
        cred = _load_credentials()
        if cred is not None:
            firebase_admin.initialize_app(cred)
        else:
            firebase_admin.initialize_app()
    return firestore.client()
