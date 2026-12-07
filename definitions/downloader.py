"""Coin-agnostic downloading/caching of definition source data (CoinGecko etc.)."""

from __future__ import annotations

import configparser
import json
import logging
import os
import time
from collections import ChainMap
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

HERE = Path(__file__).parent

CACHE_PATH = HERE / "definitions-cache.json"
ENV_PATH = HERE.parent / ".env"

# https://docs.morpho.org/api/vaults-v1/list-v1-vaults
# https://docs.morpho.org/api/vaults-v2/list-v2-vaults
MORPHO_API_URL = "https://api.morpho.org/v0"
MORPHO_PAGE_SIZE = 1000  # the largest `limit` the Morpho API accepts
# Vendor-issued key for Trezor: higher rate limits, and lets Morpho trace our
# traffic. It is a shared secret, so it is read from the environment / `.env`.
MORPHO_API_KEY_VAR = "MORPHO_API_KEY"
# The global `--sleep-duration` is sized for CoinGecko's rate limit. Morpho (with
# our key) tolerates much more, so its requests sleep at most this long.
MORPHO_SLEEP_DURATION = 0.1

# every secret `load_secrets` looks up
SECRET_NAMES = (MORPHO_API_KEY_VAR,)


def _read_dotenv(path: Path) -> dict[str, str]:
    """Minimal `.env` reader: `KEY=VALUE` lines, `#` comments, optional quotes."""
    parser = configparser.ConfigParser(
        delimiters=("=",), interpolation=None, strict=False, allow_no_value=True
    )
    parser.optionxform = str  # keep the keys' case
    # `.env` files have no section header, which configparser requires.
    # TODO: use `allow_unnamed_section=True` once we can require Python 3.13
    # (blocked by erc7730, see `requires-python` in pyproject.toml).
    text = path.read_text() if path.exists() else ""
    parser.read_string("[env]\n" + text)
    return {
        name: value.strip("'\"")
        for name, value in parser.items("env")
        if value is not None
    }


def load_secrets(
    env_path: Path = ENV_PATH, environ: Mapping[str, str] = os.environ
) -> dict[str, str]:
    """The `SECRET_NAMES` that are set: from `environ`, else from the `.env` file.

    Unset and empty secrets are left out.
    """
    # empty environment values do not mask the `.env` file
    environ = {name: value for name, value in environ.items() if value}
    lookup = ChainMap(environ, _read_dotenv(env_path))
    return {name: lookup[name] for name in SECRET_NAMES if lookup.get(name)}


class CacheableError(Exception):
    def __init__(self, error_code: int):
        self.error_code = error_code


class CachedDict(dict[str, Any]):
    """Generic cache object that caches to json."""

    def __init__(self, cache_file: Path) -> None:
        self.cache_file = cache_file
        self.dirty = False
        if not self.cache_file.exists():
            self.cache_file.write_text("{}\n")
        self.load()

    def is_valid(self) -> bool:
        return not self._is_empty() and not self._is_expired()

    def _is_empty(self) -> bool:
        return len(self) == 0

    def _is_expired(self) -> bool:
        mtime = self.cache_file.stat().st_mtime if self.cache_file.exists() else 0
        time_diff = time.time() - mtime
        return time_diff > 3600

    def load(self) -> None:
        self.clear()
        self.update(json.loads(self.cache_file.read_text()))

    def save(self, force: bool = False) -> None:
        if not self.dirty and not force:
            return
        jsontext = json.dumps(self, sort_keys=True, indent=1)
        self.cache_file.write_text(jsontext + "\n")
        self.dirty = False

    def __setitem__(self, key: str, value: Any) -> None:
        super().__setitem__(key, value)
        self.dirty = True


