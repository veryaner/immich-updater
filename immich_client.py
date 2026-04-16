import requests
from typing import Any, Dict, List, Optional, Tuple

class ImmichClient:
    def __init__(self, base_url: str, api_key: str, verify_ssl: bool = True) -> None:
        self.base_url = base_url.rstrip("/")
        self.verify_ssl = verify_ssl
        self.session = requests.Session()
        self.session.headers.update({"x-api-key": api_key, "Content-Type": "application/json"})

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    # --- simple helper to verify connection ---
    def whoami(self) -> Dict[str, Any]:
        try:
            r = self.session.get(self._url("/api/tags"), verify=self.verify_ssl, timeout=15)
            r.raise_for_status()
            return {"ok": True, "tags_count": len(r.json() or [])}
        except Exception as ex:
            return {"ok": False, "error": str(ex)}

    def get_tag_id_by_name(self, tag_name: str) -> Optional[str]:
        r = self.session.get(self._url("/api/tags"), verify=self.verify_ssl, timeout=30)
        r.raise_for_status()
        for t in r.json() or []:
            if isinstance(t, dict) and (t.get("name") or "").lower() == tag_name.lower():
                return t.get("id")
        return None

    def get_or_create_tag_id(self, tag_name: str) -> str:
        existing = self.get_tag_id_by_name(tag_name)
        if existing:
            return existing
        payload = {"name": tag_name}
        r = self.session.post(self._url("/api/tags"), json=payload, verify=self.verify_ssl, timeout=30)
        r.raise_for_status()
        data = r.json() or {}
        tag_id = data.get("id")
        if not tag_id:
            raise ValueError(f"Tag creation succeeded but no id returned for tag '{tag_name}'")
        return tag_id

    def add_tag_to_assets(self, tag_id: str, asset_ids: List[str]) -> bool:
        payload = {"ids": asset_ids}
        # API variants across versions may accept PUT or POST
        for method in ("put", "post"):
            try:
                req = getattr(self.session, method)
                r = req(
                    self._url(f"/api/tags/{tag_id}/assets"),
                    json=payload,
                    verify=self.verify_ssl,
                    timeout=30,
                )
                r.raise_for_status()
                return True
            except Exception:
                continue
        return False

    def search_assets_by_tag(
        self,
        tag_id: str,
        page: int = 1,
        size: int = 200,
        filename_contains: Optional[str] = None,  # not sent to API; kept local in app.py
        taken_after: Optional[str] = None,
        taken_before: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        payload: Dict[str, Any] = {
            "page": page,
            "size": min(size, 1000),
            "tags": [tag_id],
            "tagIds": [tag_id],
            "withTagIds": [tag_id],
            "isTrashed": False,
        }
        if taken_after:
            payload["takenAfter"] = taken_after
        if taken_before:
            payload["takenBefore"] = taken_before
        r = self.session.post(self._url("/api/search/metadata"), json=payload, verify=self.verify_ssl, timeout=60)
        r.raise_for_status()
        data = r.json() or {}
        assets = (data.get("assets") or {}).get("items") or []
        debug = {
            "request": payload,
            "endpoint": "/api/search/metadata",
            "status": r.status_code,
            "assets_count": len(assets),
        }
        return assets, debug

    def search_assets(
        self,
        page: int = 1,
        size: int = 200,
        taken_after: Optional[str] = None,
        taken_before: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        payload: Dict[str, Any] = {
            "page": page,
            "size": min(size, 1000),
            "isTrashed": False,
        }
        if taken_after:
            payload["takenAfter"] = taken_after
        if taken_before:
            payload["takenBefore"] = taken_before

        r = self.session.post(self._url("/api/search/metadata"), json=payload, verify=self.verify_ssl, timeout=60)
        r.raise_for_status()
        data = r.json() or {}
        assets = (data.get("assets") or {}).get("items") or []
        debug = {
            "request": payload,
            "endpoint": "/api/search/metadata",
            "status": r.status_code,
            "assets_count": len(assets),
        }
        return assets, debug

    def update_asset_datetime(
        self,
        asset_id: str,
        date_time_original_iso: Optional[str] = None,
        file_created_at_iso: Optional[str] = None,
        file_modified_at_iso: Optional[str] = None,
    ) -> bool:
        """
        Update asset datetime using PUT /assets/{id} endpoint.
        According to official API: https://api.immich.app/endpoints/assets/updateAsset
        Only dateTimeOriginal is officially supported, but we keep fileCreatedAt/fileModifiedAt
        as optional parameters in case they're accepted by the server.
        """
        payload: Dict[str, Any] = {}
        if date_time_original_iso:
            payload["dateTimeOriginal"] = date_time_original_iso
        # Note: fileCreatedAt and fileModifiedAt are not in official API spec,
        # but may be accepted by some Immich versions
        if file_created_at_iso:
            payload["fileCreatedAt"] = file_created_at_iso
        if file_modified_at_iso:
            payload["fileModifiedAt"] = file_modified_at_iso

        # Use PUT method as per official API specification
        r = self.session.put(self._url(f"/api/assets/{asset_id}"), json=payload, verify=self.verify_ssl, timeout=30)
        r.raise_for_status()
        return True

    def remove_tag_from_asset(self, asset_id: str, tag_id: str) -> bool:
        """
        Remove a tag from an asset.
        Immich API endpoint: DELETE /api/tags/{tagId}/assets
        Payload: {"ids": ["assetId"]}
        """
        payload = {"ids": [asset_id]}
        r = self.session.delete(
            self._url(f"/api/tags/{tag_id}/assets"),
            json=payload,
            verify=self.verify_ssl,
            timeout=30
        )
        r.raise_for_status()
        return True

    def check_asset_exists(self, filename: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """
        Check if an asset with the given filename already exists.
        Uses search API as fallback (bulk-upload-check requires checksum).
        Returns (asset dict if found, None otherwise, error message if any).
        """
        try:
            # Search by exact filename
            payload = {
                "page": 1,
                "size": 1,
                "originalFileName": filename,
            }
            r = self.session.post(
                self._url("/api/search/metadata"),
                json=payload,
                verify=self.verify_ssl,
                timeout=30
            )
            r.raise_for_status()
            data = r.json() or {}
            assets = (data.get("assets") or {}).get("items") or []
            
            # Check for exact filename match
            for asset in assets:
                if asset.get("originalFileName") == filename:
                    return asset, None
            return None, None
        except Exception as ex:
            error_msg = f"Check failed: {type(ex).__name__}: {str(ex)}"
            if hasattr(ex, 'response') and ex.response is not None:
                try:
                    error_detail = ex.response.text
                    if error_detail:
                        error_msg += f" - Response: {error_detail[:200]}"
                except:
                    pass
            return None, error_msg

    def check_bulk_upload(self, file_path: str) -> Tuple[bool, Optional[str], Optional[str]]:
        """
        Check if an asset already exists using the bulk upload check endpoint.
        This is more efficient and accurate than searching by filename.
        
        Args:
            file_path: Path to the file to check
        
        Returns:
            Tuple of (exists: bool, asset_id: str | None, error_message: str | None)
            - exists: True if asset already exists (duplicate)
            - asset_id: ID of existing asset if found, None otherwise
            - error_message: Error message if check failed, None otherwise
        """
        try:
            import hashlib
            from pathlib import Path
            
            file_path_obj = Path(file_path)
            if not file_path_obj.exists():
                return False, None, f"File not found: {file_path}"
            
            # Calculate SHA1 checksum
            sha1 = hashlib.sha1()
            with open(file_path, 'rb') as f:
                # Read in chunks to handle large files
                while chunk := f.read(8192):
                    sha1.update(chunk)
            checksum = sha1.hexdigest()
            
            # Use bulk upload check endpoint
            payload = [{
                "id": file_path_obj.name,  # Use filename as ID
                "checksum": checksum
            }]
            
            r = self.session.post(
                self._url("/api/asset/bulk-upload-check"),
                json=payload,
                verify=self.verify_ssl,
                timeout=60
            )
            r.raise_for_status()
            results = r.json() or []
            
            if results and len(results) > 0:
                result = results[0]
                action = result.get("action", "")
                if action == "reject":
                    reason = result.get("reason", "")
                    if reason == "duplicate":
                        # Asset exists - try to get the asset ID if provided
                        asset_id = result.get("assetId") or result.get("id")
                        return True, asset_id, None
                    else:
                        return False, None, f"Asset rejected: {reason}"
                elif action == "accept":
                    return False, None, None  # Asset doesn't exist, can upload
                else:
                    return False, None, f"Unknown action: {action}"
            else:
                return False, None, "No result from bulk upload check"
                
        except Exception as ex:
            error_msg = f"Bulk check failed: {type(ex).__name__}: {str(ex)}"
            if hasattr(ex, 'response') and ex.response is not None:
                try:
                    status_code = ex.response.status_code
                    error_msg += f" (HTTP {status_code})"
                    error_detail = ex.response.text
                    if error_detail:
                        error_msg += f" - Response: {error_detail[:300]}"
                except:
                    pass
            return False, None, error_msg

    def check_bulk_upload_multiple(
        self, file_paths: List[str]
    ) -> Tuple[Dict[str, Tuple[bool, Optional[str], Optional[str]]], Dict[str, Optional[str]]]:
        """
        Check multiple assets at once using Immich's bulk-upload-check endpoint.

        Returns:
            (
                { file_path: (exists: bool, asset_id_or_none, error_or_none) },
                { file_path: checksum_hex_or_none }
            )
        """
        import hashlib
        from pathlib import Path

        result_map: Dict[str, Tuple[bool, Optional[str], Optional[str]]] = {}
        checksum_map: Dict[str, Optional[str]] = {}

        # Build payload
        items = []
        id_to_path: Dict[str, str] = {}

        for fp in file_paths:
            p = Path(fp)
            if not p.exists():
                result_map[fp] = (False, None, f"File not found: {fp}")
                checksum_map[fp] = None
                continue

            try:
                h = hashlib.sha1()
                with open(fp, "rb") as f:
                    for chunk in iter(lambda: f.read(8192), b""):
                        h.update(chunk)
                # Either encoding is accepted by Immich; hex is simple and works well:
                checksum_hex = h.hexdigest()
                checksum_map[fp] = checksum_hex
                # If you ever prefer base64, uncomment the next line and use that instead:
                # checksum_b64 = base64.b64encode(h.digest()).decode("ascii")

                asset_id = p.name  # you can choose something else, but must match in response
                items.append({"id": asset_id, "checksum": checksum_hex})
                id_to_path[asset_id] = fp
            except Exception as ex:
                result_map[fp] = (False, None, f"Checksum calculation failed: {ex}")
                checksum_map[fp] = None

        if not items:
            return result_map, checksum_map

        # Call Immich
        try:
            r = self.session.post(
                self._url("/api/assets/bulk-upload-check"),  # <-- plural + correct path
                json={"assets": items},                      # <-- wrapped payload
                verify=self.verify_ssl,
                timeout=120,
            )
            r.raise_for_status()
            resp = r.json() or {}

            # Robust parsing: prefer mapping by id
            results = resp.get("results") if isinstance(resp, dict) else resp
            if not isinstance(results, list):
                # Some versions just return a list
                results = resp if isinstance(resp, list) else []

            for entry in results:
                entry_id = entry.get("id") or entry.get("filename")  # some versions use "id"
                if not entry_id:
                    continue
                fp = id_to_path.get(entry_id)
                if not fp:
                    continue

                action = entry.get("action")
                if action == "reject":
                    if (entry.get("reason") or "").lower() == "duplicate":
                        # If duplicate, Immich usually includes the existing asset id
                        asset_id = entry.get("assetId") or entry.get("duplicateId") or entry.get("id")
                        result_map[fp] = (True, asset_id, None)
                    else:
                        result_map[fp] = (False, None, f"Asset rejected: {entry.get('reason')}")
                elif action == "accept":
                    # Not present on the server; you can upload it
                    result_map[fp] = (False, None, None)
                else:
                    result_map[fp] = (False, None, f"Unknown action: {action}")

            # Anything not mentioned in response
            for fp in file_paths:
                if fp not in result_map:
                    result_map[fp] = (False, None, "No result from bulk upload check")
                    checksum_map.setdefault(fp, None)

        except Exception as ex:
            msg = f"Bulk check failed: {type(ex).__name__}: {ex}"
            # Mark all unchecked files with the same error
            for fp in file_paths:
                if fp not in result_map:
                    result_map[fp] = (False, None, msg)
                    checksum_map.setdefault(fp, None)

        return result_map, checksum_map


    def upload_asset(self, file_path: str, device_id: Optional[str] = None, file_created_at: Optional[str] = None, file_modified_at: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """
        Upload an asset to Immich using the correct API format.
        Returns (created asset dict if successful, None otherwise, error message if any).
        
        Args:
            file_path: Path to the file to upload
            device_id: Device ID (default: uses computer hostname)
            file_created_at: ISO datetime string for file creation (optional, will use file mtime if not provided)
            file_modified_at: ISO datetime string for file modification (optional, will use file mtime if not provided)
        """
        try:
            import os
            import time
            import socket
            from pathlib import Path
            from datetime import datetime, timezone
            
            file_path_obj = Path(file_path)
            if not file_path_obj.exists():
                return None, f"File not found: {file_path}"
            
            if not file_path_obj.is_file():
                return None, f"Path is not a file: {file_path}"
            
            filename = file_path_obj.name
            
            # Get computer hostname as device_id if not provided
            if device_id is None:
                try:
                    device_id = socket.gethostname()
                except Exception:
                    device_id = "UPD"  # Fallback if hostname can't be retrieved
            
            # Get file modification time
            file_stat = file_path_obj.stat()
            file_mtime = file_stat.st_mtime
            
            # Generate deviceAssetId: {device_id}-{filename}-{timestamp}
            timestamp_ms = int(time.time() * 1000)
            device_asset_id = f"{device_id.lower()}-{filename}-{timestamp_ms}"
            
            # Format datetime strings (ISO 8601 with Z)
            if file_modified_at:
                file_modified_iso = file_modified_at
            else:
                file_modified_dt = datetime.fromtimestamp(file_mtime, tz=timezone.utc)
                file_modified_iso = file_modified_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
            
            if file_created_at:
                file_created_iso = file_created_at
            else:
                # Use modification time as creation time if not provided
                file_created_iso = file_modified_iso
            
            # Determine duration (0:00:00.000000 for images, actual duration for videos)
            duration = "0:00:00.000000"
            if file_path_obj.suffix.lower() in ['.mp4', '.mov', '.avi', '.mkv', '.webm', '.m4v', '.3gp', '.flv']:
                # For videos, duration would need to be extracted from metadata
                # For now, use default
                duration = "0:00:00.000000"
            
            # Prepare multipart form data
            data = {
                'deviceAssetId': device_asset_id,
                'deviceId': device_id,
                'fileCreatedAt': file_created_iso,
                'fileModifiedAt': file_modified_iso,
                'isFavorite': 'false',
                'duration': duration,
            }
            
            # Use file path directly - requests will handle it properly
            with open(file_path, 'rb') as f:
                files = {
                    'assetData': (filename, f, 'application/octet-stream')
                }
                
                # Only pass API key header, let requests set Content-Type for multipart/form-data
                headers = {
                    'x-api-key': self.session.headers.get('x-api-key', '')
                }
                
                # Use requests directly instead of session to avoid Content-Type conflict
                r = requests.post(
                    self._url("/api/assets"),
                    files=files,
                    data=data,
                    headers=headers,
                    verify=self.verify_ssl,
                    timeout=300  # Longer timeout for large files
                )
                r.raise_for_status()
                return r.json(), None
        except Exception as ex:
            error_msg = f"Upload failed: {type(ex).__name__}: {str(ex)}"
            if hasattr(ex, 'response') and ex.response is not None:
                try:
                    status_code = ex.response.status_code
                    error_msg += f" (HTTP {status_code})"
                    error_detail = ex.response.text
                    if error_detail:
                        error_msg += f" - Response: {error_detail[:300]}"
                except:
                    pass
            return None, error_msg
