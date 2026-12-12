"""Auto-detect local mains frequency, with an explicit env override."""

import locale
import logging
import os
import re
import time
from typing import Optional

logger = logging.getLogger("eeg-vr-emi.mains_detect")

# Comprehensive list of 60Hz countries (ISO 3166-1 alpha-2)
# US, Canada, Mexico, Brazil, parts of Japan, Korea, Taiwan, Philippines, Colombia, Venezuela, etc.
COUNTRIES_60HZ = {
    "US", "CA", "MX", "BR", "JP", "KR", "TW", "PH", "CO", "VE",
    "BS", "BZ", "BM", "CR", "CU", "DO", "SV", "GT", "GY", "HT",
    "HN", "JM", "NI", "PA", "PE", "PR", "SR", "TT", "UM", "VI"
}

COUNTRY_NAME_ALIASES = {
    "united states": "US",
    "usa": "US",
    "canada": "CA",
    "mexico": "MX",
    "brazil": "BR",
    "japan": "JP",
    "korea": "KR",
    "taiwan": "TW",
    "philippines": "PH",
    "colombia": "CO",
    "venezuela": "VE",
    "united kingdom": "GB",
    "great britain": "GB",
    "ireland": "IE",
    "france": "FR",
    "germany": "DE",
    "poland": "PL",
    "spain": "ES",
    "italy": "IT",
    "netherlands": "NL",
    "australia": "AU",
    "new zealand": "NZ",
}

WINDOWS_50HZ_TIMEZONE_MARKERS = {
    "gmt standard time",
    "gmt daylight time",
}

def detect_mains_frequency() -> int:
    """
    Detect the local mains AC frequency (50 Hz or 60 Hz).

    The function checks the `EEG_MAINS_FREQ` environment variable first for an explicit override.
    If not found, it attempts to deduce the frequency based on the system locale and standard
    regional power grid mappings. Defaults to 50 Hz on failure.

    Returns
    -------
    int
        The detected or default mains frequency in Hertz (either 50 or 60).
    """
    # First, check if the user has explicitly set the frequency via environment variables.
    override = os.getenv("EEG_MAINS_FREQ")
    if override:
        try:
            # Parse the override string to an integer, handling potential decimal strings.
            freq = int(float(override))
            if freq in {50, 60}:
                logger.info("Using EEG_MAINS_FREQ override -> %dHz mains frequency.", freq)
                return freq
        except ValueError:
            pass
        logger.warning("Ignoring invalid EEG_MAINS_FREQ=%r. Expected 50 or 60.", override)

    timezone_names = _current_timezone_names()
    timezone_frequency = _frequency_from_timezone_names(timezone_names)
    if timezone_frequency is not None:
        logger.info(
            "Auto-detected timezone %s -> %dHz mains frequency.",
            ", ".join(timezone_names),
            timezone_frequency,
        )
        return timezone_frequency

    try:
        # Fall back to locale only when the timezone did not identify a grid.
        loc = _current_locale_identifier()
        country_code = _country_code_from_locale(loc)
        if country_code:
            # If the resolved country code is in our known 60Hz set, return 60.
            if country_code in COUNTRIES_60HZ:
                logger.info("Auto-detected locale %s -> 60Hz mains frequency.", loc)
                return 60
            # Otherwise, assume 50Hz (standard for most of the world).
            logger.info("Auto-detected locale %s -> 50Hz mains frequency.", loc)
            return 50
    except Exception as e:
        logger.warning("Failed to detect locale: %s. Defaulting to 50Hz.", e)

    # Final fallback if both override and locale detection fail.
    logger.info("Defaulting to 50Hz mains frequency.")
    return 50


def _current_timezone_names() -> tuple[str, ...]:
    return tuple(str(value).strip() for value in time.tzname if str(value).strip())


def _frequency_from_timezone_names(values: tuple[str, ...]) -> Optional[int]:
    """Resolve only timezone names whose regional grid is unambiguous here."""

    normalized = {str(value).strip().lower() for value in values}
    if normalized & WINDOWS_50HZ_TIMEZONE_MARKERS:
        return 50
    return None


def _current_locale_identifier() -> Optional[str]:
    """
    Retrieve the current locale identifier string.

    This function provides a fallback mechanism by checking standard POSIX
    environment variables if the `locale.getlocale()` call fails or returns None.

    Returns
    -------
    Optional[str]
        The locale string (e.g., 'en_US') if found, otherwise None.
    """
    # Attempt to get the locale from the standard library.
    loc, _encoding = locale.getlocale()
    if loc:
        return loc

    # Iterate through standard POSIX locale environment variables.
    for env_name in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
        value = os.getenv(env_name)
        if value:
            # Strip encoding or modifier suffixes (e.g., 'en_US.UTF-8' -> 'en_US')
            return value.split(":", 1)[0]
    return None


def _country_code_from_locale(value: Optional[str]) -> Optional[str]:
    """
    Extract a 2-letter ISO country code from a locale string.

    Parameters
    ----------
    value : Optional[str]
        The locale string to parse (e.g., 'en_US.UTF-8', 'fr-FR').

    Returns
    -------
    Optional[str]
        The parsed 2-letter country code in uppercase, or None if extraction fails.
    """
    if not value:
        return None

    normalized = str(value).strip()
    # Reject empty strings and POSIX generic locale settings.
    if not normalized or normalized.upper() in {"C", "POSIX"}:
        return None

    # Remove standard encoding and variant modifiers.
    normalized = normalized.split(".", 1)[0].split("@", 1)[0]
    
    # Try to match a typical `language_COUNTRY` format.
    match = re.search(r"(?:[_-])([A-Za-z]{2})(?:$|[^A-Za-z])", normalized)
    if match:
        return match.group(1).upper()

    # Fallback to checking full country names against known aliases.
    alias_key = normalized.replace("_", " ").replace("-", " ").lower()
    for name, country_code in COUNTRY_NAME_ALIASES.items():
        if name in alias_key:
            return country_code
            
    return None
