"""Build the local review page for addresses in ton-studio/ton-labels."""

import json
import logging
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from to_review.models import AssetData
from to_review.readers import (
    get_blacklist_addresses,
    get_known_assets_addresses,
    get_skip_addresses,
)
from to_review.presenter import add_blacklist, generate_to_review_html
from utlis import normalize_address

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

ROOT_DIR = Path(__file__).resolve().parent
TO_REVIEW_DIR = ROOT_DIR / "to_review"
TON_LABELS_REPO = "https://github.com/ton-studio/ton-labels.git"
TON_VIEWER_URL = "https://tonviewer.com/"
TON_API_ACCOUNT_URL = "https://tonapi.io/v2/accounts/"
BLACKLIST_NFT_TYPES = {"nft_collection", "nft_item", "nft_item_simple"}
BLACKLIST_JETTONS_TYPES = {"jetton_master", "jetton_wallet", "jetton_wallet_governed"}
CLONE_TIMEOUT = 120  # ثوانٍ — يمنع تعليق السحب إلى الأبد


def _build_http_session():
    """Create a bounded-retry session so a tonapi outage cannot hang the job."""
    retry_strategy = Retry(
        total=3,
        connect=3,
        read=3,
        status=3,
        backoff_factor=0.5,
        status_forcelist=(429, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session = requests.Session()
    session.mount("https://", adapter)
    return session


def clone_ton_labels_repo(destination: Path):
    """Clone ton-labels into a temporary directory and fail clearly on errors."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        # إعادة التشغيل على مجلد موجود: نظّفه أولاً حتى لا يفشل git clone.
        logging.warning("%s موجود مسبقاً — إزالته قبل السحب", destination)
        shutil.rmtree(destination)
    try:
        subprocess.run(
            ["git", "clone", "--depth", "1", TON_LABELS_REPO, str(destination)],
            check=True,
            cwd=str(destination.parent),
            timeout=CLONE_TIMEOUT,
            capture_output=True,
            text=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"git clone of {TON_LABELS_REPO} timed out after {CLONE_TIMEOUT}s"
        ) from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip().splitlines()
        tail = detail[-1] if detail else "unknown error"
        raise RuntimeError(f"git clone of {TON_LABELS_REPO} failed: {tail}") from exc


def get_types_from_tonapi(address: str, session=None) -> list[str]:
    """Return TonAPI interfaces for an address, or an empty list on API errors."""
    owns_session = session is None
    session = session or _build_http_session()
    try:
        response = session.get(
            TON_API_ACCOUNT_URL + address,
            timeout=(5, 20),
        )
        if response.status_code != 200:
            logging.warning("TonAPI returned HTTP %s for %s", response.status_code, address)
            return []
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        logging.warning("TonAPI request failed for %s: %s", address, exc)
        return []
    finally:
        if owns_session:
            session.close()

    if not isinstance(data, dict):
        return []
    interfaces = data.get("interfaces")
    if not isinstance(interfaces, list):
        return []
    return [item for item in interfaces if isinstance(item, str)]


def is_asset_to_blacklist(types: list[str]) -> bool:
    """Return whether the TonAPI interfaces identify an NFT or jetton."""
    if not isinstance(types, (list, tuple, set)):
        return False
    interfaces = [item for item in types if isinstance(item, str)]
    if len(interfaces) == 1 and interfaces[0] in BLACKLIST_JETTONS_TYPES:
        return True
    return any(curr_type in BLACKLIST_NFT_TYPES for curr_type in interfaces)


def _text(value) -> str:
    """Make optional metadata safe for the typed review model."""
    return value if isinstance(value, str) else "" if value is None else str(value)


def get_asset_from_json_file(
    file: Path,
    skip_addr_set: set[str],
    session=None,
    type_cache: Optional[dict[str, list[str]]] = None,
    stats: Optional[dict[str, int]] = None,
) -> dict[str, list[AssetData]]:
    """Read and classify all addresses in one ton-labels JSON file."""
    file = Path(file)
    try:
        with file.open("r", encoding="utf-8") as source:
            data = json.load(source)
    except (OSError, ValueError) as exc:
        # ملف واحد تالف في المستودع المسحوب لا يجب أن يُسقط السحب كله.
        logging.warning("%s: تخطّي ملف غير مقروء — %s", file, exc)
        return {"blacklist": [], "whitelist": []}

    if not isinstance(data, dict):
        logging.warning("%s: تخطّي — القيمة العليا ليست كائناً", file)
        return {"blacklist": [], "whitelist": []}
    metadata = data.get("metadata")
    addresses = data.get("addresses")
    if not isinstance(metadata, dict) or not isinstance(addresses, list):
        logging.warning("%s: تخطّي — metadata/addresses بصيغة غير متوقعة", file)
        return {"blacklist": [], "whitelist": []}

    label = _text(metadata.get("label"))
    category = _text(metadata.get("category"))
    website = _text(metadata.get("website"))
    description = _text(metadata.get("description"))
    assets = {"blacklist": [], "whitelist": []}

    for index, item in enumerate(addresses):
        if not isinstance(item, dict) or not item.get("address"):
            logging.warning("%s: skipping address entry %d without an address", file, index)
            continue
        try:
            address = normalize_address(item["address"], to_raw=False)
        except (TypeError, ValueError) as exc:
            logging.warning("%s: skipping invalid address at entry %d: %s", file, index, exc)
            continue
        if address in skip_addr_set:
            continue

        if type_cache is not None and address in type_cache:
            types = type_cache[address]
        else:
            types = get_types_from_tonapi(address, session=session)
            if type_cache is not None:
                type_cache[address] = types
        if not types and stats is not None:
            # غير قابل للتمييز: حساب بلا واجهات أو فشل TonAPI — يُصنَّف whitelist وقد يحتاج مراجعة يدوية.
            stats["unclassified"] = stats.get("unclassified", 0) + 1

        asset = AssetData(
            address,
            TON_VIEWER_URL + address,
            label,
            category,
            website,
            description,
        )
        bucket = "blacklist" if is_asset_to_blacklist(types) else "whitelist"
        assets[bucket].append(asset)

    return assets


def get_assets_from_dir(
    curr_dir: Path,
    skip_addr_set: set[str],
    session=None,
    type_cache: Optional[dict[str, list[str]]] = None,
    stats: Optional[dict[str, int]] = None,
) -> dict[str, list[AssetData]]:
    """Collect assets from the JSON files directly inside a label category."""
    curr_dir = Path(curr_dir)
    assets = {"blacklist": [], "whitelist": []}
    if not curr_dir.is_dir():
        logging.warning("%s: ليس مجلداً — تخطّيه", curr_dir)
        return assets
    try:
        entries = sorted(curr_dir.iterdir(), key=lambda item: item.name.lower())
    except OSError as exc:
        logging.warning("%s: تعذّرت قراءته — %s", curr_dir, exc)
        return assets
    for file in entries:
        if not file.is_file() or file.suffix.lower() != ".json":
            continue
        file_assets = get_asset_from_json_file(
            file,
            skip_addr_set,
            session=session,
            type_cache=type_cache,
            stats=stats,
        )
        assets["blacklist"].extend(file_assets["blacklist"])
        assets["whitelist"].extend(file_assets["whitelist"])
    return assets


def get_assets_from_dirs(
    assets_dir: Path,
    skip_addr_set: set[str],
    session=None,
) -> dict[str, list[AssetData]]:
    """Collect category files deterministically and avoid duplicate rows."""
    assets_dir = Path(assets_dir)
    all_assets = {"blacklist": [], "whitelist": []}
    stats: dict[str, int] = {}
    if not assets_dir.is_dir():
        logging.error("%s: مجلد assets غير موجود في المستودع المسحوب — لا شيء للمراجعة", assets_dir)
        return all_assets
    type_cache: dict[str, list[str]] = {}
    try:
        entries = sorted(assets_dir.iterdir(), key=lambda item: item.name.lower())
    except OSError as exc:
        logging.error("%s: تعذّرت قراءته — %s", assets_dir, exc)
        return all_assets
    # ملفات مباشرة في assets/ (لو غيّر المستودع هيكله) — لا تتجاهلها بصمت.
    if any(entry.is_file() and entry.suffix.lower() == ".json" for entry in entries):
        direct_assets = get_assets_from_dir(
            assets_dir,
            skip_addr_set,
            session=session,
            type_cache=type_cache,
            stats=stats,
        )
        all_assets["blacklist"].extend(direct_assets["blacklist"])
        all_assets["whitelist"].extend(direct_assets["whitelist"])
    for curr_dir in entries:
        if not curr_dir.is_dir():
            continue
        assets_from_dir = get_assets_from_dir(
            curr_dir,
            skip_addr_set,
            session=session,
            type_cache=type_cache,
            stats=stats,
        )
        all_assets["blacklist"].extend(assets_from_dir["blacklist"])
        all_assets["whitelist"].extend(assets_from_dir["whitelist"])

    # Metadata can repeat the same address in several label categories. Keep the
    # first stable entry, but let a blacklist classification take precedence.
    whitelist_by_address = {}
    for asset in all_assets["whitelist"]:
        whitelist_by_address.setdefault(asset.address, asset)
    blacklist_by_address = {}
    for asset in all_assets["blacklist"]:
        blacklist_by_address.setdefault(asset.address, asset)
    for address in blacklist_by_address:
        whitelist_by_address.pop(address, None)
    unclassified = stats.get("unclassified", 0)
    if unclassified:
        logging.warning(
            "%d عنواناً لم تُرجع TonAPI واجهات لها — صُنفت whitelist وقد تحتاج مراجعة يدوية (فشل API أو حساب بلا واجهات)",
            unclassified,
        )
    return {
        "blacklist": list(blacklist_by_address.values()),
        "whitelist": list(whitelist_by_address.values()),
    }


def main():
    known_addresses = get_known_assets_addresses(ROOT_DIR)
    blacklist_addresses = get_blacklist_addresses(TO_REVIEW_DIR / "blacklist.csv")
    skip_addresses = get_skip_addresses(TO_REVIEW_DIR / "skip_list.csv")
    skip_addresses.update(known_addresses)
    skip_addresses.update(blacklist_addresses)

    with tempfile.TemporaryDirectory(prefix="ton-labels-") as temporary_dir:
        repository = Path(temporary_dir) / "ton-labels"
        try:
            clone_ton_labels_repo(repository)
        except RuntimeError as exc:
            logging.error("فشل سحب ton-labels: %s", exc)
            sys.exit(1)

        assets_dir = repository / "assets"
        if not assets_dir.is_dir():
            logging.error("%s: لا يحوي مجلد assets — توقّف", repository)
            sys.exit(1)

        with _build_http_session() as session:
            assets = get_assets_from_dirs(
                assets_dir,
                skip_addresses,
                session=session,
            )

        generate_to_review_html(
            assets["whitelist"],
            output_path=TO_REVIEW_DIR / "to_review.html",
        )
        add_blacklist(
            assets["blacklist"],
            blacklist_path=TO_REVIEW_DIR / "blacklist.csv",
        )


if __name__ == "__main__":
    main()
