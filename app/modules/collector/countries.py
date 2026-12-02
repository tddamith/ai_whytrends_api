"""Country reference data. `gdelt` is the FIPS code GDELT's sourcecountry filter expects (differs from ISO)."""
from typing import Dict, Optional

COUNTRIES: Dict[str, Dict[str, Optional[str]]] = {
    "US": {"name": "United States", "gdelt": "US"}, "GB": {"name": "United Kingdom", "gdelt": "UK"},
    "LK": {"name": "Sri Lanka", "gdelt": "CE"},     "IN": {"name": "India", "gdelt": "IN"},
    "AU": {"name": "Australia", "gdelt": "AS"},      "CA": {"name": "Canada", "gdelt": "CA"},
    "DE": {"name": "Germany", "gdelt": "GM"},        "JP": {"name": "Japan", "gdelt": "JA"},
    "BR": {"name": "Brazil", "gdelt": "BR"},         "SG": {"name": "Singapore", "gdelt": "SN"},
    "FR": {"name": "France", "gdelt": "FR"},         "PK": {"name": "Pakistan", "gdelt": "PK"},
    "AE": {"name": "United Arab Emirates", "gdelt": "AE"},
    # optional extras (enable via EXTRA_COUNTRIES)
    "NZ": {"name": "New Zealand", "gdelt": "NZ"},    "ZA": {"name": "South Africa", "gdelt": "SF"},
    "NG": {"name": "Nigeria", "gdelt": "NI"},        "KE": {"name": "Kenya", "gdelt": "KE"},
    "MY": {"name": "Malaysia", "gdelt": "MY"},       "ID": {"name": "Indonesia", "gdelt": "ID"},
    "PH": {"name": "Philippines", "gdelt": "RP"},    "TH": {"name": "Thailand", "gdelt": "TH"},
    "MX": {"name": "Mexico", "gdelt": "MX"},         "ES": {"name": "Spain", "gdelt": "SP"},
    "IT": {"name": "Italy", "gdelt": "IT"},          "NL": {"name": "Netherlands", "gdelt": "NL"},
    "KR": {"name": "South Korea", "gdelt": "KS"},
}