class Downloader:
    """Class that handles all the downloading and caching of definitions data."""

    def __init__(
        self,
        refresh: bool | None = None,
        sleep_duration: float = 0.0,
        *,
        secrets: Mapping[str, str] | None = None,
    ) -> None:
        """
        Args:
            refresh: If True, force refresh of data. If False, use cached data. If None,
            use cached data if available, otherwise force refresh.
            secrets: API keys etc., keyed by `SECRET_NAMES` (see `load_secrets`).
            A missing one means the request goes out without it.
        """
        secrets = secrets or {}
        self.cache = CachedDict(CACHE_PATH)
        self.sleep_duration = sleep_duration
        self._morpho_sleep_duration = min(sleep_duration, MORPHO_SLEEP_DURATION)
        self.refresh = refresh
        if refresh is None and not self.cache.is_valid():
            self.refresh = True
        morpho_api_key = secrets.get(MORPHO_API_KEY_VAR)
        self.morpho_headers = {"x-api-key": morpho_api_key} if morpho_api_key else None
        self._init_requests_session()

    def save_cache(self):
        self.cache.save()

    def _download_json(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        sleep_duration: float | None = None,
        **url_params: str,
    ) -> Any:
        """`sleep_duration` overrides the pause after a fresh download"""
        encoded_params = None
        # headers (e.g. API keys) never go into the cache key: they don't change
        # the response, and the cache file must not leak them
        key = url

        # Param values are sent exactly as given, so callers must stringify them:
        # some are case-sensitive (e.g. cursors), and for CoinGecko API
        # "True" != "true", so booleans have to be passed as "true"/"false".
        if url_params:
            encoded_params = urlencode(sorted(url_params.items()))
            key += "?" + encoded_params

        if self.refresh is False and key not in self.cache:
            # refresh was explicitly disabled and key not found in cache
            raise ValueError(f"Key {key} not found in cache")

        if self.refresh is not True:
            # refresh was not explicitly enabled, so use cached data if available
            cached_result = self.cache.get(key)
            if cached_result is not None:
                if isinstance(cached_result, dict) and "error" in cached_result:
                    raise CacheableError(cached_result["error"])
                return cached_result

        logging.info(f"Fetching data from {url}")

        r = self.session.get(url, params=encoded_params, headers=headers, timeout=60)
        if r.status_code == requests.codes.forbidden:
            self.cache[key] = {"error": r.status_code}
            raise CacheableError(r.status_code)
        r.raise_for_status()
        data = r.json()
        self.cache[key] = data
        pause = self.sleep_duration if sleep_duration is None else sleep_duration
        if pause:
            time.sleep(pause)
        return data

    def _init_requests_session(self) -> None:
        self.session = requests.Session()
        # As CoinGecko API will block us after ~30 requests for the whole minute,
        # we need a way to retry the request multiple times.
        retries = Retry(total=5, status_forcelist=[502, 503, 504])
        self.session.mount("https://", HTTPAdapter(max_retries=retries))

    def get_coingecko_asset_platforms(self) -> Any:
        url = "https://api.coingecko.com/api/v3/asset_platforms"
        return self._download_json(url)

    def get_defillama_chains(self) -> Any:
        url = "https://api.llama.fi/chains"
        return self._download_json(url)

    def get_coingecko_tokens_for_network(self, coingecko_network_id: str) -> list[Any]:
        url = f"https://tokens.coingecko.com/{coingecko_network_id}/all.json"
        try:
            data = self._download_json(url)
            return data.get("tokens", [])
        except CacheableError:
            # "Forbidden" is raised by Coingecko if no tokens are available under specified id
            pass
        except requests.exceptions.HTTPError as err:
            raise err

        return []

    def get_coingecko_coins_list(self) -> Any:
        url = "https://api.coingecko.com/api/v3/coins/list"
        return self._download_json(url, include_platform="true")

    def get_coingecko_top100(self) -> Any:
        url = "https://api.coingecko.com/api/v3/coins/markets"
        return self._download_json(
            url,
            vs_currency="usd",
            order="market_cap_desc",
            per_page="100",
            page="1",
            sparkline="false",
        )

    def _get_morpho_vaults_from(self, endpoint: str) -> list[dict[str, Any]]:
        vaults: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params = {"limit": str(MORPHO_PAGE_SIZE)}
            if cursor is not None:
                params["cursor"] = cursor
            page = self._download_json(
                f"{MORPHO_API_URL}/{endpoint}",
                headers=self.morpho_headers,
                sleep_duration=self._morpho_sleep_duration,
                **params,
            )
            vaults.extend(page["data"])
            cursor = page.get("cursor")
            if not cursor or not page["data"]:
                return vaults

    def get_morpho_vaults(self) -> list[dict[str, Any]]:
        """All Morpho vaults (v1 and v2), across every chain the API covers."""
        return [
            *self._get_morpho_vaults_from("vaults-v1"),
            *self._get_morpho_vaults_from("vaults-v2"),
        ]

    def get_morpho_token(self, chain_id: int, address: str) -> dict[str, Any]:
        """Token metadata (name, symbol, decimals, ...) known to the Morpho API."""
        response = self._download_json(
            f"{MORPHO_API_URL}/tokens/{chain_id}:{address}",
            headers=self.morpho_headers,
            sleep_duration=self._morpho_sleep_duration,
        )
        return response["data"]
