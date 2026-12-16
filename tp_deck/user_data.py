"""Persistent user data lives outside the install directory.

Older builds kept settings.json, the Sister SKU map, the SKU location cache,
and the Uline draft/cache inside the tp_deck package directory. The in-app
updater has protected those file names since v0.3.0 (pre-copy, robocopy /XF,
and the v0.4.3 snapshot restore), but any update path that replaced or
recreated the install folder - a manual zip extraction over an old install,
an updater older than v0.3.0 - still wiped them.

User data now lives in %LOCALAPPDATA%\TP-DECK (override with the
TPDECK_DATA_DIR environment variable, which tests use for isolation). On
startup migrate_legacy_user_data() copies the legacy in-package files out;
the legacy copies are never deleted or modified, so a rollback to an older
build still finds its data and a failed migration changes nothing.

user_data_path() resolves per name: the new location when it exists, else
the legacy package file when it exists (pre-migration fallback, so the app
keeps working with existing data even if migration fails), else the new
location for a fresh install. The directory is created on first write.
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Optional

logger = logging.getLogger("tpdeck")

DATA_DIR_ENV = "TPDECK_DATA_DIR"
APP_DIR_NAME = "TP-DECK"
HOME_DIR_NAME = ".tp-deck"

# Persistent user data files. The updater keeps protecting these names inside
# the install directory so an install that has not migrated yet still survives
# an update; after migration the live copies sit outside the install folder.
KEEP_FILE_NAMES = (
    "settings.json",
    "sku_overrides.json",
    "sku_location_cache.json",
    "uline_cache.json",
    "uline_draft.json",
)

# Module constant that holds each file's resolved path, so startup can
# re-point the modules after migrating (constants bind at import time, which
# happens before migration runs).
MODULE_PATH_ATTRS = (
    ("tp_deck.settings_manager", "SETTINGS_PATH", "settings.json"),
    ("tp_deck.locators", "SETTINGS_PATH", "settings.json"),
    ("tp_deck.sku_overrides", "OVERRIDES_PATH", "sku_overrides.json"),
    ("tp_deck.sku_cache", "CACHE_PATH", "sku_location_cache.json"),
    ("tp_deck.uline_cache", "CACHE_PATH", "uline_cache.json"),
    ("tp_deck.uline_order", "DRAFT_PATH", "uline_draft.json"),
)


def user_data_dir() -> Path:
    """The directory persistent user data lives in for this install."""
    env = os.environ.get(DATA_DIR_ENV, "").strip()
    if env:
        return Path(env)
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        return Path(local) / APP_DIR_NAME
    return Path.home() / HOME_DIR_NAME


def legacy_path(name: str) -> Path:
    """Where builds before v0.4.4 kept the file: inside the package dir."""
    return Path(__file__).resolve().parent / name


def user_data_path(name: str, data_dir: Optional[Path] = None) -> Path:
    """Resolved path for one persistent file, with a legacy fallback.

    Never creates anything and never raises: an inaccessible or unmigrated
    state resolves to the legacy in-package file so reads and writes keep
    working on existing data instead of silently starting empty.
    """
    target = (data_dir if data_dir is not None else user_data_dir()) / name
    if target.exists():
        return target
    legacy = legacy_path(name)
    if legacy.exists():
        # Migration has not run (or failed): keep using the file in place so
        # no data is orphaned. migrate_legacy_user_data() moves it over.
        return legacy
    return target


def _copy_verified(src: Path, dst: Path) -> bool:
    """Copy src to dst atomically, verifying the byte size survived.

    Writes a .part file first and only renames it into place when complete,
    so an interrupted migration can never leave a half-written cache that
    looks migrated. Returns False (and cleans up) on any failure; src is
    never touched.
    """
    part = dst.with_name(dst.name + ".part")
    try:
        shutil.copy2(src, part)
        if part.stat().st_size != src.stat().st_size:
            logger.error(
                "User-data migration verify failed for %s; keeping the original",
                src.name,
            )
            return False
        os.replace(part, dst)
        return True
    except OSError as exc:
        logger.error("Could not migrate %s into the user data dir: %s", src.name, exc)
        return False
    finally:
        try:
            if part.exists():
                part.unlink()
        except OSError:
            pass


def ensure_user_data_dir(data_dir: Optional[Path] = None) -> bool:
    """Create the user-data directory if needed. Returns True when usable.

    Writers across the app open files without creating parent directories
    (the package dir always existed before v0.4.4), so a fresh install with
    no legacy files to migrate needs the directory created up front or the
    first settings/cache save would fail. Never raises.
    """
    target = data_dir if data_dir is not None else user_data_dir()
    try:
        target.mkdir(parents=True, exist_ok=True)
        return True
    except OSError as exc:
        logger.error("User-data dir %s could not be created: %s", target, exc)
        return False


def migrate_legacy_user_data(
    legacy_root: Optional[Path] = None,
    data_dir: Optional[Path] = None,
) -> dict[str, bool]:
    """Copy legacy in-package files into the user-data dir. Never deletes.

    Returns {file name: True when the file is available at the new location}
    - True covers both "just migrated" and "already there", so an existing
    target is never overwritten. Safe to call on every startup: a fresh
    install reports False for names with no legacy file, and a failure
    leaves the legacy file untouched so user_data_path() keeps resolving to
    it. legacy_root/data_dir exist for tests; production calls with none.
    """
    results: dict[str, bool] = {}
    target_dir = data_dir if data_dir is not None else user_data_dir()
    legacy_base = (
        legacy_root
        if legacy_root is not None
        else legacy_path(KEEP_FILE_NAMES[0]).parent
    )
    for name in KEEP_FILE_NAMES:
        src = legacy_base / name
        dst = target_dir / name
        if dst.exists():
            # Data preservation first: an existing target wins, the legacy
            # copy stays as a backup. Never overwrite what is already there.
            results[name] = True
            continue
        if not src.exists():
            results[name] = False  # fresh install; nothing to migrate
            continue
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.error(
                "User-data dir %s is inaccessible (%s); keeping %s in place",
                target_dir,
                exc,
                name,
            )
            results[name] = False
            continue
        if _copy_verified(src, dst):
            logger.info("Migrated %s into %s", name, target_dir)
            results[name] = True
        else:
            results[name] = False
    return results


def rebind_module_paths(
    results: Optional[dict[str, bool]] = None,
    data_dir: Optional[Path] = None,
) -> dict[str, Path]:
    """Point the module path constants at the user-data dir after migration.

    Constants bind at import time - before startup migration runs - so on
    the first launch of a migrated install they still point at the legacy
    files. Rebinding here keeps this session's writes in the new location
    instead of orphaning them in the package dir. Names whose migration did
    not happen keep their current (legacy fallback) binding.
    """
    import importlib

    rebound: dict[str, Path] = {}
    for mod_name, attr, file_name in MODULE_PATH_ATTRS:
        if results is not None and not results.get(file_name):
            continue
        module = importlib.import_module(mod_name)
        new_path = user_data_path(file_name, data_dir=data_dir)
        setattr(module, attr, new_path)
        rebound[file_name] = new_path
    return rebound
