"""Credential inventory for the optional listing status exporter."""

from ..plugins import register_credential_provider


class StatusCredentialProvider:
    def credentials(self, config: dict):
        url = str(config.get("status_page_url") or "").strip()
        if not url:
            return []
        from ..keys.verify import verify_format_only
        from .status_export import DEFAULT_TOKEN_ENV

        name = str(config.get("status_page_token_env") or DEFAULT_TOKEN_ENV).strip()
        return [{
            "name": name, "env_name": name, "service": "status", "required": True,
            "consumers": [f"status page {url} (write token)"],
            "verify_value": lambda value, timeout: verify_format_only(
                value, name, "status page ingest is write-only (no read probe)"
            ),
        }]


register_credential_provider(StatusCredentialProvider())
